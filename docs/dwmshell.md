# `dwmshell` 桌面小组件系统

`dwmshell` 是独立于 `dwm`（窗口管理）和 `dwmcomp`（合成器）之外的**桌面 Shell 层**，用于承载基于 HTML/CSS/JS 的桌面小组件。

## 核心特点

- **零侵入 `dwm` / `dwmcomp`**：每个小组件是独立的 32-bit ARGB `override_redirect` 弹出窗口（`Gtk.WindowType.POPUP`），在映射前通过同一 GTK X11 连接先下沉至根窗口栈底再以 `show_unraised()` 映射（无需 `XQueryTree` 轮询，不进入 `dwm` 的 `Monitor.clients`/`Monitor.stack`，不污染 monocle 计数、tag 指示与焦点链，也不会触发 `dwmcomp` 的开窗/缩放冻结）。
- **屏幕几何自适应与按需键盘焦点**：监听 `Gdk.Screen` 尺寸与显示器变化自动重算锚点坐标；日常点击不抢夺应用焦点，交互表单（如 Todo 新增）可通过 `window.dwmshell.setKeyboardFocus(true/false)` 按需获取并在结束/切窗/销毁时安全归还键盘焦点。
- **文件夹热加载**：直接往 `~/.config/dwmshell/widgets/` 放一个包含 `widget.json` 和 `index.html` 的目录，按约 3 秒的周期自动检查变化并刷新。API 写入会立即安排主线程同步，不必等待周期检查。签名扫描跳过 `.git` 和 `node_modules`，这两个目录内部的文件变化不触发热刷新。
- **本地 HTTP API（适合脚本与 AI Agent）**：默认监听 `http://127.0.0.1:17777`，可动态创建/更新/推送数据/删除小组件。

## 启动

```sh
./tools/dwmshell/dwmshell.py -v
```

如果不想加载内置示例小组件（`aqi` / `todo` / `system`），加 `--no-builtin`。`aqi` 小组件会由 `dwmshell` 后端从仓库根目录或 `~/.config/dwmshell/.env` 读取 `aqi_token`，前端不暴露密钥。

内置 `todo` 已接入云端待办 `https://todo.xunzhang.top/device/v1`。Python 后端读取本机 `TODO_TOKEN`，通过 Bearer 请求转发；HTML/JS、URL、日志不含 Token。配置优先级为进程环境变量、`~/.config/dwmshell/.env`、仓库根目录 `.env`、当前目录 `.env`，最后是仓库根目录 `.todo-private.properties`（字段同为 `TODO_TOKEN`）。私密文件应为 `0600`；`.env` 和 `.todo-private.properties` 均已被 Git 忽略。运行时只读本机配置，不调用 SSH。更换 Token 后下次请求即生效。

Todo 按网页选中的日期范围展示云端标题、任务及 `display` 样式，保留服务端排序；每分钟自动刷新，也可点击 `↻`。点击任务提交明确的 `done` 状态；点击 `＋` 输入标题及范围内的北京时间日期后新增。旧示例数据和本地 `todo.json` 不会上传。当前范围外的新增、编辑标题/日期、删除、历史查询和展示设置仍通过网页操作。

断网时保留本次页面已加载的清单并提示同步失败；北京时间跨日后隐藏旧清单，待同步成功再显示。写入期间禁用交互，不在后台自动重放写请求；新增未确认时必须先刷新核对，避免重复创建。没有离线新增、持久缓存或离线勾选队列。

本地代理接口是 `GET /api/todo/state`、`POST /api/todo/tasks` 和 `PATCH /api/todo/tasks/<id>`，请求字段与设备 API 相同。写入要求 `Content-Type: application/json`，浏览器请求还须同源；不向浏览器提供共享 Token。

## 添加自定义小组件（无需改代码、无需重启）

在 `~/.config/dwmshell/widgets/sleep/` 新建两个文件：

`widget.json`（`x`/`y` 支持负数表示从右边/底边贴齐）：

```json
{
  "title": "Sleep",
  "x": 36,
  "y": 48,
  "width": 260,
  "height": 130,
  "enabled": true
}
```

`index.html`：

