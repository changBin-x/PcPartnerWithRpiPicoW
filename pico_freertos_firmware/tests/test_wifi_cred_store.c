/**
 * @file test_wifi_cred_store.c
 * @brief Sector 510 Wi-Fi 凭据打包、解析、CRC-32 与宿主桩单元测试。
 */

#include "wifi_cred_store.h"

#include <assert.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

/* 布局偏移：与 wifi_cred_store.c 的 PersistentWifiCred 一一对应。 */
enum {
  kOffsetMagic = 0,
  kOffsetVersion = 4,
  kOffsetFlags = 5,
  kOffsetSsidLen = 6,
  kOffsetPskLen = 7,
  kOffsetSsid = 8,
  kOffsetPsk = 41,
  kOffsetCrc32 = 252,
};

/** @brief 写入小端 32 位整数，用于构造畸形测试页。 */
static void write_u32_le(uint8_t* buf, size_t offset, uint32_t value) {
  buf[offset + 0] = (uint8_t)(value & 0xFFu);
  buf[offset + 1] = (uint8_t)((value >> 8) & 0xFFu);
  buf[offset + 2] = (uint8_t)((value >> 16) & 0xFFu);
  buf[offset + 3] = (uint8_t)((value >> 24) & 0xFFu);
}

/** @brief 按 IEEE 802.3 多项式 0xEDB88320 重算前 252 字节的 CRC-32。 */
static uint32_t test_crc32(const uint8_t* data, size_t len) {
  uint32_t crc = 0xFFFFFFFFu;
  for (size_t i = 0; i < len; ++i) {
    crc ^= (uint32_t)data[i];
    for (int bit = 0; bit < 8; ++bit) {
      if ((crc & 1u) != 0u) {
        crc = (crc >> 1) ^ 0xEDB88320u;
      } else {
        crc >>= 1;
      }
    }
  }
  return crc ^ 0xFFFFFFFFu;
}

/** @brief 刷新测试页末尾的 CRC-32，让畸形样本只坏目标字段。 */
static void refresh_crc(uint8_t* page) {
  write_u32_le(page, kOffsetCrc32, test_crc32(page, kOffsetCrc32));
}

/** @brief 断言解析失败且不改写调用方的输出结构体。 */
static void assert_parse_rejects_untouched(const uint8_t* page, size_t size) {
  WifiCred out;
  WifiCred sentinel;

  memset(&out, 0x5A, sizeof(out));
  memset(&sentinel, 0x5A, sizeof(sentinel));
  assert(!wifi_cred_parse(page, size, &out));
  assert(memcmp(&out, &sentinel, sizeof(out)) == 0);
}

/** @brief 构造并打包一条合法 WPA2 凭据作为变异测试基线。 */
static void pack_baseline(uint8_t* page) {
  WifiCred cred;
  memset(&cred, 0, sizeof(cred));
  strcpy(cred.ssid, "Home-2.4G");
  strcpy(cred.psk, "supersecret123");
  assert(wifi_cred_pack(&cred, page, kWifiCredPageSize));
}

static void test_erased_and_zero_pages_rejected(void) {
  uint8_t page[kWifiCredPageSize];

  memset(page, 0xFF, sizeof(page));
  assert_parse_rejects_untouched(page, sizeof(page));

  memset(page, 0x00, sizeof(page));
  assert_parse_rejects_untouched(page, sizeof(page));
}

static void test_valid_wpa2_and_open_roundtrip(void) {
  uint8_t page[kWifiCredPageSize];
  WifiCred cred;
  WifiCred parsed;

  memset(&cred, 0, sizeof(cred));
  strcpy(cred.ssid, "Home-2.4G");
  strcpy(cred.psk, "supersecret123");
  assert(wifi_cred_pack(&cred, page, sizeof(page)));

  memset(&parsed, 0x5A, sizeof(parsed));
  assert(wifi_cred_parse(page, sizeof(page), &parsed));
  assert(strcmp(parsed.ssid, "Home-2.4G") == 0);
  assert(strcmp(parsed.psk, "supersecret123") == 0);

  /* 开放网络：psk 为空字符串。 */
  memset(&cred, 0, sizeof(cred));
  strcpy(cred.ssid, "OpenGuest");
  cred.psk[0] = '\0';
  assert(wifi_cred_pack(&cred, page, sizeof(page)));

  memset(&parsed, 0x5A, sizeof(parsed));
  assert(wifi_cred_parse(page, sizeof(page), &parsed));
  assert(strcmp(parsed.ssid, "OpenGuest") == 0);
  assert(strcmp(parsed.psk, "") == 0);
}

