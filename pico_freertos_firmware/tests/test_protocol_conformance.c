/**
 * @file test_protocol_conformance.c
 * @brief PC 端与固件端 UDP 指标/控制/心跳协议跨语言一致性测试。
 */

#include <assert.h>
#include <stdio.h>
#include <string.h>

#include "cJSON.h"

#include "heartbeat.h"
#include "metrics_parser.h"
#include "udp_control.h"
#include "generated/udp_packets_data.h"

/* 对比两个 HBEAT JSON 字符串的语义字段（hb/th/fw/rssi/mode）是否完全一致。 */
static void assert_hbeat_json_parity(const char* actual_json,
                                     const char* sample_json,
                                     const char* expected_fw) {
  static const char* const kIntKeys[] = {"hb", "th", "rssi", "mode"};
  cJSON* actual = cJSON_Parse(actual_json);
  cJSON* sample = cJSON_Parse(sample_json);

  assert((actual != NULL) && cJSON_IsObject(actual));
  assert((sample != NULL) && cJSON_IsObject(sample));

  for (size_t i = 0; i < sizeof(kIntKeys) / sizeof(kIntKeys[0]); ++i) {
    const cJSON* a_item = cJSON_GetObjectItemCaseSensitive(actual, kIntKeys[i]);
    const cJSON* s_item = cJSON_GetObjectItemCaseSensitive(sample, kIntKeys[i]);
    assert(cJSON_IsNumber(a_item) && cJSON_IsNumber(s_item));
    assert(a_item->valueint == s_item->valueint);
  }

  const cJSON* a_fw = cJSON_GetObjectItemCaseSensitive(actual, "fw");
  const cJSON* s_fw = cJSON_GetObjectItemCaseSensitive(sample, "fw");
  assert(cJSON_IsString(a_fw) && (a_fw->valuestring != NULL));
  assert(cJSON_IsString(s_fw) && (s_fw->valuestring != NULL));
  assert(strcmp(a_fw->valuestring, expected_fw) == 0);
  assert(strcmp(s_fw->valuestring, expected_fw) == 0);

  cJSON_Delete(actual);
  cJSON_Delete(sample);
}

/* 数据集由 tools/gen_protocol_fixtures.py 生成：合法报文全部来自 PC 端真实的
 * pc_metrics.protocol.encode_packet，非法报文为手写样本。本测试逐条断言固件
 * 解析器给出与 PC 端一致的判断，把「协议对齐」从口头约定变成可执行证据。 */

