#!/usr/bin/env python3
"""Install, update or remove the Claude usage tray on the Windows host.

Run from inside WSL, in the distro whose ~/.claude the tray should report on:

    python3 windows/claude-usage/install.py               # install or update
    python3 windows/claude-usage/install.py --palette gruvbox
    python3 windows/claude-usage/install.py --uninstall
    python3 windows/claude-usage/install.py --status | --start | --stop
    python3 windows/claude-usage/install.py --ensure        # the WSL timer's job

Operational cheat sheet: README.md beside this file. What it does
(PLAYBOOK §9.31): copies ClaudeUsageTray.ps1 to
%LOCALAPPDATA%\\ClaudeUsage, writes config.json beside it — this distro, the
python3 and claude_usage.py the tray runs through `wsl.exe --exec`, and the
palette's roles rendered from palettes.toml, so the repo itself carries no hex
— puts a shortcut in the Startup folder, and restarts the tray so the update
takes effect. Where this WSL runs systemd it also installs a user timer that
runs `--ensure` every few minutes: the Startup folder is the only logon trigger
and Windows has skipped it, so WSL starts the tray when it should be running
and is not. Re-running it is the update procedure after a `git pull` that
touches the tray script; Python-side changes need nothing, because the tray
runs claude_usage.py straight from this checkout.

Stdlib only, like claude_usage.py.
"""
import argparse
import base64
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
TRAY_PS1 = HERE / "ClaudeUsageTray.ps1"
COLLECTOR = REPO / "waybar" / ".config" / "waybar" / "scripts" / "claude_usage.py"
PALETTES = REPO / "palettes.toml"
DEFAULT_PALETTE = "nord"      # the repo's default and original (PLAYBOOK §3)
APP_DIR = "ClaudeUsage"       # under %LOCALAPPDATA%
SHORTCUT = "Claude Usage.lnk"
EXIT_EVENT = r"Local\ClaudeUsageTray.Exit"   # ClaudeUsageTray.ps1 listens on it
# Every file the tray or this script creates in APP_DIR: --uninstall removes
# exactly these and then the directory only if that left it empty.
OWNED = ("ClaudeUsageTray.ps1", "config.json", "last.json", "notify.json",
         "icon.png", "tray.log", "tray.log.1", "stopped")
# Written when the tray is stopped on purpose (its Exit item, --stop,
# --no-start); --ensure leaves the tray down while it is newer than this logon.
STOPPED = "stopped"
UNIT = "claude-usage-tray"    # the WSL-side systemd user .service and .timer
ENSURE_EVERY = "5min"
TOAST_NAME = "Claude usage"   # the tray's $ToastName; --uninstall finds its keys by it


def active_palette(env):
    """The palette `theme` last applied on this machine, else the default.

    `theme` keeps it in $XDG_STATE_HOME/theme/palette (PLAYBOOK §3.3). Inside
    WSL that file usually does not exist — `theme` runs on the sway desktop —
    so the default is the normal case here, not a fallback for a broken one.
    """
    state = Path(env.get("XDG_STATE_HOME") or Path(env.get("HOME", "~")).expanduser() / ".local" / "state")
    try:
        name = (state / "theme" / "palette").read_text().strip()
    except OSError:
        return DEFAULT_PALETTE
    return name or DEFAULT_PALETTE


def palette_roles(path, name):
    """The palette's top-level roles (bg, fg, indicator, ...) as {role: hex}.

    Sub-tables such as `[nord.ansi]` are the terminal ramp, not roles, and
    are left out. An unknown name is an error naming the choices, the same
    courtesy `theme` extends.
    """
    with open(path, "rb") as fh:
        table = tomllib.load(fh)
    if name not in table:
        raise SystemExit(f"install: no palette {name!r} in {path} "
                         f"(choices: {', '.join(sorted(table))})")
    return {k: v for k, v in table[name].items() if isinstance(v, str)}


def build_config(distro, python, script, interval, palette, roles, notify=True):
    return {"distro": distro, "python": python, "script": str(script),
            "interval": interval, "notify": notify, "palette": palette,
            "theme": roles}


def default_python():
    """The interpreter the tray runs claude_usage.py with.

    /usr/bin/python3 when it exists, deliberately not sys.executable: an
    installer run from inside an activated venv would otherwise pin the tray
    to that venv, and it would break the day the venv is deleted.
    """
    return "/usr/bin/python3" if Path("/usr/bin/python3").exists() else (
        shutil.which("python3") or sys.executable)