static void test_max_length_boundaries(void) {
  uint8_t page[kWifiCredPageSize];
  WifiCred cred;
  WifiCred parsed;

  memset(&cred, 0, sizeof(cred));
  memset(cred.ssid, 'S', kWifiCredSsidMax);
  cred.ssid[kWifiCredSsidMax] = '\0';
  memset(cred.psk, 'P', kWifiCredPskMax);
  cred.psk[kWifiCredPskMax] = '\0';

  assert(wifi_cred_pack(&cred, page, sizeof(page)));
  assert(wifi_cred_parse(page, sizeof(page), &parsed));
  assert(strlen(parsed.ssid) == kWifiCredSsidMax);
  assert(strlen(parsed.psk) == kWifiCredPskMax);
  assert(strcmp(parsed.ssid, cred.ssid) == 0);
  assert(strcmp(parsed.psk, cred.psk) == 0);
}

static void test_corrupted_header_and_crc(void) {
  uint8_t page[kWifiCredPageSize];

  /* 1. 魔数损坏（重算 CRC 后仍因魔数不符被拒）。 */
  pack_baseline(page);
  write_u32_le(page, kOffsetMagic, 0x12345678u);
  refresh_crc(page);
  assert_parse_rejects_untouched(page, sizeof(page));

  /* 2. 载荷单比特翻转（CRC 校验失败）。 */
  pack_baseline(page);
  page[kOffsetSsid] ^= 0x01u;
  assert_parse_rejects_untouched(page, sizeof(page));

  /* 3. CRC 自身单比特翻转。 */
  pack_baseline(page);
  page[kOffsetCrc32] ^= 0x80u;
  assert_parse_rejects_untouched(page, sizeof(page));

  /* 4. flags 非零（即使 CRC 自洽）。 */
  pack_baseline(page);
  page[kOffsetFlags] = 1u;
  refresh_crc(page);
  assert_parse_rejects_untouched(page, sizeof(page));

  /* 5. version 非 1（即使 CRC 自洽）。 */
  pack_baseline(page);
  page[kOffsetVersion] = 2u;
  refresh_crc(page);
  assert_parse_rejects_untouched(page, sizeof(page));
}

static void test_invalid_lengths_and_nul(void) {
  uint8_t page[kWifiCredPageSize];

  /* ssid_len == 0 */
  pack_baseline(page);
  page[kOffsetSsidLen] = 0u;
  refresh_crc(page);
  assert_parse_rejects_untouched(page, sizeof(page));

  /* ssid_len > 32 */
  pack_baseline(page);
  page[kOffsetSsidLen] = 33u;
  refresh_crc(page);
  assert_parse_rejects_untouched(page, sizeof(page));

  /* psk_len > 63 */
  pack_baseline(page);
  page[kOffsetPskLen] = 64u;
  refresh_crc(page);
  assert_parse_rejects_untouched(page, sizeof(page));

  /* ssid 缺少结尾 NUL（即使 CRC 自洽）。 */
  pack_baseline(page);
  page[kOffsetSsid + page[kOffsetSsidLen]] = 'X';
  refresh_crc(page);
  assert_parse_rejects_untouched(page, sizeof(page));

  /* psk 缺少结尾 NUL（即使 CRC 自洽）。 */
  pack_baseline(page);
  page[kOffsetPsk + page[kOffsetPskLen]] = 'Y';
  refresh_crc(page);
  assert_parse_rejects_untouched(page, sizeof(page));

  /* ssid 内部提前出现 NUL（即使 CRC 自洽）。 */
  pack_baseline(page);
  page[kOffsetSsid + 1] = '\0';
  refresh_crc(page);
  assert_parse_rejects_untouched(page, sizeof(page));

  /* psk 内部提前出现 NUL（即使 CRC 自洽）。 */
  pack_baseline(page);
  page[kOffsetPsk + 2] = '\0';
  refresh_crc(page);
  assert_parse_rejects_untouched(page, sizeof(page));
}

