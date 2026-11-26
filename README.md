# Pico W 电脑状态屏

基于 Raspberry Pi Pico W（RP2040）与 ST7735S 128×160 SPI TFT 的桌面状态屏。Windows 或 Jetson Orin（Ubuntu 24.04）主机通过有线网卡采集 CPU、GPU、系统内存占用与有线网卡收发速率，以 UDP 广播发送到局域网；Pico W 连接同一路由器的 Wi‑Fi，实时显示这些指标。电脑指标中断约 3 秒后，Pico 自动切换为时钟模式，显示时间、日期、星期、中文干支农历和在线天气。

仓库地址：<https://github.com/changBin-x/PcPartnerWithRpiPicoW>

## 界面预览

仪表盘模式（电脑指标在线）：

![仪表盘模式：顶栏状态图标、时间日期、天气行、CPU/GPU/RAM 进度条与 ETH 收发速率](images/dashboard.png)

时钟模式（电脑指标离线）：

![时钟模式：天气行、大号时间、日期/星期与农历日历卡片](images/clock.png)

> 预览图用 RTSP 相机拍摄设备屏幕后做透视校正，亮度与颜色受拍摄环境影响，以实机显示为准；拍摄时天气行为缓存状态（带「旧」前缀，见「使用说明 · 天气行说明」）。

## 项目简介

这是一个「主机采集 + 单片机显示」的局域网小项目：

- 主机端（`pc_metrics/`）用 Python 与 psutil 采集指标，稳态约每秒向所在子网的定向广播地址发送一个不超过 512 字节的 JSON 数据包（UDP 8765）。桌面伴侣仅在本机回环 `127.0.0.1` 上开放随机 Bearer Token HTTP IPC，不对局域网开放入站端口。
- Pico 端使用 C + FreeRTOS 固件（`pico_freertos_firmware/`）接收指标并驱动 TFT 屏幕；没有指标时显示时钟、农历和天气。`pico/` 只保留本地密钥配置（见 [`pico/README.md`](pico/README.md)）。
- 界面预览来自 Pico W + ST7735S 实机。当前仓库宿主侧已覆盖 239 项 Python `unittest` 与 21 项 C 固件宿主 `ctest`。

> **Pico 端实现是 C + FreeRTOS 固件**，位于 [`pico_freertos_firmware/`](pico_freertos_firmware/README.md)：只读资源在 `assets/`；采用 pico-sdk + FreeRTOS SMP 双核（Core 0 跑网络、Core 1 独占刷屏），带硬件看门狗与串口诊断。ST7735S 驱动采用 10 MHz SPI 时钟并实现独立的 CS 周期同步控制，已在真实 Pico W + ST7735S 上完成时钟模式与仪表盘模式的连续运行，并通过 RTSP 画面回传核验；该记录不等同于整机验收结论。详细说明见该目录的 README。

## 功能特性

### 电脑指标仪表盘

- CPU 使用率、系统内存占用率（psutil）。
- NVIDIA GPU 使用率（`nvidia-smi -i 0`，仅第一块 GPU）；没有 NVIDIA 驱动或查询超时（0.7 秒为软上限，超时后还需回收进程）时显示 `--`，不影响其他指标；连续 3 次失败后 10 秒内跳过查询，并在终端提示一次。
- 有线网卡实时收发速率，十进制 MB/s，保留 1 位小数。
- 稳态约每秒采样并广播一次（端口 8765）；启动后第一秒用于建立 CPU 与网卡计数基线，不发送数据包。
- 每个指标一张 Material Design 3 深色切角卡片，配 3 px 细进度条；RAM 超过 90% 时使用警示色。
- 顶栏显示电脑与 Wi‑Fi 状态图标，以颜色区分激活/非激活状态。

### 时钟与农历

- NTP 校时（`ntp.aliyun.com` 等阿里云 NTP 主机），按 UTC+8 显示；成功后每 6 小时重新校时，失败按 30 秒、1 分钟、5 分钟、15 分钟退避重试。
- 大号时间（26 px 数字）、公历日期、星期。
- 中文干支农历：优先使用随固件安装的香港天文台（HKO）1901–2100 年本地逐日表，表内日期无需联网；联网后由后台任务复核「当年及后两年」的 HKO 在线结果（单次 socket 操作超时 2 秒，不含 DNS，也不是整次请求的硬上限），与本地表不一致时仅记录差异，显示仍以本地表为准，复核失败不影响本地结果显示，按 1 分钟、5 分钟、30 分钟、6 小时退避重试。
- 时间未同步时显示 `--:--:--` 与「时间同步中」占位，仪表盘则显示 `TIME SYNC`；时钟页不再单独显示 NTP 状态行，同步结果直接体现在时间是否可用。

