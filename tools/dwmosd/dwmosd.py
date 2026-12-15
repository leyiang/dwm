"""X11 音量和亮度浮层。首次请求按需启动，后续按键复用同一个窗口。"""

import argparse
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import xml.etree.ElementTree as ET


SPEAKER, HEADPHONES, BRIGHTNESS, EARBUDS = range(4)


def show_volume(value, muted=False, headphones=False, *, kind=None):
    if kind is None:
        kind = HEADPHONES if headphones else SPEAKER
    return _show(value, kind, muted)


def show_brightness(value):
    return _show(value, BRIGHTNESS)


def _show(value, kind, muted=False):
    """返回 False 时调用方可回退到普通通知。"""
    display = os.getenv("DISPLAY")
    if not display:
        return False
    address = f"\0dwmosd-v4-{os.getuid()}-{display}"
    data = bytes((max(0, min(100, int(value))), kind, bool(muted)))
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.setblocking(False)
        try:
            sock.sendto(data, address)
            return True
        except ConnectionRefusedError:
            pass
        # 在加载 GTK 前占用地址，连按时新请求可以直接排队。
        try:
            sock.bind(address)
        except OSError:
            sock.sendto(data, address)
            return True
        sock.sendto(data, address)
        proc = subprocess.Popen(
            ["/usr/bin/python3", __file__, "--fd", str(sock.fileno())],
            pass_fds=(sock.fileno(),), start_new_session=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        with proc.stdout as ready:
            if select.select([ready], [], [], 2)[0]:
                return ready.readline() == b"ready\n"
            proc.terminate()
            return False


def serve(fd):
    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("Rsvg", "2.0")
    gi.require_foreign("cairo")
    import cairo
    from gi.repository import Gtk, Gdk, GLib, Rsvg

    sock = socket.socket(fileno=fd)
    window = Gtk.Window(type=Gtk.WindowType.POPUP)
    window.set_title("dwmosd")
    screen = window.get_screen()
    visual = screen.get_rgba_visual()
    if visual:
        window.set_visual(visual)
    window.set_app_paintable(True)
    window.set_accept_focus(False)
    window.set_focus_on_map(False)
    size = 240
    window.set_default_size(size, size)
    window.realize()
    window.get_window().set_pass_through(True)

    theme = Path(__file__).with_name("volume.svg")
    svg = theme.read_bytes()
    frame = None
    timer = 0

    def render(value, kind, muted):
        doc = ET.fromstring(svg)
        layers = {node.get("id"): node for node in doc.iter() if "id" in node.attrib}
        waves = 0 if muted else (value > 0) + (value > 33) + (value > 66)
        for name, visible in (("speaker", kind == SPEAKER), ("headphones", kind == HEADPHONES),
                              ("earbuds", kind == EARBUDS), ("brightness", kind == BRIGHTNESS),
                              ("headphone-mute", muted and kind in (HEADPHONES, EARBUDS)),
                              ("low", waves >= 1), ("medium", waves >= 2),
                              ("high", waves >= 3), ("mute", muted)):
            layers[name].set("display", "inline" if visible else "none")
        bar = layers["level"][0]
        bar.set("width", str(float(bar.get("width")) * value / 100))
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
        viewport = Rsvg.Rectangle()
        viewport.width = viewport.height = size
        handle = Rsvg.Handle.new_from_data(ET.tostring(doc))
        handle.render_document(cairo.Context(surface), viewport)
        return surface

    def draw(widget, ctx):
        ctx.set_operator(cairo.OPERATOR_CLEAR)
        ctx.paint()
        if frame:
            ctx.set_operator(cairo.OPERATOR_OVER)
            ctx.set_source_surface(frame)
            ctx.paint()
        return True

    def hide():
        nonlocal timer
        window.hide()
        timer = 0
        return False

    def receive(source, condition):
        nonlocal frame, timer, svg
        data = None
        while True:
            try:
                packet = sock.recv(4)
            except BlockingIOError:
                break
            if len(packet) == 3 and packet[0] <= 100 and packet[1] <= EARBUDS and packet[2] <= 1:
                data = packet
        if data is None:
            return True
        # 编辑 SVG 时若文件暂时不完整，继续使用上一次能渲染的版本。
        previous = svg
        try:
            svg = theme.read_bytes()
            frame = render(*data)
        except (OSError, ET.ParseError, GLib.Error, LookupError, ValueError, TypeError):
            svg = previous
            frame = render(*data)
        shape = None if screen.is_composited() else Gdk.cairo_region_create_from_surface(frame)
        window.get_window().shape_combine_region(shape, 0, 0)
        display = window.get_display()
        pointer = display.get_default_seat().get_pointer()
        _, x, y = pointer.get_position()
        rect = display.get_monitor_at_point(x, y).get_geometry()
        window.move(rect.x + (rect.width - size) // 2,
                    rect.y + int((rect.height - size) * .75))
        window.show()
        window.get_window().raise_()
        if timer:
            GLib.source_remove(timer)
        timer = GLib.timeout_add(1000, hide)
        window.queue_draw()
        return True

    render(100, SPEAKER, False)
    window.connect("draw", draw)
    GLib.io_add_watch(sock.fileno(), GLib.IO_IN, receive)
    print("ready", flush=True)
    Gtk.main()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("value", type=int, nargs="?", default=65)
    parser.add_argument("--muted", action="store_true")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--headphones", dest="kind", action="store_const", const=HEADPHONES)
    modes.add_argument("--earbuds", dest="kind", action="store_const", const=EARBUDS)
    modes.add_argument("--brightness", dest="kind", action="store_const", const=BRIGHTNESS)
    parser.add_argument("--fd", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.fd is not None:
        serve(args.fd)
    else:
        ok = (show_brightness(args.value) if args.kind == BRIGHTNESS else
              show_volume(args.value, args.muted, kind=args.kind))
        if not ok:
            sys.exit("无法启动 dwmosd，请检查 X11 和 GTK 依赖")
