#!/usr/bin/env python3
"""Reproducible performance benchmark suite for dwmcomp vs no-comp / old dwmcomp / picom.

Measures (with isolated Chrome profile, deterministic local 1080p60 H.264 video,
and Bilibili-style scrolling danmaku DOM layers — zero external network or login):
  - Chrome rAF callback FPS & interval percentiles (P50/P95/P99/Max, >15ms, >20ms)
  - Chrome video rVFC presentation FPS & intervals + droppedVideoFrames / totalVideoFrames
  - Chrome gpu_compositing, kVideoDecoderName, kIsPlatformVideoDecoder
  - Process CPU%: Chrome GPU, Chrome Renderer, Xorg, Compositor
  - Intel iGPU frequency (MHz mean/p95/max via DRM sysfs) & RAPL power (or unavailable)
  - dwmcomp internal stats via SIGUSR1: damage_events, offscreen_damage, paint_calls,
    paint_actual, paint_fast, paint_general, paint_skipped, fast_path_hit_rate,
    grab_count, composite_ops, unredirect_entries, compositor_fps

Scenarios:
  - windowed:     tiled Chrome window playing 1080p60 video with configurable danmaku
  - fullscreen:   fullscreen Chrome window playing 1080p60 video with configurable danmaku
  - multi-window: windowed video + concurrent 30Hz updating sibling X11 window
  - static:       idle desktop measurement (no video/danmaku)

Requires: ffmpeg, google-chrome, python3-websockets, python3-xlib, xrandr.
Temporarily pauses any running host dwmcomp and restores it on exit.
"""

import argparse
import asyncio
import glob
import http.server
import json
import os
from pathlib import Path
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

import websockets
from Xlib import X, display as xdisplay


