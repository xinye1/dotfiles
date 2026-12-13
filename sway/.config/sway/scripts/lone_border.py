#!/usr/bin/env python3
"""Fade the focused border when the focused workspace holds one window.

sway has one colour per border class and no rule keyed on how many windows
share a workspace. `smart_borders` can only hide the border, and hiding it is
wrong here: with zero gaps the border is the one edge between a lone window
and the bar (PLAYBOOK §9.8). So this listens for window and workspace events
and swaps `client.focused` between two colours:

    several windows   $frame   (calm, but the brightest edge on screen)
    one window        $muted   (structure only: nothing to tell it apart from)

`client.focused` is global, but only the focused window wears it, and that
window is always on the focused workspace, so counting there is enough.

The colours come from theme.gen.env at start, not from sway: config.d/theme
sets them, and `theme` reloads sway on a switch, which restarts this script
through its exec_always line. With no theme.gen.env (a fresh clone before
`theme` runs) it exits and the static `client.focused` line stands.

It speaks sway's IPC on $SWAYSOCK itself rather than through `swaymsg
-t subscribe`, so there is no child process to leak when sway's exec_always
`pkill -x lone_border.py` replaces it on reload. EOF on the socket means sway
is gone, and the script exits.

`#!/usr/bin/env python3` makes the process name `python3`, which that `pkill
-x` cannot see: every reload then leaked one more copy. So the script names
itself first thing (prctl PR_SET_NAME); tests/lone_border_test.py asserts it.
"""
import ctypes
import json
import os
import socket
import struct
import sys
from pathlib import Path

MAGIC = b"i3-ipc"
HEADER = struct.Struct("=6sII")
RUN_COMMAND, GET_TREE, SUBSCRIBE = 0, 4, 2
NAME = b"lone_border.py"  # the exec_always line's `pkill -x` target
PR_SET_NAME = 15


def name_self():
    try:
        ctypes.CDLL(None, use_errno=True).prctl(PR_SET_NAME, NAME, 0, 0, 0)
    except (OSError, AttributeError):
        pass


def theme_env():
    env = {}
    path = Path(os.environ.get("HOME", "~")) / ".config/sway/theme.gen.env"
    try:
        for line in path.read_text().splitlines():
            key, _, value = line.partition("=")
            if key.isupper() and value:
                env[key] = value
    except OSError:
        return None
    return env


class Ipc:
    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(path)

    def _read(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise EOFError
            buf += chunk
        return buf

    def send(self, kind, payload=""):
        body = payload.encode()
        self.sock.sendall(HEADER.pack(MAGIC, len(body), kind) + body)

    def recv(self):
        _, length, kind = HEADER.unpack(self._read(HEADER.size))
        return kind, json.loads(self._read(length))

    def request(self, kind, payload=""):
        self.send(kind, payload)
        return self.recv()[1]


def windows(node):
    """Count the windows under `node`: leaves of the tiling and floating trees."""
    children = node.get("nodes", []) + node.get("floating_nodes", [])
    if not children:
        return 1 if node.get("type") in ("con", "floating_con") else 0
    return sum(windows(child) for child in children)


def focused_workspace(node, workspace=None):
    if node.get("type") == "workspace":
        workspace = node
    if node.get("focused"):
        return workspace
    for child in node.get("nodes", []) + node.get("floating_nodes", []):
        found = focused_workspace(child, workspace)
        if found is not None:
            return found
    return None


def lone(tree):
    workspace = focused_workspace(tree)
    return workspace is not None and windows(workspace) == 1


def main():
    name_self()
    env = theme_env()
    sock = os.environ.get("SWAYSOCK")
    if env is None or not sock:
        return 0
    try:
        busy, quiet = env["FRAME"], env["MUTED"]
        rest = f'{env["BG"]} {env["FG_BRIGHT"]} {env["INDICATOR"]}'
    except KeyError:
        return 0

    try:
        commands = Ipc(sock)
        events = Ipc(sock)
        if not events.request(SUBSCRIBE, '["window","workspace"]').get("success"):
            return 1
        state = None
        while True:
            now = lone(commands.request(GET_TREE))
            if now != state:
                colour = quiet if now else busy
                commands.request(RUN_COMMAND, f"client.focused {colour} {rest} {colour}")
                state = now
            events.recv()
    except (EOFError, ConnectionError, OSError):
        return 0


if __name__ == "__main__":
    sys.exit(main())
