/**
 * @file softap_portal.c
 * @brief SoftAP 热点配网：6 位配对码校验、扫描编排与立即 connecting 应答。
 */

#include "softap_portal.h"

#include <stdio.h>
#include <string.h>

#include "cJSON.h"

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

/** @brief 从 JSON 节点提取 6 位十进制配对码（支持 6 位字符串或整数）。 */
static bool extract_otp_string(const cJSON* item, char* out, size_t cap) {
  if (out == NULL || cap < 7u) {
    return false;
  }
  if (cJSON_IsString(item) && item->valuestring != NULL) {
    if (strlen(item->valuestring) != 6u) {
      return false;
    }
    for (size_t i = 0u; i < 6u; ++i) {
      if (item->valuestring[i] < '0' || item->valuestring[i] > '9') {
        return false;
      }
    }
    snprintf(out, cap, "%s", item->valuestring);
    return true;
  }
  if (cJSON_IsNumber(item)) {
    const double v = cJSON_GetNumberValue(item);
    if (v >= 0.0 && v <= 999999.0 && (double)(uint32_t)v == v) {
      snprintf(out, cap, "%06u", (unsigned)(uint32_t)v);
      return true;
    }
  }
  return false;
}

/** @brief 恒定时间比对 6 字节配对码，避免时序侧信道泄露前缀信息。 */
static bool otp_constant_time_equal(const char* a, const char* b) {
  uint8_t diff = 0u;
  for (size_t i = 0u; i < 6u; ++i) {
    diff |= (uint8_t)((uint8_t)a[i] ^ (uint8_t)b[i]);
  }
  return diff == 0u;
}

void softap_portal_logic_init(SoftapPortal* portal, const char* mac_hex4,
                              uint32_t otp_seed) {
  if (portal == NULL) {
    return;
  }
  memset(portal, 0, sizeof(*portal));
  const char* suffix =
      (mac_hex4 != NULL && mac_hex4[0] != '\0') ? mac_hex4 : "0000";
  snprintf(portal->ap_ssid, sizeof(portal->ap_ssid), "桌面伴侣-%s", suffix);
  snprintf(portal->otp, sizeof(portal->otp), "%06u",
           (unsigned)(otp_seed % 1000000u));
}

