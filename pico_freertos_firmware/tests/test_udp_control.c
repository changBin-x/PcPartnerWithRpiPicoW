/**
 * @file test_udp_control.c
 * @brief UDP 控制包（theme / wx / probe）纯逻辑解析器的单元测试。
 */

#include "udp_control.h"

#include <assert.h>
#include <stdio.h>
#include <string.h>

/* 构造带 0x5A 哨兵填充的动作结构，用于断言失败路径完全不改写输出。 */
static void assert_rejects_untouched(const char* buf, size_t len) {
  UdpControlAction action;
  UdpControlAction sentinel;

  memset(&action, 0x5A, sizeof(action));
  memset(&sentinel, 0x5A, sizeof(sentinel));

  assert(udp_control_parse(buf, len, &action) == false);
  assert(memcmp(&action, &sentinel, sizeof(action)) == 0);
}

static void assert_rejects_cstr(const char* json) {
  assert_rejects_untouched(json, strlen(json));
}

static void test_valid_theme(void) {
  UdpControlAction action;
  const char* json_scope = "{\"c\":\"theme\",\"id\":3}";
  const char* json_swiss = "{\"c\":\"theme\",\"id\":0}";
  const char* json_hud = "{\"c\":\"theme\",\"id\":4}";

  memset(&action, 0x5A, sizeof(action));
  assert(udp_control_parse(json_scope, strlen(json_scope), &action) == true);
  assert(action.type == kUdpCtlTheme);
  assert(action.theme_id == kThemeScope);

  assert(udp_control_parse(json_swiss, strlen(json_swiss), &action) == true);
  assert(action.type == kUdpCtlTheme);
  assert(action.theme_id == kThemeSwiss);

  assert(udp_control_parse(json_hud, strlen(json_hud), &action) == true);
  assert(action.type == kUdpCtlTheme);
  assert(action.theme_id == kThemeHud);
}

static void test_valid_wx(void) {
  UdpControlAction action;
  const char* json =
      "{\"c\":\"wx\",\"t\":-2.6,\"wt\":\"\xE9\x9B\xBE\","
      "\"city\":\"\xE6\x89\xAC\xE5\xB7\x9E\",\"ts\":1764000000}";

  memset(&action, 0x5A, sizeof(action));
  assert(udp_control_parse(json, strlen(json), &action) == true);
  assert(action.type == kUdpCtlWx);
  assert(action.wx.temperature == -3);
  assert(action.wx.ts == 1764000000u);
  assert(strcmp(action.wx.city, "\xE6\x89\xAC\xE5\xB7\x9E") == 0);
  assert(strcmp(action.wx.weather, "\xE9\x9B\xBE") == 0);
}

static void test_valid_wx_rounding_and_bounds(void) {
  UdpControlAction action;
  const char* json_pos =
      "{\"c\":\"wx\",\"t\":25.6,\"wt\":\"Clear\","
      "\"city\":\"Nanjing\",\"ts\":4294967295}";
  const char* json_min =
      "{\"c\":\"wx\",\"t\":-80.0,\"wt\":\"Ice\","
      "\"city\":\"Pole\",\"ts\":1}";
  const char* json_max =
      "{\"c\":\"wx\",\"t\":70.0,\"wt\":\"Hot\","
      "\"city\":\"Desert\",\"ts\":1}";

  assert(udp_control_parse(json_pos, strlen(json_pos), &action) == true);
  assert(action.type == kUdpCtlWx);
  assert(action.wx.temperature == 26);
  assert(action.wx.ts == 4294967295u);

  assert(udp_control_parse(json_min, strlen(json_min), &action) == true);
  assert(action.wx.temperature == -80);

  assert(udp_control_parse(json_max, strlen(json_max), &action) == true);
  assert(action.wx.temperature == 70);
}

