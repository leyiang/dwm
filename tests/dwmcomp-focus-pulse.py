#!/usr/bin/env python3
"""Check dwmcomp focus pulse cleanup on rapid focus switches and partial damage.

Requires Xvfb and python3-xlib. Does not access the user's desktop.
Run after `make dwmcomp`, or pass a compositor binary as the first argument.
"""

import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import time

from Xlib import X, Xatom, display


def wait_for(predicate, message, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError(message)


def get_rgb_pixels(drawable, x, y, w, h):
    raw = drawable.get_image(x, y, w, h, X.ZPixmap, 0xFFFFFFFF)
    data = raw.data
    if isinstance(data, str):
        data = data.encode('latin1')
    pixels = []
    for i in range(0, len(data), 4):
        b, g, r = data[i], data[i + 1], data[i + 2]
        pixels.append((r, g, b))
    return pixels


def count_color(pixels, target, tol=4):
    tr, tg, tb = target
    return sum(
        1
        for r, g, b in pixels
        if abs(r - tr) <= tol and abs(g - tg) <= tol and abs(b - tb) <= tol
    )


def check(binary):
    processes = []
    conn = None
    read_fd, write_fd = os.pipe()
    with tempfile.TemporaryFile() as log:
        try:
            xvfb = subprocess.Popen(
                [
                    'Xvfb',
                    '-displayfd',
                    str(write_fd),
                    '-screen',
                    '0',
                    '800x600x24',
                    '-nolisten',
                    'tcp',
                ],
                pass_fds=(write_fd,),
                stdout=log,
                stderr=log,
            )
            processes.append(xvfb)
            os.close(write_fd)
            write_fd = None
            assert select.select([read_fd], [], [], 5)[0], 'Xvfb did not start'
            disp_num = os.read(read_fd, 32).decode().strip()
            assert disp_num.isdigit(), 'Xvfb did not return a display number'
            env = dict(os.environ, DISPLAY=':' + disp_num)

            conn = display.Display(env['DISPLAY'])
            scr = conn.screen()
            root = scr.root
            atom_pulse = conn.intern_atom('_DWM_FOCUS_PULSE')
            atom_cm = conn.intern_atom('_DWM_COMP_S0')

            comp = subprocess.Popen([binary], env=env, stdout=log, stderr=log)
            processes.append(comp)
            wait_for(
                lambda: conn.get_selection_owner(atom_cm) != X.NONE,
                'dwmcomp did not register _DWM_COMP_S0',
            )

            bw = 4
            w, h = 360, 500
            ax, ay = 10, 40
            bx, by = 390, 40
            cream = 0xFDF6E3
            grey = 0x888888
            blue = 0x0066FF
            blue_rgb = (0x00, 0x66, 0xFF)
            grey_rgb = (0x88, 0x88, 0x88)
            cream_rgb = (0xFD, 0xF6, 0xE3)

            win_a = root.create_window(
                ax, ay, w, h, bw, scr.root_depth, X.InputOutput, X.CopyFromParent,
                background_pixel=cream, border_pixel=grey,
            )
            win_b = root.create_window(
                bx, by, w, h, bw, scr.root_depth, X.InputOutput, X.CopyFromParent,
                background_pixel=cream, border_pixel=grey,
            )
            gc_a = win_a.create_gc(foreground=cream)
            gc_b = win_b.create_gc(foreground=cream)
            win_a.map()
            win_b.map()
            conn.sync()
            win_a.fill_rectangle(gc_a, 0, 0, w, h)
            win_b.fill_rectangle(gc_b, 0, 0, w, h)
            conn.sync()
            time.sleep(0.25)

            seq = 0

            def trigger_pulse(win, dur=300):
                nonlocal seq
                seq += 1
                vals = [seq, win.id, blue, dur, 16, 220, 1, 1, 0, 6, 100]
                root.change_property(atom_pulse, Xatom.CARDINAL, 32, vals)
                conn.flush()

            def assert_clean_unfocused(wx, wy, label):
                full_px = get_rgb_pixels(root, wx, wy, w + 2 * bw, h + 2 * bw)
                blue_px = count_color(full_px, blue_rgb)
                assert blue_px == 0, f'{label}: found {blue_px} leftover blue pixels'
                top_border_px = get_rgb_pixels(root, wx, wy, w + 2 * bw, bw)
                expected_border = (w + 2 * bw) * bw
                grey_px = count_color(top_border_px, grey_rgb)
                assert grey_px == expected_border, (
                    f'{label}: top border grey={grey_px}/{expected_border}'
                )

            def assert_clean_focused(wx, wy, label):
                top_border_px = get_rgb_pixels(root, wx, wy, w + 2 * bw, bw)
                expected_border = (w + 2 * bw) * bw
                blue_border = count_color(top_border_px, blue_rgb)
                assert blue_border == expected_border, (
                    f'{label}: focused top border blue={blue_border}/{expected_border}'
                )
                interior_px = get_rgb_pixels(root, wx + bw, wy + bw, w, h)
                blue_interior = count_color(interior_px, blue_rgb)
                assert blue_interior == 0, (
                    f'{label}: found {blue_interior} leftover blue pixels in focused interior'
                )
                cream_interior = count_color(interior_px, cream_rgb)
                assert cream_interior == w * h, (
                    f'{label}: focused interior cream={cream_interior}/{w * h}'
                )

            # Case 1: Rapid A -> B with interior repaint on A (exact border remnant repro).
            win_a.change_attributes(border_pixel=blue)
            trigger_pulse(win_a, dur=300)
            conn.sync()
            time.sleep(0.05)

            win_a.change_attributes(border_pixel=grey)
            win_b.change_attributes(border_pixel=blue)
            conn.sync()
            time.sleep(0.005)
            trigger_pulse(win_b, dur=180)
            conn.sync()
            time.sleep(0.015)
            win_a.fill_rectangle(gc_a, 0, 0, w, h)
            conn.sync()
            time.sleep(0.32)

            assert_clean_unfocused(ax, ay, 'case1-winA')
            assert_clean_focused(bx, by, 'case1-winB')
            print('PASS: rapid A->B switch with interior repaint leaves no border remnant')

            # Case 2: Rapid A -> B without any interior repaint on A.
            win_a.change_attributes(border_pixel=blue)
            win_b.change_attributes(border_pixel=grey)
            trigger_pulse(win_a, dur=300)
            conn.sync()
            time.sleep(0.05)

            win_a.change_attributes(border_pixel=grey)
            win_b.change_attributes(border_pixel=blue)
            trigger_pulse(win_b, dur=180)
            conn.sync()
            time.sleep(0.32)

            assert_clean_unfocused(ax, ay, 'case2-winA')
            assert_clean_focused(bx, by, 'case2-winB')
            print('PASS: rapid A->B switch without interior repaint cleans previous pulse')

            # Case 3: High-frequency back-and-forth focus switching burst.
            for i in range(30):
                if i % 2 == 0:
                    win_b.change_attributes(border_pixel=grey)
                    win_a.change_attributes(border_pixel=blue)
                    trigger_pulse(win_a, dur=240)
                    if i % 3 == 0:
                        win_b.fill_rectangle(gc_b, 0, 0, w, h)
                else:
                    win_a.change_attributes(border_pixel=grey)
                    win_b.change_attributes(border_pixel=blue)
                    trigger_pulse(win_b, dur=240)
                    if i % 3 == 0:
                        win_a.fill_rectangle(gc_a, 0, 0, w, h)
                conn.flush()
                time.sleep(0.008 + (i % 4) * 0.004)

            # Final state: A unfocused, B focused.
            win_a.change_attributes(border_pixel=grey)
            win_b.change_attributes(border_pixel=blue)
            trigger_pulse(win_b, dur=160)
            conn.sync()
            time.sleep(0.32)

            assert_clean_unfocused(ax, ay, 'case3-winA')
            assert_clean_focused(bx, by, 'case3-winB')
            print('PASS: 30x rapid back-and-forth focus switches leave zero remnants')

            # Case 4: Partial damage right as focus pulse expires on B.
            trigger_pulse(win_b, dur=80)
            conn.sync()
            start = time.monotonic()
            while time.monotonic() - start < 0.14:
                win_b.fill_rectangle(gc_b, 10, 10, 16, 16)
                conn.flush()
                time.sleep(0.004)
            time.sleep(0.15)

            assert_clean_focused(bx, by, 'case4-winB-expire-partial-damage')
            print('PASS: focus pulse expiration during partial damage leaves zero remnants')
        except Exception:
            log.seek(0)
            print(log.read().decode(errors='replace'), file=sys.stderr)
            raise
        finally:
            if conn is not None:
                conn.close()
            for proc in reversed(processes):
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
            os.close(read_fd)
            if write_fd is not None:
                os.close(write_fd)


if __name__ == '__main__':
    binary = (
        sys.argv[1]
        if len(sys.argv) > 1
        else str(Path(__file__).resolve().parents[1] / 'tools/dwmcomp')
    )
    check(binary)