static void test_buffer_sizes_null_and_pack_rejection(void) {
  uint8_t page[kWifiCredPageSize];
  uint8_t sentinel[kWifiCredPageSize];
  WifiCred cred;
  WifiCred out;

  /* 解析短缓冲区被拒绝且不改写 out。 */
  pack_baseline(page);
  assert_parse_rejects_untouched(page, kWifiCredPageSize - 1u);

  /* 空指针防御。 */
  assert(!wifi_cred_parse(NULL, sizeof(page), &out));
  assert(!wifi_cred_parse(page, sizeof(page), NULL));
  assert(!wifi_cred_pack(NULL, page, sizeof(page)));

  memset(&cred, 0, sizeof(cred));
  strcpy(cred.ssid, "Home-2.4G");
  assert(!wifi_cred_pack(&cred, NULL, sizeof(page)));

  /* 输出缓冲区不足整页时不得写入任何字节。 */
  memset(page, 0xA5, sizeof(page));
  memset(sentinel, 0xA5, sizeof(sentinel));
  assert(!wifi_cred_pack(&cred, page, kWifiCredPageSize - 1u));
  assert(memcmp(page, sentinel, sizeof(page)) == 0);

  /* 空 SSID 打包失败且不得污染输出缓冲区。 */
  memset(&cred, 0, sizeof(cred));
  cred.ssid[0] = '\0';
  memset(page, 0xA5, sizeof(page));
  assert(!wifi_cred_pack(&cred, page, sizeof(page)));
  assert(memcmp(page, sentinel, sizeof(page)) == 0);

  /* SSID 缺少 NUL 终止符（超过 32 字节）打包失败且不得污染输出缓冲区。 */
  memset(&cred, 0, sizeof(cred));
  memset(cred.ssid, 'A', sizeof(cred.ssid));
  memset(page, 0xA5, sizeof(page));
  assert(!wifi_cred_pack(&cred, page, sizeof(page)));
  assert(memcmp(page, sentinel, sizeof(page)) == 0);

  /* PSK 缺少 NUL 终止符（超过 63 字节）打包失败且不得污染输出缓冲区。 */
  memset(&cred, 0, sizeof(cred));
  strcpy(cred.ssid, "Home-2.4G");
  memset(cred.psk, 'B', sizeof(cred.psk));
  memset(page, 0xA5, sizeof(page));
  assert(!wifi_cred_pack(&cred, page, sizeof(page)));
  assert(memcmp(page, sentinel, sizeof(page)) == 0);
}

static void test_host_stubs(void) {
  WifiCred cred;
  WifiCred out;
  WifiCred sentinel;

  memset(&cred, 0, sizeof(cred));
  strcpy(cred.ssid, "Home-2.4G");
  strcpy(cred.psk, "supersecret123");

  memset(&out, 0x5A, sizeof(out));
  memset(&sentinel, 0x5A, sizeof(sentinel));
  assert(!wifi_cred_store_load(&out));
  assert(memcmp(&out, &sentinel, sizeof(out)) == 0);

  assert(wifi_cred_store_save(&cred) == kWifiCredErrVerify);
  assert(wifi_cred_store_erase() == kWifiCredErrVerify);
  assert(wifi_cred_store_save(&cred) != kWifiCredOk);
  assert(wifi_cred_store_erase() != kWifiCredOk);
}

int main(void) {
  test_erased_and_zero_pages_rejected();
  test_valid_wpa2_and_open_roundtrip();
  test_max_length_boundaries();
  test_corrupted_header_and_crc();
  test_invalid_lengths_and_nul();
  test_buffer_sizes_null_and_pack_rejection();
  test_host_stubs();

  printf("PASS: wifi_cred_store 全部测试通过\n");
  return 0;
}
