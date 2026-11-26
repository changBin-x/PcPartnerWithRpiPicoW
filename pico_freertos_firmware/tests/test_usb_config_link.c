/**
 * @file test_usb_config_link.c
 * @brief USB CDC JSON Line 配网通道纯逻辑分发与边界校验单元测试。
 */

#include "usb_config_link.h"

#include <assert.h>
#include <stdio.h>
#include <string.h>

/** @brief 记录各桩回调调用次数与最近一次入参，供断言校验。 */
typedef struct {
  int info_calls;
  int scan_calls;
  int set_wifi_calls;
  int reset_calls;
  bool set_wifi_ret;
  bool reset_ret;
  size_t last_scan_cap;
  char last_ssid[64];
  char last_psk[128];
} MockState;

static MockState s_mock;

/** @brief 重置桩状态并设定默认返回值。 */
static void reset_mock(bool set_wifi_ret, bool reset_ret) {
  memset(&s_mock, 0, sizeof(s_mock));
  s_mock.set_wifi_ret = set_wifi_ret;
  s_mock.reset_ret = reset_ret;
}

/** @brief 桩：返回模拟设备信息 JSON。 */
static void mock_on_info(char* out_json, size_t cap) {
  ++s_mock.info_calls;
  snprintf(out_json, cap,
           "{\"prv\":\"info\",\"fw\":\"1.5.0\",\"mac\":\"AABBCCDDEEFF\","
           "\"wifi\":true,\"th\":1,\"rssi\":-52}");
}

/** @brief 桩：返回模拟扫描结果 JSON。 */
static void mock_on_scan(char* out_json, size_t cap) {
  ++s_mock.scan_calls;
  s_mock.last_scan_cap = cap;
  snprintf(out_json, cap,
           "{\"prv\":\"scan_res\",\"aps\":[{\"ssid\":\"Home\","
           "\"rssi\":-45,\"auth\":1}]}");
}

/** @brief 桩：返回空列表扫描结果并记录收到的输出缓冲容量。 */
static void mock_on_scan_empty_list(char* out_json, size_t cap) {
  ++s_mock.scan_calls;
  s_mock.last_scan_cap = cap;
  snprintf(out_json, cap, "{\"prv\":\"scan_res\",\"aps\":[]}");
}

/** @brief 桩：写入空串，模拟回调未产出任何正文。 */
static void mock_on_empty(char* out_json, size_t cap) {
  if (out_json != NULL && cap > 0u) {
    out_json[0] = '\0';
  }
}

/** @brief 桩：记录 Wi-Fi 凭据并返回预设受理结果。 */
static bool mock_on_set_wifi(const char* ssid, const char* psk) {
  ++s_mock.set_wifi_calls;
  snprintf(s_mock.last_ssid, sizeof(s_mock.last_ssid), "%s", ssid);
  snprintf(s_mock.last_psk, sizeof(s_mock.last_psk), "%s", psk);
  return s_mock.set_wifi_ret;
}

/** @brief 桩：记录恢复出厂调用并返回预设结果。 */
static bool mock_on_factory_reset(void) {
  ++s_mock.reset_calls;
  return s_mock.reset_ret;
}

/** @brief 构造完整的默认桩回调表。 */
static UsbConfigCallbacks make_default_callbacks(void) {
  UsbConfigCallbacks cb = {
      .on_info = mock_on_info,
      .on_scan = mock_on_scan,
      .on_set_wifi = mock_on_set_wifi,
      .on_factory_reset = mock_on_factory_reset,
  };
  return cb;
}

