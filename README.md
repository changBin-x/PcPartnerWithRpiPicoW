# Pico W 电脑状态屏

把一块 1.8 英寸的 ST7735S 小屏接到 Raspberry Pi Pico W 上，你就得到一块局域网桌面副屏：Windows 10/11 或 Jetson Orin 在线时，它显示 CPU、GPU、内存和网卡速率；主机离线超过 5000 ms，它自动切换到时钟与万年历模式，显示 UTC+8 大号时间、公历日期星期、1901–2100 年香港天文台（HKO）干支农历和在线天气。

**你需要准备**：Pico W（RP2040）、ST7735S `128×160` SPI TFT、`GP15` 轻触按键、2.4 GHz Wi‑Fi，以及主机与 Pico 所在的可广播局域网。

**为什么值得用**

- **一眼看到主机负载**：CPU、GPU、RAM 与 ETH RX/TX 常驻屏幕，不用切窗口或开任务管理器。
- **NOVA 01 单主题视觉**：纯黑底、深炭圆角卡片、霓虹青/紫/蓝强调色，128×160 竖屏双页统一使用同一套设计语言。
- **主机离线不黑屏**：5 秒没有指标就切到时钟与万年历模式，时间、日期、农历和天气一屏显示。
- **配网不用重烧**：Windows / Ubuntu 均可通过 USB CDC 或 SoftAP 写入 Wi‑Fi 凭据，断电保留。
- **软硬件都在仓库里**：C + FreeRTOS 固件、Python 采集器、Windows 桌面伴侣、3D 打印外壳和宿主仿真。

> **30 秒版**：接好 ST7735S `128×160` 屏幕与 GP15 按键（目标硬件是 Pico W / RP2040，不是 Pico 2 W），烧录 `v1.5.0` 固件；在 Windows 或 Ubuntu 上运行 `python -m companion.app`（Windows 原生窗口 / Ubuntu 浏览器界面），用 USB 或 SoftAP 配网。屏幕出现仪表盘即完成。

仓库地址：<https://github.com/changBin-x/PcPartnerWithRpiPicoW>

> **当前状态**：`v1.5.0` 固件已在真实 Pico W + ST7735S 上完成端到端验证；Inno Setup 安装包实包构建、SoftAP 全点击流和 24 小时压测仍待补测。

## 界面预览

仪表盘模式（主机在线）：

![仪表盘模式：顶栏状态图标、时间日期、天气行、CPU/GPU/RAM 进度条与 ETH 收发速率](images/dashboard.png)

时钟模式（主机离线）：

![时钟模式：天气行、大号时间、日期/星期与农历日历卡片](images/clock.png)

> 两张图由真实 Pico W + ST7735S 屏幕实拍后做透视校正，亮度和颜色受拍摄环境影响，以实机为准。天气行的 `旧` 前缀表示当前展示的是断网或请求失败前的缓存数据。

## 最快跑通

先选一条路径：

- **路径 A**：Windows 10/11，想要托盘常驻、原生窗口控制台、一键配网和免 Key 天气推送。
- **路径 B**：Jetson Orin / Ubuntu 24.04。带图形桌面的 Ubuntu 可直接打开浏览器配置界面；无图形会话时跑命令行采集器。

两条路径都假设 Pico W 已经烧录 `v1.5.0` 固件并接好屏幕。第一次从零开始，先看「硬件、固件与配网」。

### 路径 A：Windows 10/11（推荐）

1. 安装 Python 3.10 或更新版本，在仓库根目录安装依赖：

   ```powershell
   python -m pip install -r requirements-host.txt
   ```

2. 启动桌面伴侣：

   ```powershell
   python -m companion.app          # 托盘常驻，并自动打开控制台
   python -m companion.app --no-ui  # 只跑托盘和后台推送，不自动弹窗
   ```

3. 首次配网，二选一：

   - **USB CDC**：用数据线连接 Pico W，伴侣按 VID `0x2E8A` 找到串口，通过 `@PRV` 指令写入 Wi‑Fi 凭据。
   - **SoftAP**：长按 GP15 进入配网模式，连接屏幕显示的热点，访问 `192.168.4.1:8765`，输入 6 位 OTP。

   凭据写入 RP2040 Flash Sector 510（`0x101FE000`），断电保留；修改 Wi‑Fi 不需要重新编译或烧录固件。

4. 在控制台里确认 NOVA 01 主题和城市，确认设备在线。窗口关闭后 UI 进程退出，托盘守护继续采集和推送。