### 在线天气

- 高德 Web 服务 IP 定位 + 实况天气；可用六位 adcode 固定城市。
- 天气行显示城市、天气现象与摄氏温度；`旧` 前缀表示当前展示的是断网或请求失败前的缓存数据。
- 天气请求在后台任务执行，不阻塞绘屏与指标刷新；成功后每 30 分钟刷新，失败按 1、5、15、30 分钟退避。
- TLS 校验证书链与主机名，使用随固件部署的高德根证书；不提供关闭校验的开关。

### 状态与容错

- 电脑指标停止约 3 秒后自动切换到时钟模式；重新收到指标后立即回到仪表盘。
- 指标包严格校验（字段集合、数值范围、协议版本、重复/过期序号、JSON 合法性），非法包直接丢弃。
- 屏幕每秒随快照内容变化触发 16 行双缓冲条带流式重绘（绘图函数按条带裁剪），避免分配整屏 40 KB 帧缓冲。
- 配网与安全说明：通过桌面伴侣（USB CDC / SoftAP）下发的 Wi‑Fi 凭据写入 RP2040 QSPI Flash 独立扇区（Sector 510）；RP2040 外挂 QSPI 硬件本身无片上加密熔丝，可通过 BOOTSEL 物理读出，请仅在可信环境中部署设备。
- 颜色令牌定义在 `pico_freertos_firmware/src/display/ui_theme.c`（5 套主题 `0..4`）。
- 主循环异常时显示 `APP ERROR` 错误页并在 2 秒后软重启；错误页复用已初始化的屏幕，不会重复初始化面板。异常文本不会写入串口（最多输出异常类型名），避免泄露可能包含的密钥。
- 主循环每拍喂一次硬件看门狗（RP2040 上限 8388 ms，实际设为 8000 ms；端口不支持时降级为不启用并打印 `Pico WDT error`）；绘屏或网络路径卡死超过 8 秒时设备自动复位，串口会打印重启原因 `Pico reset cause: <code>`。
- Wi‑Fi 断开后自动重连（重试间隔 1、3、10、30 秒）；重连成功后重建 UDP 监听套接字，避免旧 lwIP 套接字失效导致指标中断。
- 天气请求与农历复核都在后台任务执行，并各自检查对方是否正忙来尽量避免同时握手，减小 RP2040 堆压力。

## 硬件连接

| 屏幕信号 | Pico W 引脚 |
| --- | --- |
| SCL / SPI SCK | GP18 |
| SDA / SPI MOSI | GP19 |
| RST | GP20 |
| DC | GP21 |
| CS | GP17 |

- 目标硬件为 **Pico W（RP2040）**，不是 Pico 2 W（RP2350）；当前固件为 C + FreeRTOS，源码、构建与烧录说明见 [`pico_freertos_firmware/README.md`](pico_freertos_firmware/README.md)。
- SPI0，极性 0、相位 0，MSB first。C + FreeRTOS 固件使用 10 MHz（可抑制杜邦跳线的高频信号反射）；屏幕供电与背光按模块标识接线（待补充：所用屏幕模块型号与供电电压）。
- 屏幕分辨率 128×160，RGB565，竖屏显示。

## 环境要求

| 项目 | 要求 | 说明 |
| --- | --- | --- |
| 主机系统 | Windows 10/11 + PowerShell，或 Jetson Orin + Ubuntu 24.04 | Windows 用 `tools/start_metrics.ps1`；Linux/Orin 用 `tools/start_metrics.sh`；C 固件构建使用 bash |
| Python | 3.10 或更新版本 | 两侧启动脚本均会检查 |
| 主机依赖 | `psutil>=5.9,<8` | `requirements-host.txt` |
| 微控制器 | Raspberry Pi Pico W（RP2040） | 当前固件为 C + FreeRTOS |
| 显示屏 | ST7735S 128×160 SPI TFT | 接线见上表 |
| 固件构建（可选） | pico-sdk ≥2.3.1、FreeRTOS-Kernel、`arm-none-eabi-gcc` ≥13.2 | 仅在重新构建 C 固件时需要，详见 C 固件 README |
| GPU 采集（可选） | NVIDIA 驱动 + `nvidia-smi` | 缺失时 GPU 显示 `--` |
| 网络 | 主机有线、Pico Wi‑Fi 位于同一可广播子网 | 访客 Wi‑Fi、客户端隔离、跨 VLAN 会阻断广播 |
| 构建工具（可选） | `requests>=2.31,<3`、`Pillow>=10,<13` | 仅在重新生成字库或农历表时使用 |

