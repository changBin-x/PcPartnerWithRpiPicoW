# Pico W 固件（FreeRTOS / C）

本目录是整机固件的主实现，目标硬件为 Pico W（RP2040）。当前固件版本 `1.5.0`，基于 pico-sdk ≥2.3.1 与 FreeRTOS SMP 双核：Core 0 负责网络、配网与监督，Core 1 独占刷屏。它替代了已归档到 `archive/micropython` 分支的 MicroPython 版本；只读资源（字模、农历表、根证书）位于本目录 `assets/`，两端共用同一套 UDP 协议，界面在 128×160 分辨率上逐像素对齐。

固件当前具备以下能力：

- **NOVA 01 单主题**：纯黑底、深炭圆角卡片与霓虹青紫强调色；短按 `GP15` 刷新主题状态，约 5 秒去抖后写入 Flash（Sector 511）。
- **双通道天气**：桌面伴侣经 UDP 推送 Open-Meteo 实况（免 Key），或由固件通过腾讯位置服务（可选 Key；未配置回退 api.ip.sb / ipinfo.io）定位 + Open-Meteo 免 Key 自主拉取。
- **免重烧配网**：通过 USB CDC `@PRV` 通道或 SoftAP 热点写入 Wi-Fi 凭据，保存在 Flash Sector 510（`0x101FE000`）。

## 当前界面

![仪表盘与时钟页：左侧为 CPU/GPU/RAM 仪表盘，右侧为时间、日期、星期与干支农历时钟页](images/ui-overview.png)

上图为宿主渲染结果，不是实机照片：真实 UDP 报文字节经「解析 → 状态机 → 渲染」得到左侧仪表盘；再把时间推进到指标超时 5 秒之后，得到右侧时钟页。渲染走与固件相同的内存后端，原始帧缓冲为 128×160、RGB565，这里按 4 倍最近邻放大后拼接。实机运行同一份渲染代码，接线与 SPI 正常时，屏幕内容应与上图一致。

仪表盘读数为 CPU 43%、GPU 0%、RAM 61%；时钟页时间为 2026-11-06 12:34:56，农历丙午年十月初七，天气晴 23°C。双页与配网页的渲染由 `tests/ui_render` 与 `tests/pipeline_e2e` 覆盖。

## 状态一览

| 项目 | 现状 |
| --- | --- |
| 固件版本 | `1.5.0`，Pico W（RP2040）+ FreeRTOS SMP 双核 |
| 界面主题 | NOVA 01（编号 `0`，固件内唯一主题） |
| 天气 | 桌面伴侣推送 Open-Meteo + 固件通过腾讯位置服务（可选 Key，回退 api.ip.sb / ipinfo.io）定位 + Open-Meteo 免 Key 自主拉取，双通道 |
| 配网 | USB CDC `@PRV` 与 SoftAP 门户，凭据写入 Sector 510（`0x101FE000`） |
| 宿主测试 | 21/21 通过（WSL + CMake + CTest，约 0.5–0.7 s） |
| 实机核验 | 已完成交叉编译、BOOTSEL 烧录与主要链路实测；24 小时压测与 SoftAP 网页实点待验收 |
| 资源 | Flash `text` 约 1026 KB，RAM `bss` 约 197 KB，`.uf2` 2,094,080 字节 |

## 界面与状态机

- 收到 UDP 指标：显示仪表盘，CPU/GPU/RAM 卡片与 ETH RX/TX 刷新。
- 连续 5 秒没有新指标：切到时钟页，PC 图标隐藏。
- 时钟页收到新指标：立即切回仪表盘。
- 仪表盘每 20 ms 取一次快照，只重绘脏区；RAM 超过 90% 时进度条转红。
- 时钟页在 NTP 未同步时显示「时间同步中」，天气未就绪时显示占位。
- 短按 `GP15`：保持 NOVA 01 并持久化到 Flash 的主题扇区。
- 长按 `GP15` 3 秒：进入 SoftAP 配网模式，屏幕显示热点名与 6 位配对码。

## 双核分工与交互链路

Pico W 的无线模块是 CYW43439。pico-sdk 提供了开箱即用的 `pico_cyw43_arch_lwip_sys_freertos`，CYW43439 驱动、lwIP 与 FreeRTOS 的同步原语已经接好；RT-Thread 的 RP2040 支持缺少这套无线驱动，移植它等于先写一遍厂商驱动再谈业务，风险与工期都不可接受。因此选 pico-sdk + FreeRTOS **SMP 双核**。

### Core 0：网络、配网与监督