5. 可选：打包独立运行版或安装程序：

   ```powershell
   python -m pip install -r requirements-build.txt
   pwsh -NoProfile -File companion\build_installer.ps1
   ```

   生成 `dist\PcPartnerDesk\PcPartnerDesk.exe`；如果本机已安装 Inno Setup 6 和简体中文语言包，还会生成 `dist\installer\PcPartnerDesk-1.0.0-setup.exe`。安装脚本位于 [installer/pc_partner.iss](installer/pc_partner.iss)。

### 路径 B：Jetson Orin / Ubuntu 24.04（图形界面或纯命令行）

1. 安装依赖：

   ```bash
   python3 -m pip install -r requirements-host.txt
   ```

2.  Ubuntu 图形桌面下打开配置界面（不需要 pywebview / WebKitGTK）：

   ```bash
   python3 -m companion.app
   ```

   程序会用默认浏览器打开本地配置页；若浏览器未自动打开，终端会打印可手动访问的 URL。此模式把页面与 API 都放在 `127.0.0.1` 的随机端口上，Token 不暴露给页面。SoftAP 配网在 Ubuntu 下通过 `nmcli` 自动切换 Wi‑Fi（需安装 NetworkManager），无无线网卡时界面会提示手动连接；开机自启动写入 XDG `autostart`。纯后台运行仍用 `python3 -m companion.app --no-ui`。托盘在 Linux 上是可选的：缺少 AppIndicator 支持时自动降级为无图标，不影响界面与监控；需要托盘可安装 `gir1.2-ayatanaappindicator3-0.1`。

3. 选网卡。编辑 `pc_metrics/config.py`，或用环境变量覆盖：

   | 配置项                                                 | 默认值     | 说明                                                             |
   | ------------------------------------------------------ | ---------- | ---------------------------------------------------------------- |
   | `ETHERNET_INTERFACE`                                   | `"以太网"` | 有线网卡名；Windows 默认「以太网」，Orin 启动脚本默认 `enP8p1s0` |
   | `ETHERNET_IPV4_ADDRESS`                                | `""`       | 可选；同网卡多 IP 或读不到默认网关时显式指定                     |
   | `UDP_PORT`                                             | `8765`     | UDP 广播端口                                                     |
   | `SAMPLE_INTERVAL_SECONDS`                              | `1.0`      | 采样与广播间隔                                                   |
   | `PICO_CPU_LABEL` / `PICO_GPU_LABEL` / `PICO_RAM_LABEL` | 自动探测   | 可选；覆盖仪表盘身份文案，最长 16 字节可打印 ASCII               |

4. 纯命令行采集器启动：

   ```bash
   ./tools/start_metrics.sh
   ```

   Windows 纯命令行：

   ```powershell
   powershell -ExecutionPolicy Bypass -File tools/start_metrics.ps1
   ```

5. 终端打印网卡地址、广播目标和采样间隔即成功：

   ```text
   有线网卡：enP8p1s0 (192.168.10.5)；UDP 广播：192.168.10.255:8765；采样间隔：1 秒；身份：Orin NX/Orin nvgpu/16G。按 Ctrl+C 停止。
   ```

两个启动脚本的退出码约定一致：`0` 正常退出或 Ctrl+C，`1` 环境不满足，`2` 采集器启动失败。

> 纯命令行路径不包含桌面伴侣，因此不会有 CTL 天气推送；不过固件自身会通过腾讯位置服务（可选 Key；未配置或不可达时回退 api.ip.sb / ipinfo.io）定位 + Open-Meteo 免 Key 自主拉取天气，配好 Wi-Fi 后天气行无需天气 Key 即可显示。免 Key 源只给英文城市名，固件会用随 Flash 打包的 353 城市离线表把坐标换成中文名（`tools/gen_city_table.py` 生成）。

## 硬件、固件与配网

### 硬件清单与接线

| 屏幕信号     | Pico W 引脚 | 说明                             |
| ------------ | ----------- | -------------------------------- |
| `SCL / SCK`  | `GP18`      | SPI0 时钟                        |
| `SDA / MOSI` | `GP19`      | SPI0 数据                        |
| `CS`         | `GP17`      | 片选                             |
| `DC`         | `GP21`      | 数据 / 命令                      |
| `RST`        | `GP20`      | 复位                             |
| 按键         | `GP15`      | 内部上拉，低有效；另一端接 `GND` |

- 目标硬件是 **Pico W（RP2040）**，不是 Pico 2 W（RP2350）。
- SPI0，Mode 0（极性 0、相位 0），`10 MHz`，MSB first。屏幕为 `128×160`、RGB565、竖屏。
- 按键使用 `6×6×9.5 mm` 轻触开关：短按刷新 NOVA 01 主题状态，长按 3 秒进入 SoftAP 配网。
- 屏幕供电与背光按模块标识接线；不同模块的引脚顺序可能不同，接线前先核对丝印。

