"""在单屏、未启动合成器的测试虚机上执行 python3 tests/dwmosd.py --vm。"""

from pathlib import Path
import subprocess
import sys
import time

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "tools/dwmosd"))
from dwmosd import EARBUDS, show_brightness, show_volume


def visible():
    return subprocess.run(["xdotool", "search", "--onlyvisible", "--name", "^dwmosd$"],
                          capture_output=True).stdout.splitlines()


def capture(name):
    time.sleep(.16)
    subprocess.run(["scrot", "-o", "-a", f"{(w-260)//2},{int((h-240)*.75)-10},260,260",
                    str(out / (name + ".png"))], check=True)


def pixels(name, x=60, y=191, width=140, height=1):
    import gi
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf
    image = GdkPixbuf.Pixbuf.new_from_file(str(out / (name + ".png")))
    raw = image.get_pixels()
    stride, channels = image.get_rowstride(), image.get_n_channels()
    return b"".join(raw[row * stride + x * channels:row * stride + (x + width) * channels]
                    for row in range(y, y + height))


if __name__ == "__main__":
    if sys.argv[1:] != ["--vm"]:
        sys.exit(__doc__)
    w, h = map(int, subprocess.check_output(["xdotool", "getdisplaygeometry"]).split())
    out = root / "vm-artifacts/dwmosd"
    out.mkdir(exist_ok=True, parents=True)
    comp = subprocess.Popen([root / "tools/dwmcomp"])
    try:
        time.sleep(.25)
        assert comp.poll() is None
        focus = subprocess.check_output(["xdotool", "getwindowfocus", "-f"])
        assert show_volume(20)
        capture("low")
        ids = visible()
        assert len(ids) == 1
        for value in range(25, 81, 5):
            time.sleep(.065)
            assert show_volume(value)
            assert visible() == ids
        capture("high")
        assert show_volume(80, True)
        capture("muted")
        assert pixels("muted") == pixels("high")
        assert len({pixels(name, 55, 65, 80, 110) for name in ("low", "high", "muted")}) == 1
        assert show_volume(20, True)
        capture("muted-low")
        assert pixels("muted-low") == pixels("low") != pixels("high")
        assert show_volume(80, headphones=True)
        capture("headphones")
        assert show_volume(80, muted=True, headphones=True)
        capture("headphones-muted")
        assert pixels("headphones") == pixels("headphones-muted") == pixels("high")
        assert pixels("headphones", 110, 115, 40, 40) != pixels("headphones-muted", 110, 115, 40, 40)
        assert show_volume(80, kind=EARBUDS)
        capture("earbuds")
        assert pixels("earbuds", 80, 70, 100, 100) != pixels("headphones", 80, 70, 100, 100)
        assert show_volume(80, muted=True, kind=EARBUDS)
        capture("earbuds-muted")
        assert pixels("earbuds") == pixels("earbuds-muted") == pixels("high")
        assert pixels("earbuds", 110, 115, 40, 40) != pixels("earbuds-muted", 110, 115, 40, 40)
        assert show_brightness(80)
        capture("brightness")
        assert visible() == ids
        assert pixels("brightness") == pixels("high")
        assert pixels("brightness", 80, 70, 100, 100) != pixels("high", 80, 70, 100, 100)
        assert show_brightness(20)
        capture("brightness-low")
        assert pixels("brightness-low") == pixels("low")
        assert show_volume(20)
        capture("speaker-again")
        assert pixels("speaker-again", 80, 70, 100, 100) == pixels("low", 80, 70, 100, 100)
        time.sleep(.5)
        assert visible() == ids
        assert subprocess.check_output(["xdotool", "getwindowfocus", "-f"]) == focus
        time.sleep(.7)
        assert not visible()
        print("PASS", out)
    finally:
        comp.terminate()
        comp.wait()
