/**
 * @file dhcpserver.h
 * @brief SoftAP 模式下轻量级 lwIP raw UDP DHCP 服务端（192.168.4.1/24）。
 */

#ifndef PICO_FREERTOS_FIRMWARE_INCLUDE_DHCPSERVER_H_
#define PICO_FREERTOS_FIRMWARE_INCLUDE_DHCPSERVER_H_

#include <stdint.h>

#if defined(PICO_ON_DEVICE) && PICO_ON_DEVICE

#include "lwip/ip_addr.h"

struct udp_pcb;

/** @brief DHCP 服务端可同时维护的最大客户端租约槽位数。 */
enum { kDhcpServerMaxLeases = 8 };

/** @brief 单个客户端的 MAC 与租约记录。 */
typedef struct {
  uint8_t mac[6];  /**< 客户端以太网 MAC 地址 */
  uint16_t expiry; /**< 预留租约到期计数 */
} DhcpLease;

/** @brief 轻量级 SoftAP DHCP 服务端运行上下文。 */
typedef struct {
  ip4_addr_t ip;                         /**< 网关与服务端 IPv4 地址 */
  ip4_addr_t nm;                         /**< 子网掩码 */
  DhcpLease lease[kDhcpServerMaxLeases]; /**< 客户端租约表 */
  struct udp_pcb* udp; /**< 绑定在 UDP 67 端口的 raw PCB */
} dhcp_server_t;

/**
 * @brief 初始化并启动 SoftAP DHCP 服务端（监听 UDP 67 端口）。
 *
 * @param d       服务端上下文指针（由调用方持有生命周期）。
 * @param ip      SoftAP 网关 IPv4 地址（如 192.168.4.1）。
 * @param netmask 子网掩码（如 255.255.255.0）。
 */
void dhcp_server_init(dhcp_server_t* d, const ip_addr_t* ip,
                      const ip_addr_t* netmask);

/**
 * @brief 停止 DHCP 服务端并释放 UDP 67 端口 PCB。
 *
 * @param d 服务端上下文指针。
 */
void dhcp_server_deinit(dhcp_server_t* d);

#endif /* defined(PICO_ON_DEVICE) && PICO_ON_DEVICE */

#endif /* PICO_FREERTOS_FIRMWARE_INCLUDE_DHCPSERVER_H_ */