bool softap_portal_logic_handle_json(SoftapPortal* portal, const char* json,
                                     size_t len, char* resp_buf,
                                     size_t resp_cap,
                                     SoftapPortalAction* out_action) {
  if (portal == NULL || json == NULL || len == 0u || resp_buf == NULL ||
      resp_cap == 0u || out_action == NULL) {
    return false;
  }
  memset(out_action, 0, sizeof(*out_action));

  const char* parse_end = NULL;
  cJSON* root = cJSON_ParseWithLengthOpts(json, len, &parse_end, 0);
  if (root == NULL || !cJSON_IsObject(root) || parse_end == NULL ||
      parse_end < json || parse_end > (json + len) ||
      !tail_is_ws_only(parse_end, json + len)) {
    cJSON_Delete(root);
    return false;
  }

  const cJSON* prv = cJSON_GetObjectItemCaseSensitive(root, "prv");
  if (!cJSON_IsString(prv) || prv->valuestring == NULL) {
    cJSON_Delete(root);
    return false;
  }

  if (strcmp(prv->valuestring, "scan") == 0) {
    out_action->type = kSoftapActionScan;
    snprintf(resp_buf, resp_cap, "{\"prv\":\"ack\",\"cmd\":\"scan\"}");
    cJSON_Delete(root);
    return true;
  }

  if (strcmp(prv->valuestring, "factory_reset") == 0) {
    snprintf(resp_buf, resp_cap, "{\"prv\":\"err\",\"err\":\"forbidden\"}");
    cJSON_Delete(root);
    return true;
  }

  if (strcmp(prv->valuestring, "set_wifi") != 0) {
    snprintf(resp_buf, resp_cap, "{\"prv\":\"err\",\"err\":\"unknown_cmd\"}");
    cJSON_Delete(root);
    return true;
  }

  if (portal->locked_out) {
    snprintf(resp_buf, resp_cap, "{\"prv\":\"err\",\"err\":\"locked\"}");
    cJSON_Delete(root);
    return true;
  }

  const cJSON* ssid = cJSON_GetObjectItemCaseSensitive(root, "ssid");
  const cJSON* psk = cJSON_GetObjectItemCaseSensitive(root, "psk");
  const cJSON* otp = cJSON_GetObjectItemCaseSensitive(root, "otp");

  if (!cJSON_IsString(ssid) || ssid->valuestring == NULL ||
      ssid->valuestring[0] == '\0' || strlen(ssid->valuestring) > 32u) {
    snprintf(resp_buf, resp_cap, "{\"prv\":\"err\",\"err\":\"bad_ssid\"}");
    cJSON_Delete(root);
    return true;
  }

  /* 密码允许省略、JSON null 或字符串；其他类型直接拒绝，防止类型混淆。 */
  const char* psk_str = "";
  if (psk != NULL && !cJSON_IsNull(psk)) {
    if (!cJSON_IsString(psk) || psk->valuestring == NULL) {
      snprintf(resp_buf, resp_cap, "{\"prv\":\"err\",\"err\":\"bad_psk\"}");
      cJSON_Delete(root);
      return true;
    }
    psk_str = psk->valuestring;
  }

  const size_t psk_len = strlen(psk_str);
  if (psk_len > 63u || (psk_len > 0u && psk_len < 8u)) {
    snprintf(resp_buf, resp_cap, "{\"prv\":\"err\",\"err\":\"bad_psk\"}");
    cJSON_Delete(root);
    return true;
  }

  char otp_str[8] = {0};
  if (!extract_otp_string(otp, otp_str, sizeof(otp_str)) ||
      !otp_constant_time_equal(otp_str, portal->otp)) {
    ++portal->wrong_attempts;
    if (portal->wrong_attempts >= kSoftapMaxWrongOtpAttempts) {
      portal->locked_out = true;
      out_action->type = kSoftapActionLockedOut;
      snprintf(resp_buf, resp_cap, "{\"prv\":\"err\",\"err\":\"locked\"}");
    } else {
      const unsigned left =
          (unsigned)(kSoftapMaxWrongOtpAttempts - portal->wrong_attempts);
      snprintf(resp_buf, resp_cap,
               "{\"prv\":\"err\",\"err\":\"bad_otp\",\"left\":%u}", left);
    }
    cJSON_Delete(root);
    return true;
  }

  portal->wrong_attempts = 0u;
  out_action->type = kSoftapActionConnect;
  snprintf(out_action->ssid, sizeof(out_action->ssid), "%s", ssid->valuestring);
  snprintf(out_action->psk, sizeof(out_action->psk), "%s", psk_str);
  snprintf(resp_buf, resp_cap,
           "{\"prv\":\"ack\",\"cmd\":\"set_wifi\",\"status\":\"connecting\"}");
  cJSON_Delete(root);
  return true;
}

#if defined(PICO_ON_DEVICE) && PICO_ON_DEVICE

#include "FreeRTOS.h"
#include "cyw43.h"
#include "dhcpserver.h"
#include "lwip/ip_addr.h"
#include "pico/cyw43_arch.h"
#include "pico/rand.h"
#include "semphr.h"
#include "system_state.h"
#include "task.h"
#include "udp_listener.h"
#include "wifi_manager.h"

/** @brief 周边扫描最多保留的热点数（按最强信号去重）。 */
enum { kScanMaxAps = 8 };

/** @brief 单条 Wi-Fi 扫描结果摘要。 */
typedef struct {
  char ssid[33]; /**< 热点名称（UTF-8，NUL 结尾） */
  int16_t rssi;  /**< 信号强度（dBm） */
  uint8_t auth;  /**< 加密标志：0=开放网络，1=加密网络 */
} ScanAp;

static SoftapPortal s_portal;
static dhcp_server_t s_dhcp;
static volatile bool s_active = false;
static SemaphoreHandle_t s_scan_mutex = NULL;
static ScanAp s_scan_aps[kScanMaxAps];
static int s_scan_count = 0;

/** @brief 通过 volatile 逐字节清零敏感栈缓冲，防止死存储消除。 */
static void secure_memzero(void* ptr, size_t len) {
  volatile uint8_t* bytes = (volatile uint8_t*)ptr;
  for (size_t i = 0u; i < len; ++i) {
    bytes[i] = 0u;
  }
}

