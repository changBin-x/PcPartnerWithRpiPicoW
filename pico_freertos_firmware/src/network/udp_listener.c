/**
 * @file udp_listener.c
 * @brief UDP 接收与回传：监听 8765 端口，分流指标/配网/控制包并单播心跳。
 *
 * lwIP 以 LWIP_SOCKET=0 编译，因此这里使用 raw UDP API。接收回调在
 * tcpip 线程里把源地址与报文复制进定长队列，任务循环取出后依次尝试：
 * 1) PC 指标包（metrics_parser）；
 * 2) SoftAP 配网门户报文（softap_portal）；
 * 3) CTL 控制包（udp_control：theme / wx / probe）并学习对端用于单播心跳。
 */

#include "udp_listener.h"

#ifdef PICO_ON_DEVICE

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "FreeRTOS.h"
#include "firmware_checkin.h"
#include "heartbeat.h"
#include "lwip/ip_addr.h"
#include "lwip/pbuf.h"
#include "lwip/udp.h"
#include "metrics_parser.h"
#include "pico/cyw43_arch.h"
#include "queue.h"
#include "system_state.h"
#include "task.h"
#include "udp_control.h"
#include "weather_service.h"
#include "wifi_manager.h"

/* 监听端口，与 PC 端 pc_metrics/protocol.py 保持一致。 */
#define kUdpListenerPort 8765
/* 单包缓冲必须大于协议上限 512 字节。 */
#define kUdpListenerBufferBytes 1024
/* 队列长度：足以吸收 1Hz 指标包的短时抖动。 */
#define kUdpListenerQueueLength 4
/* UDP 任务栈（字），4KB。 */
#define kUdpListenerTaskStackWords 1024u
/* UDP 任务优先级，高于 Wi-Fi、NTP 与天气任务。 */
#define kUdpListenerTaskPriority 4u
/* 等待队列的超时时间；1 秒唤醒一次以驱动心跳节拍与看门狗签到。 */
#define kUdpListenerReceiveTimeoutMs 1000u
/* UDP 绑定失败或网络未就绪时的重试间隔。 */
#define kUdpListenerBindRetryMs 1000u
/* 非法包日志的抽样间隔。 */
#define kUdpListenerInvalidLogEvery 100u

/* M2 接入 softap_portal 前的弱符号桩，使 M1 可独立编译链接。 */
__attribute__((weak)) bool softap_portal_is_active(void) { return false; }

__attribute__((weak)) bool softap_portal_handle_udp(const char* data,
                                                    size_t len,
                                                    uint32_t src_ip_be,
                                                    uint16_t src_port) {
  (void)data;
  (void)len;
  (void)src_ip_be;
  (void)src_port;
  return false;
}

/* Task 1.4 接入 weather_service_feed_push 前的弱符号桩。 */
__attribute__((weak)) bool weather_service_feed_push(const char* city,
                                                     const char* weather,
                                                     int temperature,
                                                     uint32_t ts) {
  (void)city;
  (void)weather;
  (void)temperature;
  (void)ts;
  return false;
}

typedef struct {
  uint32_t src_ip_be;
  uint16_t src_port;
  uint16_t length;
  uint8_t data[kUdpListenerBufferBytes];
} UdpPacket;

static QueueHandle_t s_queue = NULL;
static struct udp_pcb* volatile s_pcb = NULL;
static MetricsParser s_parser;
static bool s_metrics_session_active = false;
static uint32_t s_last_metrics_ms = 0u;
static HeartbeatState s_heartbeat;
static bool s_started = false;
static volatile uint32_t s_dropped_packets = 0;
static uint32_t s_invalid_packets = 0;

/** @brief 清零静态包缓冲中的敏感载荷（防止 SoftAP 配网密码驻留内存）。 */
static void wipe_packet_data(UdpPacket* pkt) {
  volatile uint8_t* p = pkt->data;
  for (size_t i = 0u; i < sizeof(pkt->data); ++i) {
    p[i] = 0u;
  }
  pkt->length = 0u;
}

