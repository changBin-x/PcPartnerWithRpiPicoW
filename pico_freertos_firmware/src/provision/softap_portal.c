/**
 * @file softap_portal.c
 * @brief SoftAP 热点配网：6 位配对码校验、扫描编排与立即 connecting 应答。
 */

#include "softap_portal.h"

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

/** @brief 释放 JSON 树前擦除堆上明文 PSK 与 OTP，避免残留敏感数据。 */
static void scrub_and_delete_json(cJSON* root) {
  if (root == NULL) {
    return;
  }
  cJSON* psk = cJSON_GetObjectItemCaseSensitive(root, "psk");
  if (cJSON_IsString(psk) && psk->valuestring != NULL) {
    secure_memzero(psk->valuestring, strlen(psk->valuestring));
  }
  cJSON* otp = cJSON_GetObjectItemCaseSensitive(root, "otp");
  if (cJSON_IsString(otp) && otp->valuestring != NULL) {
    secure_memzero(otp->valuestring, strlen(otp->valuestring));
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

/** @brief 恒定时间比对 6 字节配对码，使用 volatile 防止编译器短路优化。 */
static bool otp_constant_time_equal(const char* a, const char* b) {
  volatile uint8_t diff = 0u;
  for (size_t i = 0u; i < 6u; ++i) {
    diff = (uint8_t)(diff | (uint8_t)((uint8_t)a[i] ^ (uint8_t)b[i]));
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

  /* 拒绝任意位置内嵌 NUL 字节，防止 C 字符串截断绕过。 */
  if (memchr(json, '\0', len) != NULL) {
    return false;
  }

  const char* parse_end = NULL;
  cJSON* root = cJSON_ParseWithLengthOpts(json, len, &parse_end, 0);
  if (root == NULL || !cJSON_IsObject(root) || parse_end == NULL ||
      parse_end < json || parse_end > (json + len) ||
      !tail_is_ws_only(parse_end, json + len)) {
    scrub_and_delete_json(root);
    return false;
  }

  const cJSON* prv = cJSON_GetObjectItemCaseSensitive(root, "prv");
  if (!cJSON_IsString(prv) || prv->valuestring == NULL) {
    scrub_and_delete_json(root);
    return false;
  }

  if (strcmp(prv->valuestring, "scan") == 0) {
    out_action->type = kSoftapActionScan;
    snprintf(resp_buf, resp_cap, "{\"prv\":\"ack\",\"cmd\":\"scan\"}");
    scrub_and_delete_json(root);
    return true;
  }

  if (strcmp(prv->valuestring, "factory_reset") == 0) {
    snprintf(resp_buf, resp_cap, "{\"prv\":\"err\",\"err\":\"forbidden\"}");
    scrub_and_delete_json(root);
    return true;
  }

  if (strcmp(prv->valuestring, "set_wifi") != 0) {
    snprintf(resp_buf, resp_cap, "{\"prv\":\"err\",\"err\":\"unknown_cmd\"}");
    scrub_and_delete_json(root);
    return true;
  }

  if (portal->locked_out) {
    snprintf(resp_buf, resp_cap, "{\"prv\":\"err\",\"err\":\"locked\"}");
    scrub_and_delete_json(root);
    return true;
  }

  const cJSON* ssid = cJSON_GetObjectItemCaseSensitive(root, "ssid");
  const cJSON* psk = cJSON_GetObjectItemCaseSensitive(root, "psk");
  const cJSON* otp = cJSON_GetObjectItemCaseSensitive(root, "otp");

  if (!cJSON_IsString(ssid) || ssid->valuestring == NULL ||
      ssid->valuestring[0] == '\0' || strlen(ssid->valuestring) > 32u) {
    snprintf(resp_buf, resp_cap, "{\"prv\":\"err\",\"err\":\"bad_ssid\"}");
    scrub_and_delete_json(root);
    return true;
  }

  /* 密码允许省略、JSON null 或字符串；其他类型直接拒绝，防止类型混淆。 */
  const char* psk_str = "";
  if (psk != NULL && !cJSON_IsNull(psk)) {
    if (!cJSON_IsString(psk) || psk->valuestring == NULL) {
      snprintf(resp_buf, resp_cap, "{\"prv\":\"err\",\"err\":\"bad_psk\"}");
      scrub_and_delete_json(root);
      return true;
    }
    psk_str = psk->valuestring;
  }

  const size_t psk_len = strlen(psk_str);
  if (psk_len > 63u || (psk_len > 0u && psk_len < 8u)) {
    snprintf(resp_buf, resp_cap, "{\"prv\":\"err\",\"err\":\"bad_psk\"}");
    scrub_and_delete_json(root);
    return true;
  }

  char otp_str[8] = {0};
  const bool otp_ok = extract_otp_string(otp, otp_str, sizeof(otp_str)) &&
                      otp_constant_time_equal(otp_str, portal->otp);
  secure_memzero(otp_str, sizeof(otp_str));
  if (!otp_ok) {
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
    scrub_and_delete_json(root);
    return true;
  }

  portal->wrong_attempts = 0u;
  out_action->type = kSoftapActionConnect;
  snprintf(out_action->ssid, sizeof(out_action->ssid), "%s", ssid->valuestring);
  snprintf(out_action->psk, sizeof(out_action->psk), "%s", psk_str);
  snprintf(resp_buf, resp_cap,
           "{\"prv\":\"ack\",\"cmd\":\"set_wifi\",\"status\":\"connecting\"}");
  scrub_and_delete_json(root);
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

/** @brief 周边扫描最多保留的热点数（按最强信号去重与淘汰）。 */
enum { kScanMaxAps = 8 };

/** @brief 单条 Wi-Fi 扫描结果摘要。 */
typedef struct {
  char ssid[33]; /**< 热点名称（UTF-8，NUL 结尾） */
  int16_t rssi;  /**< 信号强度（dBm） */
  uint8_t auth;  /**< 加密标志：0=开放网络，1=加密网络 */
} ScanAp;

/* s_portal、s_active 与 s_session_gen 统一由 s_portal_mutex 保护。 */
static SoftapPortal s_portal;
static dhcp_server_t s_dhcp;
static volatile bool s_active = false;
static uint32_t s_session_gen = 0u;

/* 静态互斥量：惰性创建且永不分配堆内存，双核 SMP 下经临界区防竞态。 */
static StaticSemaphore_t s_scan_mutex_buf;
static SemaphoreHandle_t s_scan_mutex = NULL;
static StaticSemaphore_t s_portal_mutex_buf;
static SemaphoreHandle_t s_portal_mutex = NULL;

/* s_scan_aps 在 lwIP/CYW43 回调中写入；s_scan_copy 由 s_scan_mutex 保护。 */
static ScanAp s_scan_aps[kScanMaxAps];
static ScanAp s_scan_copy[kScanMaxAps];
static int s_scan_count = 0;
static int s_cached_scan_count = 0;
static bool s_has_cached_scan = false;
static TickType_t s_last_scan_tick = 0u;
enum { kScanCacheCooldownMs = 5000u };

/* 仅由 udp_listener_task 单任务调用，静态分配避免占用 512 字节任务栈。 */
static char s_udp_resp[512];

/** @brief 惰性获取扫描互斥量句柄（静态分配，SMP 临界区保护）。 */
static SemaphoreHandle_t scan_mutex(void) {
  if (s_scan_mutex == NULL) {
    taskENTER_CRITICAL();
    if (s_scan_mutex == NULL) {
      s_scan_mutex = xSemaphoreCreateMutexStatic(&s_scan_mutex_buf);
    }
    taskEXIT_CRITICAL();
  }
  return s_scan_mutex;
}

/** @brief 惰性获取门户状态互斥量句柄（静态分配，SMP 临界区保护）。 */
static SemaphoreHandle_t portal_mutex(void) {
  if (s_portal_mutex == NULL) {
    taskENTER_CRITICAL();
    if (s_portal_mutex == NULL) {
      s_portal_mutex = xSemaphoreCreateMutexStatic(&s_portal_mutex_buf);
    }
    taskEXIT_CRITICAL();
  }
  return s_portal_mutex;
}

void softap_portal_init_sync(void) {
  (void)scan_mutex();
  (void)portal_mutex();
}

/** @brief 检查指定会话代次是否仍处于当前活跃配网会话中。 */
static bool portal_session_valid(uint32_t gen) {
  SemaphoreHandle_t mtx = portal_mutex();
  if (mtx != NULL) {
    (void)xSemaphoreTake(mtx, portMAX_DELAY);
  }
  const bool valid = s_active && (s_session_gen == gen);
  if (mtx != NULL) {
    (void)xSemaphoreGive(mtx);
  }
  return valid;
}

/** @brief 仅当会话代次未过期时同步配网状态到全局 UI 状态机。 */
static void sync_provision_ui_for_gen(uint32_t gen, ProvisionUiState st,
                                      const char* msg) {
  ProvisionUiData ui;
  memset(&ui, 0, sizeof(ui));
  bool valid = false;

  SemaphoreHandle_t mtx = portal_mutex();
  if (mtx != NULL) {
    (void)xSemaphoreTake(mtx, portMAX_DELAY);
  }
  if (s_active && s_session_gen == gen) {
    snprintf(ui.ap_ssid, sizeof(ui.ap_ssid), "%s", s_portal.ap_ssid);
    snprintf(ui.otp, sizeof(ui.otp), "%s", s_portal.otp);
    ui.state = st;
    ui.wrong_attempts = s_portal.wrong_attempts;
    if (msg != NULL) {
      snprintf(ui.status_msg, sizeof(ui.status_msg), "%s", msg);
    }
    valid = true;
  }
  if (mtx != NULL) {
    (void)xSemaphoreGive(mtx);
  }

  if (valid) {
    system_state_set_provision(&ui);
  }
}

/** @brief CYW43 扫描回调：过滤隐藏 SSID，按 SSID 去重并在满表时淘汰最弱。 */
static int scan_cb(void* env, const cyw43_ev_scan_result_t* result) {
  (void)env;
  if (result == NULL || result->ssid_len == 0u || result->ssid_len > 32u) {
    return 0;
  }
  char ssid[33];
  memcpy(ssid, result->ssid, result->ssid_len);
  ssid[result->ssid_len] = '\0';
  if (ssid[0] == '\0') {
    return 0;
  }

  for (int i = 0; i < s_scan_count; ++i) {
    if (strcmp(s_scan_aps[i].ssid, ssid) == 0) {
      if (result->rssi > s_scan_aps[i].rssi) {
        s_scan_aps[i].rssi = result->rssi;
      }
      return 0;
    }
  }

  int target = -1;
  if (s_scan_count < kScanMaxAps) {
    target = s_scan_count++;
  } else {
    int weakest = 0;
    for (int i = 1; i < kScanMaxAps; ++i) {
      if (s_scan_aps[i].rssi < s_scan_aps[weakest].rssi) {
        weakest = i;
      }
    }
    if (result->rssi > s_scan_aps[weakest].rssi) {
      target = weakest;
    }
  }

  if (target >= 0) {
    memcpy(s_scan_aps[target].ssid, ssid, result->ssid_len + 1u);
    s_scan_aps[target].rssi = result->rssi;
    s_scan_aps[target].auth = (uint8_t)(result->auth_mode != 0 ? 1 : 0);
  }
  return 0;
}

/** @brief 按信号强度 RSSI 降序对扫描结果数组执行原位插入排序。 */
static void sort_scan_aps_by_rssi_desc(ScanAp* aps, int count) {
  for (int i = 1; i < count; ++i) {
    const ScanAp key = aps[i];
    int j = i - 1;
    while (j >= 0 && aps[j].rssi < key.rssi) {
      aps[j + 1] = aps[j];
      --j;
    }
    aps[j + 1] = key;
  }
}

/** @brief 串行执行 Wi-Fi 扫描、按 RSSI 降序并自适应缓冲区大小输出 JSON。 */
static void format_scan_response(char* out, size_t cap) {
  if (out == NULL || cap == 0u) {
    return;
  }
  SemaphoreHandle_t mtx = scan_mutex();
  if (mtx != NULL) {
    (void)xSemaphoreTake(mtx, portMAX_DELAY);
  }

  int count = 0;
  const TickType_t now_tick = xTaskGetTickCount();
  const bool cache_fresh =
      s_has_cached_scan && ((uint32_t)(now_tick - s_last_scan_tick) <
                            pdMS_TO_TICKS(kScanCacheCooldownMs));
  if (cache_fresh) {
    count = s_cached_scan_count;
  } else {
    /* 若前一次扫描尚未完全退出，短暂等待以避免迟到回调撞入新表。 */
    for (int i = 0; i < 10 && cyw43_wifi_scan_active(&cyw43_state); ++i) {
      vTaskDelay(pdMS_TO_TICKS(100));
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

    cyw43_arch_lwip_begin();
    count = s_scan_count;
    if (count > kScanMaxAps) {
      count = kScanMaxAps;
    }
    if (count > 0) {
      memcpy(s_scan_copy, s_scan_aps, (size_t)count * sizeof(ScanAp));
    }
    cyw43_arch_lwip_end();

    sort_scan_aps_by_rssi_desc(s_scan_copy, count);
    s_cached_scan_count = count;
    s_last_scan_tick = xTaskGetTickCount();
    s_has_cached_scan = true;
  }

  cJSON* root = cJSON_CreateObject();
  cJSON* arr = (root != NULL) ? cJSON_AddArrayToObject(root, "aps") : NULL;
  if (root == NULL || arr == NULL ||
      cJSON_AddStringToObject(root, "prv", "scan_res") == NULL) {
    cJSON_Delete(root);
    if (mtx != NULL) {
      (void)xSemaphoreGive(mtx);
    }
    snprintf(out, cap, "{\"prv\":\"scan_res\",\"aps\":[]}");
    return;
  }

  for (int i = 0; i < count; ++i) {
    cJSON* item = cJSON_CreateObject();
    if (item == NULL) {
      continue;
    }
    if (cJSON_AddStringToObject(item, "ssid", s_scan_copy[i].ssid) == NULL ||
        cJSON_AddNumberToObject(item, "rssi", s_scan_copy[i].rssi) == NULL ||
        cJSON_AddNumberToObject(item, "auth", s_scan_copy[i].auth) == NULL ||
        !cJSON_AddItemToArray(arr, item)) {
      cJSON_Delete(item);
      continue;
    }
  }

  if (mtx != NULL) {
    (void)xSemaphoreGive(mtx);
  }

  /* 若缓冲区装不下全部热点，从末尾逐个丢弃最弱 RSSI 项后重试序列化。 */
  while (!cJSON_PrintPreallocated(root, out, (int)cap, 0)) {
    const int arr_size = cJSON_GetArraySize(arr);
    if (arr_size <= 0) {
      snprintf(out, cap, "{\"prv\":\"scan_res\",\"aps\":[]}");
      break;
    }
    cJSON_DeleteItemFromArray(arr, arr_size - 1);
  }
  cJSON_Delete(root);
}

bool softap_portal_start(void) {
  softap_portal_init_sync();

  uint8_t mac[6] = {0};
  (void)cyw43_hal_get_mac(CYW43_ITF_AP, mac);
  char hex4[8];
  snprintf(hex4, sizeof(hex4), "%02X%02X", mac[4], mac[5]);
  const uint32_t seed = get_rand_32();

  char ap_ssid[32];
  char otp[8];
  uint32_t gen = 0u;

  SemaphoreHandle_t mtx = portal_mutex();
  if (mtx != NULL) {
    (void)xSemaphoreTake(mtx, portMAX_DELAY);
  }
  if (s_active) {
    if (mtx != NULL) {
      (void)xSemaphoreGive(mtx);
    }
    return true;
  }
  ++s_session_gen;
  gen = s_session_gen;
  s_has_cached_scan = false;
  softap_portal_logic_init(&s_portal, hex4, seed);
  snprintf(ap_ssid, sizeof(ap_ssid), "%s", s_portal.ap_ssid);
  snprintf(otp, sizeof(otp), "%s", s_portal.otp);
  if (mtx != NULL) {
    (void)xSemaphoreGive(mtx);
  }

  cyw43_arch_enable_ap_mode(ap_ssid, NULL, CYW43_AUTH_OPEN);
  ip_addr_t gw;
  ip_addr_t mask;
  IP4_ADDR(ip_2_ip4(&gw), 192, 168, 4, 1);
  IP4_ADDR(ip_2_ip4(&mask), 255, 255, 255, 0);
  dhcp_server_init(&s_dhcp, &gw, &mask);
  if (s_dhcp.udp == NULL) {
    cyw43_arch_disable_ap_mode();
    return false;
  }

  if (mtx != NULL) {
    (void)xSemaphoreTake(mtx, portMAX_DELAY);
  }
  const bool same_gen = (s_session_gen == gen);
  if (same_gen) {
    s_active = true;
  }
  if (mtx != NULL) {
    (void)xSemaphoreGive(mtx);
  }
  if (!same_gen) {
    dhcp_server_deinit(&s_dhcp);
    cyw43_arch_disable_ap_mode();
    return false;
  }

  sync_provision_ui_for_gen(gen, kProvisionWaiting, "等待连接热点或 USB");
  printf("SoftAP 已开启：%s，配对码：%s\n", ap_ssid, otp);
  return true;
}

void softap_portal_stop_radio_only(void) {
  SemaphoreHandle_t mtx = portal_mutex();
  if (mtx != NULL) {
    (void)xSemaphoreTake(mtx, portMAX_DELAY);
  }
  const bool was_active = s_active;
  if (was_active) {
    s_active = false;
    ++s_session_gen;
  }
  if (mtx != NULL) {
    (void)xSemaphoreGive(mtx);
  }
  if (!was_active) {
    return;
  }
  dhcp_server_deinit(&s_dhcp);
  cyw43_arch_disable_ap_mode();
}

void softap_portal_stop(void) {
  softap_portal_stop_radio_only();
  system_state_exit_provision();
}

bool softap_portal_is_active(void) {
  SemaphoreHandle_t mtx = portal_mutex();
  if (mtx != NULL) {
    (void)xSemaphoreTake(mtx, portMAX_DELAY);
  }
  const bool active = s_active;
  if (mtx != NULL) {
    (void)xSemaphoreGive(mtx);
  }
  return active;
}

void softap_portal_scan_json(char* out, size_t cap) {
  format_scan_response(out, cap);
}

bool softap_portal_handle_udp(const char* data, size_t len, uint32_t src_ip_be,
                              uint16_t src_port) {
  SoftapPortalAction action;
  memset(&action, 0, sizeof(action));
  uint32_t gen = 0u;
  uint8_t wrong_attempts = 0u;
  bool handled = false;

  SemaphoreHandle_t mtx = portal_mutex();
  if (mtx != NULL) {
    (void)xSemaphoreTake(mtx, portMAX_DELAY);
  }
  if (s_active) {
    gen = s_session_gen;
    handled = softap_portal_logic_handle_json(&s_portal, data, len, s_udp_resp,
                                              sizeof(s_udp_resp), &action);
    wrong_attempts = s_portal.wrong_attempts;
  }
  if (mtx != NULL) {
    (void)xSemaphoreGive(mtx);
  }
  if (!handled) {
    return false;
  }

  if (action.type == kSoftapActionScan) {
    format_scan_response(s_udp_resp, sizeof(s_udp_resp));
    if (portal_session_valid(gen)) {
      (void)udp_listener_send_unicast(
          src_ip_be, src_port, (const uint8_t*)s_udp_resp, strlen(s_udp_resp));
    }
    return true;
  }

  if (!portal_session_valid(gen)) {
    secure_memzero(action.psk, sizeof(action.psk));
    return true;
  }

  /* 必须在切 STA 试连或锁定退出前立即单播回传应答，确保客户端收到 ACK。 */
  (void)udp_listener_send_unicast(
      src_ip_be, src_port, (const uint8_t*)s_udp_resp, strlen(s_udp_resp));

  if (!portal_session_valid(gen)) {
    secure_memzero(action.psk, sizeof(action.psk));
    return true;
  }

  if (action.type == kSoftapActionLockedOut) {
    sync_provision_ui_for_gen(gen, kProvisionLockedOut, "配对码错 5 次 已锁定");
    /* 仅请求 wifi_manager_task 执行 CYW43 模式切换，不在本任务关闭 AP。 */
    wifi_manager_request_lockout_exit();
  } else if (action.type == kSoftapActionConnect) {
    sync_provision_ui_for_gen(gen, kProvisionConnecting,
                              "正在尝试连接 Wi-Fi...");
    (void)wifi_manager_request_connect(action.ssid, action.psk, true);
  } else if (wrong_attempts > 0u) {
    sync_provision_ui_for_gen(gen, kProvisionFailed, "配对码错误 请重试");
  }
  secure_memzero(action.psk, sizeof(action.psk));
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
