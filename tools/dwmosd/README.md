# dwmosd 音量浮层

在仓库根目录执行以下命令可以预览，不会修改系统音量。

```sh
/usr/bin/python3 tools/dwmosd/dwmosd.py 65
/usr/bin/python3 tools/dwmosd/dwmosd.py 65 --muted
/usr/bin/python3 tools/dwmosd/dwmosd.py 65 --headphones
```

Ubuntu 需要 `python3-gi`、`python3-gi-cairo`、`gir1.2-gtk-3.0` 和
`gir1.2-rsvg-2.0`。有合成器时支持半透明，无合成器时使用 X11 窗口形状保留圆角。
浮层立即显示，最后一次按键后 1 秒直接隐藏。

本机的 `~/scripts/src/vol` 从 `~/source/dwm/tools/dwmosd` 导入
`show_volume(value, muted, headphones)`。首次调用按需启动 GTK 进程，后续通过按用户和
DISPLAY 区分的 Linux 抽象 Unix 数据报套接字更新同一窗口。浮层显示在鼠标所在屏幕。
启动失败或设置环境变量 `DWMOSD=0` 时，脚本沿用原通知。

编辑 `volume.svg` 后，下次按键就能看到效果。保留以下元素的 ID。

- `speaker` 和 `headphones` 分别是固定位置的扬声器和耳机，`headphone-mute` 是耳机静音标记。
- `low`、`medium`、`high` 是三道声波，`mute` 是静音标记。
- `level` 的第一个子元素是圆角裁剪矩形，宽度表示满格。静音时仍显示实际音量。

在单屏且未运行合成器的测试虚机上，先构建 `make dwmcomp`，再执行
`python3 tests/dwmosd.py --vm`。测试依赖 `scrot` 和 `xdotool`，
截图存放在 `vm-artifacts/dwmosd/`。
