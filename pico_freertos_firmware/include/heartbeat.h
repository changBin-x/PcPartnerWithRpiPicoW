/**
 * @file heartbeat.h
 * @brief 心跳目标源学习、周期节拍判定与 HBEAT JSON 序列化模块。
 */

#ifndef PICO_FREERTOS_FIRMWARE_INCLUDE_HEARTBEAT_H_
#define PICO_FREERTOS_FIRMWARE_INCLUDE_HEARTBEAT_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "system_state.h"

/** 固件版本号字符串，用于 HBEAT 报文中的 fw 字段。 */
#define kFirmwareVersionString "1.5.0"

/** 默认心跳发送周期（毫秒）与 HBEAT JSON 缓冲区建议上限（字节）。 */
enum { kHeartbeatDefaultIntervalMs = 10000u, kHeartbeatMaxJsonBytes = 128u };

/**
 * @brief 心跳发送状态机（记录已学习的上位机源地址与发送节拍）。
 */
typedef struct {
  uint32_t peer_ip; /* 最近一次合法 CTL 报文的源 IPv4（非 0、非广播）。 */
  uint16_t peer_port; /* 最近一次合法 CTL 报文的源 UDP 端口（非 0）。 */
  bool has_peer;        /* 是否已学习到有效上位机目标地址。 */
  uint32_t interval_ms; /* 心跳发送间隔（毫秒）。 */
  uint32_t last_send_tick; /* 上一次发送心跳的毫秒时间戳。 */
  bool has_sent; /* 是否已向当前目标发送过至少一次心跳。 */
} HeartbeatState;

/**
 * @brief 初始化心跳状态机，清空已学习对端与发送历史。
 *
 * @param state       状态机实例指针；为 NULL 时空操作。
 * @param interval_ms 发送周期（毫秒）；传入 0 时回退为默认值。
 */
void heartbeat_init(HeartbeatState* state, uint32_t interval_ms);

/**
 * @brief 从合法 CTL 报文源端学习并记录单播目标地址与端口。
 *
 * 拒绝全零 IP、全 1 广播 IP 与零端口，确保绝不向广播地址回发心跳。
 * 相同对端重复上报时保持现有发送节拍不被重置。
 *
 * @param state     状态机实例指针。
 * @param peer_ip   32 位源 IPv4 地址。
 * @param peer_port 16 位源 UDP 端口。
 * @return 学习成功返回 true；参数非法时返回 false 且不修改状态。
 */
bool heartbeat_record_peer(HeartbeatState* state, uint32_t peer_ip,
                           uint16_t peer_port);

/**
 * @brief 查询是否已学习到合法的上位机目标地址。
 *
 * @param state 状态机实例指针。
 * @return 已学习返回 true，否则返回 false。
 */
bool heartbeat_has_peer(const HeartbeatState* state);

/**
 * @brief 判定当前时刻是否应当发送一次单播心跳。
 *
 * 未学习对端时无论定时或强制 probe 均返回 false（绝不广播）。
 * 允许发送时更新发送时间戳并输出目标地址与端口。
 *
 * @param state       状态机实例指针。
 * @param now_tick    当前毫秒计数（支持 32 位无符号回绕）。
 * @param force_probe 收到 probe 控制包时传 true 触发立即回复。
 * @param out_ip      输出目标 IPv4 地址。
 * @param out_port    输出目标 UDP 端口。
 * @return 应当发送返回 true，否则返回 false。
 */
bool heartbeat_should_send(HeartbeatState* state, uint32_t now_tick,
                           bool force_probe, uint32_t* out_ip,
                           uint16_t* out_port);

/**
 * @brief 将系统快照与无线信号强度格式化为 HBEAT JSON 字符串。
 *
 * mode 字段规则：kUiModeProvision 为 0；否则 wifi_connected 为 1，断网为 2。
 *
 * @param snap       系统状态快照指针。
 * @param fw_version 非空固件版本号字符串。
 * @param rssi       当前 Wi-Fi 信号强度（dBm）。
 * @param out_buf    输出字符缓冲区。
 * @param out_cap    输出缓冲区容量（字节，含结尾 NUL）。
 * @return 写入字节数（不含结尾 NUL）；参数非法或缓冲区不足返回 -1。
 */
int heartbeat_format_json(const SystemSnapshot* snap, const char* fw_version,
                          int rssi, char* out_buf, size_t out_cap);

#endif /* PICO_FREERTOS_FIRMWARE_INCLUDE_HEARTBEAT_H_ */
