/**
 * @file test_softap_portal.c
 * @brief SoftAP 配网门户纯逻辑（OTP 校验、锁定、输入校验）单元测试。
 */

#include "softap_portal.h"

#include <assert.h>
#include <stdio.h>
#include <string.h>

/** @brief 校验初始化默认后缀、配对码补零与初始状态。 */
static void test_init_defaults_and_padding(void) {
  SoftapPortal portal;

  softap_portal_logic_init(&portal, "A1B2", 583412u);
  assert(strcmp(portal.ap_ssid, "桌面伴侣-A1B2") == 0);
  assert(strcmp(portal.otp, "583412") == 0);
  assert(portal.wrong_attempts == 0u);
  assert(!portal.locked_out);

  softap_portal_logic_init(&portal, NULL, 1234u);
  assert(strcmp(portal.ap_ssid, "桌面伴侣-0000") == 0);
  assert(strcmp(portal.otp, "001234") == 0);

  softap_portal_logic_init(&portal, "", 1000007u);
  assert(strcmp(portal.ap_ssid, "桌面伴侣-0000") == 0);
  assert(strcmp(portal.otp, "000007") == 0);

  /* NULL portal 入参不得崩溃。 */
  softap_portal_logic_init(NULL, "A1B2", 1u);
}

/** @brief 用例 1：scan 指令返回扫描动作与 ack 报文。 */
static void test_scan_command(void) {
  SoftapPortal portal;
  SoftapPortalAction action;
  char resp[256];
  const char* cmd = "{\"prv\":\"scan\"} \r\n";

  softap_portal_logic_init(&portal, "A1B2", 583412u);
  assert(softap_portal_logic_handle_json(&portal, cmd, strlen(cmd), resp,
                                         sizeof(resp), &action));
  assert(action.type == kSoftapActionScan);
  assert(strcmp(resp, "{\"prv\":\"ack\",\"cmd\":\"scan\"}") == 0);
}

/** @brief 用例 2：非法 PSK 长度与非字符串类型被拒绝且不消耗 OTP 次数。 */
static void test_bad_psk_rejected_without_attempt_penalty(void) {
  SoftapPortal portal;
  SoftapPortalAction action;
  char resp[256];
  char cmd[256];
  char psk64[65];

  softap_portal_logic_init(&portal, "A1B2", 583412u);

  /* 1..7 字节短密码必须拒绝。 */
  const char* short_cases[] = {
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home\",\"psk\":\"1\","
      "\"otp\":\"583412\"}",
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home\",\"psk\":\"123\","
      "\"otp\":\"583412\"}",
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home\",\"psk\":\"1234567\","
      "\"otp\":\"583412\"}",
  };
  for (size_t i = 0u; i < sizeof(short_cases) / sizeof(short_cases[0]); ++i) {
    assert(softap_portal_logic_handle_json(&portal, short_cases[i],
                                           strlen(short_cases[i]), resp,
                                           sizeof(resp), &action));
    assert(action.type == kSoftapActionNone);
    assert(strstr(resp, "\"err\":\"bad_psk\"") != NULL);
    assert(portal.wrong_attempts == 0u);
  }

  /* 64 字节超长密码必须拒绝。 */
  memset(psk64, 'a', 64u);
  psk64[64] = '\0';
  snprintf(cmd, sizeof(cmd),
           "{\"prv\":\"set_wifi\",\"ssid\":\"Home\",\"psk\":\"%s\","
           "\"otp\":\"583412\"}",
           psk64);
  assert(softap_portal_logic_handle_json(&portal, cmd, strlen(cmd), resp,
                                         sizeof(resp), &action));
  assert(action.type == kSoftapActionNone);
  assert(strstr(resp, "\"err\":\"bad_psk\"") != NULL);
  assert(portal.wrong_attempts == 0u);

  /* 非字符串/非 null 类型（数字、布尔、对象、数组）必须拒绝，防类型混淆。 */
  const char* type_cases[] = {
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home\",\"psk\":12345678,"
      "\"otp\":\"583412\"}",
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home\",\"psk\":true,"
      "\"otp\":\"583412\"}",
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home\",\"psk\":{},"
      "\"otp\":\"583412\"}",
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home\",\"psk\":[],"
      "\"otp\":\"583412\"}",
  };
  for (size_t i = 0u; i < sizeof(type_cases) / sizeof(type_cases[0]); ++i) {
    assert(softap_portal_logic_handle_json(&portal, type_cases[i],
                                           strlen(type_cases[i]), resp,
                                           sizeof(resp), &action));
    assert(action.type == kSoftapActionNone);
    assert(strstr(resp, "\"err\":\"bad_psk\"") != NULL);
    assert(portal.wrong_attempts == 0u);
  }
}