Pico W 的无线模块仅支持 2.4 GHz 频段；路由器需开启 2.4 GHz，并关闭客户端隔离（AP Isolation）。

## 安装与运行

### 1. 安装并启动主机指标服务

如果需要在 **Windows 10/11（64 位）** 上使用带托盘图标、主题切换、离线城市选城与 USB/SoftAP 一键配网的图形化桌面伴侣（`companion/`），请优先阅读下文「Windows 桌面伴侣应用」一节；以下为纯命令行采集服务（Windows 与 Linux/Orin 通用）：

```bash
python -m pip install -r requirements-host.txt
```

（Windows 可用 `python` / `py -3`；Orin / Ubuntu 建议用 `python3`。）

编辑 `pc_metrics/config.py`，或用环境变量 `PICO_ETHERNET_INTERFACE` 覆盖网卡名：

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `ETHERNET_INTERFACE` | `"以太网"` | 有线网卡名称；程序按该网卡默认网关匹配 IPv4 子网。Windows 默认「以太网」；Linux 启动脚本未设环境变量时默认导出 `enP8p1s0`（本机 Orin 有线） |
| `ETHERNET_IPV4_ADDRESS` | `""` | 可选；网卡有多个地址或读不到默认网关时，强制指定 IPv4 地址 |
| `UDP_PORT` | `8765` | UDP 广播端口 |
| `SAMPLE_INTERVAL_SECONDS` | `1.0` | 采样与广播间隔（秒） |
| `PICO_CPU_LABEL` / `PICO_GPU_LABEL` / `PICO_RAM_LABEL` | （自动探测） | 可选；覆盖仪表盘身份文案（可打印 ASCII，最长 16 字节） |

**Windows：**

```powershell
powershell -ExecutionPolicy Bypass -File tools/start_metrics.ps1
```

脚本会检查 `python.exe`（会识别 Microsoft Store 的占位程序）、Python ≥ 3.10 与 `psutil` 版本区间 `>=5.9,<8`，然后运行 `python -m pc_metrics.host`。

**Jetson Orin / Ubuntu 24.04：**

```bash
./tools/start_metrics.sh
```

脚本检查 `python3`（或 `python`）、Python ≥ 3.10 与 `psutil` 版本区间，未设置时导出 `PICO_ETHERNET_INTERFACE=enP8p1s0`，再运行 `python -m pc_metrics.host`。换网卡时可：

```bash
PICO_ETHERNET_INTERFACE=wlP1p1s0 ./tools/start_metrics.sh
```

两侧退出码约定一致：`0` 正常/Ctrl+C，`1` 环境不满足，`2` 主机采集器启动失败（网卡、地址、端口或采样间隔配置问题，原因打印在 stderr）。启动成功会打印实际使用的网卡地址、广播目标与采样间隔，例如：

```text
有线网卡：enP8p1s0 (192.168.10.14)；UDP 广播：192.168.10.255:8765；采样间隔：1 秒；身份：Orin NX/Orin nvgpu/16G。按 Ctrl+C 停止。
```

> 上面的 IP 只是示例。程序按网卡默认网关推导子网广播地址，不写死网段；广播地址必须属于该网卡的 IPv4 子网。

### 2. 配置 Pico 本地参数

Pico 端 C 固件仍从 `pico/` 读取两份本地密钥文件；它们只用于构建前生成
`firmware_secrets.h`，不再部署 Python 固件。文件已被 `.gitignore` 忽略，请直接创建
（详见 [`pico/README.md`](pico/README.md)）：

```python
# pico/wifi_secrets.py
SSID = "你的 Wi-Fi 名称"
PASSWORD = "你的 Wi-Fi 密码"
```

```python
# pico/weather_secrets.py
AMAP_WEB_KEY = "你的高德 Web 服务 Key"
CITY_OVERRIDE_ADCODE = ""  # 可选；六位高德 adcode，留空则按公网 IPv4 自动定位
```

| 文件 | 字段 | 说明 |
| --- | --- | --- |
| `pico/wifi_secrets.py` | `SSID` | 路由器 Wi‑Fi 名称 |
| | `PASSWORD` | Wi‑Fi 密码 |
| `pico/weather_secrets.py` | `AMAP_WEB_KEY` | 高德开放平台 **Web 服务** Key（需启用 IP 定位与天气查询） |
| | `CITY_OVERRIDE_ADCODE` | 可选；六位高德 adcode，留空则自动定位 |