def ps_literal(s):
    """A PowerShell single-quoted string literal: nothing inside expands."""
    return "'" + str(s).replace("'", "''") + "'"


def tray_command_args(ps1_windows_path):
    """powershell.exe's arguments, as the Startup shortcut passes them.

    The shortcut targets conhost.exe rather than powershell.exe. With the
    default terminal set to Windows Terminal (or "let Windows decide", which
    is the same thing on Windows 11), powershell.exe started from a shortcut
    opens a Terminal window that `-WindowStyle Hidden` cannot hide; conhost
    keeps it in the classic console, which `-WindowStyle Hidden` can.
    `conhost --headless` would hide it entirely but is refused (access denied)
    on managed machines, and a compiled hidden launcher is exactly what
    antivirus flags — both tried, PLAYBOOK §9.31.
    """
    return ("powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden "
            f'-File "{ps1_windows_path}"')


def ours(ps1):
    """A Where-Object filter for *this* session's tray running *this* script.

    By script name alone, a stop could reach a tray in another logon session
    of the same account (the exit event is session-local, the process list is
    not) and force-close it. .Contains, not -like: a path is not a pattern.
    """
    return ("Where-Object { $_.SessionId -eq [Diagnostics.Process]::GetCurrentProcess().SessionId -and "
            f"$_.CommandLine -and $_.CommandLine.Contains({ps_literal(ps1)}) }}")


def stop_snippet(ps1):
    """PowerShell that asks a running tray to exit, then makes sure.

    Signalling the tray's named event lets it remove its own icon; a killed
    process leaves a ghost icon in the notification area until hovered.
    """
    return f"""
$ev = $null
if ([Threading.EventWaitHandle]::TryOpenExisting({ps_literal(EXIT_EVENT)}, [ref]$ev)) {{ [void]$ev.Set(); $ev.Dispose() }}
$deadline = (Get-Date).AddSeconds(5)
do {{
    $left = @(Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" | {ours(ps1)})
    if ($left.Count -eq 0) {{ break }}
    Start-Sleep -Milliseconds 200
}} while ((Get-Date) -lt $deadline)
foreach ($p in $left) {{ Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }}
"""


def start_snippet(app_dir, ps1):
    """Start the tray exactly as the Startup shortcut does, without needing
    the shortcut: the README allows deleting it to stop logon starts."""
    return (f"Start-Process -FilePath (Join-Path $env:SystemRoot 'System32\\conhost.exe') "
            f"-ArgumentList {ps_literal(tray_command_args(ps1))} "
            f"-WorkingDirectory {ps_literal(app_dir)} -WindowStyle Minimized\n")


def install_snippet(lnk, app_dir, ps1, start):
    s = stop_snippet(ps1) + f"""
$sh = New-Object -ComObject WScript.Shell
$l = $sh.CreateShortcut({ps_literal(lnk)})
$l.TargetPath = Join-Path $env:SystemRoot 'System32\\conhost.exe'
$l.Arguments = {ps_literal(tray_command_args(ps1))}
$l.WorkingDirectory = {ps_literal(app_dir)}
$l.WindowStyle = 7
$l.Description = 'Claude Code usage in the notification area (dotfiles windows/claude-usage)'
$l.Save()
"""
    if start:
        s += start_snippet(app_dir, ps1)
    return s


def uninstall_snippet(lnk):
    """Remove the shortcut, and the toast names the tray registered — found by
    their DisplayName, so a key some other program owns is never touched."""
    return f"""
Remove-Item -LiteralPath {ps_literal(lnk)} -ErrorAction SilentlyContinue
Get-ChildItem 'HKCU:\\Software\\Classes\\AppUserModelId' -ErrorAction SilentlyContinue |
    Where-Object {{ $_.PSChildName -like 'Microsoft.Explorer.Notification.*' -and
                   $_.GetValue('DisplayName') -eq {ps_literal(TOAST_NAME)} }} |
    Remove-Item -Recurse -Force
"""


def status_snippet(ps1):
    return (f"""@(Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" | {ours(ps1)}) | """
            """ForEach-Object { "pid=$($_.ProcessId)" }\n""")