### 3D 打印外壳

`enclosure/` 提供 `v2 Lite` 两件套 15° 齐平贴面方案：外形 `44.0 × 68.0 × 63.8 mm`，总体积 `38.98 cm³`，0 支撑单盘打印，仅需 2 颗 `M2.5×8` 沉头自攻丝。切片参数、BOM 和装配步骤见 [打印与交付指南](enclosure/BOM_AND_PRINT_GUIDE.md)。

### 环境要求

| 项目             | 要求                                                   | 说明                                              |
| ---------------- | ------------------------------------------------------ | ------------------------------------------------- |
| 主机系统         | Windows 10/11 64 位，或 Jetson Orin / Ubuntu 24.04     | Windows 用 PowerShell；Linux / Orin 用 bash       |
| Python           | 3.10 或更新版本                                        | 两侧启动脚本都会检查                              |
| 主机依赖         | `psutil`、`pystray`、`pywebview`、`pyserial`、`Pillow` | 见 [requirements-host.txt](requirements-host.txt) |
| 微控制器         | Raspberry Pi Pico W（RP2040）                          | 当前固件为 C + FreeRTOS                           |
| 显示屏           | ST7735S `128×160` SPI TFT                              | 接线见上表                                        |
| 固件构建（可选） | pico-sdk ≥2.3.1、FreeRTOS-Kernel、`arm-none-eabi-gcc`  | 当前 Release 产物由 `12.2.1` 交叉编译             |
| GPU 采集（可选） | NVIDIA 驱动 + `nvidia-smi`                             | 缺失时 GPU 显示 `--`；利用率 `[N/A]` 时改显示显存占用 |
| 网络             | 主机有线、Pico Wi‑Fi 位于同一可广播子网                | 访客 Wi‑Fi、客户端隔离、跨 VLAN 会阻断广播        |
| 打包（可选）     | `requirements-build.txt`、Inno Setup 6                 | PyInstaller 目录程序与安装包                      |

Pico W 的无线模块仅支持 2.4 GHz 频段；路由器需开启 2.4 GHz，并关闭客户端隔离（AP Isolation）。

### 可选：本地密钥

若希望把默认 Wi-Fi 凭据或腾讯位置服务 Key 打进固件，在 `pico/` 下创建本地配置（格式见 [pico/README.md](pico/README.md)）；天气数据本身免 Key，腾讯 Key 只用于把 IP 定位到区县并显示中文城市名：

- `wifi_secrets.py`：`SSID`、`PASSWORD`。
- `tencent_secrets.py`（可选）：`TENCENT_MAP_KEY`。不配置时回退 api.ip.sb / ipinfo.io 免 Key 定位。

构建时 `tools/sync_secrets.py` 会把它生成为被 `.gitignore` 忽略的 `firmware_secrets.h`。不要手工编辑该头文件，也不要提交、粘贴或截图任何 `*_secrets.py`。

天气源有两条：固件通过腾讯位置服务（可选 Key，未配置或不可达时回退 api.ip.sb / ipinfo.io）定位 + Open-Meteo 免 Key 自主拉取；桌面伴侣通过 `CTL` 推送 Open-Meteo 中文天气。免 Key 定位源返回英文城市名时，固件按坐标查询随 Flash 打包的离线城市表（353 个地级市，约 5.5 KB），屏幕始终显示中文城市。天气数据本身都不需要 Key。HTTPS 请求校验证书链和主机名，使用随固件部署的天气根证书（`weather_root_ca.pem`，含 ISRG Root X1/X2、GTS Root R1/R4 与 DigiCert Global Root G2），不提供关闭校验的开关。

### 构建与烧录

```bash
cd pico_freertos_firmware
./build.sh
```

在 WSL、Git Bash 或 Linux 中运行。产物为 `build/pico_status_screen.uf2`；按住 BOOTSEL 上电，把 UF2 拖入 `RPI-RP2` 磁盘即可。烧录会覆盖设备上的现有固件。工具链子模块、串口诊断和测试的更多细节见 [pico_freertos_firmware/README.md](pico_freertos_firmware/README.md)。

设备装进外壳后按键够不到，可从串口让固件自己复位进 BOOTSEL，再自动拷入 UF2：

```bash
python tools/verify_device.py        # 升级前自检：工具链 / 串口 / GPU 耗时 / 证书链
python tools/flash_pico.py           # bootsel → 等待 RPI-RP2 → 拷 UF2 → 回读版本
python tools/flash_pico.py --info    # 读取固件、能力位、联网、时间与天气失败原因
python tools/flash_pico.py --wx      # 触发一次天气立即重试
```