static void test_utf8_24_byte_boundary(void) {
  UdpControlAction action;
  /* 8 个中文字符（UTF-8 共 24 字节），应当被接受。 */
  const char* eight_cn =
      "\xE4\xB8\x80\xE4\xBA\x8C\xE4\xB8\x89\xE5\x9B\x9B"
      "\xE4\xBA\x94\xE5\x85\xAD\xE4\xB8\x83\xE5\x85\xAB";
  /* 9 个中文字符（UTF-8 共 27 字节），应当被拒绝。 */
  const char* nine_cn =
      "\xE4\xB8\x80\xE4\xBA\x8C\xE4\xB8\x89\xE5\x9B\x9B"
      "\xE4\xBA\x94\xE5\x85\xAD\xE4\xB8\x83\xE5\x85\xAB\xE4\xB9\x9D";
  char json[256];

  snprintf(json, sizeof(json),
           "{\"c\":\"wx\",\"t\":10,\"wt\":\"%s\",\"city\":\"%s\","
           "\"ts\":1764000000}",
           eight_cn, eight_cn);
  memset(&action, 0x5A, sizeof(action));
  assert(udp_control_parse(json, strlen(json), &action) == true);
  assert(action.type == kUdpCtlWx);
  assert(strlen(action.wx.weather) == 24U);
  assert(strlen(action.wx.city) == 24U);

  snprintf(json, sizeof(json),
           "{\"c\":\"wx\",\"t\":10,\"wt\":\"%s\",\"city\":\"%s\","
           "\"ts\":1764000000}",
           nine_cn, eight_cn);
  assert_rejects_cstr(json);

  snprintf(json, sizeof(json),
           "{\"c\":\"wx\",\"t\":10,\"wt\":\"%s\",\"city\":\"%s\","
           "\"ts\":1764000000}",
           eight_cn, nine_cn);
  assert_rejects_cstr(json);
}

static void test_valid_probe(void) {
  UdpControlAction action;
  const char* json = "{\"c\":\"probe\"}\r\n ";

  memset(&action, 0x5A, sizeof(action));
  assert(udp_control_parse(json, strlen(json), &action) == true);
  assert(action.type == kUdpCtlProbe);
}

