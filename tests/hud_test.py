"""Tests for the volume HUD (PLAYBOOK §9.34): sway/.config/sway/scripts/hud.sh,
the writer the volume and brightness keys run, and hud_osd.py, the overlay that
reads it.

hud.sh runs with pamixer and brightnessctl as logging stubs on a PATH holding
only the stub directory plus links to the few coreutils it needs, so the real
volume and brightness never change. hud_osd.py runs `--headless` (no window) or has its drawing called on
an offscreen cairo surface, so no overlay appears. XDG_RUNTIME_DIR and HOME are
throwaway, so the live FIFO and palette are never touched.

Each FIFO rule has a test that turns red without it (checked by mutation): the
overlay opening the FIFO read-only (one key press works, then nothing), a
write with no reader (a hung process per key press), and a write to a missing
path (a regular file shadowing the FIFO). The drawing tests assert the one
thing the number exists for: at every level some of its pixels contrast with
what is under them.

HUD_BIN / HUD_OSD_BIN point the suite at other copies (the mutation check).
"""
import importlib.util
import json
import os
import re
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "sway/.config/sway/scripts"
HUD = Path(os.environ.get("HUD_BIN", SCRIPTS / "hud.sh"))
OSD = Path(os.environ.get("HUD_OSD_BIN", SCRIPTS / "hud_osd.py"))
TEMPLATE = REPO / "sway/.config/sway/theme.gen.env.tmpl"

TOOLS = ("sh", "timeout", "rm", "id", "cat", "sleep")

PAMIXER = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps({"name": "pamixer", "argv": sys.argv[1:]}) + "\n")
args = sys.argv[1:]
if args == ["--get-volume"]:
    level = os.environ.get("STUB_LEVEL", "42")
    if level == "none":            # no default sink: pamixer prints nothing
        sys.exit(1)
    print(level)
    sys.exit(1 if level == "0" else 0)   # the real pamixer's quirk
if args == ["--get-mute"]:
    muted = os.environ.get("STUB_MUTED", "false")
    print(muted)
    sys.exit(0 if muted == "true" else 1)
'''

# Two palettes' worth of contrast is not needed here: distinct, exact values
# make "which colour is this pixel" unambiguous.
THEME_ENV = "BG=#102030\nFG=#f0e0d0\nDIM=#808080\nMUTED=#405060\nCRITICAL=#ff0000\n"


def load_osd():
    spec = importlib.util.spec_from_file_location("hud_osd", OSD)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


BRIGHTNESSCTL = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps({"name": "brightnessctl", "argv": sys.argv[1:]}) + "\n")
if "-m" in sys.argv:
    row = os.environ.get("STUB_BRIGHT_ROW", "intel_backlight,backlight,72000,60%,120000")
    if row == "none":              # no backlight device: brightnessctl prints nothing
        sys.exit(1)
    print(row)
'''


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hud_test."))
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.run_dir = self.tmp / "run"
        self.run_dir.mkdir(mode=0o700)
        self.home = self.tmp / "home"
        (self.home / ".config/sway").mkdir(parents=True)
        (self.home / ".config/sway/theme.gen.env").write_text(THEME_ENV)
        self.log = self.tmp / "log"
        self.log.touch()
        for tool in TOOLS:
            (self.bin / tool).symlink_to(os.path.realpath(shutil.which(tool)))
        # The resolved interpreter, not `which python3`: that can be a version
        # manager's shim, which refuses to run under another name.
        (self.bin / "python3").symlink_to(Path(sys.executable).resolve())
        for name, body in (("pamixer", PAMIXER), ("brightnessctl", BRIGHTNESSCTL)):
            stub = self.bin / name
            stub.write_text(body.replace("#!/usr/bin/env python3", f"#!{self.bin / 'python3'}", 1))
            stub.chmod(0o755)
        self.fifo = self.run_dir / "hud.fifo"
        self.procs, self.fds = [], []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
                p.wait()
        for fd in self.fds:
            os.close(fd)
        shutil.rmtree(self.tmp)

    def env(self, **extra):
        env = {"PATH": str(self.bin), "HOME": str(self.home),
               "XDG_RUNTIME_DIR": str(self.run_dir), "STUB_LOG": str(self.log)}
        env.update(extra)
        return env

    def hud(self, *args, timeout=10, **extra):
        return subprocess.run([str(HUD), *args], env=self.env(**extra), timeout=timeout,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, text=True)

    def calls(self, name):
        rows = [json.loads(l) for l in self.log.read_text().splitlines() if l]
        return [r["argv"] for r in rows if r["name"] == name]

    def pamixer_calls(self):
        return self.calls("pamixer")


