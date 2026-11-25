/**
 * @file udp_control.h
 * @brief UDP 控制报文（theme / wx / probe）纯逻辑解析器。
 */

#ifndef PICO_FREERTOS_FIRMWARE_INCLUDE_UDP_CONTROL_H_
#define PICO_FREERTOS_FIRMWARE_INCLUDE_UDP_CONTROL_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "ui_theme_id.h"

/* 控制报文整包字节上限与文本字段（city / weather）UTF-8 字节上限。 */
enum { kUdpControlMaxBytes = 512, kUdpControlTextMaxBytes = 24 };

/* 解析出的控制动作类型。 */
typedef enum {
  kUdpCtlNone = 0, /* 无动作（占位初值）。 */
  kUdpCtlTheme,    /* 切换主题。 */
  kUdpCtlWx,       /* 推送天气数据。 */
  kUdpCtlProbe     /* 设备在线探测。 */
} UdpControlType;

/* 控制报文携带的天气载荷。 */
typedef struct {
  char city[32]; /* 城市名（UTF-8，最长 24 字节，含结尾 NUL）。 */
  char weather[32]; /* 天气现象（UTF-8，最长 24 字节，含结尾 NUL）。 */
  int temperature; /* 四舍五入后的整数摄氏温度（-80..70）。 */
  uint32_t ts;     /* 发送端 Unix 时间戳（> 0）。 */
} UdpControlWx;

/* 解析成功后的控制动作结果。 */
typedef struct {
  UdpControlType type; /* 动作类型。 */
  UiThemeId theme_id;  /* 当 type == kUdpCtlTheme 时有效。 */
  UdpControlWx wx;     /* 当 type == kUdpCtlWx 时有效。 */
} UdpControlAction;

/* 解析一条 UDP 控制 JSON 报文。
 * 成功时写入 out_action 并返回 true；
 * 任何校验失败均返回 false，且不修改 out_action。 */
bool udp_control_parse(const char* buffer, size_t length,
                       UdpControlAction* out_action);

#endif /* PICO_FREERTOS_FIRMWARE_INCLUDE_UDP_CONTROL_H_ */