/** @brief 用例 1：普通日志与非配网 JSON 噪声一律忽略并返回 false。 */
static void test_non_json_and_noise_ignored(void) {
  const UsbConfigCallbacks cb = make_default_callbacks();
  char resp[512];
  const char* noise_cases[] = {
      "random log",
      "Pico reset cause: power_on",
      "{bad",
      "[]",
      "\"info\"",
      "{}",
      "{\"prv\":123}",
      "{\"c\":\"probe\"}",
      "{\"prv\":\"info\"}GARBAGE",
      "{\"prv\":\"info\"} {}",
  };

  reset_mock(true, true);
  for (size_t i = 0u; i < sizeof(noise_cases) / sizeof(noise_cases[0]); ++i) {
    memset(resp, 0x5A, sizeof(resp));
    assert(!usb_config_link_process_line(noise_cases[i], strlen(noise_cases[i]),
                                         &cb, resp, sizeof(resp)));
    assert(resp[0] == '\0');
  }
  assert(s_mock.info_calls == 0);
  assert(s_mock.scan_calls == 0);
  assert(s_mock.set_wifi_calls == 0);
  assert(s_mock.reset_calls == 0);
}

/** @brief 用例 2：info 指令调用 on_info 并封装 "@PRV:" 帧头。 */
static void test_info_command(void) {
  const UsbConfigCallbacks cb = make_default_callbacks();
  char resp[512];
  const char* line = "{\"prv\":\"info\"} \r\n";

  reset_mock(true, true);
  assert(usb_config_link_process_line(line, strlen(line), &cb, resp,
                                      sizeof(resp)));
  assert(s_mock.info_calls == 1);
  assert(strncmp(resp, "@PRV:", 5u) == 0);
  assert(strstr(resp, "\"fw\":\"1.5.0\"") != NULL);
  assert(strstr(resp, "\"mac\":\"AABBCCDDEEFF\"") != NULL);
}

/** @brief 用例 3：scan 指令调用 on_scan 并回传 "@PRV:" + scan_res。 */
static void test_scan_command(void) {
  const UsbConfigCallbacks cb = make_default_callbacks();
  char resp[512];
  const char* line = "{\"prv\":\"scan\"}";

  reset_mock(true, true);
  assert(usb_config_link_process_line(line, strlen(line), &cb, resp,
                                      sizeof(resp)));
  assert(s_mock.scan_calls == 1);
  assert(strncmp(resp, "@PRV:", 5u) == 0);
  assert(strstr(resp, "\"scan_res\"") != NULL);
}