- **Wi-Fi 状态机（`wifi_manager`）**：启动时优先读取 Sector 510 的持久化凭据，未命中则使用构建期默认值，二者皆空时进入配网；配网试连失败会回滚到原凭据；掉线按 1、3、10、30 秒退避重连。
- **SoftAP 配网门户（`softap_portal` + `dhcpserver`）**：长按触发后广播「桌面伴侣-XXXX」热点，网页端凭 6 位配对码提交 Wi-Fi 凭据，连续输错 5 次即锁定退出。
- **USB CDC 配网通道（`usb_config_link`）**：按行收发 JSON，应答统一带 `@PRV:` 前缀，支持 `info`、`scan`、`set_wifi`、`factory_reset`。
- **UDP 8765 双通道监听（`udp_listener`）**：两段式分流，指标包交给 `metrics_parser`，SoftAP 配网包交给门户，CTL 控制包（`theme`／`wx`／`probe`）交给 `udp_control`。
- **心跳回传（`heartbeat`）**：从合法 CTL 报文的源地址学习上位机，每 10 秒单播一条 HBEAT；收到 `probe` 立即回传，实现零配置探活。
- **时间与服务**：`ntp_service` 对时并推进软时钟，`weather_service` 先向腾讯位置服务（未配置 Key 时回退 api.ip.sb / ipinfo.io）定位、再走 TLS 从 Open-Meteo 拉取天气（免 Key），`lunar_service` 以随固件打包的 HKO 表复核农历。
- **监督（`supervisor`）**：每秒检查 Wi-Fi、UDP、NTP、天气、UI 与双核心跳共 7 个槽位，全部健康才喂狗，硬件看门狗超时 8000 ms。

### Core 1：渲染与按键

- ST7735S 以 10 MHz 阻塞切片刷屏：每片 16 行、双缓冲共 8 KB，按脏矩形增量重绘，单帧最多 8 块。
- 20 ms 节拍内完成「取快照 → 计算脏区 → 绘制 → 刷屏」，并顺带采样 `GP15`；消抖逻辑在 `button_filter` 中，短按切主题、3 秒长按请求配网。

### 跨核同步

两个核通过 `system_state` 内的 FreeRTOS 互斥量安全同步共享快照。渲染任务每帧把快照快速拷贝为私有副本后再绘制，绘制全程不持锁，界面不会被网络抖动卡住。

## 硬件接线

| 屏幕信号 | Pico W 引脚 |
| --- | --- |
| SCL / SCK | GP18 |
| SDA / MOSI | GP19 |
| CS | GP17 |
| DC | GP21 |
| RST | GP20 |

| 功能信号 | Pico W 引脚 | 说明 |
| --- | --- | --- |
| 主题按键 | GP15 | 内置上拉，按下接地；短按保持 NOVA 01 并写入 Flash，长按 3 秒进入配网 |

这套屏幕引脚与归档的 `pico/st7735.py` 驱动一致。初始化命令序列（B1/B2/B3/B4/C0–C5/E0/E1、INVOFF、MADCTL 0x08、COLMOD 0x05、DISPON）逐个字节对齐；屏幕模块需物理倒装 180 度安装，固件不再做 180 度旋转补偿。针对杜邦线手工跳线的物理特性，固件 SPI 时钟选为 10 MHz（大幅降低高频反射与振铃），传输改用同步阻塞式切片轮询，并在每个命令周期与切片数据传输前后强制独立翻转片选 CS 电平，显式复位 ST7735S 内部字节解包状态机，消除异步 DMA 导致的数据相位偏移和彩色横纹花屏。

屏幕为 128×160、RGB565、竖屏，显示偏移为 0（`colstart=rowstart=0`）；SPI0 使用极性 0、相位 0、MSB first。

## 环境要求

| 项目 | 要求 |
| --- | --- |
| 交叉编译器 | `arm-none-eabi-gcc` 12.2.1 及以上（Linux 发行版包通常为 13.2；实测 12.2.1 可完成 Release 构建） |
| pico-sdk | 2.3.1 及以上 |
| FreeRTOS-Kernel | 含 `portable/ThirdParty/GCC/RP2040` 的版本 |
| Python | 3.8 及以上，仅构建脚本使用，无第三方依赖 |
| picotool | 可选；缺失时自动回退到本仓库的 `../tools/elf2uf2.py` |
| 构建工具 | CMake ≥3.16、Ninja 或 Make；Windows 另需宿主机 MinGW-w64 工具链 |

工具链路径通过环境变量传入，默认值见 `build.sh`：

```bash
export PICO_SDK_PATH="$HOME/pico-toolchain/pico-sdk"
export FREERTOS_KERNEL_PATH="$HOME/pico-toolchain/FreeRTOS-Kernel"
```

> **务必初始化 SDK 子模块**。`pico-sdk` 的 `lib/cyw43-driver` 若是空目录，CMake 会报「找不到 cyw43 相关 target」，且错误信息不会点明是子模块没拉。
>
> ```bash
> cd "$PICO_SDK_PATH" && git submodule update --init lib/cyw43-driver lib/lwip lib/mbedtls
> ```

### 环境自检：本机是否满足构建条件

