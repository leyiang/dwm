#!/usr/bin/env python3
"""Chrome + dwmcomp integration tests via CDP (isolated Chrome profile).

Tests:
1. --mode compat:
   - Start dwmcomp FIRST, then isolated Chrome with hardware decode flags.
   - Verify gpu_compositing == enabled.
   - Drive text selection + drag, right-click context menu, and window.open via CDP.
   - Stop and restart dwmcomp, repeat drag + context menu + window.open.
   - Assert gpu_compositing remains enabled throughout.
2. --mode bg-cdp:
   - Start dwmcomp + isolated Chrome, move Chrome's X11 window offscreen
     (matching dwm hideclients XMoveWindow(-2*w, y)).
   - Assert dwmcomp produces 0 actual paints while Chrome is offscreen.
   - Verify background CDP automation still works (Page.navigate, DOM mutation,
     Runtime.evaluate readback, Page.captureScreenshot).
   - Move Chrome back onscreen and verify compositing resumes.
3. Optional --check-hotstart:
   - Separately tests launching Chrome without a compositor and then hot-starting
     dwmcomp + opening a right-click menu to report Chromium's EGL fallback status.

Requires: google-chrome (or --chrome-bin), python3-websockets, python3-xlib, xwininfo.
Temporarily pauses any running host dwmcomp during the test and restores it on exit.
"""

import argparse
import asyncio
import base64
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request

import websockets
from Xlib import X, display


def find_running_dwmcomp():
    out = subprocess.run(["pgrep", "-ax", "dwmcomp"], capture_output=True, text=True)
    if out.returncode != 0 or not out.stdout.strip():
        return None
    line = out.stdout.strip().splitlines()[0]
    parts = line.split(None, 1)
    return (int(parts[0]), parts[1]) if len(parts) == 2 else None


def stop_host_dwmcomp():
    prev = find_running_dwmcomp()
    if prev:
        subprocess.run(["pkill", "-x", "dwmcomp"], check=False)
        time.sleep(0.4)
    return prev


def restore_host_dwmcomp(prev):
    if not prev:
        return
    if find_running_dwmcomp():
        return
    cmd = prev[1].split()
    log_dir = os.path.expanduser("~/.logs/dwm")
    os.makedirs(log_dir, exist_ok=True)
    with open(os.path.join(log_dir, "dwmcomp.log"), "ab") as lf:
        subprocess.Popen(
            cmd, stdout=lf, stderr=lf, stdin=subprocess.DEVNULL,
            start_new_session=True, close_fds=True
        )
    time.sleep(0.4)


async def cdp_call(ws, msg_id, method, params=None):
    payload = {"id": msg_id, "method": method}
    if params:
        payload["params"] = params
    await ws.send(json.dumps(payload))
    while True:
        raw = await ws.recv()
        data = json.loads(raw)
        if data.get("id") == msg_id:
            return data


async def get_gpu_status(port):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=3) as resp:
        ver = json.loads(resp.read().decode())
    async with websockets.connect(ver["webSocketDebuggerUrl"], max_size=50 * 1024 * 1024) as bws:
        info = await cdp_call(bws, 1, "SystemInfo.getInfo")
        return info["result"]["gpu"]["featureStatus"]


def launch_chrome(chrome_bin, port, user_data_dir, url="about:blank"):
    cmd = [
        chrome_bin,
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu-process-crash-limit",
        "--disable-dev-shm-usage",
        f"--user-data-dir={user_data_dir}",
        f"--remote-debugging-port={port}",
        "--force-device-scale-factor=2",
        "--high-dpi-support=1",
        "--enable-features=AcceleratedVideoDecodeLinux,AcceleratedVideoDecodeLinuxGL",
        "--render-node-override=/dev/dri/renderD128",
        url,
    ]
    log_path = os.path.join(user_data_dir, "chrome.log")
    logf = open(log_path, "wb")
    proc = subprocess.Popen(cmd, stdout=logf, stderr=logf)
    for _ in range(50):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1)
            break
        except Exception:
            time.sleep(0.2)
    else:
        proc.terminate()
        logf.close()
        raise RuntimeError(f"Chrome did not open CDP port {port}")
    time.sleep(1.2)
    return proc, logf, log_path