def ensure_snippet(ps1, lnk):
    """The running trays, whether the logon shortcut exists, and when this
    Windows logon began (epoch seconds).

    The shortcut is the user's say on starting at logon (the README offers
    deleting it to stop that), and --ensure stands in for a logon start that
    did not happen, so without the shortcut there is nothing to stand in for.

    The logon is sihost.exe's start in this session: it starts once per
    sign-in and, unlike explorer.exe, is not restarted when the shell crashes.
    Boot time is the fallback, and a worse one: with Fast Startup a shutdown
    hibernates the kernel, so the boot time can predate many logons.
    """
    return status_snippet(ps1) + f"if (Test-Path -LiteralPath {ps_literal(lnk)}) {{ 'shortcut=1' }}\n" + """$me = [Diagnostics.Process]::GetCurrentProcess().SessionId
$s = Get-Process sihost -ErrorAction SilentlyContinue | Where-Object { $_.SessionId -eq $me } | Sort-Object StartTime | Select-Object -First 1
$t = if ($s) { $s.StartTime } else { (Get-CimInstance Win32_OperatingSystem).LastBootUpTime }
"logon=$(([DateTimeOffset]$t).ToUnixTimeSeconds())"
"""


def parse_ps(ps_out):
    """(pids, logon epoch or None, shortcut present) from status_snippet /
    ensure_snippet output."""
    pids, logon, shortcut = [], None, False
    for line in ps_out.splitlines():
        key, _, value = line.strip().partition("=")
        if key == "pid":
            pids.append(value)
        elif key == "shortcut":
            shortcut = value == "1"
        elif key == "logon":
            try:
                logon = int(value)
            except ValueError:
                pass
    return pids, logon, shortcut


def ensure_decision(ps_out, installed, stopped_at):
    """What --ensure does: 'start', or why not.

    `stopped_at` is the stop marker's mtime (None when absent). A stop counts
    only within the logon it was made in — the README promises the tray back
    at the next logon, and this is what keeps that promise when Windows skips
    the Startup folder. With the logon unknown, a marker counts: restarting a
    tray someone exited is the worse mistake than leaving one down.
    """
    pids, logon, shortcut = parse_ps(ps_out)
    if not installed:
        return "not installed"
    if pids:
        return "running"
    if not shortcut:
        return "no logon shortcut"
    if stopped_at is not None and (logon is None or stopped_at >= logon):
        return "stopped on purpose"
    return "start"


def unit_files(python, script, distro, powershell):
    """The WSL-side watchdog: {filename: text} for ~/.config/systemd/user.

    The user manager's environment has neither WSL_DISTRO_NAME nor the
    Windows PATH entries a login shell gets, so the unit carries both.
    """
    path = f"{Path(powershell).parent}:/usr/local/bin:/usr/bin:/bin"
    service = f"""[Unit]
Description=Start the Windows Claude usage tray if it should be running and is not
Documentation=file://{Path(script).parent / 'README.md'}

[Service]
Type=oneshot
Environment="WSL_DISTRO_NAME={distro}"
Environment="PATH={path}"
ExecStart="{python}" "{script}" --ensure
"""
    timer = f"""[Unit]
Description=Check the Windows Claude usage tray every {ENSURE_EVERY}

[Timer]
OnActiveSec=1min
OnUnitActiveSec={ENSURE_EVERY}

[Install]
WantedBy=timers.target
"""
    return {f"{UNIT}.service": service, f"{UNIT}.timer": timer}


def systemd_user_dir(env):
    return Path(env.get("XDG_CONFIG_HOME") or Path(env.get("HOME", "~")).expanduser() / ".config") / "systemd" / "user"


def have_systemd():
    return Path("/run/systemd/system").is_dir() and shutil.which("systemctl") is not None


def systemctl(*args):
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True)


def install_watchdog(python):
    """Write and enable the timer; False when this WSL has no systemd."""
    if not have_systemd():
        return False
    d = systemd_user_dir(os.environ)
    d.mkdir(parents=True, exist_ok=True)
    units = unit_files(python, Path(__file__).resolve(), os.environ["WSL_DISTRO_NAME"],
                       shutil.which("powershell.exe"))
    for name, text in units.items():
        (d / name).write_text(text)
    systemctl("daemon-reload")
    r = systemctl("enable", "--now", f"{UNIT}.timer")
    if r.returncode != 0:
        raise SystemExit(f"install: enabling {UNIT}.timer failed:\n{r.stderr.strip()}")
    return True


