#ifndef PICO_FREERTOS_FIRMWARE_INCLUDE_WIFI_MANAGER_H_
#define PICO_FREERTOS_FIRMWARE_INCLUDE_WIFI_MANAGER_H_

#include <stdbool.h>
#include <stdint.h>

/* 第 attempt 次连接失败后的等待时间，单位毫秒。
 * attempt 从 0 开始：1000、3000、10000、30000，之后固定 30000。
 * 纯函数，不依赖硬件，便于宿主测试。 */
uint32_t wifi_manager_backoff_delay_ms(int attempt);

/* 启动 Wi-Fi 管理任务（Core 0）。可重复调用，只有第一次会创建任务。
 * 返回 true 表示任务已创建或此前已经创建；false 表示创建失败。 */
bool wifi_manager_start(void);

/* 最近一次连接状态。未配置 SSID、初始化失败或掉线时为 false。 */
bool wifi_manager_is_connected(void);

/* lwIP/CYW43 是否已经初始化完成。UDP、NTP、天气任务必须等到它为 true
 * 才能调用 lwIP API；未配置 SSID 时会一直为 false。 */
bool wifi_manager_is_network_ready(void);

/* SoftAP 配网热点是否处于激活状态。
 * UDP 监听任务在网络就绪或 SoftAP 激活任一条件满足时即可绑定 8765 端口。 */
bool wifi_manager_is_ap_active(void);

/* 读取当前 STA 模式的 Wi-Fi 信号强度（dBm）。
 * 未连接或宿主构建下返回 0。 */
int wifi_manager_get_rssi(void);

/**
 * @brief 提交新 Wi-Fi 凭据触发试连；连上后按 persist 决定是否落盘。
 *
 * @param ssid    目标 Wi-Fi 名称（1..32 字节）。
 * @param psk     目标 Wi-Fi 密码（0 或 8..63 字节；NULL 视为空串）。
 * @param persist 为 true 时试连成功后写入 Sector 510。
 * @return true 表示已受理并通知 Wi-Fi 任务；false 表示入参非法或宿主桩。
 */
bool wifi_manager_request_connect(const char* ssid, const char* psk,
                                  bool persist);

/** @brief 请求立即切入 SoftAP 配网引导模式（如长按按键 3 秒）。 */
void wifi_manager_request_provision(void);

/** @brief 通知 Wi-Fi 任务配对码已锁定，由其统一关闭 AP 与后续处理。 */
void wifi_manager_request_lockout_exit(void);

/**
 * @brief 恢复出厂设置：擦除 Sector 510 凭据并请求重新进入配网。
 *
 * 不在调用线程同步重启，以便 USB CDC 先向客户端回传 ACK。
 *
 * @return true 表示 Sector 510 擦除并回读确认成功；false 表示失败或宿主桩。
 */
bool wifi_manager_factory_reset(void);

#endif /* PICO_FREERTOS_FIRMWARE_INCLUDE_WIFI_MANAGER_H_ */