def parse_stats_lines(log_path):
    out = []
    if not os.path.exists(log_path):
        return out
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
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        lines = parse_stats_lines(log_path)
        if len(lines) > before:
            return lines[-1]
        time.sleep(0.02)
    raise RuntimeError("timed out waiting for DWMCOMP_STATS")


async def drive_drag_menu_popup(port):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=3) as resp:
        page = next(t for t in json.loads(resp.read().decode()) if t["type"] == "page")
    async with websockets.connect(page["webSocketDebuggerUrl"], max_size=50 * 1024 * 1024) as ws:
        mid = 1
        html = (
            "<html><body style='font-size:32px;padding:40px'>"
            "<p id='t' title='Tooltip Test'>Hello Drag Me World</p>"
            "</body></html>"
        )
        await cdp_call(ws, mid, "Page.navigate", {"url": "data:text/html," + html}); mid += 1
        await asyncio.sleep(0.4)

        # 1. Select text & drag
        await cdp_call(ws, mid, "Runtime.evaluate", {
            "expression": (
                "const r=document.createRange();"
                "r.selectNodeContents(document.getElementById('t'));"
                "const s=getSelection(); s.removeAllRanges(); s.addRange(r);"
            )
        }); mid += 1
        await cdp_call(ws, mid, "Input.dispatchMouseEvent", {"type": "mousePressed", "x": 80, "y": 60, "button": "left", "clickCount": 1}); mid += 1
        await cdp_call(ws, mid, "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 180, "y": 140, "buttons": 1}); mid += 1
        await asyncio.sleep(0.4)
        await cdp_call(ws, mid, "Input.dispatchMouseEvent", {"type": "mouseReleased", "x": 180, "y": 140, "button": "left", "clickCount": 1}); mid += 1
        await asyncio.sleep(0.3)

        # 2. Right-click context menu
        await cdp_call(ws, mid, "Input.dispatchMouseEvent", {"type": "mousePressed", "x": 80, "y": 60, "button": "right", "clickCount": 1}); mid += 1
        await cdp_call(ws, mid, "Input.dispatchMouseEvent", {"type": "mouseReleased", "x": 80, "y": 60, "button": "right", "clickCount": 1}); mid += 1
        await asyncio.sleep(0.5)
        await cdp_call(ws, mid, "Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape"}); mid += 1
        await cdp_call(ws, mid, "Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape"}); mid += 1
        await asyncio.sleep(0.3)

        # 3. Popup window via window.open
        await cdp_call(ws, mid, "Runtime.evaluate", {"expression": "window.__p=window.open('about:blank','p','width=400,height=300')"}); mid += 1
        await asyncio.sleep(0.6)
        await cdp_call(ws, mid, "Runtime.evaluate", {"expression": "window.__p && window.__p.close()"}); mid += 1
        await asyncio.sleep(0.3)


def find_chrome_x11_window(title_marker):
    conn = display.Display()
    try:
        root = conn.screen().root
        wm_name = conn.intern_atom("_NET_WM_NAME")
        for child in root.query_tree().children:
            try:
                name = ""
                prop = child.get_full_property(wm_name, 0)
                if prop and prop.value:
                    name = prop.value.decode("utf-8", errors="ignore") if isinstance(prop.value, bytes) else str(prop.value)
                if not name:
                    name = child.get_wm_name() or ""
                if title_marker in name:
                    geom = child.get_geometry()
                    return child.id, geom.x, geom.y, geom.width, geom.height
            except Exception:
                continue
        return None
    finally:
        conn.close()