在 `pico_freertos_firmware/` 下执行以下命令，逐项核对。**阻塞项**缺失会让 `build.sh` 直接失败；**可回退项**缺失不影响出包。

```bash
# 阻塞项 1：交叉编译器，需 ≥ 12.2.1
arm-none-eabi-gcc --version | head -1

# 阻塞项 2：CMake，需 ≥ 3.16
cmake --version | head -1

# 阻塞项 3：构建工具，Ninja 或 Make 至少有一个
command -v ninja || command -v make

# 阻塞项 4：Python，需 ≥ 3.8
python3 --version

# 阻塞项 5：pico-sdk，需 ≥ 2.3.1，且三个子模块非空
if [ -d "${PICO_SDK_PATH:-}" ]; then
  echo "PICO_SDK_PATH=$PICO_SDK_PATH"
  git -C "$PICO_SDK_PATH" describe --tags --always
  for m in lib/cyw43-driver lib/lwip lib/mbedtls; do
    [ -n "$(ls -A "$PICO_SDK_PATH/$m" 2>/dev/null)" ] \
      && echo "$m: OK" || echo "$m: 空目录，需初始化子模块"
  done
else
  echo "pico-sdk: 未找到，请设置 PICO_SDK_PATH"
fi

# 阻塞项 6：FreeRTOS-Kernel 的 RP2040 port
if [ -d "${FREERTOS_KERNEL_PATH:-}" ]; then
  test -f "$FREERTOS_KERNEL_PATH/portable/ThirdParty/GCC/RP2040/FreeRTOS_Kernel_import.cmake" \
    && echo "RP2040 port: OK" || echo "RP2040 port: 缺失"
else
  echo "FreeRTOS-Kernel: 未找到，请设置 FREERTOS_KERNEL_PATH"
fi

# 可回退项：picotool，缺失时 build.sh 用 tools/elf2uf2.py 转换 UF2
command -v picotool || echo "picotool 缺失：可回退，不阻塞"
```

以 Ubuntu 24.04 为例，全部满足时编译器显示 13.2.x、CMake 显示 3.28 或更高、构建工具显示 Ninja 或 Make 的路径、Python 显示 3.12 或更高、SDK 显示 `2.3.1` 且三个子模块为 `OK`、RP2040 port 为 `OK`。阻塞项任一不满足时先按下一节补齐，再运行 `./build.sh`。

### 依赖安装与补齐

以下以 Ubuntu / WSL（Debian 系）为例。

**1. 安装系统工具**

```bash
sudo apt update
sudo apt install -y build-essential cmake ninja-build git python3 gcc-arm-none-eabi
```