BENCH_HTML = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>dwmcomp-perf-bench</title>
<style>
  html, body { margin: 0; padding: 0; background: #000; overflow: hidden; width: 100vw; height: 100vh; }
  .wrap { position: relative; width: 1234px; height: 737px; margin: 20px auto; overflow: hidden; background: #000; }
  body.fs .wrap { width: 100vw; height: 100vh; margin: 0; }
  video { width: 100%; height: 100%; object-fit: contain; display: block; }
  .dm-layer { position: absolute; inset: 0; pointer-events: none; overflow: hidden; }
  @keyframes roll {
    from { transform: translateX(1280px); }
    to { transform: translateX(-640px); }
  }
  .bili-danmaku-x-dm {
    position: absolute;
    white-space: nowrap;
    font-family: SimHei, 'Microsoft JhengHei', sans-serif;
    font-weight: bold;
    font-size: 25px;
    color: #fff;
    opacity: 0.85;
    text-shadow: rgb(0,0,0) 1px 0px 1px, rgb(0,0,0) 0px 1px 1px, rgb(0,0,0) 0px -1px 1px, rgb(0,0,0) -1px 0px 1px;
    will-change: transform, opacity, top, left;
    animation: 10s linear infinite roll;
  }
</style>
</head>
<body>
<div class="wrap">
  <video id="v" src="/test_1080p60.mp4" autoplay loop muted playsinline></video>
  <div class="dm-layer" id="dm"></div>
</div>
<script>
window.setDanmaku = function(count) {
  const dm = document.getElementById('dm');
  dm.innerHTML = '';
  for (let i = 0; i < count; i++) {
    const d = document.createElement('div');
    d.className = 'bili-danmaku-x-dm';
    d.textContent = '哈哈哈哈哈哈太离谱了这个弹幕基准负载测试 ' + i;
    d.style.top = ((i * 29) % 680) + 'px';
    d.style.animationDelay = (-(i * 0.17) % 10) + 's';
    d.style.animationDuration = (8 + (i % 7)) + 's';
    dm.appendChild(d);
  }
};
window.setFullscreenLayout = function(on) {
  document.body.classList.toggle('fs', !!on);
};
</script>
</body>
</html>
"""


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
    if not prev or find_running_dwmcomp():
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


def detect_display_info():
    info = {"display": os.environ.get("DISPLAY", "unknown"), "resolution": "unavailable", "refresh_hz": "unavailable"}
    try:
        out = subprocess.check_output(["xrandr", "--current"], text=True, stderr=subprocess.DEVNULL)
        m = re.search(r"(\d+x\d+)\s+(\d+\.\d+)\*", out)
        if not m:
            m = re.search(r"(\d+x\d+)_\S+\s+(\d+\.\d+)\*", out)
        if m:
            info["resolution"] = m.group(1)
            info["refresh_hz"] = float(m.group(2))
    except Exception:
        pass
    return info


def find_gpu_freq_path():
    for pattern in ("/sys/class/drm/card*/gt_act_freq_mhz", "/sys/class/drm/card*/gt_cur_freq_mhz"):
        paths = sorted(glob.glob(pattern))
        for p in paths:
            try:
                int(Path(p).read_text().strip())
                return p
            except Exception:
                continue
    return None


def read_rapl_uj():
    p = Path("/sys/class/powercap/intel-rapl:0/energy_uj")
    try:
        return int(p.read_text().strip())
    except Exception:
        return None


def read_proc_cpu_sec(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            parts = f.read().split(")")[-1].split()
        return (int(parts[11]) + int(parts[12])) / os.sysconf(os.sysconf_names["SC_CLK_TCK"])
    except Exception:
        return 0.0


def find_xorg_pid():
    out = subprocess.run(["pgrep", "-f", "/usr/lib/xorg/Xorg"], capture_output=True, text=True)
    if out.returncode == 0 and out.stdout.strip():
        return int(out.stdout.strip().splitlines()[0])
    return None


class GpuFreqSampler:
    def __init__(self, path, interval=0.15):
        self.path = path
        self.interval = interval
        self.samples = []
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if not self.path:
            return
        self.samples = []
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            try:
                self.samples.append(int(Path(self.path).read_text().strip()))
            except Exception:
                pass
            self._stop.wait(self.interval)

    def stop(self):
        if self._thread:
            self._stop.set()
            self._thread.join(timeout=1.0)
        if not self.samples:
            return {"source": self.path or "unavailable", "mean_mhz": "unavailable", "p95_mhz": "unavailable", "max_mhz": "unavailable"}
        s = sorted(self.samples)
        return {
            "source": self.path,
            "mean_mhz": round(statistics.mean(s), 1),
            "p95_mhz": s[min(len(s) - 1, int(len(s) * 0.95))],
            "max_mhz": s[-1],
        }


class SiblingX11Updater:
    """Small override-redirect X11 window updating at 30 Hz (simulates bar/widget/multi-window load)."""
    def __init__(self, hz=30.0):
        self.hz = hz
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        time.sleep(0.2)

    def _run(self):
        conn = xdisplay.Display()
        root = conn.screen().root
        win = root.create_window(
            12, 52, 240, 40, 0,
            conn.screen().root_depth, X.InputOutput, X.CopyFromParent,
            override_redirect=True, background_pixel=0x222222
        )
        gc = win.create_gc(foreground=0x44AAFF)
        win.map()
        conn.sync()
        colors = [0x3366CC, 0x33AA66, 0xCC6633, 0x9944CC]
        i = 0
        try:
            while not self._stop.is_set():
                gc.change(foreground=colors[i % len(colors)])
                win.fill_rectangle(gc, 0, 0, 240, 40)
                conn.sync()
                i += 1
                self._stop.wait(1.0 / self.hz)
        finally:
            win.unmap()
            win.destroy()
            conn.sync()
            conn.close()

    def stop(self):
        if self._thread:
            self._stop.set()
            self._thread.join(timeout=2.0)


def parse_stats_lines(log_path):
    out = []
    if not log_path or not os.path.exists(log_path):
        return out
    with open(log_path, "r", errors="replace") as f:
        for line in f:
            if line.startswith("DWMCOMP_STATS ") and line.endswith("\n"):
                try:
                    out.append(json.loads(line[len("DWMCOMP_STATS "):]))
                except json.JSONDecodeError:
                    continue
    return out


def snapshot_dwmcomp_stats(proc, log_path):
    if not proc or not log_path:
        return None
    before = len(parse_stats_lines(log_path))
    try:
        proc.send_signal(signal.SIGUSR1)
    except Exception:
        return None
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        lines = parse_stats_lines(log_path)
        if len(lines) > before:
            return lines[-1]
        time.sleep(0.02)
    return None


def compute_stats_delta(a, b, duration_sec):
    if not a or not b:
        return "unavailable"
    keys = [
        "damage_events", "offscreen_damage", "paint_calls", "paint_actual",
        "paint_fast", "paint_general", "paint_skipped", "grab_count",
        "grab_aborts", "composite_ops", "unredirect_entries"
    ]
    d = {k: b.get(k, 0) - a.get(k, 0) for k in keys}
    d["compositor_fps"] = round(d["paint_actual"] / duration_sec, 1) if duration_sec > 0 else 0.0
    d["fast_path_hit_rate"] = round(d["paint_fast"] / d["paint_actual"], 4) if d["paint_actual"] > 0 else None
    return d


def ensure_video_assets(asset_dir):
    os.makedirs(asset_dir, exist_ok=True)
    with open(os.path.join(asset_dir, "index.html"), "w") as f:
        f.write(BENCH_HTML)
    mp4 = os.path.join(asset_dir, "test_1080p60.mp4")
    if not os.path.exists(mp4):
        subprocess.check_call([
            "ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=60:duration=12",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", mp4
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def start_http_server(asset_dir):
    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=asset_dir, **kw)
        def log_message(self, fmt, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, port


def build_git_rev_binary(repo_root, rev, out_bin):
    src = subprocess.check_output(["git", "-C", str(repo_root), "show", f"{rev}:tools/dwmcomp.c"])
    c_path = out_bin + ".c"
    with open(c_path, "wb") as f:
        f.write(src)
    subprocess.check_call([
        "cc", "-O2", "-Wall", "-Wextra", "-o", out_bin, c_path,
        "-lXcomposite", "-lXdamage", "-lXfixes", "-lXrender", "-lXext", "-lX11"
    ])
    return out_bin


async def cdp_call(ws, msg_id, method, params=None, events_out=None):
    payload = {"id": msg_id, "method": method}
    if params:
        payload["params"] = params
    await ws.send(json.dumps(payload))
    while True:
        raw = await ws.recv()
        data = json.loads(raw)
        if data.get("id") == msg_id:
            return data
        if events_out is not None and "method" in data:
            events_out.append(data)


def launch_chrome(chrome_bin, port, profile_dir, url):
    cmd = [
        chrome_bin,
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu-process-crash-limit",
        "--disable-dev-shm-usage",
        f"--user-data-dir={profile_dir}",
        f"--remote-debugging-port={port}",
        "--force-device-scale-factor=2",
        "--high-dpi-support=1",
        "--enable-features=AcceleratedVideoDecodeLinux,AcceleratedVideoDecodeLinuxGL",
        "--render-node-override=/dev/dri/renderD128",
        "--autoplay-policy=no-user-gesture-required",
        url,
    ]
    logf = open(os.path.join(profile_dir, "chrome.log"), "wb")
    p = subprocess.Popen(cmd, stdout=logf, stderr=logf)
    for _ in range(50):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1)
            break
        except Exception:
            time.sleep(0.2)
    else:
        p.terminate()
        logf.close()
        raise RuntimeError(f"Chrome did not open CDP port {port}")
    time.sleep(1.5)
    return p, logf


async def sample_static_mode(mode_name, comp_proc, comp_log, xorg_pid, gpu_freq_path, duration):
    sampler = GpuFreqSampler(gpu_freq_path)
    x0 = read_proc_cpu_sec(xorg_pid) if xorg_pid else 0.0
    c0 = read_proc_cpu_sec(comp_proc.pid) if comp_proc else 0.0
    e0 = read_rapl_uj()
    s0 = snapshot_dwmcomp_stats(comp_proc, comp_log)
    sampler.start()
    t0 = time.monotonic()
    await asyncio.sleep(duration)
    dt = time.monotonic() - t0
    gpu_freq = sampler.stop()
    s1 = snapshot_dwmcomp_stats(comp_proc, comp_log)
    x1 = read_proc_cpu_sec(xorg_pid) if xorg_pid else 0.0
    c1 = read_proc_cpu_sec(comp_proc.pid) if comp_proc else 0.0
    e1 = read_rapl_uj()
    power_w = round((e1 - e0) / 1e6 / dt, 2) if (e0 is not None and e1 is not None and e1 >= e0) else "unavailable"
    return {
        "mode": mode_name,
        "scenario": "static",
        "danmaku": 0,
        "wall_sec": round(dt, 3),
        "cpu_pct": {
            "xorg": round((x1 - x0) / dt * 100, 1),
            "compositor": round((c1 - c0) / dt * 100, 1),
            "chrome_gpu": 0.0,
            "chrome_renderer": 0.0,
        },
        "gpu_freq": gpu_freq,
        "rapl_power_w": power_w,
        "dwmcomp_stats": compute_stats_delta(s0, s1, dt),
    }


async def sample_video_mode(args, mode_name, comp_proc, comp_log, xorg_pid, gpu_freq_path, http_port, scenarios, danmaku_counts):
    results = []
    with tempfile.TemporaryDirectory(prefix=f"dwmcomp-bench-{mode_name}-") as profile_dir:
        url = f"http://127.0.0.1:{http_port}/index.html"
        ch, ch_log = launch_chrome(args.chrome_bin, args.cdp_port, profile_dir, "about:blank")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{args.cdp_port}/json/version", timeout=3) as resp:
                ver = json.loads(resp.read().decode())
            with urllib.request.urlopen(f"http://127.0.0.1:{args.cdp_port}/json/list", timeout=3) as resp:
                page = next(t for t in json.loads(resp.read().decode()) if t["type"] == "page")

            async with websockets.connect(ver["webSocketDebuggerUrl"], max_size=50 * 1024 * 1024) as bws, \
                       websockets.connect(page["webSocketDebuggerUrl"], max_size=50 * 1024 * 1024) as ws:
                mid_b, mid_p = 1, 1
                info = await cdp_call(bws, mid_b, "SystemInfo.getInfo"); mid_b += 1
                gpu_comp = info["result"]["gpu"]["featureStatus"].get("gpu_compositing")

                win_id_res = await cdp_call(bws, mid_b, "Browser.getWindowForTarget", {"targetId": page["id"]}); mid_b += 1
                chrome_win_id = win_id_res.get("result", {}).get("windowId")

                # Enable Media BEFORE navigating so decoder selection events are always captured
                mevs = []
                await cdp_call(ws, mid_p, "Media.enable", events_out=mevs); mid_p += 1
                await cdp_call(ws, mid_p, "Page.navigate", {"url": url}, events_out=mevs); mid_p += 1
                for _ in range(35):
                    r = await cdp_call(ws, mid_p, "Runtime.evaluate", {
                        "expression": "(() => { const v=document.getElementById('v'); return v ? {ct:v.currentTime, w:v.videoWidth, h:v.videoHeight, paused:v.paused} : null; })()",
                        "returnByValue": True
                    }, events_out=mevs); mid_p += 1
                    v = r["result"]["result"].get("value")
                    if v and v["w"] > 0 and not v["paused"] and v["ct"] > 0.4:
                        break
                    await asyncio.sleep(0.2)

                # Drain brief media events
                end = asyncio.get_event_loop().time() + 0.4
                while True:
                    rem = end - asyncio.get_event_loop().time()
                    if rem <= 0:
                        break
                    try:
                        d = json.loads(await asyncio.wait_for(ws.recv(), timeout=rem))
                        if "method" in d:
                            mevs.append(d)
                    except asyncio.TimeoutError:
                        break

                decoder, is_hw = "unavailable", "unavailable"
                for ev in mevs:
                    if ev.get("method") == "Media.playerPropertiesChanged":
                        for prop in ev["params"]["properties"]:
                            if prop["name"] == "kVideoDecoderName":
                                decoder = prop["value"]
                            elif prop["name"] == "kIsPlatformVideoDecoder":
                                is_hw = prop["value"]

                for scen in scenarios:
                    if scen == "static":
                        continue
                    is_fs = (scen == "fullscreen")
                    if chrome_win_id is not None:
                        await cdp_call(bws, mid_b, "Browser.setWindowBounds", {
                            "windowId": chrome_win_id,
                            "bounds": {"windowState": "fullscreen" if is_fs else "normal"}
                        }); mid_b += 1
                    await cdp_call(ws, mid_p, "Runtime.evaluate", {"expression": f"window.setFullscreenLayout({str(is_fs).lower()})"}); mid_p += 1
                    await asyncio.sleep(0.6)

                    sibling = SiblingX11Updater(hz=30.0) if scen == "multi-window" else None
                    if sibling:
                        sibling.start()
                    try:
                        dm_list = [danmaku_counts[-1]] if scen == "multi-window" else danmaku_counts
                        for dm_count in dm_list:
                            await cdp_call(ws, mid_p, "Runtime.evaluate", {"expression": f"window.setDanmaku({dm_count})"}); mid_p += 1
                            await asyncio.sleep(args.warmup)

                            for rep in range(1, args.repeats + 1):
                                p0 = {
                                    p["id"]: (p["type"], p["cpuTime"])
                                    for p in (await cdp_call(bws, mid_b, "SystemInfo.getProcessInfo"))["result"]["processInfo"]
                                }; mid_b += 1
                                x0 = read_proc_cpu_sec(xorg_pid) if xorg_pid else 0.0
                                c0 = read_proc_cpu_sec(comp_proc.pid) if comp_proc else 0.0
                                e0 = read_rapl_uj()
                                s0 = snapshot_dwmcomp_stats(comp_proc, comp_log)
                                sampler = GpuFreqSampler(gpu_freq_path)
                                sampler.start()

                                start_js = r"""
                                (() => {
                                    const v = document.getElementById('v');
                                    if (window.__b) window.__b.run = false;
                                    const st = {
                                        t0: performance.now(),
                                        q0: {t: v.getVideoPlaybackQuality().totalVideoFrames, d: v.getVideoPlaybackQuality().droppedVideoFrames},
                                        raf: [], vfc: [], run: true
                                    };
                                    window.__b = st;
                                    function onRaf(ts){ if(!st.run) return; st.raf.push(ts); requestAnimationFrame(onRaf); }
                                    requestAnimationFrame(onRaf);
                                    function onVfc(now, m){ if(!st.run) return; st.vfc.push(m.presentationTime); v.requestVideoFrameCallback(onVfc); }
                                    v.requestVideoFrameCallback(onVfc);
                                })()
                                """
                                t0 = time.monotonic()
                                await cdp_call(ws, mid_p, "Runtime.evaluate", {"expression": start_js}); mid_p += 1
                                await asyncio.sleep(args.duration)
                                dt = time.monotonic() - t0

                                stop_js = r"""
                                (() => {
                                    const b = window.__b; b.run = false;
                                    const v = document.getElementById('v');
                                    const dt = (performance.now() - b.t0) / 1000;
                                    const q1 = {t: v.getVideoPlaybackQuality().totalVideoFrames, d: v.getVideoPlaybackQuality().droppedVideoFrames};
                                    const rd = []; for(let i=1;i<b.raf.length;i++) rd.push(b.raf[i]-b.raf[i-1]); rd.sort((a,b)=>a-b);
                                    const vd = []; for(let i=1;i<b.vfc.length;i++) vd.push(b.vfc[i]-b.vfc[i-1]); vd.sort((a,b)=>a-b);
                                    const pct = (a,p) => a.length ? Math.round(a[Math.min(a.length-1, Math.floor(a.length*p))]*10)/10 : null;
                                    return {
                                        vis: document.visibilityState,
                                        window_inner: [window.innerWidth, window.innerHeight],
                                        video_res: [v.videoWidth, v.videoHeight],
                                        delta_total_frames: q1.t - b.q0.t,
                                        delta_dropped_frames: q1.d - b.q0.d,
                                        raf: {
                                            fps: Math.round(b.raf.length / dt * 10) / 10,
                                            p50_ms: pct(rd, 0.5), p95_ms: pct(rd, 0.95), p99_ms: pct(rd, 0.99),
                                            max_ms: rd.length ? Math.round(rd[rd.length-1]*10)/10 : null,
                                            over_15ms: rd.filter(x=>x>15).length,
                                            over_20ms: rd.filter(x=>x>20).length
                                        },
                                        rvfc: {
                                            fps: Math.round(b.vfc.length / dt * 10) / 10,
                                            p50_ms: pct(vd, 0.5), p95_ms: pct(vd, 0.95), p99_ms: pct(vd, 0.99),
                                            max_ms: vd.length ? Math.round(vd[vd.length-1]*10)/10 : null,
                                            over_25ms: vd.filter(x=>x>25).length
                                        }
                                    };
                                })()
                                """
                                vres = (await cdp_call(ws, mid_p, "Runtime.evaluate", {"expression": stop_js, "returnByValue": True}))["result"]["result"]["value"]; mid_p += 1
                                gpu_freq = sampler.stop()
                                s1 = snapshot_dwmcomp_stats(comp_proc, comp_log)
                                p1 = {
                                    p["id"]: (p["type"], p["cpuTime"])
                                    for p in (await cdp_call(bws, mid_b, "SystemInfo.getProcessInfo"))["result"]["processInfo"]
                                }; mid_b += 1
                                x1 = read_proc_cpu_sec(xorg_pid) if xorg_pid else 0.0
                                c1 = read_proc_cpu_sec(comp_proc.pid) if comp_proc else 0.0
                                e1 = read_rapl_uj()

                                gpu_pct = sum((c1v - p0.get(pid, (t, c1v))[1]) for pid, (t, c1v) in p1.items() if t == "GPU") / dt * 100
                                ren_pct = max([(c1v - p0.get(pid, (t, c1v))[1]) / dt * 100 for pid, (t, c1v) in p1.items() if t == "renderer"] or [0.0])
                                power_w = round((e1 - e0) / 1e6 / dt, 2) if (e0 is not None and e1 is not None and e1 >= e0) else "unavailable"

                                rec = {
                                    "mode": mode_name,
                                    "scenario": scen,
                                    "danmaku": dm_count,
                                    "repeat": rep,
                                    "wall_sec": round(dt, 3),
                                    "chrome": {
                                        "gpu_compositing": gpu_comp,
                                        "video_decoder": decoder,
                                        "is_hw_decoder": is_hw,
                                        "visibility": vres["vis"],
                                        "window_inner": vres["window_inner"],
                                        "video_res": vres["video_res"],
                                    },
                                    "raf": vres["raf"],
                                    "rvfc": vres["rvfc"],
                                    "dropped_frames": vres["delta_dropped_frames"],
                                    "total_frames": vres["delta_total_frames"],
                                    "cpu_pct": {
                                        "chrome_gpu": round(gpu_pct, 1),
                                        "chrome_renderer": round(ren_pct, 1),
                                        "xorg": round((x1 - x0) / dt * 100, 1),
                                        "compositor": round((c1 - c0) / dt * 100, 1),
                                    },
                                    "gpu_freq": gpu_freq,
                                    "rapl_power_w": power_w,
                                    "dwmcomp_stats": compute_stats_delta(s0, s1, dt),
                                }
                                results.append(rec)
                                print_single_line(rec)
                    finally:
                        if sibling:
                            sibling.stop()
        finally:
            ch.terminate()
            try: ch.wait(timeout=5)
            except Exception: ch.kill()
            ch_log.close()
    return results


def print_single_line(rec):
    st = rec["dwmcomp_stats"]
    st_str = (
        f"paints={st['paint_actual']}({st['compositor_fps']}fps,fast={st['fast_path_hit_rate']},unredir={st['unredirect_entries']},grab={st['grab_count']})"
        if isinstance(st, dict) else "stats=n/a"
    )
    gf = rec["gpu_freq"]["mean_mhz"]
    if rec["scenario"] == "static":
        print(f"[{rec['mode']:13s} | static        ] "
              f"CPU: Xorg={rec['cpu_pct']['xorg']:4.1f}% Comp={rec['cpu_pct']['compositor']:4.1f}% | "
              f"iGPU={gf}MHz | {st_str}")
        return
    print(f"[{rec['mode']:13s} | {rec['scenario']:12s} | dm={rec['danmaku']:3d} | r{rec['repeat']}] "
          f"gpu={rec['chrome']['gpu_compositing']} dec={rec['chrome']['video_decoder']}(hw={rec['chrome']['is_hw_decoder']}) | "
          f"rAF={rec['raf']['fps']:5.1f}(p50={rec['raf']['p50_ms']},p95={rec['raf']['p95_ms']},>15ms={rec['raf']['over_15ms']}) | "
          f"rVFC={rec['rvfc']['fps']:4.1f}(>25ms={rec['rvfc']['over_25ms']}) drop={rec['dropped_frames']}/{rec['total_frames']} | "
          f"CPU: GPU={rec['cpu_pct']['chrome_gpu']:4.1f}% Ren={rec['cpu_pct']['chrome_renderer']:5.1f}% "
          f"Xorg={rec['cpu_pct']['xorg']:4.1f}% Comp={rec['cpu_pct']['compositor']:4.1f}% | "
          f"iGPU={gf}MHz | {st_str}")


def print_markdown_summary(records):
    print("\n### Benchmark Summary Table\n")
    print("| Mode | Scenario | DM | rAF FPS (p50/p95) | rVFC FPS (>25ms) | Drop | GPU% | Ren% | Xorg% | Comp% | iGPU MHz | Comp FPS (Fast%) |")
    print("|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---|")
    # Group by (mode, scenario, danmaku) and average repeats
    groups = {}
    for r in records:
        key = (r["mode"], r["scenario"], r["danmaku"])
        groups.setdefault(key, []).append(r)
    for (mode, scen, dm), rs in groups.items():
        if scen == "static":
            xorg = round(statistics.mean(x["cpu_pct"]["xorg"] for x in rs), 1)
            comp = round(statistics.mean(x["cpu_pct"]["compositor"] for x in rs), 1)
            igpu_vals = [x["gpu_freq"]["mean_mhz"] for x in rs if isinstance(x["gpu_freq"]["mean_mhz"], (int, float))]
            igpu = round(statistics.mean(igpu_vals), 0) if igpu_vals else "n/a"
            st_vals = [x["dwmcomp_stats"] for x in rs if isinstance(x["dwmcomp_stats"], dict)]
            cfps = f"{round(statistics.mean(s['compositor_fps'] for s in st_vals), 1)} (actual={sum(s['paint_actual'] for s in st_vals)})" if st_vals else "n/a"
            print(f"| {mode} | {scen} | 0 | - | - | - | - | - | {xorg}% | {comp}% | {igpu} | {cfps} |")
            continue
        raf_fps = round(statistics.mean(x["raf"]["fps"] for x in rs), 1)
        raf_p50 = round(statistics.mean(x["raf"]["p50_ms"] for x in rs if x["raf"]["p50_ms"] is not None), 1)
        raf_p95 = round(statistics.mean(x["raf"]["p95_ms"] for x in rs if x["raf"]["p95_ms"] is not None), 1)
        vfc_fps = round(statistics.mean(x["rvfc"]["fps"] for x in rs), 1)
        vfc_o25 = round(statistics.mean(x["rvfc"]["over_25ms"] for x in rs), 1)
        drops = f"{sum(x['dropped_frames'] for x in rs)}/{sum(x['total_frames'] for x in rs)}"
        gpu = round(statistics.mean(x["cpu_pct"]["chrome_gpu"] for x in rs), 1)
        ren = round(statistics.mean(x["cpu_pct"]["chrome_renderer"] for x in rs), 1)
        xorg = round(statistics.mean(x["cpu_pct"]["xorg"] for x in rs), 1)
        comp = round(statistics.mean(x["cpu_pct"]["compositor"] for x in rs), 1)
        igpu_vals = [x["gpu_freq"]["mean_mhz"] for x in rs if isinstance(x["gpu_freq"]["mean_mhz"], (int, float))]
        igpu = int(round(statistics.mean(igpu_vals))) if igpu_vals else "n/a"
        st_vals = [x["dwmcomp_stats"] for x in rs if isinstance(x["dwmcomp_stats"], dict)]
        if st_vals:
            cfps_v = round(statistics.mean(s["compositor_fps"] for s in st_vals), 1)
            f_rates = [s["fast_path_hit_rate"] for s in st_vals if s["fast_path_hit_rate"] is not None]
            f_str = f"{round(statistics.mean(f_rates) * 100, 1)}%" if f_rates else "n/a"
            unredir_sum = sum(s.get("unredirect_entries", 0) for s in st_vals)
            cfps = f"{cfps_v} ({f_str}" + (f", unredir={unredir_sum}" if unredir_sum else "") + ")"
        else:
            cfps = "n/a"
        print(f"| {mode} | {scen} | {dm} | {raf_fps} ({raf_p50}/{raf_p95}ms) | {vfc_fps} ({vfc_o25}) | {drops} | {gpu}% | {ren}% | {xorg}% | {comp}% | {igpu} | {cfps} |")


async def async_main(args):
    repo_root = Path(__file__).resolve().parents[1]
    disp_info = detect_display_info()
    gpu_freq_path = find_gpu_freq_path()
    xorg_pid = find_xorg_pid()
    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    scenarios = [s.strip() for s in args.scenarios.split(",") if s.strip()]
    danmaku_counts = [int(x.strip()) for x in args.danmaku.split(",") if x.strip()]

    print("=== Environment ===")
    print(json.dumps({
        "display": disp_info,
        "gpu_freq_sysfs": gpu_freq_path or "unavailable",
        "rapl_available": read_rapl_uj() is not None,
        "xorg_pid": xorg_pid,
        "modes": modes,
        "scenarios": scenarios,
        "danmaku": danmaku_counts,
        "warmup_sec": args.warmup,
        "duration_sec": args.duration,
        "repeats": args.repeats,
    }, indent=2))

    with tempfile.TemporaryDirectory(prefix="dwmcomp-bench-assets-") as workdir:
        asset_dir = os.path.join(workdir, "www")
        ensure_video_assets(asset_dir)
        srv, http_port = start_http_server(asset_dir)

        old_bin = args.old_bin
        if "dwmcomp-old" in modes and not old_bin:
            old_bin = build_git_rev_binary(repo_root, args.old_rev, os.path.join(workdir, "dwmcomp-old"))

        prev_comp = stop_host_dwmcomp()
        all_records = []
        try:
            for mode in modes:
                comp_proc = None
                comp_log_path = None
                comp_log_f = None
                if mode == "no-comp":
                    pass
                elif mode == "dwmcomp":
                    comp_log_path = os.path.join(workdir, f"{mode}.log")
                    comp_log_f = open(comp_log_path, "wb")
                    cmd = [args.dwmcomp_bin, "--stats"]
                    if args.dwmcomp_extra_args:
                        cmd.extend(args.dwmcomp_extra_args.split())
                    comp_proc = subprocess.Popen(cmd, stdout=comp_log_f, stderr=comp_log_f)
                    await asyncio.sleep(0.7)
                elif mode == "dwmcomp-old":
                    comp_proc = subprocess.Popen([old_bin], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    await asyncio.sleep(0.7)
                elif mode == "picom-xrender":
                    picom = shutil.which("picom")
                    if not picom:
                        print("SKIP picom-xrender (picom not installed)")
                        continue
                    comp_proc = subprocess.Popen([picom, "--backend", "xrender"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    await asyncio.sleep(0.8)
                elif mode == "picom-glx":
                    picom = shutil.which("picom")
                    if not picom:
                        print("SKIP picom-glx (picom not installed)")
                        continue
                    comp_proc = subprocess.Popen([picom, "--backend", "glx"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    await asyncio.sleep(0.8)
                elif mode == "picom-glx-unredir":
                    picom = shutil.which("picom")
                    if not picom:
                        print("SKIP picom-glx-unredir (picom not installed)")
                        continue
                    comp_proc = subprocess.Popen([picom, "--backend", "glx", "--unredir-if-possible"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    await asyncio.sleep(0.8)
                else:
                    raise ValueError(f"unknown mode: {mode}")

                try:
                    if "static" in scenarios:
                        srec = await sample_static_mode(mode, comp_proc, comp_log_path, xorg_pid, gpu_freq_path, args.duration)
                        all_records.append(srec)
                        print_single_line(srec)
                    video_scens = [s for s in scenarios if s != "static"]
                    if video_scens:
                        vrecs = await sample_video_mode(
                            args, mode, comp_proc, comp_log_path, xorg_pid, gpu_freq_path,
                            http_port, video_scens, danmaku_counts
                        )
                        all_records.extend(vrecs)
                finally:
                    if comp_proc and comp_proc.poll() is None:
                        comp_proc.terminate()
                        try: comp_proc.wait(timeout=5)
                        except Exception: comp_proc.kill()
                    if comp_log_f:
                        comp_log_f.close()
                    await asyncio.sleep(0.4)
        finally:
            srv.shutdown()
            restore_host_dwmcomp(prev_comp)

    print_markdown_summary(all_records)
    if args.out:
        payload = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "environment": disp_info,
            "params": vars(args),
            "results": all_records,
        }
        with open(args.out, "w") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        print(f"\nSaved JSON report to {args.out}")


def main():
    repo_root = Path(__file__).resolve().parents[1]
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dwmcomp-bin", default=str(repo_root / "tools/dwmcomp"))
    ap.add_argument("--dwmcomp-extra-args", default="", help="Extra CLI flags passed to dwmcomp")
    ap.add_argument("--old-bin", default="", help="Path to old dwmcomp binary for dwmcomp-old mode")
    ap.add_argument("--old-rev", default="c0ba527", help="Git revision to build for dwmcomp-old if --old-bin unset")
    ap.add_argument("--chrome-bin", default=shutil.which("google-chrome") or "/opt/google/chrome/chrome")
    ap.add_argument("--cdp-port", type=int, default=9329)
    ap.add_argument("--modes", default="no-comp,dwmcomp", help="Comma-separated: no-comp,dwmcomp,dwmcomp-old,picom-xrender,picom-glx")
    ap.add_argument("--scenarios", default="windowed,fullscreen,multi-window,static")
    ap.add_argument("--danmaku", default="0,250", help="Comma-separated danmaku counts")
    ap.add_argument("--warmup", type=float, default=1.2)
    ap.add_argument("--duration", type=float, default=5.0)
    ap.add_argument("--repeats", type=int, default=2)
    ap.add_argument("--out", default="", help="Optional path to write JSON benchmark report")
    args = ap.parse_args()
    asyncio.run(async_main(args))


if __name__ == "__main__":
    main()