void softap_portal_init_sync(void) {
  if (s_scan_mutex == NULL) {
    s_scan_mutex = xSemaphoreCreateMutex();
  }
}

/** @brief CYW43 扫描结果回调：按 SSID 去重并保留最强 RSSI。 */
static int scan_cb(void* env, const cyw43_ev_scan_result_t* result) {
  (void)env;
  if (result == NULL || result->ssid_len == 0u || result->ssid_len > 32u) {
    return 0;
  }
  char ssid[33];
  memcpy(ssid, result->ssid, result->ssid_len);
  ssid[result->ssid_len] = '\0';
  for (int i = 0; i < s_scan_count; ++i) {
    if (strcmp(s_scan_aps[i].ssid, ssid) == 0) {
      if (result->rssi > s_scan_aps[i].rssi) {
        s_scan_aps[i].rssi = result->rssi;
      }
      return 0;
    }
  }
  if (s_scan_count < kScanMaxAps) {
    snprintf(s_scan_aps[s_scan_count].ssid, sizeof(s_scan_aps[0].ssid), "%s",
             ssid);
    s_scan_aps[s_scan_count].rssi = result->rssi;
    s_scan_aps[s_scan_count].auth = (uint8_t)(result->auth_mode != 0 ? 1 : 0);
    ++s_scan_count;
  }
  return 0;
}

/** @brief 串行执行 Wi-Fi 扫描并序列化为 scan_res JSON。 */
static void format_scan_response(char* out, size_t cap) {
  if (out == NULL || cap == 0u) {
    return;
  }
  if (s_scan_mutex != NULL) {
    (void)xSemaphoreTake(s_scan_mutex, portMAX_DELAY);
  }

  cyw43_arch_lwip_begin();
  s_scan_count = 0;
  cyw43_arch_lwip_end();

  cyw43_wifi_scan_options_t opt = {0};
  if (cyw43_wifi_scan(&cyw43_state, &opt, NULL, scan_cb) == 0) {
    for (int i = 0; i < 20 && cyw43_wifi_scan_active(&cyw43_state); ++i) {
      vTaskDelay(pdMS_TO_TICKS(100));
    }
  }

  ScanAp aps_copy[kScanMaxAps];
  int count = 0;
  cyw43_arch_lwip_begin();
  count = s_scan_count;
  if (count > kScanMaxAps) {
    count = kScanMaxAps;
  }
  if (count > 0) {
    memcpy(aps_copy, s_scan_aps, (size_t)count * sizeof(ScanAp));
  }
  cyw43_arch_lwip_end();

  if (s_scan_mutex != NULL) {
    (void)xSemaphoreGive(s_scan_mutex);
  }

  cJSON* root = cJSON_CreateObject();
  cJSON* arr = (root != NULL) ? cJSON_AddArrayToObject(root, "aps") : NULL;
  if (root == NULL || arr == NULL ||
      cJSON_AddStringToObject(root, "prv", "scan_res") == NULL) {
    cJSON_Delete(root);
    snprintf(out, cap, "{\"prv\":\"scan_res\",\"aps\":[]}");
    return;
  }
  for (int i = 0; i < count; ++i) {
    cJSON* item = cJSON_CreateObject();
    if (item == NULL) {
      continue;
    }
    cJSON_AddStringToObject(item, "ssid", aps_copy[i].ssid);
    cJSON_AddNumberToObject(item, "rssi", aps_copy[i].rssi);
    cJSON_AddNumberToObject(item, "auth", aps_copy[i].auth);
    cJSON_AddItemToArray(arr, item);
  }
  if (!cJSON_PrintPreallocated(root, out, (int)cap, 0)) {
    snprintf(out, cap, "{\"prv\":\"scan_res\",\"aps\":[]}");
  }
  cJSON_Delete(root);
}

/** @brief 同步当前 SoftAP 配网信息到全局状态机以驱动屏幕引导页。 */
static void sync_provision_ui(ProvisionUiState st, const char* msg) {
  ProvisionUiData ui;
  memset(&ui, 0, sizeof(ui));
  snprintf(ui.ap_ssid, sizeof(ui.ap_ssid), "%s", s_portal.ap_ssid);
  snprintf(ui.otp, sizeof(ui.otp), "%s", s_portal.otp);
  ui.state = st;
  ui.wrong_attempts = s_portal.wrong_attempts;
  if (msg != NULL) {
    snprintf(ui.status_msg, sizeof(ui.status_msg), "%s", msg);
  }
  system_state_set_provision(&ui);
}

