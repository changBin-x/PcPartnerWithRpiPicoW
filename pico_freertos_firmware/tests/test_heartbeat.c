/**
 * @file test_heartbeat.c
 * @brief 心跳源学习状态机与 HBEAT JSON 序列化的单元测试。
 */

#include "heartbeat.h"

#include <assert.h>
#include <stdio.h>
#include <string.h>

#include "cJSON.h"

#include "system_state.h"

/* 解析并校验 HBEAT JSON 的全部字段。 */
static void assert_hbeat_json(const char* json, int expected_th,
                              const char* expected_fw, int expected_rssi,
                              int expected_mode) {
  cJSON* root = cJSON_Parse(json);
  const cJSON* item = NULL;

  assert(root != NULL);
  assert(cJSON_IsObject(root));

  item = cJSON_GetObjectItemCaseSensitive(root, "hb");
  assert(cJSON_IsNumber(item) && (item->valueint == 1));

  item = cJSON_GetObjectItemCaseSensitive(root, "th");
  assert(cJSON_IsNumber(item) && (item->valueint == expected_th));

  item = cJSON_GetObjectItemCaseSensitive(root, "fw");
  assert(cJSON_IsString(item) && (item->valuestring != NULL));
  assert(strcmp(item->valuestring, expected_fw) == 0);

  item = cJSON_GetObjectItemCaseSensitive(root, "rssi");
  assert(cJSON_IsNumber(item) && (item->valueint == expected_rssi));

  item = cJSON_GetObjectItemCaseSensitive(root, "mode");
  assert(cJSON_IsNumber(item) && (item->valueint == expected_mode));

  cJSON_Delete(root);
}

static void test_init_and_no_peer(void) {
  HeartbeatState hb;
  uint32_t out_ip = 0x12345678u;
  uint16_t out_port = 9999u;

  heartbeat_init(NULL, 0u);

  heartbeat_init(&hb, kHeartbeatDefaultIntervalMs);
  assert(!heartbeat_has_peer(&hb));
  assert(!heartbeat_has_peer(NULL));

  /* 无对端时无论定时还是强制 probe 都必须拒绝发送，绝不广播。 */
  assert(!heartbeat_should_send(&hb, 1000u, false, &out_ip, &out_port));
  assert(out_ip == 0x12345678u);
  assert(out_port == 9999u);

  assert(!heartbeat_should_send(&hb, 1000u, true, &out_ip, &out_port));
  assert(out_ip == 0x12345678u);
  assert(out_port == 9999u);

  /* interval_ms == 0 回退为 kHeartbeatDefaultIntervalMs（10000 ms）。 */
  heartbeat_init(&hb, 0u);
  assert(heartbeat_record_peer(&hb, 0x0A01A8C0u, 54321u));
  assert(heartbeat_should_send(&hb, 1000u, true, &out_ip, &out_port));
  assert(!heartbeat_should_send(&hb, 10999u, false, &out_ip, &out_port));
  assert(heartbeat_should_send(&hb, 11000u, false, &out_ip, &out_port));
}

static void test_reject_invalid_peer(void) {
  HeartbeatState hb;
  uint32_t out_ip = 0u;
  uint16_t out_port = 0u;

  heartbeat_init(&hb, kHeartbeatDefaultIntervalMs);
  assert(!heartbeat_record_peer(&hb, 0u, 54321u));
  assert(!heartbeat_has_peer(&hb));

  assert(!heartbeat_record_peer(&hb, 0xFFFFFFFFu, 54321u));
  assert(!heartbeat_has_peer(&hb));

  assert(!heartbeat_record_peer(&hb, 0x0A01A8C0u, 0u));
  assert(!heartbeat_has_peer(&hb));

  assert(!heartbeat_record_peer(NULL, 0x0A01A8C0u, 54321u));

  /* 已有合法对端后，后续非法对端不得覆盖既有对端。 */
  assert(heartbeat_record_peer(&hb, 0x0A01A8C0u, 54321u));
  assert(!heartbeat_record_peer(&hb, 0u, 12345u));
  assert(!heartbeat_record_peer(&hb, 0xFFFFFFFFu, 12345u));
  assert(!heartbeat_record_peer(&hb, 0x0B01A8C0u, 0u));
  assert(heartbeat_has_peer(&hb));
  assert(heartbeat_should_send(&hb, 500u, true, &out_ip, &out_port));
  assert(out_ip == 0x0A01A8C0u);
  assert(out_port == 54321u);
}

static void test_peer_learning_and_interval(void) {
  HeartbeatState hb;
  uint32_t out_ip = 0u;
  uint16_t out_port = 0u;

  heartbeat_init(&hb, kHeartbeatDefaultIntervalMs);
  assert(heartbeat_record_peer(&hb, 0x0A01A8C0u, 54321u));
  assert(heartbeat_has_peer(&hb));

  /* 首次定时轮询（has_sent == false 且 now_tick < interval_ms）立即发送。 */
  assert(heartbeat_should_send(&hb, 100u, false, &out_ip, &out_port));
  assert(out_ip == 0x0A01A8C0u);
  assert(out_port == 54321u);

  /* 9999 ms 内定时轮询不得重复发送。 */
  assert(!heartbeat_should_send(&hb, 10099u, false, &out_ip, &out_port));

  /* 相同对端重复记录不会重置既有发送周期。 */
  assert(heartbeat_record_peer(&hb, 0x0A01A8C0u, 54321u));
  assert(!heartbeat_should_send(&hb, 10099u, false, &out_ip, &out_port));

  /* 到达 +10000 ms 时允许定时发送。 */
  out_ip = 0u;
  out_port = 0u;
  assert(heartbeat_should_send(&hb, 10100u, false, &out_ip, &out_port));
  assert(out_ip == 0x0A01A8C0u);
  assert(out_port == 54321u);

  /* 切换新 IP 或新端口时重置 has_sent，允许下次定时轮询立即通知新对端。 */
  assert(heartbeat_record_peer(&hb, 0x0B01A8C0u, 54321u));
  out_ip = 0u;
  out_port = 0u;
  assert(heartbeat_should_send(&hb, 10101u, false, &out_ip, &out_port));
  assert(out_ip == 0x0B01A8C0u);
  assert(out_port == 54321u);

  assert(heartbeat_record_peer(&hb, 0x0B01A8C0u, 54322u));
  out_ip = 0u;
  out_port = 0u;
  assert(heartbeat_should_send(&hb, 10102u, false, &out_ip, &out_port));
  assert(out_ip == 0x0B01A8C0u);
  assert(out_port == 54322u);

  /* NULL 参数保护。 */
  assert(!heartbeat_should_send(NULL, 10102u, true, &out_ip, &out_port));
  assert(!heartbeat_should_send(&hb, 10102u, true, NULL, &out_port));
  assert(!heartbeat_should_send(&hb, 10102u, true, &out_ip, NULL));
}