该组包在 Ubuntu 24.04 上的候选版本为 `gcc-arm-none-eabi` 13.2、CMake 3.28.3、Ninja 1.11.1、Python 3.12.3，满足上节全部版本要求。若发行版提供的 `gcc-arm-none-eabi` 低于 12.2.1（例如旧版 Ubuntu），从 [Arm 官网 GNU Arm 工具链下载页](https://developer.arm.com/downloads/-/gnu-rm) 获取 12.2.1 或更高版本的 x86_64 Linux 压缩包，解压并加入 `PATH`：

```bash
ARCHIVE=/path/to/downloaded/arm-gnu-toolchain.tar.xz   # 改成实际下载路径
mkdir -p "$HOME/pico-toolchain/arm-gnu-toolchain"
tar -xf "$ARCHIVE" -C "$HOME/pico-toolchain/arm-gnu-toolchain" --strip-components=1
export PATH="$HOME/pico-toolchain/arm-gnu-toolchain/bin:$PATH"
arm-none-eabi-gcc --version | head -1
```

**2. 拉取 SDK 与内核**

`build.sh` 默认从 `$HOME/pico-toolchain/` 读取工具链。拉取时把 pico-sdk 固定到 2.3.1，并用 `--recurse-submodules` 一次性带入 cyw43、lwIP、mbedTLS：

```bash
mkdir -p "$HOME/pico-toolchain"
git clone -b 2.3.1 --recurse-submodules \
  https://github.com/raspberrypi/pico-sdk.git "$HOME/pico-toolchain/pico-sdk"
git clone https://github.com/FreeRTOS/FreeRTOS-Kernel.git \
  "$HOME/pico-toolchain/FreeRTOS-Kernel"
```

若 clone 时遗漏了 `--recurse-submodules`，按上文「环境要求」中的命令补齐三个子模块。FreeRTOS-Kernel 只需包含 RP2040 port（自检已覆盖），但应在团队内固定到同一个 commit 以保证可复现：

```bash
git -C "$HOME/pico-toolchain/FreeRTOS-Kernel" rev-parse HEAD
```

**3. 导出路径**

```bash
export PICO_SDK_PATH="$HOME/pico-toolchain/pico-sdk"
export FREERTOS_KERNEL_PATH="$HOME/pico-toolchain/FreeRTOS-Kernel"
```

要长期生效，把这两行追加到 `~/.bashrc` 或 `~/.zshrc`。重新执行上一节自检，确认阻塞项全部为 OK 后，回到 `pico_freertos_firmware/` 运行 `./build.sh`。

## 配网与密钥

### 默认路径：免重烧配网

日常使用不需要修改源码，也不需要重新编译：桌面伴侣通过 USB CDC 或 SoftAP 下发的凭据，会整页写入 Sector 510，重启后优先加载。

- **USB CDC**：设备以 USB 串口枚举，桌面伴侣发送 `{"prv":"info"}` 之类的单行 JSON，设备以 `@PRV:` 开头的单行 JSON 应答。
- **SoftAP**：长按 `GP15` 3 秒进入热点配网，网页端用 6 位配对码校验身份；试连失败会回滚旧凭据，不会把设备锁在离线状态。
- **天气**：固件优先用腾讯位置服务（在 `pico/tencent_secrets.py` 配置 Key）定位到区县并显示中文城市名；未配置或定位失败时回退 api.ip.sb / ipinfo.io 免 Key 定位。免 Key 源只返回英文城市名，此时固件用坐标查询随 Flash 打包的离线城市表（`assets/city_table.bin`，353 个地级市，由 `tools/gen_city_table.py` 生成）得到中文名，因此屏幕不会再出现英文城市。天气本身始终由 Open-Meteo 提供，不需要天气 Key；桌面伴侣也可用 Open-Meteo 取数后以 `wx` 控制包推送。

> RP2040 外挂的 QSPI Flash 没有片上加密熔丝，Sector 510 可通过 BOOTSEL 物理读出。请仅在可信环境中部署设备，不要把设备连同敏感网络凭据交给不可信的人。

### 可选路径：构建期默认值

若你从源码交叉编译，并希望把默认 Wi-Fi 凭据或腾讯位置服务 Key 直接打进固件，在本仓库的 `pico/` 目录按格式创建：

```python
# pico/wifi_secrets.py
SSID = "你的 2.4 GHz 热点"
PASSWORD = "口令"

# pico/tencent_secrets.py（可选；不配则回退免 Key 定位）
TENCENT_MAP_KEY = "腾讯位置服务 WebService Key"
```

`build.sh` 会在配置前调用 `../tools/sync_secrets.py`，把 Wi-Fi 凭据转换成被 `.gitignore` 忽略的 `include/firmware_secrets.h`。你也可以在 `pico_freertos_firmware/` 下单独执行：

```bash
python3 ../tools/sync_secrets.py
```

未配置时的降级行为：SSID 为空 → 设备进入 SoftAP 配网模式，其余任务照常运行。腾讯 Key 为空或腾讯定位失败 → 回退 api.ip.sb / ipinfo.io 免 Key 定位；两者都失败则用默认北京坐标，`wx_err` 报 `geo`。天气数据始终由 Open-Meteo 提供，不需要天气 Key。

> 不要打开、回显、截图或提交 `firmware_secrets.h` 与 `pico/*_secrets.py`。排查配置问题时，只确认文件是否存在、字段是否有效。

## 构建与烧录

### Linux / WSL

```bash
cd pico_freertos_firmware
./build.sh
```

`build.sh` 依次完成：同步密钥 → CMake 配置（Release、`PICO_BOARD=pico_w`）→ 编译 → 生成 `.uf2` → 打印体积。产物：

- `build/pico_status_screen.uf2`：直接拖进 BOOTSEL 模式下的 `RPI-RP2` 磁盘。
- `build/pico_status_screen.elf`、`.bin`、`.map`：调试与体积分析用。

按住 BOOTSEL 上电即可进入 `RPI-RP2` 磁盘，随后把 `.uf2` 拖进去。**注意**：C 固件会覆盖 MicroPython 解释器；想回到 MicroPython，请使用 `archive/micropython` 分支与 `micropython-final` 标签中的归档说明重新烧录。

### 封闭外壳内升级（无需 BOOTSEL 按键）

设备装进 3D 打印外壳后按键与 BOOTSEL 都被包在里面。pico-sdk 2.3.1 的
`pico_stdio_usb` **不提供** 1200 bps touch 复位，也不提供 vendor reset 接口，
所以 `picotool reboot -u` 对运行中的应用无效；本版本固件因此内置了一条
USB 指令，用软件把自己送进 ROM 的 UF2 模式：

```text
{"prv":"bootsel"}   →  {"prv":"ack","cmd":"bootsel","status":"rebooting"}
```

升级流程（`tools/flash_pico.py` 已把三步串起来）：

```bash
cd pico_freertos_firmware && ./build.sh
python ../tools/verify_device.py         # 升级前自检：工具链 / 串口 / GPU / 证书链
python ../tools/flash_pico.py            # 自动找串口 → bootsel → 拷 UF2 → 回读版本
python ../tools/flash_pico.py --info     # 只看状态（含天气失败原因）
python ../tools/flash_pico.py --wx       # 触发一次天气立即重试
python ../tools/flash_pico.py --wx --log 80  # 触发重试并抓串口原文（含失败阶段）
```

脚本按 Raspberry Pi 的 USB VID（`0x2E8A`）自动识别串口，按 `INFO_UF2.TXT`
识别 `RPI-RP2` 磁盘，因此 Windows / Linux / macOS 都能用（需要 `pyserial`，
已列在 `requirements-host.txt`）。

固件版本号仍是 `1.5.0`，新能力用 `info.cmdset` 标识（本版为 `2`）。`cmdset`
缺失或小于 2 表示设备还跑着旧固件——`flash_pico.py` 与 `verify_device.py`
都据此判断，不必靠版本号猜。

> **首次升级是唯一例外**：`bootsel` 指令本身要靠新固件才能生效。外壳后盖只有
> 2 颗 `M2.5 × 8 mm` 自攻丝；拧下后盖后把 Pico 沿底轨滑出一段（屏幕与按键的
> 杜邦线不用拔），按住 BOOTSEL 插 USB 烧录一次即可。此后所有升级都只需要一根
> USB 线。若希望以后连开盖都免了，可在后盖 BOOTSEL 位置钻一个 `Φ2 mm` 通孔，
> 用回形针顶住上电。

### USB CDC 指令一览

| 指令 | 应答 | 用途 |
| --- | --- | --- |
| `{"prv":"info"}` | `{"prv":"info","fw","cmdset","mac","wifi","th","rssi","time","wx","wx_stale","wx_err"}` | 版本、能力位、联网、时间与天气状态 |
| `{"prv":"scan"}` | `{"prv":"scan_res","aps":[...]}` | 扫描 2.4 GHz 热点 |
| `{"prv":"set_wifi","ssid","psk"}` | `{"prv":"ack","cmd":"set_wifi","status":"connecting"}` | 写入凭据并试连 |
| `{"prv":"factory_reset"}` | `{"prv":"ack","cmd":"factory_reset","status":"ok"}` | 擦除凭据并回到配网 |
| `{"prv":"bootsel"}` | `{"prv":"ack","cmd":"bootsel","status":"rebooting"}` | 重启进 UF2 烧录模式 |
| `{"prv":"wx"}` | `{"prv":"ack","cmd":"wx","status":"refreshing"}` | 跳过退避，立即重拉天气 |

`wx_err` 是自主拉取失败阶段的短码：`none`／`init`／`dns`／`tcp`／`tls`／
`http`／`json`／`geo`。`init` 表示 TLS 上下文还没建起来（证书解析、DRBG
或内存），此时设备只会在串口打印「天气 TLS 初始化失败，剩余堆 … 字节」；
`geo` 表示天气本身已拉取成功，但 IP 定位失败、设备仍在用默认北京坐标。
天气长时间显示「正在联网同步...」时，先读这一项，再对照串口里
`天气XXX失败：...` 的完整错误，就能区分是初始化、DNS、TCP、证书链、
JSON 解析还是定位。

腾讯定位失败时会打印 `腾讯位置服务定位失败（阶段 X，err=Y）`，其中
`阶段` 对应 `dns/tcp/tls/http/json`，`err` 是 mbedTLS 原始错误码；
若阶段为 `json`，紧跟的 `腾讯定位响应解析失败（status=N）` 会给出腾讯
业务状态码：`121` 是当日调用量超限、`111` 是签名校验失败、`311` 是 Key
非法。这三种错误重试无意义，固件会在本次运行内暂停腾讯定位并改用离线
城市表，重启后才重新尝试——配额恢复（次日）后自然恢复。

怀疑证书链时，先在主机上跑同一份信任锚的握手，不必烧录：

```bash
python ../tools/check_weather_tls.py
```

它会分别用 `assets/weather_root_ca.pem` 和系统证书库连接
`api.open-meteo.com`、`api.ip.sb`、`ipinfo.io` 与 `apis.map.qq.com`：固件包失败、系统库通过，
就说明是信任锚不足（把对端链的根证书补进 PEM 即可）；两边都失败则是本机
网络问题。注意主机可能走代理，设备的实际可达性以现场串口日志为准。

### Windows + Ninja 构建要点

在 Windows 上交叉编译同样可行，前提是把以下工具都加入 `PATH`：

- `arm-none-eabi-gcc`（实测 12.2.1）
- CMake 与 Ninja
- 宿主机 MinGW-w64 工具链（编译 `pioasm` 等宿主机小程序）

在 Git Bash 中执行：

```bash
export PICO_SDK_PATH="/c/pico-toolchain/pico-sdk"
export FREERTOS_KERNEL_PATH="/c/pico-toolchain/FreeRTOS-Kernel"
cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release -DPICO_BOARD=pico_w
cmake --build build --parallel
```

若你误用了 Qt 自带的 `mingw810_64` 来编译 `pioasmBuild`，可能遇到 `0xC0000142`（DLL 初始化失败）。此时先只编译该目标，并给它加静态链接：

```bash
LDFLAGS='-static' cmake --build build --target pioasmBuild
unset LDFLAGS
cmake --build build --parallel
```

如果全量编译结束却没有生成 `.uf2`（通常是 `picotool` 缺失），用仓库自带脚本兜底转换：

```bash
python ../tools/elf2uf2.py build/pico_status_screen.elf build/pico_status_screen.uf2
```

## 串口日志

`stdio` 走 USB CDC。Windows 下可用 PuTTY、`pwsh` 的串口读取或任意串口工具连接 `COM4`（以设备管理器显示为准）；Linux 下用 `minicom -D /dev/ttyACM0 -b 115200`。启动顺序与关键日志：

```text
复位原因：非看门狗（上电或外部复位）。阶段标记 = 0。
Wi-Fi 已初始化，准备连接 SSID：***
Wi-Fi 已连接：***
UDP 指标监听已启动：0.0.0.0:8765
时间已同步：...（东八区）
监督任务已启动：看门狗 8000 毫秒，检查周期 1000 毫秒。
网络子系统启动：Wi-Fi 已创建，UDP 已创建，NTP 已创建，天气已创建。
[诊断] 堆剩余 41232 字节 / 历史最低 39880 字节
  supervisor     状态=3 优先级=3 栈水位=402 字
  ...
```

### 看门狗与复位

监督任务每秒检查 7 个子系统（Wi-Fi、UDP、NTP、天气、UI、双核心跳）是否在签到，**全部健康才调用 `watchdog_update()`**。任何一项超过各自的超时阈值未签到，它就停止喂狗并打印（例如）：

```text
[监督] 子系统「天气服务」超过 30000 毫秒未签到，停止喂狗。
        看门狗将在 8000 毫秒后复位整机。
```

8 秒后硬件看门狗复位整机，重启后第一行会说明这次是看门狗复位，以及复位前监督任务处在哪个阶段。阶段标记写在看门狗 scratch 寄存器里，普通 RAM 内容复位后会丢失，这是唯一能跨复位传递信息的渠道。

超时阈值：UI 1000 ms、双核心跳 3000 ms、UDP 15000 ms、Wi-Fi 20000 ms、NTP／天气 30000 ms。Wi-Fi 的阈值必须大于单次连接尝试的 15 秒，NTP 与天气给得宽，是因为一次 TLS 握手加证书校验本身就可能耗时数秒。

### 诊断行

每 10 秒打印一次堆剩余、历史最低堆，以及整机任务表（状态、优先级、栈最低水位）。设备上没有调试器可用，这行日志是判断「某个任务栈给少了」的唯一依据：某个任务的栈水位长期接近 0，就说明它快溢出了。

## 任务与调度

| 任务 | 绑核 | 优先级 | 栈 | 节奏 |
| --- | --- | --- | --- | --- |
| `udp_listener` | 0 | 4 | 4 KB | 阻塞等队列，收到即解析 |
| `supervisor` | 0 | 3 | 2 KB | 1000 ms 检查签到并喂狗 |
| `vTaskUIRender` | **1** | 3 | 2 KB | 20 ms 取快照并画脏区 |
| `usb_cfg` | 0 | 2 | 4 KB | USB CDC 行到达即处理 |
| `wifi_manager` | 0 | 2 | 4 KB | 事件驱动，掉线按 1／3／10／30 秒退避 |
| `ntp_service` | 0 | 2 | 4 KB | 每秒推进软时钟，6 小时同步一次 |
| `heartbeat_core0` | 0 | 2 | 2 KB | 1000 ms 签到，30 秒打一行日志 |
| `heartbeat_core1` | **1** | 2 | 2 KB | 同上 |
| `theme commit` | 0 | 2 | 1 KB | 事件驱动，短按后约 5 秒去抖写主题扇区 |
| `weather_service` | 0 | 1 | 16 KB | 30 分钟刷新；TLS 握手吃栈 |
| `tcpip_thread` | 0 | 3 | 8 KB | lwIP 协议栈 |
| 定时器守护 | 任选 | 7 | 1 KB | FreeRTOS 软件定时器 |

任务栈合计约 50 KB，其中天气任务 16 KB（TLS 握手吃栈），Wi-Fi／UDP／NTP／USB 各 4 KB，显示 2 KB，监督 2 KB，tcpip 线程 8 KB。

与设计规格的偏差：显示任务栈由规格的 10 KB 降到 2 KB（渲染全程只用两块静态切片缓冲，栈上不放大数组）；Wi-Fi／UDP／NTP 由规格的各 4 KB 保持不变；天气任务 16 KB 与规格一致。堆从规格的 80 KB 提到 96 KB，理由是 TLS 握手还要动态申请 4~8 KB。

## 资源占用（实测）

以下数据来自 `ff0f4eb` 的 Release 构建输出：

| 项目 | 数值 |
| --- | --- |
| `text` | 1,051,056 字节（约 1026 KB） |
| `data` | 0 字节 |
| `bss` | 202,100 字节（约 197 KB，含 96 KB FreeRTOS 堆） |
| `dec` 合计 | 1,253,156 字节（`0x131f24`） |
| `.uf2` | 2,094,080 字节（4090 块，起始地址 `0x10000000`） |

RP2040 的 SRAM 共 264 KB，`bss` 占约 197 KB 后仍余约 66 KB，属于充裕的安全余量。Flash 为 2 MB，代码镜像从 `0x10000000` 起只占用约 1 MB，距离倒数第二扇区 Sector 510（`0x101FE000`，Wi-Fi 凭据区）还有约 1 MB 空白；主题数据放在紧随其后的 Sector 511。因此持久化区不会与代码镜像相撞。

字模、农历表与根证书以 `const` 数据的形式嵌在 Flash 里（`asset_store`），不占 RAM。

## 目录结构

```text
pico_freertos_firmware/
├── build.sh                     交叉编译入口（同步密钥 → CMake → uf2）
├── check_style.sh               clang-format + 80 列行宽闸门
├── CMakeLists.txt               pico-sdk + FreeRTOS SMP 工程，资源以 objcopy 嵌入
├── assets/                      字模、农历表与根证书（只读，构建时嵌入）
│   ├── font_cn.bin              中文字模
│   ├── lunar_table.bin          1901–2100 年农历表
│   ├── weather_root_ca.pem      天气 HTTPS 根证书（ISRG X1/X2、GTS R1/R4、DigiCert G2）
│   └── hko_root_ca.pem          香港天文台根证书
├── images/                      README 界面图（宿主渲染，4× 放大）
├── include/                     对外契约头文件（系统快照、主题、配网、协议）
│   ├── system_state.h           快照类型与状态机 API
│   ├── FreeRTOSConfig.h         SMP 双核、96 KB 堆、栈溢出检查
│   ├── lwipopts.h               NO_SYS=0、PBUF 池、tcpip 线程栈
│   ├── mbedtls_project_config.h 裁剪到只留 TLS 1.2 client + ECDHE
│   ├── ui_theme_id.h            NOVA 01 单主题枚举
│   ├── wifi_cred_store.h        Sector 510 凭据布局
│   ├── softap_portal.h          SoftAP 门户状态机
│   ├── usb_config_link.h        USB CDC 配网协议
│   ├── udp_control.h            theme／wx／probe 控制包解析
│   └── heartbeat.h              HBEAT 序列化与对端学习
├── linker/                      链接脚本附加段（资源段边界）
├── src/
│   ├── main.c                   启动顺序、FreeRTOS 钩子、双核心跳
│   ├── app/                     supervisor、supervisor_monitor、theme_commit_task
│   ├── assets/                  asset_store
│   ├── display/                 st7735s_driver、font_engine、ui_font、ui_gfx、
│   │                            ui_layout、ui_render、ui_theme
│   ├── logic/                   button_filter、render_window、theme_commit_policy、
│   │                            theme_config、theme_switch
│   ├── network/                 wifi_manager、udp_listener、udp_control、
│   │                            metrics_parser、heartbeat、network_start
│   ├── platform/                board_button、theme_storage、mbedtls_time_source
│   ├── provision/               wifi_cred_store、softap_portal、dhcpserver、
│   │                            usb_config_link
│   ├── services/                ntp_service、weather_service、lunar_service
│   └── state/                   system_state
└── tests/                       21 个已注册宿主测试 + cJSON + 生成数据
    ├── CMakeLists.txt           测试固件构建与 ctest 注册
    ├── cjson/                   第三方 JSON 解析器
    ├── generated/               由 Python 侧生成的协议样例
    ├── host_udp_sink.c          主机侧 UDP 收包桩
    ├── render_preview.c         预览图渲染工具
    └── test_*.c                 宿主测试源文件（其中 21 个已注册到 ctest）
```

字模、农历表与根证书放在本目录 `assets/`，构建时由 `CMakeLists.txt` 嵌入；生成脚本与主机联调脚本在仓库根的 `tools/` 下，`build.sh` 通过 `../tools/sync_secrets.py` 同步密钥。

## 测试

所有不依赖硬件外设的部分都能在宿主机编译运行。请在 WSL 或 Linux 下，从仓库根目录执行（Windows 原生 MSVC 不是受支持的宿主组合）：

```bash
cd pico_freertos_firmware/tests
cmake -S . -B build -G Ninja
cmake --build build --parallel
ctest --test-dir build --output-on-failure
```

> 测试要在 `pico_freertos_firmware/tests/` 下的构建目录里运行：字模与农历表是按 `../../assets/` 的相对路径读取的，放到 `/tmp` 会直接失败。

本机实测 21/21 通过，总耗时约 0.5 s（不同宿主与磁盘位置通常落在 0.5–0.7 s）。相比旧的 13 项记录，新增覆盖 `udp_control`、`heartbeat`、`wifi_cred_store`、`softap_portal`、`usb_config_link`，并把渲染管线扩到 NOVA 01 双页端到端验收。覆盖范围：

| 分组 | 测试 |
| --- | --- |
| 协议与状态 | `protocol_conformance`、`metrics_parser`、`system_state`、`udp_control`、`heartbeat` |
| 显示与输入 | `ui_layout`、`ui_theme`、`ui_render`、`pipeline_e2e`、`button_filter`、`theme_config`、`theme_commit_policy`、`asset_store` |
| 网络与服务 | `wifi_manager`、`ntp_service`、`weather_service`、`lunar_service`、`supervisor_monitor` |
| 配网与持久化 | `wifi_cred_store`、`softap_portal`、`usb_config_link` |

其中 `pipeline_e2e` 是端到端串联测试：把与 PC 端 `pc_metrics.protocol.encode_packet` 输出同格式的真实报文字节喂进「解析 → 状态机 → 渲染」，用内存后端出帧并以像素断言验收，覆盖 NOVA 01 仪表盘与时钟页，同时验证「指标超时 3 秒自动切到时钟页」这条业务规则。仓库里的预览图就是宿主渲染的 PPM 经 [`../tools/ppm_to_png.py`](../tools/ppm_to_png.py) 转成 PNG 后得到的。

代码风格由 clang-format（Google 风格，80 列）与行宽检查把关：

```bash
./check_style.sh
```

主机侧还能跑一次真实 UDP 收发联调（本机回环，不需要 Pico），在仓库根目录运行：

```bash
python3 tools/verify_udp_end_to_end.py
```

## 实机核验状态

已完成 Windows 主机上的 `arm-none-eabi-gcc 12.2.1` Release 交叉编译与 BOOTSEL 烧录，并在真实 Pico W（`COM4`、`FW 1.5.0`）+ ST7735S 屏幕 + RTSP 相机的组合上完成以下核验：

| 场景 | 结果 |
| --- | --- |
| 启动与版本 | 真实 Pico W 在 `COM4` 枚举，串口报告 `FW 1.5.0` |
| USB CDC 配网 | `@PRV` 请求与应答往返正常，可读取设备信息 |
| 零配置探活 | 主机未配置设备地址时，`probe` 控制包可触发心跳单播回传 |
| 主题渲染 | NOVA 01 仪表盘、时钟页与配网页逐页验收，画面与配色正确 |
| 时钟与天气 | NTP 对时成功，天气控制包推送后时钟页正确显示 |
| 断线恢复 | 指标流中断后以 `seq=0` 重新开始，状态机正常恢复仪表盘 |
| 画面核验 | 经 RTSP 相机回传屏幕画面，与宿主渲染结果一致 |

仍待验收：24 小时连续压测（观察堆水位、栈水位与看门狗复位次数）、物理 SoftAP 门户在手机浏览器上的完整实点（含 5 次错误配对码锁定）。

## 已知限制

1. **RP2040 没有 RTC**。断网时无法得到真实时间，时钟页会停在 `--:--:--` 与「时间同步中」；这不是缺陷，是硬件限制。
2. **城市定位**。配置腾讯 Key 时优先用腾讯位置服务定位到区县并显示中文城市名；未配置或失败时依次尝试 api.ip.sb / ipinfo.io。IP 定位精度受运营商出口限制，通常到区县，无法保证街道级；全部失败时回退默认北京坐标，此时 `wx_err` 报 `geo`。定位结果与实际位置不符时天气内容会显示别的城市。
3. **证书校验依赖时间**。`mbedtls_time_source_is_valid()` 为假时固件不会发起 HTTPS 请求——1970 年的时间会让所有证书判为「尚未生效」。因此天气 HTTPS 校验证书链，仍需等 NTP 时间就绪后才会开始刷新。
4. **Flash 凭据可物理读出**。Sector 510 没有硬件加密保护，请把设备部署在可信环境中。
5. **实机结论的边界**。上表的实机记录覆盖主要交互链路，但不等同于整机验收；24 小时压测与 SoftAP 网页实点完成前，不要把「长期稳定」当作既成事实。
6. **mbedTLS 裁剪必须显式开 SHA-384**。3.6 起 SHA-384 是独立模块，`MBEDTLS_SHA512_C` 不会带出 `MBEDTLS_SHA384_C`；缺它时所有 SHA-384 证书解析失败，天气会永久卡在初始化重试（实测证书包 3/5 张失败）。详见 `include/mbedtls_project_config.h` 的注释。
