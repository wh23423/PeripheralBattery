# PeripheralBattery v0.3.0

> 目标发布：2026-11（Windows 11 / x64 构建；实际发布日期以发布页为准）
> 本版本加上**轮询档位**，并把隐藏态里最贵的蓝牙 PowerShell 进程换成可回退的进程内采集。

产品仍是 Windows 托盘常驻的外设电量面板。协议保持 1，只增加字段。`app.json` 不新增键；已有的重命名、隐藏、低电阈值和外壳设置原样可读。

## 安装包与校验

本说明不附带安装包。版本号已写入 `tauri.conf.json` / `Cargo.toml` / `package.json`（均为 0.3.0）。
安装包大小、SHA-256 与签名状态以构建时的 `SHA256SUMS.txt` / `build-info.json` 为准，规则与 v0.2.0 相同。

## 新功能

### 1. 轮询档位（F-09）

设置抽屉在「提醒」和「面板」之间新增「采集」，三档：

| 档位 | 外设轮询 | 全量对齐 | 何时生效 |
|---|---|---|---|
| 省电 | 基础间隔 ×2 | 60 秒 | 始终 |
| 标准 | 基础间隔（鼠标 5 秒、键盘/耳机 15 秒、手柄 10 秒） | `config.json` 里的 `tick_interval`，默认 30 秒 | 默认；也是拔电后实时档的临时节奏 |
| 实时 | 基础间隔 ×0.5（不低于 1 秒） | 15 秒 | 仅接通电源时可选 |

抽屉里会写明当前鼠标 / 键盘 / 手柄间隔和全量对齐周期。使用电池时实时档禁用，并说明「暂时按标准档采集」。已经保存的实时档不会被改写成标准档，重新接通电源后恢复。

`config.json` 新增 `poll_profile`。`poll` 与 `tick_interval` 仍是基数，档位只在读取时乘倍率。因此：

- 切回标准档会精确回到原来的间隔，包括用户改过的 `tick_interval`。
- 回滚到不认识 `poll_profile` 的旧 collector 时，该键被忽略，间隔仍是基数。

调度器保持 1 Hz。`stat.timers_per_s` 不会因为档位变化；变化的是每个 provider 的到期时间，也就是 HID 打开和 PowerShell 启动的次数。

### 2. 进程内蓝牙采集

v0.2 隐藏态进程树约 247.7 MB，其中常驻 PowerShell 蓝牙 watcher 约 125.5 MB RSS，也是 P2 CPU 的主要来源。当时把上游 2 秒睡眠改成 30 秒后，P2 降到 0.318%。v0.3.0 把同一套时间表放进 collector 进程：

- 冷启动有设备根节点时，+3 / +8 / +15 / +30 秒补采；
- 连接状态变化时，同一轮里做 +0 / +3 / +8 / +15 秒快照；
- 全量快照 60 秒一次；
- 连接检查仍按 `bt_watch_ms`（默认 30 秒）单独走，不在每次补采时查 WinRT。

`PB_BT_BACKEND`：

| 值 | 行为 |
|---|---|
| `auto`（默认） | cfgmgr32 与 WinRT 工厂都能加载时走进程内；否则启动原来的 PowerShell watcher |
| `native` | 即使 WinRT 不可用也走进程内。没有 WinRT 时，30 秒的连接检查改用 PnP 连接标志（该标志会抖动，所以这不是默认）。cfgmgr32 缺失则 watcher 失败，退回 60 秒一次的兜底轮询 |
| `powershell` | 强制 v0.2 的常驻脚本 |

`collector/providers/bluetooth.py` 源文件不改。PowerShell 补丁仍由 `btconfig` 在内存里打，回退路径与 v0.2 相同。

快照 JSON 仍是 `devs` / `props` / `aep` / `roots`，分组、平滑和 `bt:` 设备键都留在原来的 provider 里。WinRT 没有设备对象时 `conn` 为 `null`，不会被当成断开。

## 性能

下面的数字里，125 MB 与 0.318% 来自 v0.2 的 Windows 测量，本仓库这次没有在 Windows 上重测。调用次数是单测断言的。

| 路径 | v0.2 | v0.3.0 | 预期 |
|---|---|---|---|
| 蓝牙 watcher | 常驻 `powershell.exe`，约 125.5 MB RSS | `auto` 且 WinRT 可用时无该进程；否则不变 | 隐藏态少约 125 MB，且去掉这份 P2 CPU。加载失败时与 v0.2 相同 |
| 蓝牙时间表 | 冷启动与连接变化的补采、60 秒全量、30 秒连接检查 | 同一张表，补采的 +0 发生在检测到变化的同一轮 | 检测延迟上限仍是 30 秒，没有为了省内存把设备藏得更久 |
| HID 接口列表 | 每一轮每个厂商各走一次 cfgmgr32 | 0.25 秒内共享一次结果 | 一轮 15 个厂商从 15 次列表变成 1 次。失败结果不缓存 |
| Windows.Gaming.Input | 有手柄时每 8 秒启动一次 PowerShell（脚本注释约 1–2 秒） | 已有报告且未在充电：30 秒；充电中或尚无报告：仍 8 秒 | 一只闲置手柄大约少 3.75 倍进程启动。充电状态仍按 8 秒更新 |
| 调度器 | 1 Hz | 1 Hz | 不增加定时器。省电档把到期时间拉长，实时档在接通电源时缩短 |

## 兼容

- 协议版本仍是 1。`hello.settings` 增加 `poll_profile`、`poll_active`、`poll_scale`、`on_ac`。`tick_interval` 改为**当前生效**的周期（省电 60、实时 15、标准等于磁盘上的值）。`poll` 仍是基数。
- `set` 增加全局字段 `poll_profile`。`tick_interval` 仍然不能写。未知字段仍整条忽略。
- 旧 UI 忽略新字段，继续按自己的默认节奏显示；采集节奏由 collector 决定。
- 旧 `config.json` 没有 `poll_profile` 时按标准档读取，不改写其它键。

## 测试

- `python -m pytest tests/collector -q`：本环境 **151 passed, 6 skipped**（6 项是 Windows / PowerShell 专属，在 Windows 上会执行；v0.2 基线是 142 passed。新增档位、蓝牙时间表、GUID 布局、HID 缓存与 WGI 间隔用例）。
- `node tools/ui_smoke.js`：**29 passed**（v0.2 基线 28）。设置分组变为 6 组，并覆盖档位切换与拔电降级。本环境用 Playwright Chromium 跑完，没有 Tauri / WebView2 窗口。
- `.github/workflows/collector.yml`：Ubuntu 上安装 pytest 与 `collector/requirements.txt` 后跑采集器测试。
- `cargo test` 未在本环境执行：`rust-version = "1.90"`，当前工具链更旧。这次没有改 Rust 源码。

## 已知限制

- 进程内 WinRT 的 vtable 槽位按 `windows.devices.bluetooth.idl` 核对过，但没有在 Windows 上对真实蓝牙设备跑通过。`auto` 在工厂激活失败时回到 PowerShell，所以失败不会变成“没有蓝牙电量”，只是省不下那 125 MB。
- PnP 连接标志会抖动，这是当初要 WinRT 的原因。`native` 在没有 WinRT 时只用该标志，不作为默认。
- 手柄查询仍会启动 PowerShell，只是闲置时更疏。
- 24 小时内存曲线仍未采样（v0.2 的 5 分钟 +21 MB 主要来自 PowerShell，进程内路径预期能拿掉这一块，尚未复测）。
- F-05 至 F-08、F-10 至 F-12、睡眠唤醒、应用内更新都未做。