**安全提示**：`*_secrets.py` 不得提交、粘贴到聊天或日志，也不要出现在截图中。天气 Key 会随固件写入 Pico 闪存，设备持有者可能提取；建议为设备单独创建 Key 并限制配额。构建脚本只读取文件并生成 C 头文件，不打印配置内容。

### 3. 构建并烧录 C 固件

C 固件位于 `pico_freertos_firmware/`，依赖、构建脚本、UF2 烧录与串口诊断见该目录的
[`README.md`](pico_freertos_firmware/README.md)。典型流程：

```bash
cd pico_freertos_firmware
./build.sh
```

构建产物为 `build/pico_status_screen.uf2`。按住 BOOTSEL 上电，把 UF2 拖入 `RPI-RP2`
磁盘即可；烧录会覆盖设备上现有固件。

### 4. 上电自检

设备上电后自动运行 C 固件：连接 Wi‑Fi → NTP 校时 → 显示时钟模式并请求天气；收到电脑指标后切换到仪表盘。正常使用时不需要打开串口工具。

## Windows 桌面伴侣应用（`companion/`）

除命令行脚本外，仓库在 `companion/` 提供了面向 Windows 10/11（2004 及以上 64 位）的双进程桌面伴侣应用：

- **双进程分离架构**：后台守护进程（`python -m companion.app`，支持 `--no-ui` 纯托盘模式）常驻系统托盘，负责指标采集与广播、临时端口 UDP 探测/控制（不占用设备端 `8765`）、Open-Meteo 免 Key 天气推送与随机 Bearer Token 回环 IPC；主窗口（`--ui`）仅在打开时按需拉起 `pywebview` + Edge WebView2，关闭窗口即销毁界面进程，守护进程继续后台推送。
- **双通道零重烧配网**：首启向导支持 **USB CDC 串口（VID `0x2E8A`）**、**SoftAP 热点（`192.168.4.1:8765` + OTP 校验）** 与 **局域网在线控制** 三条配网/管理路径；修改 Wi‑Fi 凭据后会写入 RP2040 独立扇区（Sector 510），无需重新编译烧录固件，断电重启依然生效。
- **主题与离线天气选城**：支持 `0..4` 共 5 套屏幕主题（瑞士大字阶 / 复古终端 / 便当网格 / 工业示波 / 战术机甲）实时切换；内置 353 城市离线库与字库覆盖校对，通过主机侧 Open-Meteo 推送中文天气到设备。
- **安装依赖与直接运行**：

```powershell
python -m pip install -r requirements-host.txt
python -m companion.app          # 启动托盘守护并自动打开设置窗口
python -m companion.app --no-ui  # 仅启动托盘后台（不自动弹窗）
```

- **打包 PyInstaller 目录程序与 Inno Setup 安装包**（可选）：

```powershell
python -m pip install -r requirements-build.txt
pwsh -NoProfile -File companion\build_installer.ps1
```