/** @brief 用例 3：非法 SSID（空、超 32 字节、非字符串）被拒绝且不扣次数。 */
static void test_bad_ssid_rejected_without_attempt_penalty(void) {
  SoftapPortal portal;
  SoftapPortalAction action;
  char resp[256];
  char cmd[256];
  char ssid33[34];

  softap_portal_logic_init(&portal, "A1B2", 583412u);

  const char* bad_cases[] = {
      "{\"prv\":\"set_wifi\",\"ssid\":\"\",\"psk\":\"12345678\","
      "\"otp\":\"583412\"}",
      "{\"prv\":\"set_wifi\",\"psk\":\"12345678\",\"otp\":\"583412\"}",
      "{\"prv\":\"set_wifi\",\"ssid\":12345,\"psk\":\"12345678\","
      "\"otp\":\"583412\"}",
  };
  for (size_t i = 0u; i < sizeof(bad_cases) / sizeof(bad_cases[0]); ++i) {
    assert(softap_portal_logic_handle_json(&portal, bad_cases[i],
                                           strlen(bad_cases[i]), resp,
                                           sizeof(resp), &action));
    assert(action.type == kSoftapActionNone);
    assert(strstr(resp, "\"err\":\"bad_ssid\"") != NULL);
    assert(portal.wrong_attempts == 0u);
  }

  memset(ssid33, 'S', 33u);
  ssid33[33] = '\0';
  snprintf(cmd, sizeof(cmd),
           "{\"prv\":\"set_wifi\",\"ssid\":\"%s\",\"psk\":\"12345678\","
           "\"otp\":\"583412\"}",
           ssid33);
  assert(softap_portal_logic_handle_json(&portal, cmd, strlen(cmd), resp,
                                         sizeof(resp), &action));
  assert(action.type == kSoftapActionNone);
  assert(strstr(resp, "\"err\":\"bad_ssid\"") != NULL);
  assert(portal.wrong_attempts == 0u);
}

