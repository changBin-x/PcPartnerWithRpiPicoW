/**
 * @file usb_config_link.c
 * @brief USB CDC 非阻塞 JSON Line 配网通道实现（含宿主纯逻辑与设备端任务）。
 */

#include "usb_config_link.h"

#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "cJSON.h"

/** @brief 通过 volatile 逐字节清零敏感缓冲，防止死存储消除（CWE-14）。 */
static void secure_memzero(void* ptr, size_t len) {
  volatile uint8_t* bytes = (volatile uint8_t*)ptr;
  for (size_t i = 0u; i < len; ++i) {
    bytes[i] = 0u;
  }
}

/** @brief 释放 JSON 树前擦除堆上明文 PSK，避免敏感凭据残留内存。 */
static void scrub_and_delete_json(cJSON* root) {
  if (root == NULL) {
    return;
  }
  if (cJSON_IsObject(root)) {
    cJSON* psk = cJSON_GetObjectItemCaseSensitive(root, "psk");
    if (cJSON_IsString(psk) && psk->valuestring != NULL) {
      secure_memzero(psk->valuestring, strlen(psk->valuestring));
    }
  }
  cJSON_Delete(root);
}

/** @brief 校验 JSON 结束位置之后的尾随字节是否仅包含 RFC 8259 空白字符。 */
static bool tail_is_ws_only(const char* tail, const char* limit) {
  while (tail < limit) {
    const char c = *tail;
    if (c != ' ' && c != '\t' && c != '\r' && c != '\n') {
      return false;
    }
    ++tail;
  }
  return true;
}

bool usb_config_link_process_line(const char* line, size_t len,
                                  const UsbConfigCallbacks* cb, char* out_resp,
                                  size_t resp_cap) {
  if (line == NULL || len == 0u || cb == NULL || out_resp == NULL ||
      resp_cap < 16u) {
    return false;
  }
  out_resp[0] = '\0';

  /* 拒绝任意位置内嵌 NUL 字节，防止 C 字符串截断绕过。 */
  if (memchr(line, '\0', len) != NULL) {
    return false;
  }

  const char* parse_end = NULL;
  cJSON* root = cJSON_ParseWithLengthOpts(line, len, &parse_end, 0);
  if (root == NULL || !cJSON_IsObject(root) || parse_end == NULL ||
      parse_end < line || parse_end > (line + len) ||
      !tail_is_ws_only(parse_end, line + len)) {
    scrub_and_delete_json(root);
    return false;
  }

  const cJSON* prv = cJSON_GetObjectItemCaseSensitive(root, "prv");
  if (!cJSON_IsString(prv) || prv->valuestring == NULL) {
    scrub_and_delete_json(root);
    return false;
  }

  char body[480];
  body[0] = '\0';
  const char* cmd = prv->valuestring;

  if (strcmp(cmd, "info") == 0) {
    if (cb->on_info != NULL) {
      cb->on_info(body, sizeof(body));
      body[sizeof(body) - 1u] = '\0';
    }
  } else if (strcmp(cmd, "scan") == 0) {
    if (cb->on_scan != NULL) {
      cb->on_scan(body, sizeof(body));
      body[sizeof(body) - 1u] = '\0';
    }
  } else if (strcmp(cmd, "set_wifi") == 0) {
    const cJSON* ssid = cJSON_GetObjectItemCaseSensitive(root, "ssid");
    const cJSON* psk = cJSON_GetObjectItemCaseSensitive(root, "psk");
    if (!cJSON_IsString(ssid) || ssid->valuestring == NULL ||
        ssid->valuestring[0] == '\0' || strlen(ssid->valuestring) > 32u) {
      snprintf(body, sizeof(body), "{\"prv\":\"err\",\"err\":\"bad_ssid\"}");
    } else {
      /* 密码允许省略、JSON null 或字符串；其他类型一律拒绝防类型混淆。 */
      const char* psk_str = "";
      bool psk_type_ok = true;
      if (psk != NULL && !cJSON_IsNull(psk)) {
        if (cJSON_IsString(psk) && psk->valuestring != NULL) {
          psk_str = psk->valuestring;
        } else {
          psk_type_ok = false;
        }
      }
      const size_t psk_len = strlen(psk_str);
      if (!psk_type_ok || psk_len > 63u || (psk_len > 0u && psk_len < 8u)) {
        snprintf(body, sizeof(body), "{\"prv\":\"err\",\"err\":\"bad_psk\"}");
      } else if (cb->on_set_wifi != NULL &&
                 cb->on_set_wifi(ssid->valuestring, psk_str)) {
        snprintf(body, sizeof(body),
                 "{\"prv\":\"ack\",\"cmd\":\"set_wifi\","
                 "\"status\":\"connecting\"}");
      } else {
        snprintf(body, sizeof(body), "{\"prv\":\"err\",\"err\":\"busy\"}");
      }
    }
  } else if (strcmp(cmd, "factory_reset") == 0) {
    const bool ok =
        (cb->on_factory_reset != NULL) ? cb->on_factory_reset() : false;
    snprintf(body, sizeof(body),
             "{\"prv\":\"ack\",\"cmd\":\"factory_reset\",\"status\":\"%s\"}",
             ok ? "ok" : "err");
  } else {
    snprintf(body, sizeof(body), "{\"prv\":\"err\",\"err\":\"unknown_cmd\"}");
  }

  scrub_and_delete_json(root);
  if (body[0] == '\0') {
    return false;
  }

  const int n = snprintf(out_resp, resp_cap, "@PRV:%s", body);
  if (n <= 0 || (size_t)n >= resp_cap) {
    out_resp[0] = '\0';
    return false;
  }
  return true;
}