```html
<!doctype html>
<html>
<body style="margin:0;background:transparent;font-family:sans-serif">
  <div style="height:100vh;padding:18px;border-radius:18px;background:rgba(28,30,36,.82);color:#fff;box-sizing:border-box">
    <div style="font-size:12px;opacity:.7">LAST NIGHT</div>
    <div id="val" style="font-size:32px;font-weight:700;margin-top:8px">7h 42m</div>
  </div>
  <script>
    window.dwmshell.onData((d) => {
      if (d && d.text) document.getElementById('val').textContent = d.text;
    });
  </script>
</body>
</html>
```

## 通过 CLI / Agent 动态推送

```sh
# 查看运行中的小组件
./tools/dwmshell/dwmshell-ctl.py list

# 动态创建一个小组件
./tools/dwmshell/dwmshell-ctl.py push note \
  --x 36 --y 48 --width 260 --height 120 \
  --html '<div style="padding:16px;border-radius:16px;background:rgba(28,30,36,.85);color:#fff;font-family:sans-serif">Hello from Agent!</div>'

# 实时推送数据到已有小组件（不刷新页面）
./tools/dwmshell/dwmshell-ctl.py data sleep '{"text":"8h 10m"}'

# 移除或禁用小组件
./tools/dwmshell/dwmshell-ctl.py remove note
```

## 小组件内置 JS API (`window.dwmshell`)

- `window.dwmshell.id`：当前小组件 ID
- `window.dwmshell.onData(fn)` / `window.dwmshell.getData()`：接收实时推送数据
- `window.dwmshell.loadState()` / `window.dwmshell.saveState(obj)`：持久化小组件交互状态到 `~/.local/state/dwmshell/<id>.json`
- `window.dwmshell.getSystem()`：获取 CPU / 内存 / 负载 / 运行时间
- `window.dwmshell.setKeyboardFocus(active)`：按需申请或归还 X11 键盘焦点（用于表单编辑，结束或失焦时自动安全恢复）
- `document.documentElement.classList.contains('dwmshell-occupied')`：当桌面有活动窗口时自动加上该 class，可做柔和变暗

## 同步调度与线程约定

- `sync_widgets()` 只执行同步逻辑，返回 `None`，不直接注册为 GLib 事件源。
- 周期检查通过 `GLib.timeout_add_seconds(3, _on_periodic_sync)` 注册，回调返回 `GLib.SOURCE_CONTINUE`。
- 创建/更新、删除和 `/api/reload` 统一调用 `schedule_sync()`。尚未执行的请求合并为一个 idle 回调；回调在同步前清除待执行标志，因此同步期间到达的新写入会再安排一轮。一次性回调返回 `GLib.SOURCE_REMOVE`，避免 idle 无限扫描目录并占满 CPU。
- 小组件注册表和供 HTTP 使用的元数据由同一把锁保护，列表响应在锁内生成独立快照，HTML bridge 也在锁内读取状态。GTK/WebKit 的创建、销毁、加载和脚本执行在主线程、锁外执行；新小组件先登记，再加载 HTML，确保首次请求可以注入 bridge。
- X11 事件监听同时处理 `IO_IN`、`IO_HUP`、`IO_ERR`、`IO_NVAL`。断连条件或读取异常会记录错误并移除监听，避免反复异常；此处不自动重连。关闭后不再执行待同步任务。

为保持桌面 32-bit ARGB 透明窗口的稳定性，继续使用 `HardwareAccelerationPolicy.NEVER`，并默认设置 `WEBKIT_DISABLE_DMABUF_RENDERER=1`。

## 回归检查

安装运行 `dwmshell` 所需的 Python GI、GTK3、WebKit2 typelib（4.1 或 4.0）和 python-xlib 后执行：

```sh
/usr/bin/python3 tests/dwmshell-runtime.py
```

测试使用真实 GLib 主上下文和本地 HTTP 服务，不创建 GTK 窗口、不连接 X Server。覆盖 API 一次性同步、并发请求合并、同步期间新写入、周期扫描保留、关闭后丢弃任务、HTTP 快照一致性、GTK 操作锁范围、依赖目录排除以及 X11 断连处理。