static void test_invalid_cases(void) {
  UdpControlAction action;
  char oversized[kUdpControlMaxBytes + 16];

  /* 空串、空白、非 JSON、非对象。 */
  assert_rejects_untouched("", 0U);
  assert_rejects_cstr("   \t\r\n");
  assert_rejects_cstr("not json");
  assert_rejects_cstr("{bad");
  assert_rejects_cstr("[]");

  /* theme 的非法 id 取值与类型。 */
  assert_rejects_cstr("{\"c\":\"theme\",\"id\":-1}");
  assert_rejects_cstr("{\"c\":\"theme\",\"id\":5}");
  assert_rejects_cstr("{\"c\":\"theme\",\"id\":1.5}");
  assert_rejects_cstr("{\"c\":\"theme\",\"id\":true}");
  assert_rejects_cstr("{\"c\":\"theme\",\"id\":1e20}");
  assert_rejects_cstr("{\"c\":\"theme\"}");

  /* wx 的非法温度、空文本、ts 与缺字段。 */
  assert_rejects_cstr(
      "{\"c\":\"wx\",\"t\":100,\"wt\":\"Sunny\","
      "\"city\":\"Beijing\",\"ts\":1764000000}");
  assert_rejects_cstr(
      "{\"c\":\"wx\",\"t\":-81,\"wt\":\"Cold\","
      "\"city\":\"Beijing\",\"ts\":1764000000}");
  assert_rejects_cstr(
      "{\"c\":\"wx\",\"t\":\"20\",\"wt\":\"Sunny\","
      "\"city\":\"Beijing\",\"ts\":1764000000}");
  assert_rejects_cstr(
      "{\"c\":\"wx\",\"t\":20,\"wt\":\"\","
      "\"city\":\"Beijing\",\"ts\":1764000000}");
  assert_rejects_cstr(
      "{\"c\":\"wx\",\"t\":20,\"wt\":\"Sunny\","
      "\"city\":\"\",\"ts\":1764000000}");
  assert_rejects_cstr(
      "{\"c\":\"wx\",\"t\":20,\"wt\":\"Sunny\","
      "\"city\":\"Beijing\",\"ts\":0}");
  assert_rejects_cstr(
      "{\"c\":\"wx\",\"t\":20,\"wt\":\"Sunny\","
      "\"city\":\"Beijing\",\"ts\":1.5}");
  assert_rejects_cstr(
      "{\"c\":\"wx\",\"t\":20,\"wt\":\"Sunny\","
      "\"city\":\"Beijing\",\"ts\":1e20}");
  assert_rejects_cstr(
      "{\"c\":\"wx\",\"t\":20,\"city\":\"Beijing\",\"ts\":1764000000}");
  assert_rejects_cstr(
      "{\"c\":\"wx\",\"t\":20,\"wt\":\"Sunny\",\"ts\":1764000000}");

  /* 非法 UTF-8 与控制字符。 */
  assert_rejects_cstr(
      "{\"c\":\"wx\",\"t\":20,\"wt\":\"\xff\xfe\","
      "\"city\":\"Beijing\",\"ts\":1764000000}");
  assert_rejects_cstr(
      "{\"c\":\"wx\",\"t\":20,\"wt\":\"Sunny\","
      "\"city\":\"\xff\xfe\",\"ts\":1764000000}");
  assert_rejects_cstr(
      "{\"c\":\"wx\",\"t\":20,\"wt\":\"\xE4\xB8\","
      "\"city\":\"Beijing\",\"ts\":1764000000}");
  assert_rejects_cstr(
      "{\"c\":\"wx\",\"t\":20,\"wt\":\"\xC0\xAF\","
      "\"city\":\"Beijing\",\"ts\":1764000000}");
  assert_rejects_cstr(
      "{\"c\":\"wx\",\"t\":20,\"wt\":\"\xED\xA0\x80\","
      "\"city\":\"Beijing\",\"ts\":1764000000}");
  assert_rejects_cstr(
      "{\"c\":\"wx\",\"t\":20,\"wt\":\"\xF4\x90\x80\x80\","
      "\"city\":\"Beijing\",\"ts\":1764000000}");
  assert_rejects_cstr(
      "{\"c\":\"wx\",\"t\":20,\"wt\":\"Sun\\nny\","
      "\"city\":\"Beijing\",\"ts\":1764000000}");
  assert_rejects_cstr(
      "{\"c\":\"wx\",\"t\":20,\"wt\":\"Sun\x7fny\","
      "\"city\":\"Beijing\",\"ts\":1764000000}");

  /* 尾部垃圾、未知命令、缺命令字段。 */
  assert_rejects_cstr("{\"c\":\"probe\"}XYZ");
  assert_rejects_untouched("{\"c\":\"probe\"}\0", 14U);
  assert_rejects_cstr("{\"prv\":\"set_wifi\"}");
  assert_rejects_cstr("{\"c\":\"unknown\"}");
  assert_rejects_cstr("{\"c\":123}");

  /* NULL 指针、零长度、超长报文。 */
  memset(&action, 0x5A, sizeof(action));
  assert(udp_control_parse(NULL, 10U, &action) == false);
  assert(udp_control_parse("{\"c\":\"probe\"}", 0U, &action) == false);
  assert(udp_control_parse("{\"c\":\"probe\"}", 13U, NULL) == false);

  memset(oversized, ' ', sizeof(oversized));
  memcpy(oversized, "{\"c\":\"probe\"}", 13U);
  assert_rejects_untouched(oversized, (size_t)kUdpControlMaxBytes + 1U);
}

int main(void) {
  test_valid_theme();
  test_valid_wx();
  test_valid_wx_rounding_and_bounds();
  test_utf8_24_byte_boundary();
  test_valid_probe();
  test_invalid_cases();
  printf("test_udp_control: ALL PASSED\n");
  return 0;
}