/* 回调在 tcpip 线程运行：复制到队列即返回，解析放到任务里做。 */
static void udp_listener_receive(void* argument, struct udp_pcb* pcb,
                                 struct pbuf* packet, const ip_addr_t* address,
                                 uint16_t port) {
  (void)argument;
  (void)pcb;

  if (packet == NULL) {
    return;
  }

  /* 回调只在 tcpip 线程串行执行，静态缓冲避免占用 1KB 协议栈。 */
  static UdpPacket received;
  if (packet->tot_len > kUdpListenerBufferBytes) {
    ++s_dropped_packets;
  } else {
    received.src_ip_be = (address != NULL && IP_IS_V4(address))
                             ? ip_addr_get_ip4_u32(address)
                             : 0u;
    received.src_port = port;
    received.length = packet->tot_len;
    if (pbuf_copy_partial(packet, received.data, packet->tot_len, 0) !=
        packet->tot_len) {
      ++s_dropped_packets;
    } else if (xQueueSend(s_queue, &received, 0) != pdPASS) {
      ++s_dropped_packets;
    }
    wipe_packet_data(&received);
  }
  pbuf_free(packet);
}

/* 按节拍或 probe 强制请求向已学习的上位机单播发送 HBEAT。 */
static void udp_listener_maybe_send_heartbeat(bool force_probe) {
  uint32_t dest_ip = 0u;
  uint16_t dest_port = 0u;
  const uint32_t now_ms = (uint32_t)pdTICKS_TO_MS(xTaskGetTickCount());
  if (!heartbeat_should_send(&s_heartbeat, now_ms, force_probe, &dest_ip,
                             &dest_port)) {
    return;
  }

  SystemSnapshot snap;
  system_state_get_snapshot(&snap);
  char json[kHeartbeatMaxJsonBytes];
  int len = heartbeat_format_json(&snap, kFirmwareVersionString,
                                  wifi_manager_get_rssi(), json, sizeof(json));
  if (len > 0) {
    (void)udp_listener_send_unicast(dest_ip, dest_port, (const uint8_t*)json,
                                    (size_t)len);
  }
}

/* 两段式收包分流：指标 -> SoftAP 配网 -> CTL 控制；仅 probe 包返回 true。 */
static bool udp_listener_handle_packet(UdpPacket* packet) {
  const TickType_t now_tick = xTaskGetTickCount();
  const uint32_t now_ms = (uint32_t)(now_tick * portTICK_PERIOD_MS);
  if (metrics_parser_maybe_expire_session(&s_parser, s_metrics_session_active,
                                          now_ms, s_last_metrics_ms, 3000u)) {
    s_metrics_session_active = false;
  }

  PcMetricsData metrics;
  MetricsParseResult metrics_result = metrics_parser_parse(
      &s_parser, (const char*)packet->data, packet->length, &metrics);
  if (metrics_result == kMetricsParseOk) {
    s_metrics_session_active = true;
    s_last_metrics_ms = now_ms;
    /* 时间戳必须是毫秒：离线判定用 pdTICKS_TO_MS 换算后的时间轴，
     * 直接传原始 tick 在非 1 kHz 节拍下会差出一个数量级。 */
    system_state_update_metrics(&metrics, now_ms);
    return false;
  }

  if (softap_portal_is_active() &&
      softap_portal_handle_udp((const char*)packet->data, packet->length,
                               packet->src_ip_be, packet->src_port)) {
    wipe_packet_data(packet);
    return false;
  }

  UdpControlAction action;
  if (udp_control_parse((const char*)packet->data, packet->length, &action)) {
    (void)heartbeat_record_peer(&s_heartbeat, packet->src_ip_be,
                                packet->src_port);
    switch (action.type) {
      case kUdpCtlTheme:
        system_state_set_theme(action.theme_id);
        return false;
      case kUdpCtlWx:
        (void)weather_service_feed_push(action.wx.city, action.wx.weather,
                                        action.wx.temperature, action.wx.ts);
        return false;
      case kUdpCtlProbe:
        return true;
      default:
        return false;
    }
  }

  ++s_invalid_packets;
  if (s_invalid_packets <= 3u ||
      (s_invalid_packets % kUdpListenerInvalidLogEvery) == 0u) {
    printf("收到非法 UDP 包（累计 %u 个），指标解析错误码 %d。\n",
           (unsigned)s_invalid_packets, (int)metrics_result);
  }
  return false;
}

