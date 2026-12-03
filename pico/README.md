# 本地密钥配置

本目录下的 `*_secrets.py` 都被 `.gitignore` 忽略，不会进入版本库。
构建前 `tools/sync_secrets.py` 会把它们转换成
`pico_freertos_firmware/include/firmware_secrets.h`（同样被忽略）。

## wifi_secrets.py

```python
SSID = "你的 2.4 GHz 热点"
PASSWORD = "口令"
```

## tencent_secrets.py（可选）

腾讯位置服务 WebService Key，用于把公网 IP 定位到区县并显示中文城市名。
不配置时固件回退 api.ip.sb / ipinfo.io 免 Key 定位；这两个源只返回英文
城市名，固件会保留已有中文名或显示「本地」，不会把英文刷到屏幕上。

```python
TENCENT_MAP_KEY = "你的 Key"
```

申请：打开 https://lbs.qq.com/ ，控制台 → 应用管理 → 创建应用 → 添加 Key，
启用 **WebServiceAPI**。不要开启签名校验，不要设置 IP 白名单（设备公网 IP
会变化，白名单会拒绝请求）。

## 安全

这些文件包含凭据，不要提交、粘贴、截图或分享。固件里的 Key 与 Wi-Fi 凭据
一样可以通过 BOOTSEL 物理读出，只在可信环境部署，并给 Key 设置最小配额。
