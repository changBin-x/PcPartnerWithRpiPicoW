#ifndef PICO_FREERTOS_FIRMWARE_INCLUDE_UDP_LISTENER_H_
#define PICO_FREERTOS_FIRMWARE_INCLUDE_UDP_LISTENER_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/* 启动 UDP 指标监听任务（Core 0，端口 8765）。
 * 可重复调用，只有第一次会创建任务。
 * 返回 true 表示任务已创建或此前已经创建；false 表示创建失败。 */
bool udp_listener_start(void);

/* 通过已绑定的 UDP PCB 向指定单播地址发送数据报。
 * ip_be 为网络字节序 IPv4 地址（非 0），port 为目标 UDP 端口（非 0），
 * length 须在 1..65535 字节之间。宿主构建或 PCB 未就绪时返回 false。 */
bool udp_listener_send_unicast(uint32_t ip_be, uint16_t port,
                               const uint8_t* data, size_t length);

#endif /* PICO_FREERTOS_FIRMWARE_INCLUDE_UDP_LISTENER_H_ */
