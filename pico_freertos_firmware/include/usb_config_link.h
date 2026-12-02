/**
 * @file usb_config_link.h
 * @brief USB CDC 非阻塞 JSON Line 配网通道：协议分发与设备端轮询任务。
 */

#ifndef PICO_FREERTOS_FIRMWARE_INCLUDE_USB_CONFIG_LINK_H_
#define PICO_FREERTOS_FIRMWARE_INCLUDE_USB_CONFIG_LINK_H_

#include <stdbool.h>
#include <stddef.h>

/** @brief USB 配网指令回调表，便于纯逻辑单元测试注入桩函数。 */
typedef struct {
  /** @brief 生成设备信息 JSON（不含 "@PRV:" 前缀）并写入 out_json。 */
  void (*on_info)(char* out_json, size_t cap);
  /** @brief 执行周边 Wi-Fi 扫描并将 scan_res JSON 写入 out_json。 */
  void (*on_scan)(char* out_json, size_t cap);
  /** @brief 提交 Wi-Fi 凭据触发试连（USB 通道免 OTP）；返回是否受理。 */
  bool (*on_set_wifi)(const char* ssid, const char* psk);
  /** @brief 执行恢复出厂设置（仅 USB 通道允许）；返回是否成功。 */
  bool (*on_factory_reset)(void);
  /** @brief 请求重启进入 ROM BOOTSEL（UF2 烧录）模式；返回是否受理。
   *  设备封在外壳内时，这是唯一无需拆机、无需按 BOOTSEL 键的刷机入口。 */
  bool (*on_reboot_bootsel)(void);
  /** @brief 请求立刻重试一次自主天气拉取；返回是否受理。 */
  bool (*on_weather_refresh)(void);
} UsbConfigCallbacks;

/**
 * @brief 解析单行 USB CDC 文本并分发配网指令，输出带 "@PRV:" 前缀应答。
 *
 * 非 JSON 噪声、非对象、缺少字符串字段 "prv"、含内嵌 NUL 或尾随非空白
 * 字节的输入均被忽略（返回 false），以免误拦截普通串口调试输出。
 *
 * @param line     输入行起始指针（按 len 截断，不要求 NUL 结尾）。
 * @param len      输入行字节数。
 * @param cb       指令回调表指针。
 * @param out_resp 带 "@PRV:" 前缀的应答输出缓冲区（不含末尾换行）。
 * @param resp_cap 输出缓冲区容量（字节，至少 16）。
 * @return true 表示已处理并写入完整应答；false 表示忽略或缓冲不足。
 */
bool usb_config_link_process_line(const char* line, size_t len,
                                  const UsbConfigCallbacks* cb, char* out_resp,
                                  size_t resp_cap);

/**
 * @brief 启动 USB CDC 配网轮询任务（固定在 Core 0，幂等）。
 *
 * @return true 表示任务已创建或已在运行；宿主机桩或创建失败返回 false。
 */
bool usb_config_link_start(void);

#endif /* PICO_FREERTOS_FIRMWARE_INCLUDE_USB_CONFIG_LINK_H_ */