bool softap_portal_start(void) {
  softap_portal_init_sync();
  if (s_active) {
    return true;
  }
  uint8_t mac[6] = {0};
  (void)cyw43_hal_get_mac(CYW43_ITF_AP, mac);
  char hex4[8];
  snprintf(hex4, sizeof(hex4), "%02X%02X", mac[4], mac[5]);
  softap_portal_logic_init(&s_portal, hex4, get_rand_32());
  cyw43_arch_enable_ap_mode(s_portal.ap_ssid, NULL, CYW43_AUTH_OPEN);
  ip_addr_t gw;
  ip_addr_t mask;
  IP4_ADDR(ip_2_ip4(&gw), 192, 168, 4, 1);
  IP4_ADDR(ip_2_ip4(&mask), 255, 255, 255, 0);
  dhcp_server_init(&s_dhcp, &gw, &mask);
  s_active = true;
  sync_provision_ui(kProvisionWaiting, "等待连接热点或 USB");
  printf("SoftAP 已开启：%s，配对码：%s\n", s_portal.ap_ssid, s_portal.otp);
  return true;
}

void softap_portal_stop_radio_only(void) {
  if (!s_active) {
    return;
  }
  dhcp_server_deinit(&s_dhcp);
  cyw43_arch_disable_ap_mode();
  s_active = false;
}

void softap_portal_stop(void) {
  softap_portal_stop_radio_only();
  system_state_exit_provision();
}

bool softap_portal_is_active(void) { return s_active; }

void softap_portal_scan_json(char* out, size_t cap) {
  format_scan_response(out, cap);
}

bool softap_portal_handle_udp(const char* data, size_t len, uint32_t src_ip_be,
                              uint16_t src_port) {
  if (!s_active) {
    return false;
  }
  char resp[512];
  SoftapPortalAction action;
  if (!softap_portal_logic_handle_json(&s_portal, data, len, resp, sizeof(resp),
                                       &action)) {
    return false;
  }
  if (action.type == kSoftapActionScan) {
    format_scan_response(resp, sizeof(resp));
    (void)udp_listener_send_unicast(src_ip_be, src_port, (const uint8_t*)resp,
                                    strlen(resp));
    return true;
  }
  /* 必须在切 STA 试连或锁定退出前立即单播回传应答，确保客户端收到 ACK。 */
  (void)udp_listener_send_unicast(src_ip_be, src_port, (const uint8_t*)resp,
                                  strlen(resp));
  if (action.type == kSoftapActionLockedOut) {
    sync_provision_ui(kProvisionLockedOut, "配对码错 5 次 已锁定");
    /* 仅请求 wifi_manager_task 执行 CYW43 模式切换，不在本任务关闭 AP。 */
    wifi_manager_request_lockout_exit();
  } else if (action.type == kSoftapActionConnect) {
    sync_provision_ui(kProvisionConnecting, "正在尝试连接 Wi-Fi...");
    (void)wifi_manager_request_connect(action.ssid, action.psk, true);
    secure_memzero(action.psk, sizeof(action.psk));
  } else if (s_portal.wrong_attempts > 0u) {
    sync_provision_ui(kProvisionFailed, "配对码错误 请重试");
  }
  return true;
}

#else /* !(defined(PICO_ON_DEVICE) && PICO_ON_DEVICE) */

void softap_portal_init_sync(void) {}

bool softap_portal_start(void) { return false; }

void softap_portal_stop(void) {}

void softap_portal_stop_radio_only(void) {}

bool softap_portal_is_active(void) { return false; }

void softap_portal_scan_json(char* out, size_t cap) {
  if (out != NULL && cap > 0u) {
    snprintf(out, cap, "{\"prv\":\"scan_res\",\"aps\":[]}");
  }
}

bool softap_portal_handle_udp(const char* data, size_t len, uint32_t src_ip_be,
                              uint16_t src_port) {
  (void)data;
  (void)len;
  (void)src_ip_be;
  (void)src_port;
  return false;
}

#endif /* defined(PICO_ON_DEVICE) && PICO_ON_DEVICE */
