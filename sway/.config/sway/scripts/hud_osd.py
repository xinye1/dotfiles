#!/usr/bin/python3
"""hud_osd.py — the volume HUD's overlay (PLAYBOOK §9.34).

A translucent bar, lower centre, shown for a moment after each volume or
brightness key, with an icon and the level as a number in the middle. It reads
`<level>`, `<level> muted` or `<level> brightness` lines from
$XDG_RUNTIME_DIR/hud.fifo, which `hud.sh` writes after pamixer or
brightnessctl has made the change.

The number inverts against the bar: over the filled part it is drawn in `bg`,
over the empty part in `fg`, split exactly at the fill edge. So at every level
each digit sits on a colour it contrasts with. It cannot invert against the
windows underneath: sway composites the overlay after it has drawn, so their
pixels are never visible to it. The 70% `bg` behind the bar is what keeps the
`fg` half readable over any content.

This replaced wob, which draws a bar but no text.

    hud_osd.py              run the overlay (exec_always, via `pkill -x hud_osd.py`)
    hud_osd.py --check      load GTK, layer shell and the palette, then exit
    hud_osd.py --headless   no window: print each value it would draw (tests)

/usr/bin/python3 rather than `env python3`: PyGObject is the system package,
and a version manager's python earlier on PATH would not have it.
"""
import os
import stat
import sys
from pathlib import Path

FIFO_NAME = "hud.fifo"
TIMEOUT_MS = 1200
WIDTH, HEIGHT = 320, 30
MARGIN_BOTTOM = 160          # clear of the bar and of mako's corner
BORDER, PAD, RADIUS = 2, 3, 6
BG_ALPHA = 0.70
FONT = "JetBrainsMono Nerd Font"
# Every key the drawing uses. tests/hud_test.py asserts each one is in
# theme.gen.env.tmpl, so a renamed role fails there, not as a dead HUD.
ROLES = ("BG", "FG", "DIM", "MUTED", "CRITICAL")
# The icons waybar's pulseaudio and backlight modules show
# (waybar/.config/waybar/config), so the HUD and the bar agree. Nerd Font
# Material Design codepoints; each list steps through the levels in order.
ICONS = {
    "volume": ("\U000f057f", "\U000f0580", "\U000f057e"),
    "muted": ("\U000f075f",),
    "brightness": ("\U000f0130", "\U000f0a9e", "\U000f0a9f", "\U000f0aa0", "\U000f0aa1",
                   "\U000f0aa2", "\U000f0aa3", "\U000f0aa4", "\U000f0aa5"),
}


def fifo_path(env=os.environ):
    runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(runtime) / FIFO_NAME


def parse_line(line):
    """`42` -> (42, "volume"); `42 muted` -> (42, "muted");
    `42 brightness` -> (42, "brightness"); anything else -> None."""
    words = line.split()
    if not words or not words[0].isdigit() or len(words) > 2:
        return None
    kind = words[1] if len(words) == 2 else "volume"
    if kind not in ICONS or kind == "volume" and len(words) == 2:
        return None
    return min(int(words[0]), 100), kind


