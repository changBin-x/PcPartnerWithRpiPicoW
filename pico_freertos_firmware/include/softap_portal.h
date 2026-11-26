/**
 * @file softap_portal.h
 * @brief SoftAP 配网门户状态机：6 位配对码校验、5 次锁定、扫描与试连触发。
 */

#ifndef PICO_FREERTOS_FIRMWARE_INCLUDE_SOFTAP_PORTAL_H_
#define PICO_FREERTOS_FIRMWARE_INCLUDE_SOFTAP_PORTAL_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/** @brief 触发配网锁定的连续错误配对码次数上限。 */
enum { kSoftapMaxWrongOtpAttempts = 5u };

/** @brief 配网门户解析 JSON 指令后需要上层执行的动作类型。 */
typedef enum {
  kSoftapActionNone = 0, /**< 仅回复应答，无需执行额外设备动作 */
  kSoftapActionScan,     /**< 执行周边 Wi-Fi 热点扫描并回传结果 */
  kSoftapActionConnect,  /**< 使用新凭据触发 Wi-Fi 试连流程 */
  kSoftapActionLockedOut, /**< 连续输错 5 次配对码，触发锁定退出 */
} SoftapActionType;

/** @brief 配网指令处理输出的动作与目标 Wi-Fi 凭据。 */
typedef struct {
  SoftapActionType type; /**< 需要上层执行的动作类型 */
  char ssid[33];         /**< 目标 Wi-Fi SSID（1..32 字节 + NUL） */
  char psk[64]; /**< 目标 Wi-Fi 密码（0 或 8..63 字节 + NUL） */
} SoftapPortalAction;

/** @brief SoftAP 配网门户纯逻辑状态（可脱离硬件单测）。 */
typedef struct {
  char ap_ssid[32];       /**< 广播的热点名称（桌面伴侣-XXXX） */
  char otp[8];            /**< 6 位十进制随机配对码（含 NUL） */
  uint8_t wrong_attempts; /**< 当前连续输错配对码次数 */
  bool locked_out;        /**< 是否已因连续输错 5 次而锁定 */
} SoftapPortal;

/**
 * @brief 初始化 SoftAP 门户纯逻辑状态（生成热点名与 6 位配对码）。
 *
 * @param portal   门户状态指针。
 * @param mac_hex4 MAC 后 4 位十六进制字符串；为 NULL 或空串时默认 "0000"。
 * @param otp_seed 随机种子，取模 1000000 格式化为 6 位补零配对码。
 */
void softap_portal_logic_init(SoftapPortal* portal, const char* mac_hex4,
                              uint32_t otp_seed);

/**
 * @brief 解析并处理单条 SoftAP 配网 JSON 报文。
 *
 * 仅处理包含合法字符串字段 "prv" 的 JSON 对象；非配网报文或格式非法时
 * 返回 false。处理成功返回 true，并向 resp_buf 写入 JSON 应答、向
 * out_action 写入待执行动作。
 *
 * @param portal     门户状态指针。
 * @param json       输入报文起始地址。
 * @param len        输入报文字节数。
 * @param resp_buf   应答 JSON 输出缓冲区。
 * @param resp_cap   应答缓冲区容量（字节）。
 * @param out_action 输出动作结构体指针。
 * @return true 表示已识别为配网指令并生成应答；false 表示忽略该报文。
 */
bool softap_portal_logic_handle_json(SoftapPortal* portal, const char* json,
                                     size_t len, char* resp_buf,
                                     size_t resp_cap,
                                     SoftapPortalAction* out_action);

/** @brief 初始化设备端扫描互斥量（幂等，应在启动配网前调用）。 */
void softap_portal_init_sync(void);

/**
 * @brief 开启 SoftAP 开放热点、DHCP 服务端与屏幕配网引导界面。
 *
 * @return true 表示热点已开启或已在运行；宿主机桩返回 false。
 */
bool softap_portal_start(void);

/** @brief 关闭 SoftAP 热点与 DHCP 服务端，并退出屏幕配网引导界面。 */
void softap_portal_stop(void);

/** @brief 仅关闭 SoftAP 无线与 DHCP 服务端，保留屏幕配网状态显示。 */
void softap_portal_stop_radio_only(void);

/** @brief 查询 SoftAP 配网门户当前是否处于活跃状态。 */
bool softap_portal_is_active(void);

/**
 * @brief 处理 UDP 8765 端口收到的配网报文并单播回传应答。
 *
 * @param data      UDP 载荷起始指针。
 * @param len       载荷字节数。
 * @param src_ip_be 对端 IPv4 地址（网络字节序）。
 * @param src_port  对端 UDP 端口（主机字节序）。
 * @return true 表示该报文已被配网门户消费；false 表示交由后续链路处理。
 */
bool softap_portal_handle_udp(const char* data, size_t len, uint32_t src_ip_be,
                              uint16_t src_port);

/**
 * @brief 执行周边 Wi-Fi 扫描并将结果序列化为 scan_res JSON 写入 out。
 *
 * @param out 输出 JSON 缓冲区。
 * @param cap 缓冲区容量（字节）。
 */
void softap_portal_scan_json(char* out, size_t cap);

#endif /* PICO_FREERTOS_FIRMWARE_INCLUDE_SOFTAP_PORTAL_H_ */