/** @brief 用例 4 & 5：错 4 次递减 left，第 5 次锁定，锁定后仍允许 scan。 */
static void test_otp_lockout_and_persistence(void) {
  SoftapPortal portal;
  SoftapPortalAction action;
  char resp[256];

  softap_portal_logic_init(&portal, "A1B2", 583412u);

  const char* wrong_otps[4] = {
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home\",\"psk\":\"12345678\","
      "\"otp\":\"000000\"}",
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home\",\"psk\":\"12345678\","
      "\"otp\":\"12345a\"}",
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home\",\"psk\":\"12345678\","
      "\"otp\":1234.5}",
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home\",\"psk\":\"12345678\","
      "\"otp\":1000000}",
  };

  for (int i = 0; i < 4; ++i) {
    char expect_left[32];
    snprintf(expect_left, sizeof(expect_left), "\"left\":%u",
             (unsigned)(kSoftapMaxWrongOtpAttempts - (uint8_t)(i + 1)));
    assert(softap_portal_logic_handle_json(&portal, wrong_otps[i],
                                           strlen(wrong_otps[i]), resp,
                                           sizeof(resp), &action));
    assert(action.type == kSoftapActionNone);
    assert(strstr(resp, "\"err\":\"bad_otp\"") != NULL);
    assert(strstr(resp, expect_left) != NULL);
    assert(!portal.locked_out);
    assert(portal.wrong_attempts == (uint8_t)(i + 1));
  }

  /* 第 5 次错误触发锁定。 */
  const char* fifth_bad =
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home\",\"psk\":\"12345678\"}";
  assert(softap_portal_logic_handle_json(&portal, fifth_bad, strlen(fifth_bad),
                                         resp, sizeof(resp), &action));
  assert(action.type == kSoftapActionLockedOut);
  assert(portal.locked_out);
  assert(portal.wrong_attempts == kSoftapMaxWrongOtpAttempts);
  assert(strstr(resp, "\"err\":\"locked\"") != NULL);

  /* 锁定后即便携带正确 OTP 也必须拒绝且不再触发 LockedOut 动作。 */
  const char* locked_ok =
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home\",\"psk\":\"12345678\","
      "\"otp\":\"583412\"}";
  assert(softap_portal_logic_handle_json(&portal, locked_ok, strlen(locked_ok),
                                         resp, sizeof(resp), &action));
  assert(action.type == kSoftapActionNone);
  assert(portal.locked_out);
  assert(strstr(resp, "\"err\":\"locked\"") != NULL);

  /* 锁定期间只读 scan 指令仍允许执行。 */
  const char* scan_cmd = "{\"prv\":\"scan\"}";
  assert(softap_portal_logic_handle_json(&portal, scan_cmd, strlen(scan_cmd),
                                         resp, sizeof(resp), &action));
  assert(action.type == kSoftapActionScan);
  assert(strcmp(resp, "{\"prv\":\"ack\",\"cmd\":\"scan\"}") == 0);
}