def remove_watchdog():
    d = systemd_user_dir(os.environ)
    if not (d / f"{UNIT}.timer").exists() and not (d / f"{UNIT}.service").exists():
        return
    if have_systemd():
        systemctl("disable", "--now", f"{UNIT}.timer")
    for suffix in (".timer", ".service"):
        (d / f"{UNIT}{suffix}").unlink(missing_ok=True)
    if have_systemd():
        systemctl("daemon-reload")


def watchdog_state():
    if not (systemd_user_dir(os.environ) / f"{UNIT}.timer").exists():
        return "not installed (re-run install.py)" if have_systemd() else "none (no systemd in this WSL)"
    return systemctl("is-active", f"{UNIT}.timer").stdout.strip() or "unknown"


def stopped_at(app):
    """The stop marker's mtime, or None; a marker removed mid-read is absent."""
    try:
        return (app / STOPPED).stat().st_mtime
    except FileNotFoundError:
        return None


def held_lock(env):
    """Serialises every run of this script on the machine.

    --ensure checks and then starts; without the lock, a --stop (or an
    install's restart, or --no-start) could finish between the two, and
    the timer would start the tray straight after it was stopped. The
    tray's own Exit needs no lock: it writes the marker before exiting.
    """
    d = Path(env.get("XDG_RUNTIME_DIR") or tempfile.gettempdir())
    fh = open(d / "claude-usage-tray.lock", "a")
    fcntl.flock(fh, fcntl.LOCK_EX)
    return fh


def mark_stopped(app, stopped):
    marker = app / STOPPED
    if stopped:
        marker.write_text(time.strftime("%Y-%m-%d %H:%M:%S\n"))
    else:
        marker.unlink(missing_ok=True)


def append_log(app, message):
    """A line in the tray's own log, so --status and Open log show it."""
    try:
        with open(app / "tray.log", "a", newline="\r\n") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    except OSError:
        pass


def status_report(ps_out, app, watchdog=None):
    """Plain-language state from the process list and the files in APP_DIR."""
    pids, _, _ = parse_ps(ps_out)
    lines = [f"tray: {'running, pid ' + ', '.join(pids) if pids else 'not running'}"]
    if not (app / "config.json").exists():
        lines.append("install: not installed")
        return "\n".join(lines)
    try:
        cfg = json.loads((app / "config.json").read_text())
        lines.append(f"config: distro {cfg.get('distro')!r}, every {cfg.get('interval')}s, "
                     f"notifications {'on' if cfg.get('notify', True) else 'off'}, "
                     f"palette {cfg.get('palette')!r}")
    except (OSError, ValueError) as e:
        lines.append(f"config: unreadable ({e})")
    if watchdog is not None:
        lines.append(f"watchdog: {UNIT}.timer {watchdog}")
    try:
        stop = (app / STOPPED).read_text().strip()
    except FileNotFoundError:
        stop = None
    if stop is not None:
        lines.append(f"stopped on purpose at {stop} "
                     "(tray Exit, --stop or --no-start); the timer honours it only if it is newer than this Windows logon")
    log = app / "tray.log"
    if log.exists():
        lines.append("log (last 5):")
        lines += ["  " + l for l in log.read_text(errors="replace").splitlines()[-5:]]
    return "\n".join(lines)


def run_powershell(script):
    """Run a PowerShell script on the host. -EncodedCommand, because quoting a
    script through wsl -> powershell.exe's command-line parser is a bug farm."""
    encoded = base64.b64encode(script.encode("utf-16-le")).decode()
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive",
                        "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
                       capture_output=True, text=True, cwd="/mnt/c")
    if r.returncode != 0:
        raise SystemExit(f"install: powershell.exe failed ({r.returncode}):\n{r.stderr.strip()}")
    return r.stdout.replace("\r", "")


def windows_folders():
    out = run_powershell("[Environment]::GetFolderPath('LocalApplicationData'); "
                         "[Environment]::GetFolderPath('Startup')")
    local, startup = [l for l in out.splitlines() if l.strip()][:2]
    return local.strip(), startup.strip()