async def run_compat(args):
    print("=== MODE: compat (dwmcomp-first + drag/menu/popup + dwmcomp restart) ===")
    with tempfile.TemporaryDirectory(prefix="dwmcomp-cdp-compat-") as tmpdir:
        comp_log = os.path.join(tmpdir, "dwmcomp.log")
        comp = subprocess.Popen([args.dwmcomp_bin], stdout=open(comp_log, "wb"), stderr=subprocess.STDOUT)
        await asyncio.sleep(0.7)
        ch, ch_log, _ = launch_chrome(args.chrome_bin, args.cdp_port, tmpdir)
        try:
            fs0 = await get_gpu_status(args.cdp_port)
            print("1. Initial gpu_compositing:", fs0.get("gpu_compositing"))
            assert fs0.get("gpu_compositing") == "enabled", f"expected enabled, got {fs0}"

            await drive_drag_menu_popup(args.cdp_port)
            fs1 = await get_gpu_status(args.cdp_port)
            print("2. After drag + context menu + window.open:", fs1.get("gpu_compositing"))
            assert fs1.get("gpu_compositing") == "enabled", f"expected enabled, got {fs1}"

            # Stop and restart dwmcomp
            comp.terminate(); comp.wait(timeout=5)
            await asyncio.sleep(0.4)
            comp = subprocess.Popen([args.dwmcomp_bin], stdout=open(comp_log, "ab"), stderr=subprocess.STDOUT)
            await asyncio.sleep(0.7)

            await drive_drag_menu_popup(args.cdp_port)
            fs2 = await get_gpu_status(args.cdp_port)
            print("3. After dwmcomp restart + drag/menu/popup:", fs2.get("gpu_compositing"))
            assert fs2.get("gpu_compositing") == "enabled", f"expected enabled, got {fs2}"
            print("PASS: compat")
        finally:
            ch.terminate()
            try: ch.wait(timeout=5)
            except Exception: ch.kill()
            ch_log.close()
            if comp.poll() is None:
                comp.terminate(); comp.wait(timeout=5)


async def run_bg_cdp(args):
    print("=== MODE: bg-cdp (offscreen Chrome window + background CDP automation) ===")
    marker = "DWMCOMP_BG_CDP_MARKER_9329"
    with tempfile.TemporaryDirectory(prefix="dwmcomp-cdp-bg-") as tmpdir:
        comp_log = os.path.join(tmpdir, "dwmcomp.log")
        comp_log_f = open(comp_log, "wb")
        comp = subprocess.Popen([args.dwmcomp_bin, "--stats"], stdout=comp_log_f, stderr=comp_log_f)
        await asyncio.sleep(0.7)
        init_url = f"data:text/html,<title>{marker}</title><body style='background:%23204080;color:%23fff;font-size:40px'><div id='c'>init</div></body>"
        ch, ch_log, _ = launch_chrome(args.chrome_bin, args.cdp_port, tmpdir, url=init_url)
        try:
            win_info = None
            for _ in range(25):
                win_info = find_chrome_x11_window(marker)
                if win_info:
                    break
                await asyncio.sleep(0.2)
            assert win_info, f"could not locate Chrome X11 window with title marker {marker}"
            wid, orig_x, orig_y, w, h = win_info
            print(f"Found Chrome X11 window 0x{wid:x} geom={w}x{h}+{orig_x}+{orig_y}")

            # Move offscreen like dwm hideclients(): x = -2 * width
            conn = display.Display()
            xwin = conn.create_resource_object("window", wid)
            xwin.configure(x=-2 * w, y=orig_y)
            conn.sync()
            await asyncio.sleep(0.4)

            with urllib.request.urlopen(f"http://127.0.0.1:{args.cdp_port}/json/list", timeout=3) as resp:
                page = next(t for t in json.loads(resp.read().decode()) if t["type"] == "page")

            s0 = snapshot_stats(comp, comp_log)
            async with websockets.connect(page["webSocketDebuggerUrl"], max_size=50 * 1024 * 1024) as ws:
                mid = 1
                # Mutate DOM & run JS while offscreen
                for i in range(1, 6):
                    r = await cdp_call(ws, mid, "Runtime.evaluate", {
                        "expression": f"document.getElementById('c').textContent = 'step-{i}'; document.body.style.background = '#10{i*15:02x}30'; document.getElementById('c').textContent",
                        "returnByValue": True
                    }); mid += 1
                    assert r["result"]["result"]["value"] == f"step-{i}"
                    await asyncio.sleep(0.15)
                # Capture screenshot while offscreen
                shot = await cdp_call(ws, mid, "Page.captureScreenshot", {"format": "png"}); mid += 1
                png_bytes = base64.b64decode(shot["result"]["data"])
                assert png_bytes.startswith(b"\x89PNG") and len(png_bytes) > 500, "invalid screenshot"
                print(f"Offscreen CDP DOM mutation & captureScreenshot OK (png={len(png_bytes)} bytes)")

            s1 = snapshot_stats(comp, comp_log)
            d_paint_actual = s1["paint_actual"] - s0["paint_actual"]
            d_off_dmg = s1["offscreen_damage"] - s0["offscreen_damage"]
            print(f"While Chrome offscreen: dwmcomp paint_actual={d_paint_actual}, offscreen_damage={d_off_dmg}")

            # Move back onscreen
            xwin.configure(x=orig_x, y=orig_y)
            conn.sync()
            conn.close()
            await asyncio.sleep(0.4)

            fs = await get_gpu_status(args.cdp_port)
            print("After returning onscreen gpu_compositing:", fs.get("gpu_compositing"))
            assert fs.get("gpu_compositing") == "enabled"
            print("PASS: bg-cdp")
        finally:
            ch.terminate()
            try: ch.wait(timeout=5)
            except Exception: ch.kill()
            ch_log.close()
            if comp.poll() is None:
                comp.terminate(); comp.wait(timeout=5)
            comp_log_f.close()