/** @brief 用例 6：合法 set_wifi（WPA2、开放网络、数字 0/普通 OTP）与清零。 */
static void test_valid_set_wifi_variants(void) {
  SoftapPortal portal;
  SoftapPortalAction action;
  char resp[256];

  softap_portal_logic_init(&portal, "C3D4", 1234u);
  assert(strcmp(portal.otp, "001234") == 0);

  /* 先制造 2 次失败，再验证成功后 wrong_attempts 归零。 */
  const char* bad_cmd =
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home\",\"psk\":\"pass123456\","
      "\"otp\":\"111111\"}";
  assert(softap_portal_logic_handle_json(&portal, bad_cmd, strlen(bad_cmd),
                                         resp, sizeof(resp), &action));
  assert(softap_portal_logic_handle_json(&portal, bad_cmd, strlen(bad_cmd),
                                         resp, sizeof(resp), &action));
  assert(portal.wrong_attempts == 2u);

  /* 6a. 标准 WPA2 + 字符串 OTP。 */
  const char* ok_wpa2 =
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home-2.4G\",\"psk\":\"pass123456\","
      "\"otp\":\"001234\"}";
  assert(softap_portal_logic_handle_json(&portal, ok_wpa2, strlen(ok_wpa2),
                                         resp, sizeof(resp), &action));
  assert(action.type == kSoftapActionConnect);
  assert(strcmp(action.ssid, "Home-2.4G") == 0);
  assert(strcmp(action.psk, "pass123456") == 0);
  assert(strstr(resp, "\"status\":\"connecting\"") != NULL);
  assert(portal.wrong_attempts == 0u);

  /* 6b. 开放网络（空字符串 psk）+ 数字 OTP。 */
  const char* ok_open_empty =
      "{\"prv\":\"set_wifi\",\"ssid\":\"CafeFree\",\"psk\":\"\",\"otp\":1234}";
  assert(softap_portal_logic_handle_json(&portal, ok_open_empty,
                                         strlen(ok_open_empty), resp,
                                         sizeof(resp), &action));
  assert(action.type == kSoftapActionConnect);
  assert(strcmp(action.ssid, "CafeFree") == 0);
  assert(action.psk[0] == '\0');
  assert(strstr(resp, "\"status\":\"connecting\"") != NULL);

  /* 6c. 开放网络（省略 psk 与 null psk）及 32/63 字节边界。 */
  const char* ok_open_omitted =
      "{\"prv\":\"set_wifi\",\"ssid\":\"OpenNoPsk\",\"otp\":\"001234\"}";
  assert(softap_portal_logic_handle_json(&portal, ok_open_omitted,
                                         strlen(ok_open_omitted), resp,
                                         sizeof(resp), &action));
  assert(action.type == kSoftapActionConnect);
  assert(strcmp(action.ssid, "OpenNoPsk") == 0);
  assert(action.psk[0] == '\0');

  const char* ok_open_null =
      "{\"prv\":\"set_wifi\",\"ssid\":\"OpenNull\",\"psk\":null,"
      "\"otp\":\"001234\"}";
  assert(softap_portal_logic_handle_json(&portal, ok_open_null,
                                         strlen(ok_open_null), resp,
                                         sizeof(resp), &action));
  assert(action.type == kSoftapActionConnect);
  assert(strcmp(action.ssid, "OpenNull") == 0);
  assert(action.psk[0] == '\0');

  char ssid32[33];
  char psk63[64];
  char max_cmd[256];
  memset(ssid32, 'A', 32u);
  ssid32[32] = '\0';
  memset(psk63, 'B', 63u);
  psk63[63] = '\0';
  snprintf(max_cmd, sizeof(max_cmd),
           "{\"prv\":\"set_wifi\",\"ssid\":\"%s\",\"psk\":\"%s\","
           "\"otp\":\"001234\"}",
           ssid32, psk63);
  assert(softap_portal_logic_handle_json(&portal, max_cmd, strlen(max_cmd),
                                         resp, sizeof(resp), &action));
  assert(action.type == kSoftapActionConnect);
  assert(strcmp(action.ssid, ssid32) == 0);
  assert(strcmp(action.psk, psk63) == 0);

  /* 6d. 数字 0 必须匹配补零后的 "000000"。 */
  softap_portal_logic_init(&portal, "00FF", 1000000u);
  assert(strcmp(portal.otp, "000000") == 0);
  const char* ok_zero_otp =
      "{\"prv\":\"set_wifi\",\"ssid\":\"ZeroNet\",\"psk\":\"12345678\","
      "\"otp\":0}";
  assert(softap_portal_logic_handle_json(
      &portal, ok_zero_otp, strlen(ok_zero_otp), resp, sizeof(resp), &action));
  assert(action.type == kSoftapActionConnect);
  assert(strcmp(action.ssid, "ZeroNet") == 0);
  assert(strcmp(action.psk, "12345678") == 0);
}