`bootsel` 指令由本版本固件提供（`info.cmdset >= 2`）；更早的固件首次升级仍需开壳按住 BOOTSEL（后盖只有 2 颗 `M2.5 × 8 mm` 自攻丝），之后即可全程免按键。

首次上电后，设备自动连接 Wi‑Fi → NTP 校时 → 显示时钟模式并请求天气；收到电脑指标后切到仪表盘。

## 系统架构

| 部分         | 位置                                | 职责                                                                                                                                                                                                                                                                         |
| ------------ | ----------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 固件         | `pico_freertos_firmware/`           | `v1.5.0`，C + pico-sdk ≥2.3.1 + FreeRTOS SMP 双核。Core 0 负责 Wi‑Fi、UDP 8765 监听（指标与 `CTL` 控制分流）、`HBEAT` 单播回传、NTP 对时、HTTPS 天气 / 农历与 8000 ms 看门狗监督；Core 1 独占 ST7735S `10 MHz` 同步切片局部刷屏，每 20 ms 比对脏区。                         |
| 桌面伴侣     | `companion/`                        | Windows 双进程：托盘守护常驻，窗口打开时才拉起 `pywebview` + Edge WebView2；Ubuntu 图形桌面走浏览器界面，不依赖 WebKitGTK。两者共用 USB CDC / SoftAP 配网（Ubuntu 用 `nmcli`）、XDG / 注册表自启动与随机 Token 回环 IPC；用临时端口做 UDP 探测 / 控制，不占用设备端 `8765`。 |
| 命令行采集器 | `pc_metrics/`                       | Windows 与 Jetson Orin / Ubuntu 24.04 通用，入口 `python -m pc_metrics.host`。                                                                                                                                                                                               |
| 3D 打印外壳  | `enclosure/`                        | `v2 Lite` 两件套，15° 齐平贴面，`44.0 × 68.0 × 63.8 mm`，`38.98 cm³`，0 支撑单盘打印，仅 2 颗 `M2.5×8` 沉头自攻丝。                                                                                                                                                          |
| 宿主仿真     | `desktop-sim/`、`sim-showcase.html` | 不用硬件，在宿主机调用 C 渲染桥接验证 NOVA 01 双页排版。                                                                                                                                                                                                                        |

桌面伴侣内置 353 座城市离线库，城市库与固件字库的覆盖关系由测试把关，避免屏幕缺字；它通过 Open-Meteo 免 Key 接口把中文天气推给设备。无界面守护进程的稳态内存实测约 25.9 MB 私有内存、43.3 MB RSS（不超过 45 MB）。它自动按 Windows 默认网关子网选择物理网卡，过滤 Clash / TUN 等虚拟网段，并支持同网卡多 IPv4；例如双 IP + 代理环境下会自动命中网关所在网段。

主机采集路径只向 UDP 广播端口 8765 发送指标，不开放局域网 TCP / HTTP 入站服务；桌面伴侣的 IPC 只在本机回环，端口与 Token 均随机。

## 日常使用

### 主题与按键

| 编号 | 主题     | 版式关键词                                   |
| ---- | -------- | -------------------------------------------- |
| `0`  | NOVA 01  | 纯黑底、深炭卡片、环形仪表、发光波浪、霓虹青紫 |

- 短按 GP15：按 `0 → 1 → 2 → 3 → 4 → 0` 循环，立即生效；变更后约 5 秒去抖写入 Sector 511，断电保留。
- 长按 GP15 3 秒：进入 SoftAP 配网模式，屏幕显示热点名与 6 位配对码。
- 桌面伴侣只提供 NOVA 01 单主题；旧编号会在固件入口夹紧到 `0`。

### 显示模式

| 模式   | 触发条件                          | 屏幕内容                                                                       |
| ------ | --------------------------------- | ------------------------------------------------------------------------------ |
| 仪表盘 | 最近 5000 ms 内收到有效指标包     | 顶栏状态图标、时间、日期、天气行、CPU / GPU / RAM 卡片与进度条、ETH RX/TX 速率；GPU 利用率不可用时该卡片改显示显存占用比例 |
| 时钟   | 未收到指标，或超过 5000 ms 未更新 | 天气行、大号 UTC+8 时间、日期 / 星期、干支农历                                 |
| 配网   | 长按 GP15 或 USB 配网             | 热点名、6 位 OTP、配网状态                                                     |

时间以 UTC+8 显示；NTP 成功前显示 `--:--` 或 `--:--:--` 占位。天气行显示天气现象与摄氏温度；`旧` 前缀表示当前展示的是断网或请求失败前的缓存，没有可用缓存时显示「天气暂不可用」。天气请求在后台任务执行，不阻塞绘屏和指标刷新。

### 串口诊断