#if defined(PICO_ON_DEVICE) && PICO_ON_DEVICE

#include "FreeRTOS.h"
#include "cyw43.h"
#include "heartbeat.h"
#include "pico/stdlib.h"
#include "semphr.h"
#include "softap_portal.h"
#include "system_state.h"
#include "task.h"
#include "wifi_manager.h"

/** @brief USB CDC 配网任务缓冲区与调度参数常量。 */
enum {
  kUsbLineBufSize = 256u, /**< 单行输入缓冲区字节数（含结尾 NUL） */
  kUsbRespBufSize = 512u, /**< 单行应答帧缓冲区字节数（含 "@PRV:"） */
  kUsbTxBufSize = 520u, /**< 发送行缓冲区字节数（含结尾换行与 NUL） */
  kUsbTaskStackWords = 1024u, /**< 任务栈大小（字，4 KB） */
  kUsbTaskPriority = 2u, /**< 任务优先级（与网络管理任务对齐） */
  kUsbPollMs = 20u,      /**< 无输入时的轮询休眠间隔（毫秒） */
  kUsbMaxDrainPerTick = 512u, /**< 单拍最多读取字节数，防持续灌包饿死 Core 0 */
};

/* 静态互斥量与缓冲区：避免占任务栈，并在发送 stdout 时防止与其他日志交错。 */
static StaticSemaphore_t s_stdout_mutex_buf;
static SemaphoreHandle_t s_stdout_mutex = NULL;
static bool s_started = false;
static char s_tx_line[kUsbTxBufSize];
static char s_rx_line[kUsbLineBufSize];
static char s_resp_buf[kUsbRespBufSize];

/** @brief 在互斥锁保护下向 USB CDC stdout 原子输出带换行的协议帧。 */
static void usb_send_framed(const char* framed) {
  if (framed == NULL || s_stdout_mutex == NULL) {
    return;
  }
  if (xSemaphoreTake(s_stdout_mutex, portMAX_DELAY) != pdTRUE) {
    return;
  }
  const int n = snprintf(s_tx_line, sizeof(s_tx_line), "%s\n", framed);
  if (n > 0 && (size_t)n < sizeof(s_tx_line)) {
    (void)fwrite(s_tx_line, 1u, (size_t)n, stdout);
    (void)fflush(stdout);
  }
  (void)xSemaphoreGive(s_stdout_mutex);
}