static void udp_listener_task(void* argument) {
  (void)argument;

  metrics_parser_init(&s_parser);
  heartbeat_init(&s_heartbeat, kHeartbeatDefaultIntervalMs);

  for (;;) {
    FIRMWARE_CHECK_IN(kSupervisorSlotUdp);
    if (wifi_manager_is_network_ready() || wifi_manager_is_ap_active()) {
      struct udp_pcb* pcb = NULL;
      cyw43_arch_lwip_begin();
      pcb = udp_new();
      if (pcb != NULL) {
        if (udp_bind(pcb, IP_ADDR_ANY, kUdpListenerPort) == ERR_OK) {
          udp_recv(pcb, udp_listener_receive, NULL);
          s_pcb = pcb;
        } else {
          udp_remove(pcb);
          pcb = NULL;
        }
      }
      cyw43_arch_lwip_end();
      if (pcb != NULL) {
        break;
      }
      printf("UDP 监听初始化失败，1 秒后重试。\n");
    }
    vTaskDelay(pdMS_TO_TICKS(kUdpListenerBindRetryMs));
  }

  printf("UDP 指标监听已启动：0.0.0.0:%d\n", kUdpListenerPort);
  static UdpPacket packet;
  uint32_t reported_drops = 0;
  for (;;) {
    FIRMWARE_CHECK_IN(kSupervisorSlotUdp);
    bool force_probe = false;
    if (xQueueReceive(s_queue, &packet,
                      pdMS_TO_TICKS(kUdpListenerReceiveTimeoutMs)) == pdTRUE) {
      force_probe = udp_listener_handle_packet(&packet);

      uint32_t drops = s_dropped_packets;
      if (drops != reported_drops) {
        printf("UDP 接收队列丢弃 %u 个报文。\n", (unsigned)drops);
        reported_drops = drops;
      }
    }
    udp_listener_maybe_send_heartbeat(force_probe);
  }
}

bool udp_listener_send_unicast(uint32_t ip_be, uint16_t port,
                               const uint8_t* data, size_t length) {
  if (s_pcb == NULL || data == NULL || length == 0u || length > 65535u ||
      ip_be == 0u || port == 0u) {
    return false;
  }

  bool sent = false;
  cyw43_arch_lwip_begin();
  struct udp_pcb* pcb = s_pcb;
  if (pcb != NULL) {
    struct pbuf* p = pbuf_alloc(PBUF_TRANSPORT, (u16_t)length, PBUF_RAM);
    if (p != NULL) {
      memcpy(p->payload, data, length);
      ip_addr_t dest;
      ip_addr_set_ip4_u32_val(dest, ip_be);
      sent = (udp_sendto(pcb, p, &dest, port) == ERR_OK);
      pbuf_free(p);
    }
  }
  cyw43_arch_lwip_end();
  return sent;
}

bool udp_listener_start(void) {
  if (s_started) {
    return true;
  }
  s_queue = xQueueCreate(kUdpListenerQueueLength, sizeof(UdpPacket));
  if (s_queue == NULL) {
    printf("UDP 接收队列创建失败。\n");
    return false;
  }

  TaskHandle_t task = NULL;
  BaseType_t created =
      xTaskCreate(udp_listener_task, "udp_listener", kUdpListenerTaskStackWords,
                  NULL, kUdpListenerTaskPriority, &task);
  if (created != pdPASS || task == NULL) {
    vQueueDelete(s_queue);
    s_queue = NULL;
    printf("UDP 监听任务创建失败。\n");
    return false;
  }
#if (configNUMBER_OF_CORES > 1)
  vTaskCoreAffinitySet(task, 1u << 0);
#endif
  s_started = true;
  return true;
}

#else /* PICO_ON_DEVICE */

bool udp_listener_start(void) { return false; }

bool udp_listener_send_unicast(uint32_t ip_be, uint16_t port,
                               const uint8_t* data, size_t length) {
  (void)ip_be;
  (void)port;
  (void)data;
  (void)length;
  return false;
}

#endif /* PICO_ON_DEVICE */