int main(void) {
  assert(kUdpPacketCaseCount > 0u);

  unsigned int accepted = 0;
  unsigned int rejected = 0;
  for (unsigned int i = 0; i < kUdpPacketCaseCount; ++i) {
    const UdpPacketCase* item = &kUdpPacketCases[i];

    /* 长度字段必须与字符串真实长度一致，否则说明生成器写错了，会掩盖
     * 「按长度解析」路径上的问题。 */
    if (strlen(item->packet) != (size_t)item->length) {
      printf("FAIL: 用例「%s」的长度字段 %u 与字符串长度 %zu 不一致\n",
             item->name, item->length, strlen(item->packet));
      return 1;
    }
    /* 每条用例都用全新解析器，避免上一条的 last_seq 影响判定。 */
    MetricsParser parser;
    metrics_parser_init(&parser);
    PcMetricsData metrics;
    memset(&metrics, 0x5a, sizeof(metrics));

    MetricsParseResult result = metrics_parser_parse(
        &parser, item->packet, (size_t)item->length, &metrics);
    if ((int)result != item->expected) {
      printf("FAIL: 用例「%s」期望 %d，实际 %d\n", item->name, item->expected,
             (int)result);
      return 1;
    }

    if (result == kMetricsParseOk) {
      ++accepted;
      /* 合法报文必须真的被解出内容，不能只是返回码正确。 */
      if (metrics.seq == 0u && item->length > 0u) {
        /* seq 允许为 0，这里只确保字段被写过：ts 必须落在合理区间。 */
        if (metrics.ts == 0u) {
          printf("FAIL: 用例「%s」判定合法但 ts 未被填充\n", item->name);
          return 1;
        }
      }
      if (metrics.cpu < 0.0f || metrics.cpu > 100.0f) {
        printf("FAIL: 用例「%s」cpu 越界 %f\n", item->name,
               (double)metrics.cpu);
        return 1;
      }
    } else {
      ++rejected;
      /* 拒绝时报文内容不得污染输出结构体。 */
      const unsigned char* raw = (const unsigned char*)&metrics;
      for (size_t b = 0; b < sizeof(metrics); ++b) {
        if (raw[b] != 0x5a) {
          printf("FAIL: 用例「%s」被拒绝却改写了输出结构体\n", item->name);
          return 1;
        }
      }
    }
  }

  /* 数据集必须同时覆盖两侧，否则「全部接受」或「全部拒绝」也能让测试通过。 */
  assert(accepted >= 5u);
  assert(rejected >= 10u);
  printf("PASS: 协议一致性 %u 条合法 / %u 条拒绝，共 %u 条\n", accepted,
         rejected, kUdpPacketCaseCount);

  /* 补充：同一 seq 重复到达必须判为过期，跨包状态机与单包校验是两件事。 */
  MetricsParser parser;
  metrics_parser_init(&parser);
  PcMetricsData metrics;
  static const char kPacket[] =
      "{\"v\":2,\"seq\":7,\"ts\":1762400000,\"cpu\":50,\"gpu\":null,"
      "\"ram\":40,\"rx\":1,\"tx\":2,"
      "\"cpu_label\":\"CPU\",\"gpu_label\":\"GPU\",\"ram_label\":\"16G\"}";
  assert(metrics_parser_parse(&parser, kPacket, sizeof(kPacket) - 1,
                              &metrics) == kMetricsParseOk);
  assert(metrics_parser_parse(&parser, kPacket, sizeof(kPacket) - 1,
                              &metrics) == kMetricsErrStaleSeq);
  printf("PASS: 重复 seq 判为过期\n");

  /* CTL 控制报文跨语言一致性检查。 */
  assert(kUdpCtlCaseCount >= 6u);
  unsigned int ctl_ok = 0;
  unsigned int ctl_bad = 0;
  for (unsigned int i = 0; i < kUdpCtlCaseCount; ++i) {
    const UdpCtlCase* c = &kUdpCtlCases[i];
    if ((memchr(c->packet, '\0', (size_t)c->length) == NULL) &&
        (strlen(c->packet) != (size_t)c->length)) {
      printf("FAIL: CTL 用例「%s」长度字段 %u 与实际长度 %zu 不一致\n", c->name,
             c->length, strlen(c->packet));
      return 1;
    }
    UdpControlAction act;
    memset(&act, 0x5a, sizeof(act));
    bool ok = udp_control_parse(c->packet, (size_t)c->length, &act);
    if (ok != (c->expected_ok != 0)) {
      printf("FAIL: CTL 用例「%s」期望 %d，实际 %d\n", c->name, c->expected_ok,
             ok ? 1 : 0);
      return 1;
    }
    if (ok) {
      ++ctl_ok;
      assert(act.type != kUdpCtlNone);
      assert((int)act.type == c->expected_type);
    } else {
      ++ctl_bad;
      const unsigned char* raw = (const unsigned char*)&act;
      for (size_t b = 0; b < sizeof(act); ++b) {
        if (raw[b] != 0x5a) {
          printf("FAIL: CTL 用例「%s」被拒绝却改写了输出\n", c->name);
          return 1;
        }
      }
    }
  }
  assert(ctl_ok >= 3u && ctl_bad >= 3u);
  printf("PASS: CTL 一致性 %u 条合法 / %u 条拒绝，共 %u 条\n", ctl_ok, ctl_bad,
         kUdpCtlCaseCount);

  /* HBEAT 心跳 JSON 格式化一致性检查（使用 cJSON 对比语义字段）。 */
  SystemSnapshot hb_snap;
  memset(&hb_snap, 0, sizeof(hb_snap));
  hb_snap.theme_id = kThemeNova01;
  hb_snap.wifi_connected = true;
  hb_snap.ui_mode = kUiModeDashboard;
  char hb_buf[kHeartbeatMaxJsonBytes];
  int hb_len = heartbeat_format_json(&hb_snap, kFirmwareVersionString, -58,
                                     hb_buf, sizeof(hb_buf));
  assert(hb_len > 0);
  assert_hbeat_json_parity(hb_buf, kHbeatSampleJson, kFirmwareVersionString);
  printf("PASS: HBEAT 格式化一致性\n");

  printf("PASS: test_protocol_conformance\n");
  return 0;
}
