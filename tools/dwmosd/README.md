# dwmosd 音量和亮度浮层

在仓库根目录执行以下命令可以预览，不会修改系统音量或屏幕亮度。

```sh
/usr/bin/python3 tools/dwmosd/dwmosd.py 65
/usr/bin/python3 tools/dwmosd/dwmosd.py 65 --muted
/usr/bin/python3 tools/dwmosd/dwmosd.py 65 --headphones
/usr/bin/python3 tools/dwmosd/dwmosd.py 65 --earbuds
/usr/bin/python3 tools/dwmosd/dwmosd.py 65 --earbuds --muted
/usr/bin/python3 tools/dwmosd/dwmosd.py 65 --brightness
```

Ubuntu 需要 `python3-gi`、`python3-gi-cairo`、`gir1.2-gtk-3.0` 和
`gir1.2-rsvg-2.0`。有合成器时支持半透明，无合成器时使用 X11 窗口形状保留圆角。
浮层立即显示，最后一次按键后 1 秒直接隐藏。

本机的 `~/scripts/src/vol` 从 `~/source/dwm/tools/dwmosd` 导入
`show_volume(value, muted, kind=...)`。按当前默认输出选择图标，WH-1000XM5 使用头戴式耳机，
OPPO Enco 系列使用入耳式耳机。其他设备按端口和设备类型判断，无法识别时显示扬声器。
首次调用按需启动 GTK 进程，后续通过按用户和
DISPLAY 区分的 Linux 抽象 Unix 数据报套接字更新同一窗口。浮层显示在鼠标所在屏幕。
本机的 `~/scripts/src/bri` 在 `up`、`down`、`set` 和 `default` 执行成功后，
读取 `brightnessctl -m` 返回的亮度百分比，通过 `--brightness` 更新同一个窗口。
启动失败或设置环境变量 `DWMOSD=0` 时，脚本沿用原通知。

编辑 `volume.svg` 后，下次按键就能看到效果。保留以下元素的 ID。

- `brightness` 是太阳图标，`speaker` 是扬声器。
- `headphones` 和 `earbuds` 分别是头戴式和入耳式耳机，共用 `headphone-mute` 静音标记。
- `low`、`medium`、`high` 是三道声波，`mute` 是静音标记。
- `level` 的第一个子元素是圆角裁剪矩形，宽度表示满格。静音时仍显示实际音量。

在单屏且未运行合成器的测试虚机上，先构建 `make dwmcomp`，再执行
`python3 tests/dwmosd.py --vm`。测试依赖 `scrot` 和 `xdotool`，
截图存放在 `vm-artifacts/dwmosd/`。