/** @brief 用例 7 & 8：禁止恢复出厂、未知指令、内嵌 NUL 与畸形报文拒绝。 */
static void test_forbidden_unknown_and_malformed(void) {
  SoftapPortal portal;
  SoftapPortalAction action;
  char resp[256];

  softap_portal_logic_init(&portal, "A1B2", 583412u);

  /* 网络侧禁止 factory_reset。 */
  const char* rst_cmd = "{\"prv\":\"factory_reset\"}";
  assert(softap_portal_logic_handle_json(&portal, rst_cmd, strlen(rst_cmd),
                                         resp, sizeof(resp), &action));
  assert(action.type == kSoftapActionNone);
  assert(strstr(resp, "\"err\":\"forbidden\"") != NULL);

  /* 未知指令返回 unknown_cmd。 */
  const char* unk_cmd = "{\"prv\":\"reboot\"}";
  assert(softap_portal_logic_handle_json(&portal, unk_cmd, strlen(unk_cmd),
                                         resp, sizeof(resp), &action));
  assert(action.type == kSoftapActionNone);
  assert(strstr(resp, "\"err\":\"unknown_cmd\"") != NULL);

  /* 畸形 JSON、尾部垃圾、非对象、缺 prv 均返回 false。 */
  const char* invalid_cases[] = {
      "not json",
      "{bad",
      "[]",
      "\"scan\"",
      "{}",
      "{\"prv\":123}",
      "{\"c\":\"probe\"}",
      "{\"prv\":\"scan\"}GARBAGE",
      "{\"prv\":\"scan\"} {}",
  };
  for (size_t i = 0u; i < sizeof(invalid_cases) / sizeof(invalid_cases[0]);
       ++i) {
    assert(!softap_portal_logic_handle_json(&portal, invalid_cases[i],
                                            strlen(invalid_cases[i]), resp,
                                            sizeof(resp), &action));
  }

  /* 开头、token 间、字符串内部与尾部的内嵌 NUL 均必须拒绝。 */
  const char nul_start[] = "\0{\"prv\":\"scan\"}";
  assert(!softap_portal_logic_handle_json(
      &portal, nul_start, sizeof(nul_start) - 1u, resp, sizeof(resp), &action));

  const char nul_inter[] = "{\"prv\":\"scan\"\0}";
  assert(!softap_portal_logic_handle_json(
      &portal, nul_inter, sizeof(nul_inter) - 1u, resp, sizeof(resp), &action));

  const char nul_in_str[] =
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home\0Evil\",\"psk\":\"12345678\","
      "\"otp\":\"583412\"}";
  assert(!softap_portal_logic_handle_json(&portal, nul_in_str,
                                          sizeof(nul_in_str) - 1u, resp,
                                          sizeof(resp), &action));

  const char trailing_nul[] = "{\"prv\":\"scan\"}\0";
  assert(!softap_portal_logic_handle_json(&portal, trailing_nul,
                                          sizeof(trailing_nul) - 1u, resp,
                                          sizeof(resp), &action));

  /* 非法入参必须返回 false。 */
  assert(!softap_portal_logic_handle_json(NULL, rst_cmd, strlen(rst_cmd), resp,
                                          sizeof(resp), &action));
  assert(!softap_portal_logic_handle_json(&portal, NULL, 10u, resp,
                                          sizeof(resp), &action));
  assert(!softap_portal_logic_handle_json(&portal, rst_cmd, 0u, resp,
                                          sizeof(resp), &action));
  assert(!softap_portal_logic_handle_json(&portal, rst_cmd, strlen(rst_cmd),
                                          NULL, sizeof(resp), &action));
  assert(!softap_portal_logic_handle_json(&portal, rst_cmd, strlen(rst_cmd),
                                          resp, 0u, &action));
  assert(!softap_portal_logic_handle_json(&portal, rst_cmd, strlen(rst_cmd),
                                          resp, sizeof(resp), NULL));
}

/** @brief 覆盖宿主机桩函数行为，确保宿主链接与基础契约稳定。 */
static void test_host_stubs(void) {
  char scan_buf[64];

  softap_portal_init_sync();
  assert(!softap_portal_start());
  assert(!softap_portal_is_active());
  softap_portal_stop_radio_only();
  softap_portal_stop();

  memset(scan_buf, 0x5A, sizeof(scan_buf));
  softap_portal_scan_json(scan_buf, sizeof(scan_buf));
  assert(strcmp(scan_buf, "{\"prv\":\"scan_res\",\"aps\":[]}") == 0);
  softap_portal_scan_json(NULL, sizeof(scan_buf));
  softap_portal_scan_json(scan_buf, 0u);

  assert(
      !softap_portal_handle_udp("{\"prv\":\"scan\"}", 14u, 0x0104A8C0u, 8765u));
}

int main(void) {
  printf("== test_softap_portal ==\n");
  test_init_defaults_and_padding();
  test_scan_command();
  test_bad_psk_rejected_without_attempt_penalty();
  test_bad_ssid_rejected_without_attempt_penalty();
  test_otp_lockout_and_persistence();
  test_valid_set_wifi_variants();
  test_forbidden_unknown_and_malformed();
  test_host_stubs();
  printf("PASS: test_softap_portal\n");
  return 0;
}