/** @brief 用例 4：set_wifi 免 OTP，支持 WPA2、开放网络与 busy 错误。 */
static void test_set_wifi_variants_and_busy(void) {
  const UsbConfigCallbacks cb = make_default_callbacks();
  char resp[512];

  /* 4a. WPA2（无 otp 字段）。 */
  reset_mock(true, true);
  const char* wpa2 =
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home-2.4G\",\"psk\":\"pass123456\"}";
  assert(usb_config_link_process_line(wpa2, strlen(wpa2), &cb, resp,
                                      sizeof(resp)));
  assert(s_mock.set_wifi_calls == 1);
  assert(strcmp(s_mock.last_ssid, "Home-2.4G") == 0);
  assert(strcmp(s_mock.last_psk, "pass123456") == 0);
  assert(strncmp(resp, "@PRV:", 5u) == 0);
  assert(strstr(resp, "\"status\":\"connecting\"") != NULL);

  /* 4b. 开放网络：空字符串 psk。 */
  reset_mock(true, true);
  const char* open_empty =
      "{\"prv\":\"set_wifi\",\"ssid\":\"CafeFree\",\"psk\":\"\"}";
  assert(usb_config_link_process_line(open_empty, strlen(open_empty), &cb, resp,
                                      sizeof(resp)));
  assert(s_mock.set_wifi_calls == 1);
  assert(strcmp(s_mock.last_ssid, "CafeFree") == 0);
  assert(s_mock.last_psk[0] == '\0');
  assert(strstr(resp, "\"status\":\"connecting\"") != NULL);

  /* 4c. 开放网络：省略 psk 字段。 */
  reset_mock(true, true);
  const char* open_omit = "{\"prv\":\"set_wifi\",\"ssid\":\"OpenNoPsk\"}";
  assert(usb_config_link_process_line(open_omit, strlen(open_omit), &cb, resp,
                                      sizeof(resp)));
  assert(s_mock.set_wifi_calls == 1);
  assert(strcmp(s_mock.last_ssid, "OpenNoPsk") == 0);
  assert(s_mock.last_psk[0] == '\0');
  assert(strstr(resp, "\"status\":\"connecting\"") != NULL);

  /* 4d. 开放网络：psk 为 JSON null。 */
  reset_mock(true, true);
  const char* open_null =
      "{\"prv\":\"set_wifi\",\"ssid\":\"OpenNull\",\"psk\":null}";
  assert(usb_config_link_process_line(open_null, strlen(open_null), &cb, resp,
                                      sizeof(resp)));
  assert(s_mock.set_wifi_calls == 1);
  assert(strcmp(s_mock.last_ssid, "OpenNull") == 0);
  assert(s_mock.last_psk[0] == '\0');
  assert(strstr(resp, "\"status\":\"connecting\"") != NULL);

  /* 4e. 最小与最大长度边界：1+8 字节及 32+63 字节 SSID/PSK。 */
  reset_mock(true, true);
  const char* min_line =
      "{\"prv\":\"set_wifi\",\"ssid\":\"A\",\"psk\":\"12345678\"}";
  assert(usb_config_link_process_line(min_line, strlen(min_line), &cb, resp,
                                      sizeof(resp)));
  assert(s_mock.set_wifi_calls == 1);
  assert(strcmp(s_mock.last_ssid, "A") == 0);
  assert(strcmp(s_mock.last_psk, "12345678") == 0);
  assert(strstr(resp, "\"status\":\"connecting\"") != NULL);

  /* JSON 转义字符：SSID 与 PSK 中的 \" 与 \\ 正确解码。 */
  reset_mock(true, true);
  const char* esc_line =
      "{\"prv\":\"set_wifi\",\"ssid\":\"A\\\"B\\\\C\","
      "\"psk\":\"12\\\"34\\\\5678\"}";
  assert(usb_config_link_process_line(esc_line, strlen(esc_line), &cb, resp,
                                      sizeof(resp)));
  assert(s_mock.set_wifi_calls == 1);
  assert(strcmp(s_mock.last_ssid, "A\"B\\C") == 0);
  assert(strcmp(s_mock.last_psk, "12\"34\\5678") == 0);
  assert(strstr(resp, "\"status\":\"connecting\"") != NULL);

  char ssid32[33];
  char psk63[64];
  char max_line[256];
  memset(ssid32, 'S', 32u);
  ssid32[32] = '\0';
  memset(psk63, 'P', 63u);
  psk63[63] = '\0';
  snprintf(max_line, sizeof(max_line),
           "{\"prv\":\"set_wifi\",\"ssid\":\"%s\",\"psk\":\"%s\"}", ssid32,
           psk63);
  reset_mock(true, true);
  assert(usb_config_link_process_line(max_line, strlen(max_line), &cb, resp,
                                      sizeof(resp)));
  assert(s_mock.set_wifi_calls == 1);
  assert(strcmp(s_mock.last_ssid, ssid32) == 0);
  assert(strcmp(s_mock.last_psk, psk63) == 0);
  assert(strstr(resp, "\"status\":\"connecting\"") != NULL);

  /* 4f. 回调返回 false 或为 NULL 时回复 busy。 */
  reset_mock(false, true);
  assert(usb_config_link_process_line(wpa2, strlen(wpa2), &cb, resp,
                                      sizeof(resp)));
  assert(s_mock.set_wifi_calls == 1);
  assert(strncmp(resp, "@PRV:", 5u) == 0);
  assert(strstr(resp, "\"err\":\"busy\"") != NULL);

  UsbConfigCallbacks no_wifi_cb = cb;
  no_wifi_cb.on_set_wifi = NULL;
  assert(usb_config_link_process_line(wpa2, strlen(wpa2), &no_wifi_cb, resp,
                                      sizeof(resp)));
  assert(strstr(resp, "\"err\":\"busy\"") != NULL);
}

