#!/usr/bin/env python3
"""Verify dwmcomp offscreen/static compositing behavior on an isolated Xvfb display.

Tests:
1. Static desktop produces 0 actual composites during idle.
2. Offscreen window (dwm hideclients XMoveWindow style) refreshing at 30 Hz
   produces 0 actual composites (paint_actual == 0), and reports damage/wakeup counts.
3. Moving the offscreen window back onscreen renders its latest painted content.
4. Onscreen window refreshing at 30 Hz actually composites and updates screen pixels.

Requires: Xvfb, python3-xlib. Does not touch the host desktop.
"""

import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time

from Xlib import X, display


def wait_for(predicate, message, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(0.02)
    raise AssertionError(message)


def parse_stats_lines(log_path):
    out = []
    with open(log_path, "r", errors="replace") as f:
        for line in f:
            if line.startswith("DWMCOMP_STATS ") and line.endswith("\n"):
                try:
                    out.append(json.loads(line[len("DWMCOMP_STATS "):]))
                except json.JSONDecodeError:
                    continue
    return out


def snapshot_stats(proc, log_path):
    before = len(parse_stats_lines(log_path))
    proc.send_signal(signal.SIGUSR1)
    def got():
        lines = parse_stats_lines(log_path)
        return lines[-1] if len(lines) > before else None
    return wait_for(got, "timed out waiting for DWMCOMP_STATS after SIGUSR1")


def delta_stats(a, b):
    keys = [
        "damage_events", "offscreen_damage", "paint_calls", "paint_actual",
        "paint_fast", "paint_general", "paint_skipped", "grab_count",
        "grab_aborts", "composite_ops", "unredirect_entries"
    ]
    return {k: b.get(k, 0) - a.get(k, 0) for k in keys}


def read_root_pixel(conn, root, x, y):
    raw = root.get_image(x, y, 1, 1, X.ZPixmap, 0xFFFFFFFF).data
    if isinstance(raw, str):
        raw = raw.encode("latin1")
    # 24-bit BGRX in Xvfb
    b, g, r = raw[0], raw[1], raw[2]
    return (r, g, b)


def run_test(binary, require_zero_offscreen_damage=False):
    processes = []
    conn = None
    read_fd, write_fd = os.pipe()
    with tempfile.TemporaryDirectory(prefix="dwmcomp-offscreen-") as tmpdir:
        xvfb_log = os.path.join(tmpdir, "xvfb.log")
        comp_log = os.path.join(tmpdir, "dwmcomp.log")
        try:
            with open(xvfb_log, "wb") as xlog:
                server = subprocess.Popen(
                    ["Xvfb", "-displayfd", str(write_fd), "-screen", "0", "800x600x24", "-nolisten", "tcp"],
                    pass_fds=(write_fd,), stdout=xlog, stderr=xlog
                )
            processes.append(server)
            os.close(write_fd)
            write_fd = None
            assert select.select([read_fd], [], [], 5)[0], "Xvfb did not start"
            dnum = os.read(read_fd, 32).decode().strip()
            assert dnum.isdigit(), f"bad Xvfb display: {dnum!r}"
            env = dict(os.environ, DISPLAY=":" + dnum)

            conn = display.Display(env["DISPLAY"])
            root = conn.screen().root
            cm_atom = conn.intern_atom("_NET_WM_CM_S0")
            conn.sync()

            with open(comp_log, "wb") as clog:
                comp = subprocess.Popen([binary, "--stats"], env=env, stdout=clog, stderr=clog)
            processes.append(comp)
            wait_for(lambda: conn.get_selection_owner(cm_atom) != X.NONE, "dwmcomp did not start")
            time.sleep(0.3)

            # Create a normal client window (400x300) and map it onscreen first
            win = root.create_window(
                50, 50, 400, 300, 0,
                conn.screen().root_depth, X.InputOutput, X.CopyFromParent,
                background_pixel=0x112233
            )
            gc = win.create_gc(foreground=0xFF0000)
            win.map()
            conn.sync()
            win.fill_rectangle(gc, 0, 0, 400, 300)
            conn.sync()
            time.sleep(0.3)

            # 1. Static desktop idle check
            s0 = snapshot_stats(comp, comp_log)
            time.sleep(1.0)
            s1 = snapshot_stats(comp, comp_log)
            d_idle = delta_stats(s0, s1)
            print("1. Static idle (1.0s):", json.dumps(d_idle))
            assert d_idle["paint_actual"] == 0, f"expected 0 paints on static desktop, got {d_idle}"

            # 2. Move window offscreen (exact dwm hideclients pattern: x = -2 * width)
            win.configure(x=-800, y=50)
            conn.sync()
            time.sleep(0.25)

            s2 = snapshot_stats(comp, comp_log)
            colors = [0x00FF00, 0x0000FF, 0xFFFF00, 0x00FFFF, 0xFF00FF]
            for i in range(45):  # 1.5s @ 30Hz
                gc.change(foreground=colors[i % len(colors)])
                win.fill_rectangle(gc, 0, 0, 400, 300)
                conn.sync()
                time.sleep(1.0 / 30.0)
            # Final distinct offscreen color: pure green (0x00E040)
            gc.change(foreground=0x00E040)
            win.fill_rectangle(gc, 0, 0, 400, 300)
            conn.sync()
            time.sleep(0.1)
            s3 = snapshot_stats(comp, comp_log)
            d_off = delta_stats(s2, s3)
            print("2. Offscreen 30Hz x 1.5s:", json.dumps(d_off))
            assert d_off["paint_actual"] == 0, f"expected 0 actual paints for offscreen updates, got {d_off}"
            if require_zero_offscreen_damage:
                assert d_off["damage_events"] == 0, f"expected 0 damage_events for offscreen window, got {d_off}"
                assert d_off["paint_calls"] == 0, f"expected 0 paint_calls for offscreen window, got {d_off}"

            # 3. Move window back onscreen and verify latest offscreen content (0x00E040) is displayed
            win.configure(x=50, y=50)
            conn.sync()
            time.sleep(0.25)
            px = read_root_pixel(conn, root, 150, 150)
            print(f"3. Returned onscreen pixel at (150,150): {px} (expected ~(0, 224, 64))")
            assert px == (0, 224, 64), f"expected latest offscreen color (0, 224, 64), got {px}"

            # 4. Onscreen 30Hz refresh should actually composite & update screen
            s4 = snapshot_stats(comp, comp_log)
            for i in range(30):  # 1.0s @ 30Hz
                gc.change(foreground=0xE02010 if i == 29 else colors[i % len(colors)])
                win.fill_rectangle(gc, 0, 0, 400, 300)
                conn.sync()
                time.sleep(1.0 / 30.0)
            time.sleep(0.1)
            s5 = snapshot_stats(comp, comp_log)
            d_on = delta_stats(s4, s5)
            px2 = read_root_pixel(conn, root, 150, 150)
            print("4. Onscreen 30Hz x 1.0s:", json.dumps(d_on), f"final pixel={px2}")
            assert d_on["paint_actual"] >= 10, f"expected onscreen paints >= 10, got {d_on}"
            assert px2 == (224, 32, 16), f"expected final onscreen color (224, 32, 16), got {px2}"

            print("PASS: dwmcomp offscreen/static/return-onscreen checks passed")
        finally:
            if conn is not None:
                conn.close()
            for p in reversed(processes):
                if p.poll() is None:
                    p.terminate()
                    try:
                        p.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        p.kill()
                        p.wait()
            os.close(read_fd)
            if write_fd is not None:
                os.close(write_fd)


if __name__ == "__main__":
    require_zero_dmg = "--strict-zero-offscreen-damage" in sys.argv
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    binary = args[0] if args else str(Path(__file__).resolve().parents[1] / "tools/dwmcomp")
    run_test(binary, require_zero_offscreen_damage=require_zero_dmg)