USB CDC 串口不需要特殊波特率，用任意串口终端打开即可；终端会占用设备端口，关闭终端不影响固件运行。日志会显示 Wi‑Fi 连接、UDP 监听、NTP 同步、天气更新和复位来源（`Pico reset cause: <code>`），便于区分上电、看门狗复位和软复位。

### 现场验收

1. 先不启动主机指标服务，上电 Pico；确认屏幕显示时钟、日期与天气。
2. 启动主机指标服务，确认打印的网卡地址和广播目标属于同一网段。
3. 屏幕切到仪表盘；CPU / GPU / RAM 与任务管理器大致一致，ETH RX/TX 随网络活动变化。
4. 停止指标服务或拔掉主机网线，等待 5 秒，屏幕切到时钟模式。
5. 重新启动指标服务，屏幕立即回到仪表盘。

### 常见问题

| 现象                           | 排查方向                                                                                                         |
| ------------------------------ | ---------------------------------------------------------------------------------------------------------------- |
| Pico 一直显示时钟模式          | 主机与 Pico 不在同一广播域、Pico Wi‑Fi 未连接，或 UDP 8765 被防火墙拦截；确认桌面伴侣选中的物理网卡有默认网关    |
| 天气行显示「天气暂不可用」     | Pico 未联网（Wi-Fi 未连接或 NTP 未就绪）、IP 定位（腾讯位置服务 / api.ip.sb / ipinfo.io）或 Open-Meteo 请求失败；也可能是 DNS / TLS / 网络出口问题。串口日志里 `DNS 域名 -> IP`、`握手诊断` 与 `天气阶段耗时` 三行可区分 DNS 污染、TCP 不通与握手超时 |
| 天气行显示英文城市名 | 不应再出现：免 Key 源返回英文名时固件改用离线城市表；若仍出现请附串口日志 |
| 串口报 `腾讯定位响应解析失败（status=121）` | 腾讯 Key 当日调用量已超限。固件会暂停腾讯定位并改用离线城市表，次日配额恢复后自动重试；可在腾讯位置服务控制台的「配额管理」查看或提高上限 |
| 时间显示 `--:--` 或 `--:--:--` | Pico 未联网或 NTP 请求失败；确认 Wi‑Fi 与 UDP 123 出站未被拦截                                                   |
| GPU 卡片显示 `GPU VRAM`        | 独显处于运行时挂起，`utilization.gpu` 为 `[N/A]`，卡片改画显存占用比例与「已用/总量」；唤醒独显后自动回到利用率    |
| GPU 显示 `--`                  | 没有 NVIDIA 显卡 / 驱动，或 `nvidia-smi` 不在 PATH，且显存也读不到；这是预期行为                                 |
| 桌面伴侣找不到设备             | 换一根支持数据传输的 USB 线；确认 VID 为 `0x2E8A`；SoftAP 配网时确认已连接设备热点并输入 6 位 OTP                |
| PowerShell 脚本被策略拦截      | 使用 `powershell -ExecutionPolicy Bypass -File tools/start_metrics.ps1`，或先调整本机执行策略                    |
| 固件构建失败                   | 检查 pico-sdk ≥2.3.1、`lib/cyw43-driver` 等子模块、FreeRTOS-Kernel 的 RP2040 port 与 `arm-none-eabi-gcc`         |

## 协议与代码常量

### 指标包（UDP v3）

主机稳态约每秒向所在子网的定向广播地址发送一个 UTF-8 JSON 包，端口 `8765`。字段固定为 13 个；设备端同时接受 `v=3` 与旧版 `v=2`（`v=2` 没有显存两项，GPU 卡片按旧逻辑显示）。

| 字段            | 类型           | 说明                                                |
| --------------- | -------------- | --------------------------------------------------- |
| `v`             | int            | 协议版本，当前为 `3`（设备端兼容 `2`）              |
| `seq`           | int            | 序号，从 0 递增，仅在发送成功后加一                 |
| `ts`            | int            | 采样时间，Unix 秒                                   |
| `cpu`           | number         | CPU 使用率 0–100                                    |
| `gpu`           | number \| null | GPU 使用率 0–100，无数据时为 `null`                 |
| `ram`           | number         | 内存占用率 0–100                                    |
| `rx`            | number         | 有线网卡接收速率，MB/s                              |
| `tx`            | number         | 有线网卡发送速率，MB/s                              |
| `gpu_mem_used`  | int \| null    | 已用显存，MiB；未知时为 `null`                      |
| `gpu_mem_total` | int \| null    | 显存总量，MiB；未知时为 `null`，必须与上一项成对出现 |
| `cpu_label`     | string         | CPU 身份短文案，可打印 ASCII，1–16 字节             |
| `gpu_label`     | string         | GPU 身份短文案，可打印 ASCII，1–16 字节             |
| `ram_label`     | string         | 内存档位短文案（如 `16G`），可打印 ASCII，1–16 字节 |