/** @brief 用例 5：USB 通道允许 factory_reset 并按回调返回值回传 ok/err。 */
static void test_factory_reset_command(void) {
  const UsbConfigCallbacks cb = make_default_callbacks();
  char resp[512];
  const char* line = "{\"prv\":\"factory_reset\"}";

  reset_mock(true, true);
  assert(usb_config_link_process_line(line, strlen(line), &cb, resp,
                                      sizeof(resp)));
  assert(s_mock.reset_calls == 1);
  assert(strcmp(resp,
                "@PRV:{\"prv\":\"ack\",\"cmd\":\"factory_reset\","
                "\"status\":\"ok\"}") == 0);

  reset_mock(true, false);
  assert(usb_config_link_process_line(line, strlen(line), &cb, resp,
                                      sizeof(resp)));
  assert(s_mock.reset_calls == 1);
  assert(strcmp(resp,
                "@PRV:{\"prv\":\"ack\",\"cmd\":\"factory_reset\","
                "\"status\":\"err\"}") == 0);

  UsbConfigCallbacks no_reset_cb = cb;
  no_reset_cb.on_factory_reset = NULL;
  assert(usb_config_link_process_line(line, strlen(line), &no_reset_cb, resp,
                                      sizeof(resp)));
  assert(strstr(resp, "\"status\":\"err\"") != NULL);
}

/** @brief 用例 6a：非法 SSID / PSK 与未知指令的安全校验。 */
static void test_validation_and_unknown_cmd(void) {
  const UsbConfigCallbacks cb = make_default_callbacks();
  char resp[512];
  char cmd[256];
  char ssid33[34];
  char psk64[65];

  /* 非法 SSID：空串、缺失、非字符串、33 字节超长。 */
  reset_mock(true, true);
  const char* bad_ssids[] = {
      "{\"prv\":\"set_wifi\",\"ssid\":\"\",\"psk\":\"12345678\"}",
      "{\"prv\":\"set_wifi\",\"psk\":\"12345678\"}",
      "{\"prv\":\"set_wifi\",\"ssid\":12345,\"psk\":\"12345678\"}",
      "{\"prv\":\"set_wifi\",\"ssid\":null,\"psk\":\"12345678\"}",
  };
  for (size_t i = 0u; i < sizeof(bad_ssids) / sizeof(bad_ssids[0]); ++i) {
    assert(usb_config_link_process_line(bad_ssids[i], strlen(bad_ssids[i]), &cb,
                                        resp, sizeof(resp)));
    assert(strncmp(resp, "@PRV:", 5u) == 0);
    assert(strstr(resp, "\"err\":\"bad_ssid\"") != NULL);
  }
  memset(ssid33, 'A', 33u);
  ssid33[33] = '\0';
  snprintf(cmd, sizeof(cmd),
           "{\"prv\":\"set_wifi\",\"ssid\":\"%s\",\"psk\":\"12345678\"}",
           ssid33);
  assert(
      usb_config_link_process_line(cmd, strlen(cmd), &cb, resp, sizeof(resp)));
  assert(strstr(resp, "\"err\":\"bad_ssid\"") != NULL);
  assert(s_mock.set_wifi_calls == 0);

  /* 非法 PSK：1..7 字节、64 字节、非字符串类型混淆。 */
  const char* bad_psks[] = {
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home\",\"psk\":\"1\"}",
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home\",\"psk\":\"1234567\"}",
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home\",\"psk\":12345678}",
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home\",\"psk\":true}",
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home\",\"psk\":{}}",
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home\",\"psk\":[]}",
  };
  for (size_t i = 0u; i < sizeof(bad_psks) / sizeof(bad_psks[0]); ++i) {
    assert(usb_config_link_process_line(bad_psks[i], strlen(bad_psks[i]), &cb,
                                        resp, sizeof(resp)));
    assert(strncmp(resp, "@PRV:", 5u) == 0);
    assert(strstr(resp, "\"err\":\"bad_psk\"") != NULL);
  }
  memset(psk64, 'B', 64u);
  psk64[64] = '\0';
  snprintf(cmd, sizeof(cmd),
           "{\"prv\":\"set_wifi\",\"ssid\":\"Home\",\"psk\":\"%s\"}", psk64);
  assert(
      usb_config_link_process_line(cmd, strlen(cmd), &cb, resp, sizeof(resp)));
  assert(strstr(resp, "\"err\":\"bad_psk\"") != NULL);
  assert(s_mock.set_wifi_calls == 0);

  /* 未知指令返回 unknown_cmd。 */
  const char* unk = "{\"prv\":\"reboot\"}";
  assert(
      usb_config_link_process_line(unk, strlen(unk), &cb, resp, sizeof(resp)));
  assert(strcmp(resp, "@PRV:{\"prv\":\"err\",\"err\":\"unknown_cmd\"}") == 0);
}

