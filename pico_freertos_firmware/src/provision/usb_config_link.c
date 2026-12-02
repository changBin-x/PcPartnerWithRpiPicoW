/**
 * @file usb_config_link.c
 * @brief USB CDC 非阻塞 JSON Line 配网通道实现（含宿主纯逻辑与设备端任务）。
 */

#include "usb_config_link.h"

#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "cJSON.h"

/** @brief 配网 JSON 解析允许的最大对象/数组嵌套深度（防 4 KB 栈递归溢出）。 */
enum {
  kUsbMaxJsonDepth = 4u,
};

/** @brief 通过 volatile 逐字节清零敏感缓冲，防止死存储消除（CWE-14）。 */
static void secure_memzero(void* ptr, size_t len) {
  volatile uint8_t* bytes = (volatile uint8_t*)ptr;
  for (size_t i = 0u; i < len; ++i) {
    bytes[i] = 0u;
  }
}

/** @brief 释放 JSON 树前擦除全部明文 "psk" 子项，避免凭据残留堆内存。 */
static void scrub_and_delete_json(cJSON* root) {
  if (root == NULL) {
    return;
  }
  if (cJSON_IsObject(root)) {
    for (cJSON* item = root->child; item != NULL; item = item->next) {
      if (item->string != NULL && strcmp(item->string, "psk") == 0 &&
          cJSON_IsString(item) && item->valuestring != NULL) {
        secure_memzero(item->valuestring, strlen(item->valuestring));
      }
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

/**
 * @brief 线性预检输入是否以 JSON 对象起始且嵌套深度不超过上限。
 *
 * 在调用 cJSON 递归解析前拦截非对象噪声、未闭合字符串及深层嵌套输入，
 * 避免 4 KB FreeRTOS 任务栈发生递归溢出。
 */
static bool precheck_json_object_depth(const char* line, size_t len,
                                       unsigned int max_depth) {
  size_t i = 0u;
  while (i < len && (line[i] == ' ' || line[i] == '\t' || line[i] == '\r' ||
                     line[i] == '\n')) {
    ++i;
  }
  if (i >= len || line[i] != '{') {
    return false;
  }

  unsigned int depth = 0u;
  bool in_string = false;
  bool escaped = false;
  for (; i < len; ++i) {
    const char c = line[i];
    if (in_string) {
      if (escaped) {
        escaped = false;
      } else if (c == '\\') {
        escaped = true;
      } else if (c == '"') {
        in_string = false;
      }
      continue;
    }
    if (c == '"') {
      in_string = true;
    } else if (c == '{' || c == '[') {
      ++depth;
      if (depth > max_depth) {
        return false;
      }
    } else if (c == '}' || c == ']') {
      if (depth == 0u) {
        return false;
      }
      --depth;
    }
  }
  return !in_string && depth == 0u;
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

  /* 线性预检：要求首非空字节为 '{' 且嵌套深度 <= kUsbMaxJsonDepth。 */
  if (!precheck_json_object_depth(line, len, kUsbMaxJsonDepth)) {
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

  /* 直接在 out_resp 中写入帧头 "@PRV:"，避免在 4 KB 任务栈上开辟大缓冲。 */
  memcpy(out_resp, "@PRV:", 5u);
  char* body = out_resp + 5u;
  const size_t body_cap = resp_cap - 5u;
  body[0] = '\0';
  bool body_ok = false;
  const char* cmd = prv->valuestring;

  if (strcmp(cmd, "info") == 0) {
    if (cb->on_info != NULL) {
      cb->on_info(body, body_cap);
      body[body_cap - 1u] = '\0';
      body_ok = (body[0] != '\0') && precheck_json_object_depth(
                                         body, strlen(body), kUsbMaxJsonDepth);
    }
  } else if (strcmp(cmd, "scan") == 0) {
    if (cb->on_scan != NULL) {
      cb->on_scan(body, body_cap);
      body[body_cap - 1u] = '\0';
      body_ok = (body[0] != '\0') && precheck_json_object_depth(
                                         body, strlen(body), kUsbMaxJsonDepth);
    }
  } else if (strcmp(cmd, "set_wifi") == 0) {
    const cJSON* ssid = cJSON_GetObjectItemCaseSensitive(root, "ssid");
    const cJSON* psk = cJSON_GetObjectItemCaseSensitive(root, "psk");
    int n = 0;
    if (!cJSON_IsString(ssid) || ssid->valuestring == NULL ||
        ssid->valuestring[0] == '\0' || strlen(ssid->valuestring) > 32u) {
      n = snprintf(body, body_cap, "{\"prv\":\"err\",\"err\":\"bad_ssid\"}");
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
        n = snprintf(body, body_cap, "{\"prv\":\"err\",\"err\":\"bad_psk\"}");
      } else if (cb->on_set_wifi != NULL &&
                 cb->on_set_wifi(ssid->valuestring, psk_str)) {
        n = snprintf(body, body_cap,
                     "{\"prv\":\"ack\",\"cmd\":\"set_wifi\","
                     "\"status\":\"connecting\"}");
      } else {
        n = snprintf(body, body_cap, "{\"prv\":\"err\",\"err\":\"busy\"}");
      }
    }
    body_ok = (n > 0 && (size_t)n < body_cap);
  } else if (strcmp(cmd, "factory_reset") == 0) {
    const bool ok =
        (cb->on_factory_reset != NULL) ? cb->on_factory_reset() : false;
    const int n = snprintf(
        body, body_cap,
        "{\"prv\":\"ack\",\"cmd\":\"factory_reset\",\"status\":\"%s\"}",
        ok ? "ok" : "err");
    body_ok = (n > 0 && (size_t)n < body_cap);
  } else if (strcmp(cmd, "bootsel") == 0) {
    /* 只登记“请求重启”，真正的重启由任务在应答发完之后执行，避免主机
     * 还没读到 ack 设备就掉线。 */
    const bool ok =
        (cb->on_reboot_bootsel != NULL) ? cb->on_reboot_bootsel() : false;
    const int n = snprintf(
        body, body_cap,
        "{\"prv\":\"%s\",\"cmd\":\"bootsel\",\"status\":\"%s\"}",
        ok ? "ack" : "err", ok ? "rebooting" : "unsupported");
    body_ok = (n > 0 && (size_t)n < body_cap);
  } else if (strcmp(cmd, "wx") == 0) {
    const bool ok =
        (cb->on_weather_refresh != NULL) ? cb->on_weather_refresh() : false;
    const int n = snprintf(
        body, body_cap,
        "{\"prv\":\"%s\",\"cmd\":\"wx\",\"status\":\"%s\"}",
        ok ? "ack" : "err", ok ? "refreshing" : "unsupported");
    body_ok = (n > 0 && (size_t)n < body_cap);
  } else {
    const int n =
        snprintf(body, body_cap, "{\"prv\":\"err\",\"err\":\"unknown_cmd\"}");
    body_ok = (n > 0 && (size_t)n < body_cap);
  }

  scrub_and_delete_json(root);
  if (!body_ok || body[0] == '\0') {
    out_resp[0] = '\0';
    return false;
  }
  return true;
}

#if defined(PICO_ON_DEVICE) && PICO_ON_DEVICE

#include "FreeRTOS.h"
#include "cyw43.h"
#include "heartbeat.h"
#include "pico/bootrom.h"
#include "pico/stdlib.h"
#include "softap_portal.h"
#include "system_state.h"
#include "task.h"
#include "weather_service.h"
#include "wifi_manager.h"

/** @brief USB CDC 配网任务缓冲区与调度参数常量。 */
enum {
  kUsbLineBufSize = 512u, /**< 单行输入缓冲区字节数（含结尾 NUL） */
  kUsbRespBufSize = 512u, /**< 单行应答帧缓冲区字节数（含 "@PRV:"） */
  kUsbTxBufSize = 520u, /**< 发送行缓冲区字节数（含结尾换行与 NUL） */
  kUsbTaskStackWords = 1024u, /**< 任务栈大小（字，4 KB） */
  kUsbTaskPriority = 2u, /**< 任务优先级（与网络管理任务对齐） */
  kUsbPollMs = 20u,      /**< 无输入时的轮询休眠间隔（毫秒） */
  kUsbMaxDrainPerTick = 512u, /**< 单拍最多读取字节数，防持续灌包饿死 Core 0 */
};

/*
 * 以下静态缓冲区仅由 usb_config_link_task 单一任务独占访问，
 * 避免在 4 KB 任务栈上分配大数组；跨任务写 stdout 由 pico_stdio_usb
 * 内部互斥锁按单次 fwrite() 调用串行化。
 */
static bool s_started = false;
static char s_tx_line[kUsbTxBufSize];
static char s_rx_line[kUsbLineBufSize];
static char s_resp_buf[kUsbRespBufSize];

/**
 * @brief 以单次 fwrite() 向 USB CDC stdout 输出完整协议帧（含末尾换行）。
 *
 * 仅由 usb_config_link_task 调用，独占 s_tx_line；整帧一次写入 stdout，
 * 借助 pico_stdio_usb 内部锁避免与其他任务日志字节交错。
 */
static void usb_send_framed(const char* framed) {
  if (framed == NULL) {
    return;
  }
  const int n = snprintf(s_tx_line, sizeof(s_tx_line), "%s\n", framed);
  if (n > 0 && (size_t)n < sizeof(s_tx_line)) {
    (void)fwrite(s_tx_line, 1u, (size_t)n, stdout);
    (void)fflush(stdout);
  }
}

/** @brief USB 指令集版本：2 起新增 bootsel / wx 与信息字段。
 *
 * 固件版本号仍沿用 1.5.0，避免把未完成实机验收的改动写成已发布版本；
 * 上位机改用这个能力位判断“设备是否支持免按键进 BOOTSEL”。 */
enum { kUsbCommandSetVersion = 2 };

/** @brief 设备端 info 回调：汇总固件版本、MAC、联网状态、主题与 RSSI。 */
static void dev_on_info(char* out_json, size_t cap) {
  SystemSnapshot snap;
  system_state_get_snapshot(&snap);
  uint8_t mac[6] = {0};
  if (wifi_manager_is_network_ready() || wifi_manager_is_ap_active()) {
    (void)cyw43_hal_get_mac(CYW43_ITF_STA, mac);
  }
  snprintf(out_json, cap,
           "{\"prv\":\"info\",\"fw\":\"%s\",\"cmdset\":%d,"
           "\"mac\":\"%02X%02X%02X%02X%02X%02X\","
           "\"wifi\":%s,\"th\":%d,\"rssi\":%d,"
           "\"time\":%s,\"wx\":%s,\"wx_stale\":%s,\"wx_err\":\"%s\"}",
           kFirmwareVersionString, (int)kUsbCommandSetVersion, mac[0], mac[1],
           mac[2], mac[3], mac[4], mac[5],
           snap.wifi_connected ? "true" : "false", (int)snap.theme_id,
           wifi_manager_get_rssi(), snap.clock.time_synced ? "true" : "false",
           snap.weather.valid ? "true" : "false",
           snap.weather.is_stale ? "true" : "false",
           weather_service_last_error());
}

/** @brief 设备封壳后的刷机入口：登记重启请求，由任务在回完 ack 后执行。 */
static volatile bool s_reboot_requested = false;

static bool dev_on_reboot_bootsel(void) {
  s_reboot_requested = true;
  return true;
}

/** @brief 立即重试一次自主天气拉取，便于串口现场排查。 */
static bool dev_on_weather_refresh(void) {
  return weather_service_request_refresh();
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
      .on_reboot_bootsel = dev_on_reboot_bootsel,
      .on_weather_refresh = dev_on_weather_refresh,
  };
  size_t pos = 0u;
  bool overflow = false;
  bool has_nul = false;

  for (;;) {
    for (size_t drained = 0u; drained < kUsbMaxDrainPerTick; ++drained) {
      const int ch = getchar_timeout_us(0);
      if (ch < 0) {
        break;
      }
      if (ch == '\r' || ch == '\n') {
        if (pos > 0u && !overflow && !has_nul) {
          s_rx_line[pos] = '\0';
          if (usb_config_link_process_line(s_rx_line, pos, &cb, s_resp_buf,
                                           sizeof(s_resp_buf))) {
            usb_send_framed(s_resp_buf);
            if (s_reboot_requested) {
              /* ack 已 fflush 到 CDC，留 250ms 让主机读走再跳 ROM，
               * 否则上位机只能看到“设备已断开”而不知道为何断开。 */
              vTaskDelay(pdMS_TO_TICKS(250));
              reset_usb_boot(0, 0); /* 不返回：芯片复位进 BOOTSEL */
            }
          }
        }
        if (pos > 0u) {
          secure_memzero(s_rx_line, pos);
        }
        pos = 0u;
        overflow = false;
        has_nul = false;
      } else if (ch == 0) {
        /* 行内出现 NUL 字节时立即擦除已收内容并标记整行无效，丢弃至换行。 */
        if (pos > 0u) {
          secure_memzero(s_rx_line, pos);
          pos = 0u;
        }
        has_nul = true;
      } else if (!overflow && !has_nul) {
        if (pos + 1u < sizeof(s_rx_line)) {
          s_rx_line[pos++] = (char)ch;
        } else {
          /* 超长行立即擦除已收内容并丢弃剩余字节直到换行，防截断片段解析。 */
          if (pos > 0u) {
            secure_memzero(s_rx_line, pos);
            pos = 0u;
          }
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