/** @brief 设备端 info 回调：汇总固件版本、MAC、联网状态、主题与 RSSI。 */
static void dev_on_info(char* out_json, size_t cap) {
  SystemSnapshot snap;
  system_state_get_snapshot(&snap);
  uint8_t mac[6] = {0};
  (void)cyw43_hal_get_mac(CYW43_ITF_STA, mac);
  snprintf(out_json, cap,
           "{\"prv\":\"info\",\"fw\":\"%s\","
           "\"mac\":\"%02X%02X%02X%02X%02X%02X\","
           "\"wifi\":%s,\"th\":%d,\"rssi\":%d}",
           kFirmwareVersionString, mac[0], mac[1], mac[2], mac[3], mac[4],
           mac[5], snap.wifi_connected ? "true" : "false", (int)snap.theme_id,
           wifi_manager_get_rssi());
}

/** @brief 设备端 scan 回调：仅在无线就绪或 SoftAP 激活时触发扫描。 */
static void dev_on_scan(char* out_json, size_t cap) {
  if (!wifi_manager_is_network_ready() && !wifi_manager_is_ap_active()) {
    snprintf(out_json, cap, "{\"prv\":\"scan_res\",\"aps\":[]}");
    return;
  }
  softap_portal_scan_json(out_json, cap);
}

/** @brief 设备端 set_wifi 回调：请求 Wi-Fi 管理器试连并落盘新凭据。 */
static bool dev_on_set_wifi(const char* ssid, const char* psk) {
  return wifi_manager_request_connect(ssid, psk, true);
}

/** @brief 设备端 factory_reset 回调：擦除持久化凭据并触发恢复出厂。 */
static bool dev_on_factory_reset(void) { return wifi_manager_factory_reset(); }

/** @brief Core 0 USB CDC 非阻塞行接收与协议分发任务主循环。 */
static void usb_config_link_task(void* arg) {
  (void)arg;
  const UsbConfigCallbacks cb = {
      .on_info = dev_on_info,
      .on_scan = dev_on_scan,
      .on_set_wifi = dev_on_set_wifi,
      .on_factory_reset = dev_on_factory_reset,
  };
  size_t pos = 0u;
  bool overflow = false;
  bool has_nul = false;

  for (;;) {
    for (size_t drained = 0u; drained < kUsbMaxDrainPerTick; ++drained) {
      const int ch = getchar_timeout_us(0);
      if (ch == PICO_ERROR_TIMEOUT) {
        break;
      }
      if (ch == '\r' || ch == '\n') {
        if (pos > 0u && !overflow && !has_nul) {
          s_rx_line[pos] = '\0';
          if (usb_config_link_process_line(s_rx_line, pos, &cb, s_resp_buf,
                                           sizeof(s_resp_buf))) {
            usb_send_framed(s_resp_buf);
          }
        }
        if (pos > 0u) {
          secure_memzero(s_rx_line, pos);
        }
        pos = 0u;
        overflow = false;
        has_nul = false;
      } else if (ch == 0) {
        /* 行内出现 NUL 字节时标记整行无效，丢弃至换行防截断绕过。 */
        has_nul = true;
      } else if (!overflow && !has_nul) {
        if (pos + 1u < sizeof(s_rx_line)) {
          s_rx_line[pos++] = (char)ch;
        } else {
          /* 超长行丢弃剩余字节直到换行，绝不把截断片段送入解析器。 */
          overflow = true;
        }
      }
    }
    vTaskDelay(pdMS_TO_TICKS(kUsbPollMs));
  }
}

bool usb_config_link_start(void) {
  if (s_started) {
    return true;
  }
  if (s_stdout_mutex == NULL) {
    s_stdout_mutex = xSemaphoreCreateMutexStatic(&s_stdout_mutex_buf);
    if (s_stdout_mutex == NULL) {
      return false;
    }
  }
  TaskHandle_t task = NULL;
  const BaseType_t created =
      xTaskCreate(usb_config_link_task, "usb_cfg", kUsbTaskStackWords, NULL,
                  kUsbTaskPriority, &task);
  if (created != pdPASS || task == NULL) {
    return false;
  }
#if (configNUMBER_OF_CORES > 1)
  vTaskCoreAffinitySet(task, 1u << 0);
#endif
  s_started = true;
  return true;
}

#else /* !(defined(PICO_ON_DEVICE) && PICO_ON_DEVICE) */

bool usb_config_link_start(void) { return false; }

#endif /* defined(PICO_ON_DEVICE) && PICO_ON_DEVICE */