/** @brief 用例 6b：内嵌 NUL、非法入参、缓冲截断拒绝、缺失回调与宿主桩。 */
static void test_security_and_boundary_guards(void) {
  const UsbConfigCallbacks cb = make_default_callbacks();
  char resp[512];

  /* 内嵌 NUL 无论位于开头、中间、字符串内还是尾部均必须拒绝。 */
  const char nul_start[] = "\0{\"prv\":\"info\"}";
  assert(!usb_config_link_process_line(nul_start, sizeof(nul_start) - 1u, &cb,
                                       resp, sizeof(resp)));

  const char nul_mid[] = "{\"prv\":\"info\"\0}";
  assert(!usb_config_link_process_line(nul_mid, sizeof(nul_mid) - 1u, &cb, resp,
                                       sizeof(resp)));

  const char nul_str[] =
      "{\"prv\":\"set_wifi\",\"ssid\":\"Home\0Evil\",\"psk\":\"12345678\"}";
  assert(!usb_config_link_process_line(nul_str, sizeof(nul_str) - 1u, &cb, resp,
                                       sizeof(resp)));

  const char nul_tail[] = "{\"prv\":\"info\"}\0";
  assert(!usb_config_link_process_line(nul_tail, sizeof(nul_tail) - 1u, &cb,
                                       resp, sizeof(resp)));

  /* 非法入参（NULL 指针、零长度、过小缓冲区）返回 false。 */
  const char* info_line = "{\"prv\":\"info\"}";
  assert(!usb_config_link_process_line(NULL, 10u, &cb, resp, sizeof(resp)));
  assert(!usb_config_link_process_line(info_line, 0u, &cb, resp, sizeof(resp)));
  assert(!usb_config_link_process_line(info_line, strlen(info_line), NULL, resp,
                                       sizeof(resp)));
  assert(!usb_config_link_process_line(info_line, strlen(info_line), &cb, NULL,
                                       sizeof(resp)));
  assert(!usb_config_link_process_line(info_line, strlen(info_line), &cb, resp,
                                       15u));

  /* 输出缓冲区不足容纳完整 "@PRV:..." 时拒绝输出并清空首字节。 */
  char tiny_resp[20];
  memset(tiny_resp, 0x5A, sizeof(tiny_resp));
  assert(!usb_config_link_process_line(info_line, strlen(info_line), &cb,
                                       tiny_resp, sizeof(tiny_resp)));
  assert(tiny_resp[0] == '\0');

  /* info / scan 回调缺失或输出空串时返回 false。 */
  const UsbConfigCallbacks empty_cb = {0};
  const char* scan_line = "{\"prv\":\"scan\"}";
  assert(!usb_config_link_process_line(info_line, strlen(info_line), &empty_cb,
                                       resp, sizeof(resp)));
  assert(!usb_config_link_process_line(scan_line, strlen(scan_line), &empty_cb,
                                       resp, sizeof(resp)));

  const UsbConfigCallbacks blank_cb = {
      .on_info = mock_on_empty,
      .on_scan = mock_on_empty,
      .on_set_wifi = NULL,
      .on_factory_reset = NULL,
  };
  assert(!usb_config_link_process_line(info_line, strlen(info_line), &blank_cb,
                                       resp, sizeof(resp)));
  assert(!usb_config_link_process_line(scan_line, strlen(scan_line), &blank_cb,
                                       resp, sizeof(resp)));

  /* 非 NUL 结尾输入切片严格按 len 截断，忽略后续垃圾字节。 */
  reset_mock(true, true);
  const char* slice = "{\"prv\":\"info\"}GARBAGE";
  assert(usb_config_link_process_line(slice, 14u, &cb, resp, sizeof(resp)));
  assert(s_mock.info_calls == 1);
  assert(strncmp(resp, "@PRV:", 5u) == 0);
  assert(strstr(resp, "\"fw\":\"1.5.0\"") != NULL);

  /* 深度嵌套 JSON（对象 5 层、64 层数组）必须被预检拒绝防递归爆栈。 */
  reset_mock(true, true);
  const char* deep_obj = "{\"a\":{\"b\":{\"c\":{\"d\":{\"e\":1}}}}}";
  memset(resp, 0x5A, sizeof(resp));
  assert(!usb_config_link_process_line(deep_obj, strlen(deep_obj), &cb, resp,
                                       sizeof(resp)));
  assert(resp[0] == '\0');

  const char* deep_prv_obj =
      "{\"prv\":\"info\",\"a\":{\"b\":{\"c\":{\"d\":{\"e\":1}}}}}";
  memset(resp, 0x5A, sizeof(resp));
  assert(!usb_config_link_process_line(deep_prv_obj, strlen(deep_prv_obj), &cb,
                                       resp, sizeof(resp)));
  assert(resp[0] == '\0');
  assert(s_mock.info_calls == 0);

  char deep_arr[160];
  memset(deep_arr, '[', 64u);
  memset(deep_arr + 64u, ']', 64u);
  deep_arr[128] = '\0';
  memset(resp, 0x5A, sizeof(resp));
  assert(
      !usb_config_link_process_line(deep_arr, 128u, &cb, resp, sizeof(resp)));
  assert(resp[0] == '\0');

  /* 小 resp_cap 时 on_scan 收到精确的 resp_cap - 5，避免截断溢出。 */
  reset_mock(true, true);
  UsbConfigCallbacks small_scan_cb = cb;
  small_scan_cb.on_scan = mock_on_scan_empty_list;
  char small_resp[64];
  assert(usb_config_link_process_line(scan_line, strlen(scan_line),
                                      &small_scan_cb, small_resp,
                                      sizeof(small_resp)));
  assert(s_mock.scan_calls == 1);
  assert(s_mock.last_scan_cap == sizeof(small_resp) - 5u);
  assert(strcmp(small_resp, "@PRV:{\"prv\":\"scan_res\",\"aps\":[]}") == 0);

  /* 宿主机桩函数固定返回 false。 */
  assert(!usb_config_link_start());
}

int main(void) {
  printf("== test_usb_config_link ==\n");
  test_non_json_and_noise_ignored();
  test_info_command();
  test_scan_command();
  test_set_wifi_variants_and_busy();
  test_factory_reset_command();
  test_validation_and_unknown_cmd();
  test_security_and_boundary_guards();
  printf("PASS: test_usb_config_link\n");
  return 0;
}