class Writer(Sandbox):
    """hud.sh: the volume change always happens; the HUD write never blocks."""

    def reader(self):
        os.mkfifo(self.fifo)
        fd = os.open(self.fifo, os.O_RDWR | os.O_NONBLOCK)
        self.fds.append(fd)
        return fd

    def read(self, fd):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                return os.read(fd, 4096).decode()
            except BlockingIOError:
                time.sleep(0.02)
        return ""

    def test_level_and_muted_style_are_written(self):
        fd = self.reader()
        self.hud("volume", "up")
        self.assertEqual(self.read(fd), "42\n")
        self.hud("volume", "mute", STUB_MUTED="true", STUB_LEVEL="30")
        self.assertEqual(self.read(fd), "30 muted\n")

    def test_level_zero_is_written_despite_pamixer_exiting_1(self):
        fd = self.reader()
        self.hud("volume", "down", STUB_LEVEL="0")
        self.assertEqual(self.read(fd), "0\n")

    def test_pamixer_arguments(self):
        for key, change in (("up", ["-u", "-i", "2"]), ("down", ["-u", "-d", "2"]),
                            ("mute", ["--toggle-mute"])):
            self.log.write_text("")
            self.assertEqual(self.hud("volume", key).returncode, 0)
            self.assertEqual(self.pamixer_calls(),
                             [change, ["--get-volume"], ["--get-mute"]], key)

    def test_no_fifo_returns_at_once_and_creates_nothing(self):
        start = time.monotonic()
        r = self.hud("volume", "up")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(time.monotonic() - start, 0.9)
        self.assertFalse(self.fifo.exists(), "a write created a regular file at the FIFO path")
        self.assertEqual(self.pamixer_calls()[0], ["-u", "-i", "2"])

    def test_fifo_with_no_reader_does_not_hang(self):
        os.mkfifo(self.fifo)          # the overlay died: the FIFO is there, nobody reads it
        r = self.hud("volume", "up", timeout=5)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_no_sink_writes_nothing(self):
        fd = self.reader()
        self.hud("volume", "up", STUB_LEVEL="none")
        with self.assertRaises(BlockingIOError):
            os.read(fd, 4096)

    def test_brightness_level_is_written(self):
        fd = self.reader()
        self.hud("brightness", "up")
        self.assertEqual(self.read(fd), "60 brightness\n")

    def test_brightnessctl_arguments(self):
        for key, change in (("up", ["-c", "backlight", "set", "+5%"]),
                            ("down", ["-c", "backlight", "set", "5%-"])):
            self.log.write_text("")
            self.assertEqual(self.hud("brightness", key).returncode, 0)
            self.assertEqual(self.calls("brightnessctl"),
                             [change, ["-c", "backlight", "-m"]], key)

    def test_no_backlight_or_odd_output_writes_nothing(self):
        fd = self.reader()
        for row in ("none", "garbage", "a,b,c,x%,d"):
            self.assertEqual(self.hud("brightness", "up", STUB_BRIGHT_ROW=row).returncode, 0, row)
        with self.assertRaises(BlockingIOError):
            os.read(fd, 4096)

    def test_unknown_argument_changes_nothing(self):
        for args in (("volume", "louder"), ("volume",), ("brightness", "mute"),
                     ("brightness",), ("serve",), ()):
            self.assertEqual(self.hud(*args).returncode, 2, args)
        self.assertEqual(self.pamixer_calls(), [])
        self.assertEqual(self.calls("brightnessctl"), [])