static void test_tick_wrap_boundary(void) {
  HeartbeatState hb;
  uint32_t out_ip = 0u;
  uint16_t out_port = 0u;

  heartbeat_init(&hb, kHeartbeatDefaultIntervalMs);
  assert(heartbeat_record_peer(&hb, 0x0A01A8C0u, 54321u));

  assert(heartbeat_should_send(&hb, 0xFFFFFF00u, true, &out_ip, &out_port));
  assert(!heartbeat_should_send(&hb, 0xFFFFFF00u + 9999u, false, &out_ip,
                                &out_port));

  out_ip = 0u;
  out_port = 0u;
  assert(heartbeat_should_send(&hb, 0xFFFFFF00u + 10000u, false, &out_ip,
                               &out_port));
  assert(out_ip == 0x0A01A8C0u);
  assert(out_port == 54321u);
}

static void assert_format_fails_cleanly(const SystemSnapshot* snap,
                                        const char* fw, int rssi, char* buf,
                                        size_t cap) {
  memset(buf, 'X', cap);
  assert(heartbeat_format_json(snap, fw, rssi, buf, cap) < 0);
  assert(buf[0] == '\0');
}

static void test_format_json(void) {
  SystemSnapshot snap;
  char json[kHeartbeatMaxJsonBytes];
  char small[16];
  char exact_buf[kHeartbeatMaxJsonBytes];
  int len;
  int exact_len;

  memset(&snap, 0, sizeof(snap));

  /* mode == 0：处于配网模式（即使 wifi_connected 为 true 也优先报 0）。 */
  snap.ui_mode = kUiModeProvision;
  snap.theme_id = kThemeNova01;
  snap.wifi_connected = true;
  len = heartbeat_format_json(&snap, kFirmwareVersionString, -58, json,
                              sizeof(json));
  assert(len > 0);
  assert((size_t)len == strlen(json));
  assert_hbeat_json(json, (int)kThemeNova01, "1.5.0", -58, 0);

  /* mode == 1：非配网且 Wi-Fi 已连接。 */
  snap.ui_mode = kUiModeDashboard;
  snap.theme_id = kThemeNova01;
  snap.wifi_connected = true;
  len = heartbeat_format_json(&snap, "1.5.0", -58, json, sizeof(json));
  assert(len > 0);
  assert_hbeat_json(json, (int)kThemeNova01, "1.5.0", -58, 1);

  /* mode == 2：非配网且 Wi-Fi 未连接。 */
  snap.ui_mode = kUiModeClock;
  snap.theme_id = kThemeNova01;
  snap.wifi_connected = false;
  len = heartbeat_format_json(&snap, "1.5.0", -58, json, sizeof(json));
  assert(len > 0);
  assert_hbeat_json(json, (int)kThemeNova01, "1.5.0", -58, 2);

  /* 精确容量边界：cap == len 截断失败且清零，cap == len + 1 成功。 */
  assert((size_t)(len + 1) <= sizeof(exact_buf));
  assert_format_fails_cleanly(&snap, "1.5.0", -58, exact_buf, (size_t)len);
  exact_len =
      heartbeat_format_json(&snap, "1.5.0", -58, exact_buf, (size_t)len + 1u);
  assert(exact_len == len);
  assert(strcmp(exact_buf, json) == 0);

  /* 缓冲区不足、NULL、空串与非法 fw_version 字符均失败并置 out_buf[0]=='\0'。
   */
  assert_format_fails_cleanly(&snap, "1.5.0", -58, small, sizeof(small));
  assert_format_fails_cleanly(NULL, "1.5.0", -58, json, sizeof(json));
  assert_format_fails_cleanly(&snap, NULL, -58, json, sizeof(json));
  assert_format_fails_cleanly(&snap, "", -58, json, sizeof(json));
  assert_format_fails_cleanly(&snap, "1.5\"0", -58, json, sizeof(json));
  assert_format_fails_cleanly(&snap, "1.5\\0", -58, json, sizeof(json));
  assert_format_fails_cleanly(&snap, "1.5\n0", -58, json, sizeof(json));
  assert_format_fails_cleanly(&snap, "\x80", -58, json, sizeof(json));
  assert(heartbeat_format_json(&snap, "1.5.0", -58, json, 0u) < 0);
  assert(heartbeat_format_json(&snap, "1.5.0", -58, NULL, sizeof(json)) < 0);
}

int main(void) {
  test_init_and_no_peer();
  test_reject_invalid_peer();
  test_peer_learning_and_interval();
  test_tick_wrap_boundary();
  test_format_json();
  printf("test_heartbeat: ALL PASSED\n");
  return 0;
}