示例（独显运行时挂起：利用率为 `null`，显存仍可读）：

```json
{"v":3,"seq":42,"ts":1793713669,"cpu":16.0,"gpu":null,"ram":57.0,"rx":0.1,"tx":0.0,"gpu_mem_used":1090,"gpu_mem_total":2004,"cpu_label":"Orin NX","gpu_label":"Orin nvgpu","ram_label":"16G"}
```

约束：数据包不超过 512 字节（`<= 512 B`）；`cpu` / `gpu` / `ram` 限定 0–100；`seq` / `ts` / `rx` / `tx` 只校验下界（`seq >= 0`、`ts >= 1`、速率非负），允许任意大的正数；显存两项必须同时为 `null` 或同时为非负整数 MiB，且总量大于 0、已用不超过总量；三个 `*_label` 必须为非空可打印 ASCII 且不超过 16 字节。主机启动时自动探测标签，可用 `PICO_*_LABEL` 覆盖；探测失败回退 `CPU` / `GPU` / `RAM`。

主机生产路径只做编码；`pc_metrics.protocol.decode_packet` 供测试与诊断使用，拒绝重复字段、`NaN` / `Infinity`、多余或缺失字段与越界数值。Pico 端会丢弃非 `v=2` / `v=3`、重复序号、明显过期以及校验失败的包。协议没有校验和 / CRC，完整性依赖 UDP 报文本身与 JSON 字段严格校验。

### 控制与心跳

设备在 UDP `8765` 上同时解析两类包：

- 指标包：`v=3` JSON，字段见上表（设备端同时接受旧版 `v=2`）。
- 控制包 `CTL`：例如 `{"c":"theme","id":0}` 确认 NOVA 01 主题，`{"c":"wx","city":"扬州","wt":"晴","t":23,"ts":1793713669}` 推送天气，`{"c":"probe"}` 探活。

设备通过 `HBEAT` 单播回伴侣的临时源端口，例如：

```json
{"hb":1,"th":2,"fw":"1.5.0","rssi":-58,"mode":1}
```

`th` 是当前主题，`mode` 为 `0` 表示配网、`1` 表示 Wi‑Fi 已连接、`2` 表示离线。桌面伴侣用临时端口做 UDP 探测 / 控制，不绑定设备端的 `8765`。

### 安全边界

- 指标与控制都是局域网明文 UDP，没有认证或加密；同一广播域内的主机可以伪造指标包或控制包。只在你信任的内网使用。
- 桌面伴侣的 HTTP IPC 只绑定 `127.0.0.1`，端口随机，每次启动生成随机 Bearer Token；不对局域网开放。
- Wi‑Fi 凭据保存在 RP2040 Flash Sector 510（`0x101FE000`）。RP2040 外挂 QSPI 没有片上加密熔丝，能通过 BOOTSEL 物理读出；只在可信环境部署设备。
- 固件天气数据通过 Open-Meteo 免 Key 拉取；可选的腾讯位置服务 Key 保存在被 `.gitignore` 忽略的 `pico/tencent_secrets.py`，构建时编入固件。它能通过 BOOTSEL 物理读出，因此只在可信环境部署，并给 Key 设置最小配额。

### 代码内常量

| 常量           | 值                                 | 位置                                                                                         |
| -------------- | ---------------------------------- | -------------------------------------------------------------------------------------------- |
| UDP 广播端口   | `8765`                             | `pc_metrics/config.py`、`pico_freertos_firmware/src/network/udp_listener.c`                  |
| 指标包上限     | `512` 字节                         | `pc_metrics/protocol.py`、`pico_freertos_firmware/include/metrics_parser.h`                  |
| 离线判定       | `5000 ms`                          | `pico_freertos_firmware/src/state/system_state.c`                                            |
| UI 渲染周期    | `20 ms`                            | `pico_freertos_firmware/src/display/ui_render.c`                                             |
| 看门狗超时     | `8000 ms`（RP2040 上限 `8388 ms`） | `pico_freertos_firmware/include/supervisor.h`、`pico_freertos_firmware/src/app/supervisor.c` |
| 天气刷新       | 30 分钟                            | `pico_freertos_firmware/src/services/weather_service.c`                                      |
| 天气失败退避   | 1/5/15/30 分钟                     | `pico_freertos_firmware/src/services/weather_service.c`                                      |
| NTP 重校间隔   | 6 小时                             | `pico_freertos_firmware/src/services/ntp_service.c`                                          |
| Wi‑Fi 重连间隔 | 1/3/10/30 秒                       | `pico_freertos_firmware/src/network/wifi_manager.c`                                          |
| 农历本地表范围 | 1901–2100                          | `pico_freertos_firmware/assets/lunar_table.bin`、`tools/build_lunar_table.py`                |