class Daemon(Sandbox):
    """hud_osd.py --headless: the FIFO side of the overlay, with no window."""

    def start(self):
        p = subprocess.Popen([str(OSD), "--headless"], env=self.env(), text=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL)
        self.procs.append(p)
        deadline = time.monotonic() + 5
        while not (self.fifo.exists() and stat.S_ISFIFO(self.fifo.stat().st_mode)):
            self.assertLess(time.monotonic(), deadline, "overlay never made its FIFO")
            self.assertIsNone(p.poll(), "overlay exited")
            time.sleep(0.02)
        return p

    def line(self, p, timeout=5):
        """One line of the overlay's output, or a failure after `timeout` s.
        A bare readline() would wait forever on exactly the regression these
        tests exist for: an overlay that is alive but no longer reports.
        Reads the raw pipe into its own buffer: select() cannot see lines a
        file object has already buffered."""
        buf = self.__dict__.setdefault("_out", {}).setdefault(p.pid, b"")
        deadline = time.monotonic() + timeout
        while b"\n" not in buf:
            left = deadline - time.monotonic()
            ready, _, _ = select.select([p.stdout], [], [], max(left, 0))
            self.assertTrue(ready, "the overlay reported nothing within the deadline")
            chunk = os.read(p.stdout.fileno(), 4096)
            self.assertTrue(chunk, "the overlay closed its output")
            buf += chunk
        line, buf = buf.split(b"\n", 1)
        self._out[p.pid] = buf
        return line.decode().strip()

    def test_every_key_press_reaches_the_overlay_not_just_the_first(self):
        p = self.start()
        for level, muted in (("10", "false"), ("20", "false"), ("30", "true")):
            self.assertEqual(self.hud("volume", "up", STUB_LEVEL=level,
                                      STUB_MUTED=muted).returncode, 0)
        self.assertEqual(self.hud("brightness", "down").returncode, 0)
        lines = [self.line(p) for _ in range(4)]
        self.assertEqual(lines, ["10 volume", "20 volume", "30 muted", "60 brightness"])
        self.assertIsNone(p.poll(), "overlay exited after a writer closed")

    def test_idle_after_a_writer_closes(self):
        # Opened read-only, the FIFO reports a hang-up to every poll once the
        # last writer closes, and the main loop spins at full CPU while the
        # HUD looks perfectly fine.
        p = self.start()
        self.hud("volume", "up")
        self.line(p)
        def cpu():
            fields = Path(f"/proc/{p.pid}/stat").read_text().rsplit(")", 1)[1].split()
            return int(fields[11]) + int(fields[12])      # utime + stime, in ticks
        before = cpu()
        time.sleep(1)
        ticks = cpu() - before
        self.assertLess(ticks, os.sysconf("SC_CLK_TCK") // 10,
                        f"overlay used {ticks} ticks in an idle second: it is spinning")

    def test_replaces_a_regular_file_at_the_fifo_path(self):
        self.fifo.write_text("stale")
        self.start()

    def test_without_a_palette_it_leaves_no_fifo(self):
        (self.home / ".config/sway/theme.gen.env").unlink()
        self.fifo.write_text("stale")
        r = subprocess.run([str(OSD), "--headless"], env=self.env(), timeout=10,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertFalse(self.fifo.exists(), "a FIFO with no overlay makes every key press wait")


    def test_without_a_display_it_leaves_no_fifo(self):
        # The window path, not --headless: GTK cannot start with no display,
        # and a FIFO left behind would make every key press wait.
        os.mkfifo(self.fifo)
        r = subprocess.run([str(OSD)], env=self.env(), timeout=20,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertFalse(self.fifo.exists(), "a FIFO with no overlay makes every key press wait")


    def test_a_path_that_reappears_during_restart_is_retried(self):
        # The race make_fifo closes: the first mkfifo finds a regular file a
        # writer's `>` created after the unlink.
        osd = load_osd()
        real, calls = os.mkfifo, []

        def racing_mkfifo(path, mode):
            calls.append(path)
            if len(calls) == 1:
                Path(path).write_text("created by a writer's >")
            return real(path, mode)

        os.mkfifo = racing_mkfifo
        try:
            osd.make_fifo(self.fifo)
        finally:
            os.mkfifo = real
        self.assertTrue(stat.S_ISFIFO(self.fifo.stat().st_mode))
        self.assertEqual(len(calls), 2)


class Parsing(unittest.TestCase):
    def setUp(self):
        self.osd = load_osd()

    def test_parse_line(self):
        p = self.osd.parse_line
        self.assertEqual(p("42"), (42, "volume"))
        self.assertEqual(p("42 muted"), (42, "muted"))
        self.assertEqual(p("42 brightness"), (42, "brightness"))
        self.assertEqual(p("150"), (100, "volume"))
        for bad in ("", "x", "-3", "42 loud", "42 volume", "42 muted extra", "4.5"):
            self.assertIsNone(p(bad), bad)

    def test_icons_step_through_the_levels_like_waybar(self):
        icon, icons = self.osd.icon, self.osd.ICONS
        for kind, seq in icons.items():
            self.assertEqual(icon(0, kind), seq[0], kind)
            self.assertEqual(icon(100, kind), seq[-1], kind)
            seen = [icon(level, kind) for level in range(101)]
            self.assertEqual(sorted(set(seen), key=seen.index), list(seq), kind)
        # The same glyphs waybar shows, so the bar and the HUD agree.
        waybar = (REPO / "waybar/.config/waybar/config").read_text()
        for seq in icons.values():
            for glyph in seq:
                self.assertIn(glyph, waybar, f"U+{ord(glyph):X} is not one of waybar's icons")

    def test_every_role_the_overlay_draws_with_is_rendered(self):
        keys = set(re.findall(r"^([A-Z_]+)=\{\{", TEMPLATE.read_text(), re.M))
        for role in self.osd.ROLES:
            self.assertIn(role, keys, f"theme.gen.env.tmpl has no {role}=")


class Drawing(unittest.TestCase):
    """The number must contrast with what is under it, at every level."""

    def setUp(self):
        import cairo
        self.cairo = cairo
        self.osd = load_osd()
        self.colours = self.osd.parse_env(THEME_ENV)

    def render(self, level, kind="volume"):
        osd, cairo = self.osd, self.cairo
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, osd.WIDTH, osd.HEIGHT)
        osd.draw(cairo.Context(surf), level, kind, self.colours)
        surf.flush()
        data, stride = bytes(surf.get_data()), surf.get_stride()

        def px(x, y):                       # ARGB32 is BGRA in memory, little-endian
            b, g, r, a = data[y * stride + x * 4: y * stride + x * 4 + 4]
            return (r, g, b, a)
        return px

    def rgb(self, role):
        return tuple(round(c * 255) for c in self.colours[role])

    def count(self, px, role, xs):
        inset = self.osd.BORDER + self.osd.PAD
        want = self.rgb(role) + (255,)
        return sum(px(x, y) == want for x in xs
                   for y in range(inset, self.osd.HEIGHT - inset))

    def middle(self):
        return range(self.osd.WIDTH // 2 - 30, self.osd.WIDTH // 2 + 30)

    def test_full_bar_draws_the_number_in_bg(self):
        px = self.render(100)
        self.assertGreater(self.count(px, "BG", self.middle()), 20,
                           "number invisible on a full bar")

    def test_empty_bar_draws_the_number_in_fg(self):
        px = self.render(0)
        self.assertGreater(self.count(px, "FG", self.middle()), 20,
                           "number invisible on an empty bar")

    def test_half_bar_splits_the_number_at_the_fill_edge(self):
        px = self.render(50)
        w = self.osd.WIDTH
        left, right = range(w // 2 - 30, w // 2 - 2), range(w // 2 + 2, w // 2 + 30)
        self.assertGreater(self.count(px, "BG", left), 3, "left half of the number invisible")
        self.assertGreater(self.count(px, "FG", right), 3, "right half of the number invisible")

    def test_brightness_number_inverts_too(self):
        px = self.render(100, kind="brightness")
        self.assertGreater(self.count(px, "BG", self.middle()), 20)
        px = self.render(0, kind="brightness")
        self.assertGreater(self.count(px, "FG", self.middle()), 20)

    def test_muted_fill_is_dim_and_number_still_inverts(self):
        px = self.render(100, kind="muted")
        self.assertGreater(self.count(px, "DIM", range(10, 40)), 20)
        self.assertGreater(self.count(px, "BG", self.middle()), 20)


if __name__ == "__main__":
    unittest.main()
