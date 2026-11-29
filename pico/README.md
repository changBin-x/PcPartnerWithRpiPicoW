# pico/ 目录：本地密钥配置

本目录不再放 MicroPython 部署脚本。固件主实现是 C + FreeRTOS，源码在 [`../pico_freertos_firmware/`](../pico_freertos_firmware/README.md)；日常配网已经不需要改代码或重新烧录。

## 当前的角色

`pico/` 只承担一件事：存放构建期可选的本机密钥文件。运行期的 Wi-Fi 凭据走下面两条免重烧通道，由桌面伴侣发起：

1. **USB CDC 串口**：设备以串口枚举，桌面伴侣按行发送 JSON，设备以 `@PRV:` 开头的 JSON 应答；凭据整页写入 Flash Sector 510。
2. **SoftAP 热点**：长按 `GP15` 3 秒进入配网，手机或电脑连接设备热点后，用 6 位配对码提交 Wi-Fi 名称与口令；试连失败会自动回滚旧凭据。

天气同样可以不配置本目录：桌面伴侣用 Open-Meteo 取数后经 UDP 推送给设备，不需要任何 API Key。

## 可选的构建期默认值

如果你从源码交叉编译，并希望把默认 Wi-Fi 或高德离线天气凭据直接打进固件，可以在本目录按以下格式创建两个文件：

```python
# pico/wifi_secrets.py
SSID = "你的 2.4 GHz 热点"
PASSWORD = "口令"
```

```python
# pico/weather_secrets.py
AMAP_WEB_KEY = "高德 Web 服务 Key"
CITY_OVERRIDE_ADCODE = ""   # 可选，六位 adcode；留空则用固件内置默认城市
```

构建前，[`../tools/sync_secrets.py`](../tools/sync_secrets.py) 会把它们转换成 `pico_freertos_firmware/include/firmware_secrets.h`。`build.sh` 已自动调用该脚本；也可以手动执行：

```bash
python3 ../tools/sync_secrets.py
```

生成的头文件同样被 `.gitignore` 忽略。凭据缺失时构建仍然成功：SSID 为空则设备进入配网模式，高德 Key 为空则跳过 HTTPS 天气。

## 安全红线

- `wifi_secrets.py` 与 `weather_secrets.py` 已被 `.gitignore` 忽略，**不得提交到版本库**。
- 不要截图、粘贴到聊天、写入日志或放进诊断包；排查问题时只确认文件是否存在、字段是否有效。
- 高德 Key 会随 TLS 请求发出并保存在设备存储中，设备持有者可能提取；建议单独申请 Key 并限制配额。
- Sector 510 没有硬件加密，能通过 BOOTSEL 物理读出；只在可信环境中部署设备。