以上常量以对应源文件为准；修改 Pico 端常量后需要重新部署固件。

## 目录结构

```text
pc_partner/
├─ companion/               # Windows / Ubuntu 桌面伴侣
│  ├─ app.py                # 守护进程入口、IPC 路由、pywebview 桥接
│  ├─ browser_ui.py         # Ubuntu 浏览器界面与 IPC 代理
│  ├─ tray.py               # 托盘与在线状态
│  ├─ ipc.py                # 127.0.0.1 随机 Bearer Token HTTP IPC
│  ├─ device_link.py        # USB CDC / SoftAP / UDP 探测与控制
│  ├─ metrics_runner.py     # 可中断采集线程与自动选网
│  ├─ weather.py            # Open-Meteo 天气与设备推送
│  ├─ city_db.py            # 353 城市离线库
│  ├─ settings.py           # 设置持久化与开机自启动
│  ├─ build_installer.ps1   # PyInstaller + Inno Setup 6
│  ├─ data/                 # cities.json、字库字符集
│  └─ webui/                # index.html、styles.css、app.js
├─ desktop-sim/             # 宿主仿真桥接与 pygame 预览
├─ enclosure/               # v2 Lite 外壳、STL / STEP、打印指南
├─ images/                  # README 界面预览
├─ installer/               # pc_partner.iss
├─ pc_metrics/              # 主机采集与 UDP 广播
│  ├─ config.py             # 网卡、端口、采样间隔
│  ├─ collectors.py         # CPU / GPU / 内存 / 网卡速率采集
│  ├─ broadcaster.py        # 子网广播地址计算与 UDP 发送
│  ├─ protocol.py           # v3 JSON 指标包编解码与校验
│  ├─ labels.py             # 身份标签探测与环境变量覆盖
│  └─ host.py               # 主程序入口
├─ pico/                    # 本地密钥配置说明（*_secrets.py 不纳入版本库）
│  └─ README.md
├─ pico_freertos_firmware/  # Pico W C + FreeRTOS 固件
│  ├─ assets/               # 字模、农历表、根证书
│  ├─ include/              # 对外契约头文件
│  ├─ src/                  # app / display / logic / network / platform / provision / services / state
│  ├─ tests/                # 21 个宿主测试
│  └─ images/               # 固件 README 渲染图
├─ tests/                   # Python unittest（242 项）
├─ tools/                   # 启动脚本、字库 / 农历 / 城市库生成、UDP 联调
├─ sim-showcase.html        # 宿主仿真环境报告
├─ requirements-host.txt
├─ requirements-build.txt
├─ .gitignore
├─ .clang-format
├─ .clang-format-ignore
└─ README.md
```

## 开发、测试与仿真

### 宿主测试

```powershell
python -m unittest discover -s tests -v
python -m pyflakes pc_metrics companion tools tests
python -m compileall -q pc_metrics companion tools tests
node --check companion/webui/app.js
```

当前结果：242 项 Python 测试全部通过，`pyflakes`、`compileall`、`node --check` 通过。

### 固件宿主测试

```bash
cd pico_freertos_firmware/tests
cmake -S . -B build
cmake --build build -j
ctest --test-dir build --output-on-failure
```

当前 WSL 环境 21/21 通过。测试读取 `../../assets/` 下的字模和农历表，构建目录建议放在 `pico_freertos_firmware/tests/` 内。

### 宿主仿真

```powershell
pwsh -NoProfile -File desktop-sim/build_sim.ps1
python desktop-sim/pico_sim.py
```

或双击 `desktop-sim/start_sim.bat`。仿真器用固件原始 C 源码编译渲染桥接，不需要 Pico；`T` 回到 NOVA 01、`F` 暂停 / 恢复指标、`1` 直选 NOVA 01、`Esc` 退出。`sim-showcase.html` 是离线可看的仿真报告。

### 重新生成资源

```bash
python -m pip install -r requirements-build.txt
python tools/build_font.py --font <CJK 字体路径> --ascii-font <ASCII 字体路径>
python tools/build_lunar_table.py
```

字模生成到 `pico_freertos_firmware/assets/font_cn.bin`，农历表生成到 `pico_freertos_firmware/assets/lunar_table.bin`。两者都是生成资产，不要手工修改；农历表生成需要能访问 HKO 数据。

## 验证状态

以下为 2026-11-29 核对的本仓库验证状态：