脚本会生成图标并在 `dist\PcPartnerDesk\` 输出目录模式程序；若本机已安装 Inno Setup 6 及简体中文语言包 `Languages\ChineseSimplified.isl`，还会继续编出 `dist\installer\PcPartnerDesk-1.0.0-setup.exe`（仅当前用户安装、检测 WebView2 运行时、支持取消/卸载清理开机自启动项）。

- **当前验证与延后项说明**：桌面伴侣全部模块与前端静态契约已通过宿主 Python 单元测试与 JS/HTML 校验，C 固件新增控制/配网/多字阶模块已通过 WSL 宿主测试（21 项）；**ARM `.uf2` 交叉编译、Inno Setup 安装包实包生成、24 小时桌面伴侣连续稳定性压测，以及真实 Pico W + ST7735S 实机端到端验收**仍需在具备 `arm-none-eabi-gcc`、Inno Setup 6 与实体硬件的环境中完成。

## 使用说明

### 显示模式

| 模式 | 触发条件 | 屏幕内容 |
| --- | --- | --- |
| 仪表盘 | 最近 3 秒内收到有效指标包 | 顶栏图标、时间、日期、天气行、CPU/GPU/RAM 卡片与进度条、ETH RX/TX 速率 |
| 时钟 | 未收到指标或超过 3 秒未更新 | 顶栏图标、天气行、大号时间、日期/星期、中文干支农历 |

### 顶栏状态图标

- 左侧为电脑图标，右侧为 Wi‑Fi 图标。
- 电脑图标：仪表盘模式为激活色，时钟模式（电脑离线）为非激活色。
- Wi‑Fi 已连接时点亮，断开时切换为非激活色。
- 激活色与警示色定义在 `pico_freertos_firmware/src/display/ui_render.c` 的 M3 颜色令牌中。

### 天气行说明

| 显示 | 含义 |
| --- | --- |
| `宁波 雾 16℃` | 天气数据正常 |
| `旧 宁波 雾 16℃` | 断网或请求失败，展示上一次成功获取的缓存数据 |
| `天气获取中` | 正在请求或等待时间同步 |
| `天气未配置` | 未填写 `AMAP_WEB_KEY` |
| `WIFI CONFIG` | 未填写 Wi‑Fi SSID，等待本地配置 |
| `天气暂不可用` | 请求失败且没有可用缓存 |

### 串口日志

使用任意 USB CDC 串口终端（如 PuTTY、`screen`、`minicom`）查看设备输出。串口终端会占用设备端口，调试结束后关闭即可，不会中断固件运行。

- `WX ok <温度> <天气>`：天气刷新成功。
- `WX err <异常类型> [<errno>]`：天气刷新失败，只输出类型名与数字错误码（如存在），不输出 URL、Key 或响应体。
- `NTP err <异常类型>`：本轮三个 NTP 主机全部失败，随后按退避重试。
- `HKO err <异常类型>`：农历在线复核失败，本地表结果继续显示。
- `Pico reset cause: <code>`：启动时打印本次复位来源，用于区分上电、看门狗复位与软复位。
- 应用异常：屏幕显示 `APP ERROR`；若错误页也无法绘制，串口输出 `Pico dashboard error: <异常类型>`。

### 现场验收步骤

1. 启动主机指标服务，确认打印的网卡地址与广播目标属于预期网段。
2. 上电 Pico，确认串口出现 `WX ok`，屏幕显示时间、日期、农历与天气。
3. 观察仪表盘：CPU/GPU/RAM 数值与 Windows 任务管理器大致一致；`ETH RX/TX` 随网络活动变化。
4. 停止指标服务（或拔掉主机网线），约 3 秒后屏幕切换到时钟模式。
5. 重新启动指标服务，屏幕应立即回到仪表盘。
6. 断开 Pico 的 Wi‑Fi（或关闭路由器外网并等待下一次天气刷新），确认天气行出现 `旧` 标记；NTP 已校时的情况下时间仍正常走时。
7. 重启 Pico，确认无需打开 Thonny 即可自动恢复显示。
8. 运行中拔掉再插回主机网线：主机服务不应退出，终端可见「采样或广播失败：…；N 秒后重试」，网卡恢复后仪表盘自动回填。
9. 若屏幕卡死超过 8 秒，看门狗应复位设备；串口重启后打印 `Pico reset cause: <code>`。

### 常见问题

| 现象 | 排查方向 |
| --- | --- |
| 启动报「启动失败：ETHERNET_INTERFACE 必须是非空字符串」或「有线网卡“…”不存在或未连接」 | 核对 `pc_metrics/config.py` 的 `ETHERNET_INTERFACE`；网卡未启用或名称不符，报错信息会列出候选网卡 |
| 启动报「启动失败：UDP_PORT …」「SAMPLE_INTERVAL_SECONDS …」 | 配置值类型或范围不合法（端口 1–65535 的整数、间隔为有限正数） |
| 运行中出现「采样或广播失败：…；N 秒后重试」 | 网卡被拔/禁用、计数器重置或发送失败；服务按 1/2/5/10/20/30 秒退避并自动重建广播端点，恢复后继续 |
| 运行中出现「数据无效：…；N 秒后重试」 | 采样值越界、字段缺失或编码失败等确定性错误；服务只等一个采样间隔后重试，不退避也不重建套接字 |
| 启动报「无法读取有线网卡…的 IPv4 默认网关」 | 网卡没有默认网关，或系统限制读取网络配置；用 `ETHERNET_IPV4_ADDRESS` 显式指定地址 |
| Pico 一直显示时钟模式 | 主机与 Pico 不在同一广播域、Pico Wi‑Fi 未连接，或 UDP 8765 被防火墙拦截 |
| 天气行显示「天气未配置」 | 未填写 `AMAP_WEB_KEY`，或 Key 未启用 Web 服务 |
| 天气行显示「旧」 | 设备无法访问高德 API（DNS/TLS/网络出口问题），先检查串口 `WX err` |
| 时间显示 `--:--:--` | Pico 未联网或 NTP 请求失败；确认 Wi‑Fi 与 UDP 123 出站未被拦截 |
| C 固件构建失败 | 检查 pico-sdk ≥2.3.1、FreeRTOS-Kernel 的 RP2040 port、`arm-none-eabi-gcc` ≥13.2 与 submodule 是否齐全；详见 C 固件 README |
| 设备无法联网或天气未配置 | 检查 `pico/wifi_secrets.py`、`pico/weather_secrets.py` 是否创建，以及 `AMAP_WEB_KEY` 是否为空 |
| GPU 显示 `--` | 没有 NVIDIA 显卡/驱动、`nvidia-smi` 不在 PATH，或连续失败后处于 10 秒降频期（终端会提示一次） |

## 配置参考

### 主机配置

见上文「安装与运行」中的 `pc_metrics/config.py` 表格；修改后需重新启动指标服务生效。

### 代码内常量

| 常量 | 值 | 位置 |
| --- | --- | --- |
| UDP 广播端口 | `8765` | `pc_metrics/config.py`、`pico_freertos_firmware/src/network/udp_listener.c` |
| 指标包上限 | `512` 字节 | `pc_metrics/protocol.py`、`pico_freertos_firmware/include/metrics_parser.h` |
| 离线判定 | `3000` 毫秒 | `pico_freertos_firmware/src/state/system_state.c` |
| UI 渲染周期 | `20` 毫秒 | `pico_freertos_firmware/src/display/ui_render.c` |
| 看门狗超时 | `8000` 毫秒（RP2040 上限 8388） | `pico_freertos_firmware/include/supervisor.h`、`src/app/supervisor.c` |
| 天气刷新 | 30 分钟 | `pico_freertos_firmware/src/services/weather_service.c` |
| 天气失败退避 | 1 / 5 / 15 / 30 分钟 | `pico_freertos_firmware/src/services/weather_service.c` |
| NTP 重校间隔 | 6 小时 | `pico_freertos_firmware/src/services/ntp_service.c` |
| Wi‑Fi 重连间隔 | 1 / 3 / 10 / 30 秒 | `pico_freertos_firmware/src/network/wifi_manager.c` |
| 农历本地表范围 | 1901–2100 | `pico_freertos_firmware/assets/lunar_table.bin`（生成器 `tools/build_lunar_table.py`） |

> 以上常量以对应源文件为准；修改 Pico 端常量后需要重新部署固件。

## 目录结构

```text
pc_partner/
├─ pc_metrics/              # Windows / Linux 主机采集与 UDP 广播
│  ├─ __init__.py           # 包标记
│  ├─ config.py             # 网卡、端口、采样间隔配置
│  ├─ collectors.py         # CPU/GPU/内存/网卡速率采集
│  ├─ broadcaster.py        # 子网广播地址计算与 UDP 发送
│  ├─ protocol.py           # v2 JSON 指标包编解码与校验
│  ├─ labels.py             # CPU/GPU/RAM 身份标签探测与环境变量覆盖
│  └─ host.py               # 主程序入口（python -m pc_metrics.host）
├─ companion/               # Windows 桌面伴侣（双进程守护 + WebUI + 打包脚本）
│  ├─ app.py                # 守护进程、IPC 路由、pywebview 桥接入口
│  ├─ tray.py               # 系统托盘控制与在线状态图标
│  ├─ ipc.py                # 仅绑定 127.0.0.1 的随机 Bearer Token HTTP IPC
│  ├─ device_link.py        # 临时端口 UDP 心跳/控制、USB CDC 与 SoftAP 编排
│  ├─ metrics_runner.py     # 可中断、自动选网（过滤虚拟/TUN 网卡）的主机广播线程
│  ├─ weather.py            # Open-Meteo 免 Key 天气抓取与固件推送
│  ├─ city_db.py            # 离线城市查询与字库覆盖回退
│  ├─ settings.py           # 设置持久化与当前用户开机自启动
│  ├─ build_installer.ps1   # PyInstaller + Inno Setup 6 构建脚本
│  ├─ data/                 # 离线城市表（cities.json）与字库字符集清单
│  └─ webui/                # 正式暗色控制台前端（index.html / styles.css / app.js）
├─ installer/               # Windows Inno Setup 6 简体中文安装脚本（pc_partner.iss）
├─ pico/                    # 本地密钥配置（不纳入版本库）
│  ├─ README.md             # 密钥文件创建说明
│  ├─ wifi_secrets.py       # 本地忽略
│  └─ weather_secrets.py    # 本地忽略
├─ pico_freertos_firmware/  # Pico W C + FreeRTOS 固件（当前主路径）
│  ├─ assets/               # 字模、农历表与两张根证书
│  ├─ src/                  # 驱动、界面、配网与网络服务
│  └─ tests/                # 21 个宿主测试（ctest）
├─ tools/
│  ├─ start_metrics.ps1     # Windows 启动主机指标服务
│  ├─ start_metrics.sh      # Linux / Orin 启动主机指标服务
│  ├─ build_font.py         # 生成基础中文字库（C 资产）
│  ├─ build_font_multi.py   # 生成多字阶字库（font_cn.bin）与字符集清单
│  ├─ gen_city_db.py        # 生成离线城市库（companion/data/cities.json）
│  └─ build_lunar_table.py  # 生成农历本地表
├─ tests/                   # Python unittest（主机侧与桌面伴侣）
├─ images/                  # README 界面预览图
├─ docs/                    # 本地设计/交接资料（不纳入版本库）
├─ .gitignore               # 忽略本地配置与内部资料
├─ requirements-host.txt
├─ requirements-build.txt
└─ README.md
```

`pico/README.md` 说明两份本地密钥文件的创建方式；`pico/wifi_secrets.py`、`pico/weather_secrets.py` 不纳入版本库，`docs/` 下的规格、计划与交接文档同样被 `.gitignore` 忽略。

## UDP 协议

主机稳态约每秒发送一个 UTF-8 JSON 数据包（紧凑格式），字段固定为 11 个（**仅支持 v2**；旧版 v1 包会被固件丢弃）：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `v` | int | 协议版本，固定为 `2` |
| `seq` | int | 序号，从 0 递增，仅在发送成功后加一 |
| `ts` | int | 采样时间，Unix 秒 |
| `cpu` | number | CPU 使用率 0–100 |
| `gpu` | number \| null | GPU 使用率 0–100，无数据时为 `null` |
| `ram` | number | 内存占用率 0–100 |
| `rx` | number | 有线网卡接收速率，MB/s |
| `tx` | number | 有线网卡发送速率，MB/s |
| `cpu_label` | string | CPU 身份短文案，可打印 ASCII，1–16 字节 |
| `gpu_label` | string | GPU 身份短文案，可打印 ASCII，1–16 字节 |
| `ram_label` | string | 内存档位短文案（如 `16G`），可打印 ASCII，1–16 字节 |

示例：

```json
{"v":2,"seq":42,"ts":1793713669,"cpu":16.0,"gpu":null,"ram":57.0,"rx":0.1,"tx":0.0,"cpu_label":"Orin NX","gpu_label":"Orin nvgpu","ram_label":"16G"}
```

约束：数据包不超过 512 字节；`cpu`/`gpu`/`ram` 限定 0–100，`seq`/`ts`/`rx`/`tx` 只校验下界（`seq >= 0`、`ts >= 1`、速率非负），允许任意大的正数；三个 `*_label` 必须为非空可打印 ASCII 且不超过 16 字节。主机启动时自动探测标签（可用 `PICO_*_LABEL` 覆盖；探测失败回退 `CPU`/`GPU`/`RAM`）。主机生产路径只做编码；`pc_metrics.protocol.decode_packet` 供测试与诊断使用，拒绝重复字段、`NaN`/`Infinity`、多余或缺失字段与上述越界数值，并单独报告重复字段名。Pico 端会丢弃非 v2、重复序号、明显过期以及校验失败的包。

协议没有校验和/CRC，完整性依赖 UDP 报文本身与 JSON 字段严格校验；损坏或不合规的数据包会被直接丢弃，不会显示到屏幕。

> 协议为局域网明文广播，没有认证或加密；同一广播域内的主机都可以发送或伪造指标包，请只在可信内网使用。

## 开发与测试

在项目根目录使用 PowerShell：

```powershell
python -m pip install -r requirements-host.txt
python -m unittest discover -s tests -v
python -m pyflakes pc_metrics companion tools tests
python -m compileall -q pc_metrics companion tools tests
```

- 当前主机侧与桌面伴侣测试覆盖协议编解码、采集与广播地址、主机循环容错与重建、设置与自启动、城市库与天气推送、设备链路/IPC/托盘/WebUI 静态契约，以及 `tools/start_metrics.ps1` / `tools/start_metrics.sh`；C 固件宿主测试（21 项）通过 `ctest` 运行，命令见 [`pico_freertos_firmware/README.md`](pico_freertos_firmware/README.md)。
- 验证环境：Linux + Python 3.12.3（含 Jetson Orin NX）；`python -m unittest discover -s tests`；`python -m pyflakes pc_metrics tools tests` 与 `python -m compileall -q pc_metrics tests tools`。Windows 路径未实跑。
- 主机侧用 mock/注入覆盖，不依赖真实网卡或串口；`tests/test_start_metrics.py` 与 `tests/test_start_metrics_sh.py` 只读脚本做静态断言。`.ps1` 改动后需在 Windows PowerShell 5.1 与 pwsh 7 各实跑一次；`.sh` 在 Orin / Ubuntu 上实跑。仓库当前未配置 CI。
- 重新生成字库（需 CJK TTF/OTF 与 ASCII 字体）：

  ```powershell
  python -m pip install -r requirements-build.txt
  python tools/build_font.py --font <CJK字体路径> --ascii-font <ASCII字体路径>
  ```

  默认只写 C 固件资产 `pico_freertos_firmware/assets/font_cn.bin`。

- 重新生成农历表（需要能访问 HKO 数据）：

  ```powershell
  python tools/build_lunar_table.py
  ```

C 固件使用的 `pico_freertos_firmware/assets/font_cn.bin` 与 `pico_freertos_firmware/assets/lunar_table.bin` 由上述脚本生成，请勿手工修改。

## 已知限制

- 仅采集有线网卡速率；Wi‑Fi 网卡速率不参与显示（可用环境变量改采 Wi‑Fi 接口，但语义仍是「选定网卡」速率）。
- GPU 仅支持 NVIDIA（`nvidia-smi`）；AMD/Intel 显卡显示 `--`。
- Jetson Orin 上 `nvidia-smi` 的 `utilization.gpu` 常返回 `[N/A]`，仪表盘 GPU 会显示 `--`（CPU / RAM / ETH 不受影响）；本仓库暂不接入 `tegrastats`。
- 主机与 Pico 必须位于同一可广播子网；访客网络、客户端隔离与跨 VLAN 会阻断 UDP 广播。Pico W 仅支持 2.4 GHz Wi‑Fi。
- Orin 联调锚点（本机）：有线 `enP8p1s0`，子网示例 `192.168.10.0/24`；换板或换网卡时用 `PICO_ETHERNET_INTERFACE` 覆盖。
- 天气定位依赖大陆 IPv4 出口；可用 `CITY_OVERRIDE_ADCODE` 固定城市。
- 农历本地表覆盖 1901–2100；HKO 在线 API 复核仅限其文档支持的「当年及后两年」，表外年份只使用本地表结果。
- HKO 在线农历复核 API 的端到端可用性尚未完成验收：开发环境发现其中间 CA 已被撤销，而设备没有 CRL/OCSP 支持，且不允许关闭 TLS 校验；该路径失败时保留本地表结果并在串口输出 `HKO err`。
- 天气与农历都在后台任务执行，连接与读写有超时，但 DNS 解析（`getaddrinfo`）本身没有代码级超时。极端情况下后台任务可能长时间不返回：主循环与显示不受影响，但该服务会一直保持 busy，直到复位后才会重新请求（期间显示最近一次结果或退避状态）。
- NTP 校时同样在主循环内做无超时的 DNS 解析。若解析挂起超过 8 秒，看门狗会复位设备（串口可见 `Pico reset cause`），随后按正常启动流程重试——表现为 DNS 异常时周期性重启，而不是永久定格。
- 首次上电或断电后需要联网完成 NTP 校时，时间才可用。
- 指标包为局域网明文广播，无认证/加密，不适用于不可信网络。
- 天气 Key 会写入设备闪存，存在被设备持有者提取的风险；请使用独立 Key 并限制配额。
- 整机验收尚未完成：长时间稳定性、看门狗超时复位、断电重启自动恢复仍需在真实设备上确认。

## 许可证

(待补充：仓库当前未包含 LICENSE/COPYING 文件，许可证类型与版权声明需由项目维护者确认。)

## 参考链接

- 高德开放平台 Web 服务：<https://lbs.amap.com/api/webservice/summary>
- 高德天气查询：<https://lbs.amap.com/api/webservice/guide/api/weatherinfo>
- 香港天文台开放数据（农历）：<https://www.hko.gov.hk/sc/abouthko/opendata_intro.htm>

> AI生成
