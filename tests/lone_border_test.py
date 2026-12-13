"""lone_border.py against a fake sway IPC socket; never reaches the live sway.

The fake answers GET_TREE from a script of trees and records every RUN_COMMAND.
After each GET_TREE reply it sends one window event, which makes the script look
again; when the trees run out it closes the socket. The assertions: one window
-> $muted, several (tiled or floating) -> $frame, only the focused workspace
counts, an empty focused workspace is not lone, the command keeps all five
columns, an unchanged count sends nothing, the process is named for the
exec_always `pkill -x`, no theme.gen.env sends nothing, and EOF ends the script.

LONE_BORDER_BIN points it at a copy for mutation checks.
"""
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
BIN = os.environ.get(
    "LONE_BORDER_BIN", str(REPO / "sway/.config/sway/scripts/lone_border.py"))
HEADER = struct.Struct("=6sII")
ENV = {"FRAME": "#111111", "MUTED": "#222222", "BG": "#000000",
       "FG_BRIGHT": "#ffffff", "INDICATOR": "#333333"}
failures = 0


def check(name, ok):
    global failures
    print(("ok   " if ok else "FAIL ") + name)
    failures += not ok


def win(focused=False):
    return {"type": "con", "focused": focused, "nodes": [], "floating_nodes": []}


def tree(*workspaces):
    return {"type": "root", "nodes": [{"type": "output", "nodes": list(workspaces)}]}


def ws(tiled, floating=(), focused=False):
    return {"type": "workspace", "focused": focused,
            "nodes": list(tiled), "floating_nodes": list(floating)}


def send(conn, kind, obj):
    body = json.dumps(obj).encode()
    conn.sendall(HEADER.pack(b"i3-ipc", len(body), kind) + body)


def recv(conn):
    head = b""
    while len(head) < HEADER.size:
        chunk = conn.recv(HEADER.size - len(head))
        if not chunk:
            return None
        head += chunk
    _, length, kind = HEADER.unpack(head)
    body = b""
    while len(body) < length:
        body += conn.recv(length - len(body))
    return kind, body.decode()


def run(trees, env=ENV):
    """Serve `trees` in order; return the RUN_COMMAND payloads and the exit code."""
    tmp = Path(tempfile.mkdtemp(dir="/tmp", prefix="lbt"))
    home = tmp / "home"
    (home / ".config/sway").mkdir(parents=True)
    if env is not None:
        (home / ".config/sway/theme.gen.env").write_text(
            "".join(f"{k}={v}\n" for k, v in env.items()))
    path = str(tmp / "s")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen(2)
    server.settimeout(5)
    commands = []
    state = {"events": None, "comm": None}

    def serve():
        try:
            first, second = server.accept()[0], server.accept()[0]
        except OSError:
            return
        conns = {first: None, second: None}
        pending = list(trees)
        # Whichever connection subscribes is the event one.
        for conn in (first, second):
            conn.settimeout(5)
        import select
        while True:
            ready, _, _ = select.select(list(conns), [], [], 5)
            if not ready:
                break
            for conn in ready:
                msg = recv(conn)
                if msg is None:
                    return
                kind, body = msg
                if kind == 2:
                    state["comm"] = Path(f"/proc/{proc.pid}/comm").read_text().strip()
                    state["events"] = conn
                    send(conn, 2, {"success": True})
                elif kind == 4:
                    if not pending:
                        for c in conns:
                            c.close()
                        return
                    send(conn, 4, pending.pop(0))
                    if state["events"] is not None:
                        send(state["events"], 0x80000003, {"change": "focus"})
                elif kind == 0:
                    commands.append(body)
                    send(conn, 0, [{"success": True}])

    child_env = {"HOME": str(home), "SWAYSOCK": path, "PATH": "/usr/bin:/bin"}
    # Through env, as the shebang runs it, so the name it starts with is python3.
    proc = subprocess.Popen(["/usr/bin/env", "python3", BIN], env=child_env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        code = proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        # A copy that ignores EOF would stay alive, and a stray process named
        # lone_border.py fails check_consumers.sh's one-copy assertion.
        code = None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        thread.join(5)
        server.close()
    run.comm = state["comm"]
    return commands, code


def colour(cmd):
    return cmd.split()[1]


one = tree(ws([win(True)], focused=False))
two = tree(ws([win(True), win()]))
float_two = tree(ws([win()], [win(True)]))
other_full = tree(ws([win(True)]), ws([win(), win()]))
empty_focus = tree(ws([], focused=True), ws([win(), win()]))

cmds, code = run([one])
check("one window -> muted", [colour(c) for c in cmds] == ["#222222"])
check("command keeps all five columns",
      cmds == ["client.focused #222222 #000000 #ffffff #333333 #222222"])
check("EOF from sway ends the script with 0", code == 0)
check("the process is named for the exec_always `pkill -x`",
      run.comm == "lone_border.py")

cmds, _ = run([two])
check("two tiled windows -> frame", [colour(c) for c in cmds] == ["#111111"])

cmds, _ = run([float_two])
check("a floating window counts", [colour(c) for c in cmds] == ["#111111"])

cmds, _ = run([other_full])
check("only the focused workspace counts", [colour(c) for c in cmds] == ["#222222"])

cmds, _ = run([empty_focus])
check("an empty focused workspace is not lone", [colour(c) for c in cmds] == ["#111111"])

cmds, _ = run([two, two, one, one, two])
check("a command only when the count crosses one",
      [colour(c) for c in cmds] == ["#111111", "#222222", "#111111"])

cmds, code = run([one], env=None)
check("no theme.gen.env -> exits, sends nothing", cmds == [] and code == 0)

sys.exit(1 if failures else 0)