def icon(level, kind):
    icons = ICONS[kind]
    return icons[min(len(icons) - 1, level * len(icons) // 100)]


def parse_env(text):
    """theme.gen.env's `KEY=#rrggbb` lines -> {KEY: (r, g, b)} in 0..1."""
    colours = {}
    for line in text.splitlines():
        key, sep, val = line.strip().partition("=")
        if sep and len(val) == 7 and val.startswith("#"):
            try:
                colours[key] = tuple(int(val[i:i + 2], 16) / 255 for i in (1, 3, 5))
            except ValueError:
                pass
    return colours


def load_colours(home):
    path = Path(home) / ".config/sway/theme.gen.env"
    colours = parse_env(path.read_text())
    missing = [r for r in ROLES if r not in colours]
    if missing:
        raise KeyError(f"{path} lacks {', '.join(missing)}")
    return colours


def rounded(cr, x, y, w, h, r):
    from math import pi
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, pi / 2)
    cr.arc(x + r, y + h - r, r, pi / 2, pi)
    cr.arc(x + r, y + r, r, pi, 3 * pi / 2)
    cr.close_path()


def draw(cr, level, kind, colours, w=WIDTH, h=HEIGHT):
    """Paint the HUD on a cairo context of size w x h."""
    import cairo
    muted = kind == "muted"
    bg, fg = colours["BG"], colours["FG"]
    fill = colours["DIM"] if muted else fg
    edge = colours["CRITICAL"] if muted else colours["MUTED"]

    cr.save()
    cr.set_operator(cairo.OPERATOR_SOURCE)
    cr.set_source_rgba(0, 0, 0, 0)
    cr.paint()
    cr.restore()

    rounded(cr, 0, 0, w, h, RADIUS)
    cr.set_source_rgba(*bg, BG_ALPHA)
    cr.fill()
    rounded(cr, BORDER / 2, BORDER / 2, w - BORDER, h - BORDER, RADIUS - BORDER / 2)
    cr.set_source_rgb(*edge)
    cr.set_line_width(BORDER)
    cr.stroke()

    inset = BORDER + PAD
    inner_w, inner_h = w - 2 * inset, h - 2 * inset
    edge_x = inset + round(inner_w * level / 100)
    cr.rectangle(inset, inset, edge_x - inset, inner_h)
    cr.set_source_rgb(*fill)
    cr.fill()

    text = f"{icon(level, kind)} {level}%"
    cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    cr.set_font_size(inner_h * 0.8)
    ext = cr.text_extents(text)
    x = w / 2 - ext.x_bearing - ext.width / 2
    y = h / 2 - ext.y_bearing - ext.height / 2
    # The same glyphs twice, each clipped to one side of the fill edge.
    for clip_x, clip_w, colour in ((0, edge_x, bg), (edge_x, w - edge_x, fg)):
        cr.save()
        cr.rectangle(clip_x, 0, clip_w, h)
        cr.clip()
        cr.set_source_rgb(*colour)
        cr.move_to(x, y)
        cr.show_text(text)
        cr.restore()


def make_fifo(path, attempts=5):
    """A fresh FIFO at `path`, replacing whatever was there (a stale regular
    file from a write to a missing path, or an old FIFO).

    Retried, because a key press during a restart can recreate the path
    between the unlink and the mkfifo: hud.sh checks `-p`, this process
    unlinks, and the writer's `>` then creates a regular file. sh cannot open
    without O_CREAT, so the race is closed here rather than there."""
    for _ in range(attempts):
        try:
            if not stat.S_ISDIR(path.lstat().st_mode):
                path.unlink()
        except FileNotFoundError:
            pass
        try:
            os.mkfifo(path, 0o600)
            return
        except FileExistsError:
            continue
    raise FileExistsError(f"{path} keeps reappearing; cannot make the FIFO")


def open_fifo(path):
    # Read-WRITE, so this process is always a writer too. Read-only, the FIFO
    # reports a hang-up to every poll once the last writer closes: a blocking
    # reader sees EOF and the HUD works once per login, and this non-blocking
    # one spins the main loop at full CPU (PLAYBOOK §9.34).
    return os.open(path, os.O_RDWR | os.O_NONBLOCK)


class Reader:
    """Splits the FIFO's bytes into lines; calls on_value for each valid one."""

    def __init__(self, fd, on_value):
        self.fd, self.on_value, self.buf = fd, on_value, b""

    def __call__(self, *_):
        try:
            self.buf += os.read(self.fd, 4096)
        except BlockingIOError:
            return True
        *lines, self.buf = self.buf.split(b"\n")
        for raw in lines:
            value = parse_line(raw.decode("utf-8", "replace"))
            if value is not None:
                self.on_value(*value)
        return True


def headless(path):
    from gi.repository import GLib
    make_fifo(path)
    fd = open_fifo(path)

    def show(level, kind):
        print(level, kind, flush=True)

    GLib.unix_fd_add_full(GLib.PRIORITY_DEFAULT, fd, GLib.IOCondition.IN, Reader(fd, show))
    GLib.MainLoop().run()


def overlay(path, colours):
    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("GtkLayerShell", "0.1")
    import cairo
    from gi.repository import GLib, Gtk, GtkLayerShell

    # Both checked before the FIFO exists: without a display, or on a
    # compositor with no layer shell, nothing could ever be drawn.
    if not Gtk.init_check(sys.argv)[0]:
        raise RuntimeError("no display to draw on")
    if not GtkLayerShell.is_supported():
        raise RuntimeError("the compositor has no layer shell")

    win = Gtk.Window()
    GtkLayerShell.init_for_window(win)
    GtkLayerShell.set_namespace(win, "hud")
    GtkLayerShell.set_layer(win, GtkLayerShell.Layer.OVERLAY)
    GtkLayerShell.set_anchor(win, GtkLayerShell.Edge.BOTTOM, True)
    GtkLayerShell.set_margin(win, GtkLayerShell.Edge.BOTTOM, MARGIN_BOTTOM)
    GtkLayerShell.set_keyboard_mode(win, GtkLayerShell.KeyboardMode.NONE)
    win.set_app_paintable(True)
    visual = win.get_screen().get_rgba_visual()
    if visual is not None:
        win.set_visual(visual)
    win.set_size_request(WIDTH, HEIGHT)

    state = {"level": 0, "kind": "volume", "timer": 0}
    area = Gtk.DrawingArea()
    area.connect("draw", lambda _w, cr: draw(cr, state["level"], state["kind"], colours,
                                             _w.get_allocated_width(), _w.get_allocated_height()))
    win.add(area)
    # Clicks pass through to the window underneath: an empty input region.
    win.connect("realize", lambda w: w.input_shape_combine_region(cairo.Region()))

    def hide():
        state["timer"] = 0
        win.hide()
        return False

    def show(level, kind):
        state["level"], state["kind"] = level, kind
        win.show_all()
        area.queue_draw()
        if state["timer"]:
            GLib.source_remove(state["timer"])
        state["timer"] = GLib.timeout_add(TIMEOUT_MS, hide)

    make_fifo(path)
    fd = open_fifo(path)
    GLib.unix_fd_add_full(GLib.PRIORITY_DEFAULT, fd, GLib.IOCondition.IN, Reader(fd, show))
    Gtk.main()


def main(argv):
    mode = argv[1] if len(argv) > 1 else ""
    if mode not in ("", "--check", "--headless"):
        print("usage: hud_osd.py [--check | --headless]", file=sys.stderr)
        return 2
    path = fifo_path()
    try:
        colours = load_colours(os.environ.get("HOME", "~"))
        if mode == "--headless":
            headless(path)
            return 0
        import gi
        gi.require_version("Gtk", "3.0")
        gi.require_version("GtkLayerShell", "0.1")
        from gi.repository import Gtk, GtkLayerShell  # noqa: F401
        if mode == "--check":
            print("hud_osd: GTK, layer shell and palette ok")
            return 0
    except (OSError, KeyError, ValueError, ImportError) as e:
        # Cannot draw: leave no FIFO, so `hud.sh volume` returns at once
        # instead of waiting out its timeout on every key press.
        if mode != "--check":
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        print(f"hud_osd: {e}", file=sys.stderr)
        return 1
    try:
        overlay(path, colours)
    except Exception as e:
        # Any failure to draw, before or after the FIFO was made: remove it,
        # as above. The FIFO is this process's only while it can draw.
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        print(f"hud_osd: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