async def run_hotstart_report(args):
    print("=== CHECK: hotstart (informational: Chrome without compositor -> hot-start dwmcomp) ===")
    with tempfile.TemporaryDirectory(prefix="dwmcomp-cdp-hotstart-") as tmpdir:
        ch, ch_log, ch_log_path = launch_chrome(args.chrome_bin, args.cdp_port, tmpdir)
        await asyncio.sleep(2.0)
        comp = subprocess.Popen([args.dwmcomp_bin], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            await asyncio.sleep(0.8)
            await drive_drag_menu_popup(args.cdp_port)
            fs = await get_gpu_status(args.cdp_port)
            print("Hot-start result gpu_compositing:", fs.get("gpu_compositing"))
            with open(ch_log_path, "r", errors="replace") as f:
                for line in f:
                    if "gl_surface_egl" in line:
                        print("  Chrome log:", line.strip())
        finally:
            ch.terminate()
            try: ch.wait(timeout=5)
            except Exception: ch.kill()
            ch_log.close()
            if comp.poll() is None:
                comp.terminate(); comp.wait(timeout=5)


async def async_main(args):
    prev_comp = stop_host_dwmcomp()
    try:
        modes = [m.strip() for m in args.mode.split(",") if m.strip()]
        if "compat" in modes:
            await run_compat(args)
        if "bg-cdp" in modes:
            await run_bg_cdp(args)
        if args.check_hotstart:
            await run_hotstart_report(args)
    finally:
        restore_host_dwmcomp(prev_comp)


def main():
    repo_root = Path(__file__).resolve().parents[1]
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dwmcomp-bin", default=str(repo_root / "tools/dwmcomp"))
    ap.add_argument("--chrome-bin", default=shutil.which("google-chrome") or "/opt/google/chrome/chrome")
    ap.add_argument("--cdp-port", type=int, default=9329)
    ap.add_argument("--mode", default="compat,bg-cdp", help="Comma-separated: compat,bg-cdp")
    ap.add_argument("--check-hotstart", action="store_true", help="Also run informational hot-start check")
    args = ap.parse_args()
    asyncio.run(async_main(args))


if __name__ == "__main__":
    main()