def to_wsl(path):
    return Path(subprocess.run(["wslpath", "-u", path], capture_output=True,
                               text=True, check=True).stdout.strip())


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--palette", help="palette from palettes.toml "
                    "(default: the one `theme` last applied, else nord)")
    ap.add_argument("--interval", type=int, default=60,
                    help="seconds between collector runs (default 60; the API "
                    "itself is still fetched at most every 300s)")
    ap.add_argument("--python", default=None, help="python3 inside WSL")
    ap.add_argument("--no-notify", action="store_true",
                    help="no toasts at 70/90/100%% or on a limit's reset")
    ap.add_argument("--no-start", action="store_true", help="install without starting")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--uninstall", action="store_true",
                      help="stop the tray; remove its shortcut, files and toast name")
    mode.add_argument("--start", action="store_true", help="start the installed tray")
    mode.add_argument("--stop", action="store_true", help="stop the tray (it returns at next logon)")
    mode.add_argument("--status", action="store_true", help="is it running, and the log's tail")
    mode.add_argument("--ensure", action="store_true",
                      help="start the tray if it is installed, not running and not stopped "
                      "on purpose this logon (what the WSL timer runs)")
    args = ap.parse_args(argv)

    distro = os.environ.get("WSL_DISTRO_NAME")
    if not distro or not shutil.which("powershell.exe"):
        raise SystemExit("install: run this inside WSL with Windows interop enabled "
                         "(WSL_DISTRO_NAME unset or powershell.exe not on PATH)")
    if args.interval < 15:
        raise SystemExit("install: --interval below 15s would only burn CPU; the "
                         "API is cached for 300s regardless")

    lock = held_lock(os.environ)   # noqa: F841 - held until exit
    local, startup = windows_folders()
    app_win = f"{local}\\{APP_DIR}"
    lnk_win = f"{startup}\\{SHORTCUT}"
    app = to_wsl(local) / APP_DIR

    ps1_win = f"{app_win}\\{TRAY_PS1.name}"
    if args.ensure:
        # The marker is read after the check: the tray's Exit writes it before
        # exiting, so a check that no longer sees the tray finds the marker.
        ps_out = run_powershell(ensure_snippet(ps1_win, lnk_win))
        decision = ensure_decision(ps_out, (app / TRAY_PS1.name).exists(), stopped_at(app))
        if decision == "start":
            run_powershell(start_snippet(app_win, ps1_win))
            append_log(app, "watchdog: tray was not running; started it from WSL")
        print(f"ensure: {decision}")
        return
    if args.stop:
        run_powershell(stop_snippet(ps1_win))
        if app.is_dir():
            mark_stopped(app, True)
        print("install: tray stopped; it starts again at next logon (or --start)")
        return
    if args.start:
        if not (app / TRAY_PS1.name).exists():
            raise SystemExit("install: not installed; run install.py without flags first")
        mark_stopped(app, False)
        run_powershell(start_snippet(app_win, ps1_win))
        print("install: tray started")
        return
    if args.status:
        print(status_report(run_powershell(status_snippet(ps1_win)), app, watchdog_state()))
        return
    if args.uninstall:
        remove_watchdog()
        run_powershell(stop_snippet(ps1_win) + uninstall_snippet(lnk_win))
        for name in OWNED:
            (app / name).unlink(missing_ok=True)
        try:
            app.rmdir()
        except OSError:
            pass   # something we did not create is in there: leave it
        print(f"install: removed the tray, its shortcut and {app_win}")
        return

    palette = args.palette or active_palette(os.environ)
    config = build_config(distro, args.python or default_python(), COLLECTOR,
                          args.interval, palette, palette_roles(PALETTES, palette),
                          notify=not args.no_notify)
    app.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(TRAY_PS1, app / TRAY_PS1.name)
    (app / "config.json").write_text(json.dumps(config, indent=2) + "\n")
    mark_stopped(app, args.no_start)
    run_powershell(install_snippet(lnk_win, app_win, ps1_win, not args.no_start))
    watchdog = install_watchdog(config["python"])
    print(f"install: tray script and config in {app_win}")
    print(f"install: starts at logon via {lnk_win}")
    print(f"install: WSL timer {UNIT}.timer starts it within {ENSURE_EVERY} if it is not running"
          if watchdog else "install: no systemd in this WSL, so no restart timer: logon shortcut only")
    print(f"install: reports on WSL distro {distro!r} with palette {palette!r}"
          + ("" if args.no_start else "; started"))
    print("install: notifications " + ("off" if args.no_notify else
          "on (70/90/100% and resets; right-click > Send test notification)"))
    print("install: a new icon starts in the overflow (^): drag it onto the taskbar once, or "
          "the tray moves itself out after your next sign-in (README.md)")


if __name__ == "__main__":
    main()