| 项目               | 结果                                                                                                                                                                                                                                                                |
| ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Python 宿主测试    | 251/251 通过（`python -m unittest discover -s tests`）                                                                                                                                                                                                              |
| Python 静态检查    | `pyflakes`、`compileall` 通过                                                                                                                                                                                                                                       |
| 前端语法           | `node --check companion/webui/app.js` 通过                                                                                                                                                                                                                          |
| C 固件宿主测试     | WSL 21/21 通过                                                                                                                                                                                                                                                      |
| 无界面守护进程内存 | 私有约 25.9 MB、RSS 约 43.3 MB（不超过 45 MB）                                                                                                                                                                                                                      |
| ARM Release 构建   | `arm-none-eabi-gcc 12.2.1`，`.uf2` 2,094,080 字节                                                                                                                                                                                                                   |
| 实机链路           | Windows + Pico W `COM4`（`v1.5.0`）+ ST7735S（RTSP 相机实拍）：BOOTSEL 烧录、多 IP 物理网卡 + 代理 TUN 自动选网、USB CDC `@PRV` 查询、UDP 零配置探活、NOVA 01 双页实时渲染、时钟模式 + Open-Meteo 天气推送（「扬州」）、停发超过 5 秒后新起点 `seq=0` 恢复仪表盘 |
| 待补验证           | Inno Setup 6 安装包 `.exe` 实包构建、物理设备 SoftAP 网页配网全点击流、24 小时连续运行 / 看门狗超时复位长时间压测                                                                                                                                                   |

## 已知限制

- **没有硬件 RTC**：RP2040 没有片内 RTC，断网时无法得到真实时间；未完成 NTP 校时前，时间显示 `--:--` 或 `--:--:--`。这不是固件缺陷。
- **只支持 2.4 GHz**：Pico W 的无线模块只支持 2.4 GHz；主机与 Pico 必须在同一可广播子网，访客 Wi‑Fi、客户端隔离和跨 VLAN 会阻断 UDP 广播。
- **凭据没有硬件加密**：Wi‑Fi 凭据保存在 Sector 510，RP2040 外挂 QSPI 没有片上加密熔丝，可通过 BOOTSEL 物理读出；只在可信环境部署。
- **GPU 只支持 NVIDIA**：采集器通过一次 `nvidia-smi -i 0 --query-gpu=utilization.gpu,memory.used,memory.total` 同时读取利用率与显存，查询超时 2.5 秒、每 3 秒刷新一次，单次失败沿用最近 20 秒内的成功值。独显处于运行时挂起时 `utilization.gpu` 返回 `[N/A]`（实测 i5-5200U + 470 驱动为 10 ms 返回），但 `memory.used` / `memory.total` 仍可读，此时协议里 `gpu` 为 `null`、显存两项照常下发，GPU 卡片改标 `GPU VRAM`，弧与进度条画显存占用比例，状态行显示「已用/总量」（如 `1090/2004M`）；有程序唤醒独显后自动回到利用率显示。只有 `nvidia-smi` 缺失、驱动未加载或连续三次超时，卡片才显示 `--` / 待机，CPU / RAM / ETH 不受影响。
- **HKO 在线复核的证书问题**：农历优先使用随固件部署的 1901–2100 年 HKO 本地逐日表，离线可用；早期在线复核曾遇到中间 CA 被撤销，失败会自动降级本地表并打印 `HKO err`，显示仍以本地表为准。
- **DNS 没有代码级超时**：天气、农历和 NTP 的连接与读写有超时，但 `getaddrinfo` 本身没有代码级超时。极端情况下后台任务可能长时间不返回；绘屏和指标主循环不受影响。NTP 的 DNS 若挂起超过 8000 ms，看门狗会复位设备并按正常启动流程重试。
- **明文广播**：指标和控制包是局域网明文 UDP，没有认证或加密；只用于可信内网。
- **天气数据免 Key**：固件通过腾讯位置服务（可选 Key，未配置回退 api.ip.sb / ipinfo.io）定位 + Open-Meteo 自主拉取天气；但仍需联网并等待 NTP 校时以校验证书链。IP 定位精度受运营商出口限制，通常到区县，无法保证街道级。拉取失败时 USB `info` 的 `wx_err` 会给出 `dns`／`tcp`／`tls`／`http`／`json`／`geo` 阶段码，串口同时打印完整错误。
- **长时间稳定性待补测**：24 小时连续运行、看门狗超时复位长时间压测仍需在真实设备上确认。

## 许可证

仓库当前未附带 `LICENSE` 或 `COPYING` 文件，许可证类型与版权声明需由项目维护者补充。

## 参考资料

- [Open-Meteo 天气 API](https://open-meteo.com/)
- [香港天文台开放数据](https://www.hko.gov.hk/sc/abouthko/opendata_intro.htm)
