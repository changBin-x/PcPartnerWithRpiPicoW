/**
 * @file wifi_cred_store.c
 * @brief Sector 510 Wi-Fi 凭据打包、解析、CRC-32 与设备端安全擦写实现。
 */

#include "wifi_cred_store.h"

#include <stddef.h>
#include <stdint.h>
#include <string.h>

#if defined(PICO_ON_DEVICE) && PICO_ON_DEVICE
#include <stdio.h>

#include "FreeRTOS.h"
#include "hardware/flash.h"
#include "pico/flash.h"
#include "pico/stdlib.h"
#include "semphr.h"
#include "task.h"

#include "render_window.h"
#endif /* defined(PICO_ON_DEVICE) && PICO_ON_DEVICE */

/** @brief 256 字节落盘布局（小端字节序），编译期锁死偏移与总长。 */
typedef struct {
  uint32_t magic;                   /**< 魔数 kWifiCredMagic */
  uint8_t version;                  /**< 版本号 kWifiCredVersion */
  uint8_t flags;                    /**< 保留标志位，当前必须为 0 */
  uint8_t ssid_len;                 /**< SSID 有效长度（1..32） */
  uint8_t psk_len;                  /**< PSK 有效长度（0..63） */
  char ssid[kWifiCredSsidMax + 1u]; /**< NUL 结尾 SSID 槽位 */
  char psk[kWifiCredPskMax + 1u];   /**< NUL 结尾 PSK 槽位 */
  uint8_t reserved[147];            /**< 保留填充字节，恒置 0 */
  uint32_t crc32;                   /**< 前 252 字节 IEEE 802.3 CRC-32 */
} PersistentWifiCred;

_Static_assert(sizeof(PersistentWifiCred) == kWifiCredPageSize,
               "PersistentWifiCred 大小必须恰好为 256 字节");
_Static_assert(offsetof(PersistentWifiCred, magic) == 0u, "magic 偏移变更");
_Static_assert(offsetof(PersistentWifiCred, version) == 4u, "version 偏移变更");
_Static_assert(offsetof(PersistentWifiCred, flags) == 5u, "flags 偏移变更");
_Static_assert(offsetof(PersistentWifiCred, ssid_len) == 6u,
               "ssid_len 偏移变更");
_Static_assert(offsetof(PersistentWifiCred, psk_len) == 7u, "psk_len 偏移变更");
_Static_assert(offsetof(PersistentWifiCred, ssid) == 8u, "ssid 偏移变更");
_Static_assert(offsetof(PersistentWifiCred, psk) == 41u, "psk 偏移变更");
_Static_assert(offsetof(PersistentWifiCred, crc32) == 252u, "crc32 偏移变更");

/** @brief IEEE 802.3 CRC-32 反转多项式。 */
#define kWifiCredCrc32Poly 0xEDB88320u

/** @brief 通过 volatile 逐字节清零敏感缓冲，防止死存储消除（CWE-14）。 */
static void secure_memzero(void* ptr, size_t len) {
  volatile uint8_t* bytes = (volatile uint8_t*)ptr;
  for (size_t i = 0u; i < len; ++i) {
    bytes[i] = 0u;
  }
}

/** @brief 写入小端 32 位无符号整数。 */
static void put_u32_le(uint8_t* buf, size_t offset, uint32_t value) {
  buf[offset + 0u] = (uint8_t)(value & 0xFFu);
  buf[offset + 1u] = (uint8_t)((value >> 8) & 0xFFu);
  buf[offset + 2u] = (uint8_t)((value >> 16) & 0xFFu);
  buf[offset + 3u] = (uint8_t)((value >> 24) & 0xFFu);
}

/** @brief 读取小端 32 位无符号整数。 */
static uint32_t get_u32_le(const uint8_t* buf, size_t offset) {
  return (uint32_t)buf[offset + 0u] | ((uint32_t)buf[offset + 1u] << 8) |
         ((uint32_t)buf[offset + 2u] << 16) |
         ((uint32_t)buf[offset + 3u] << 24);
}

/** @brief 纯 C11 有界字符串测长（等价于 strnlen），避免缺失 NUL 时越界读。 */
static size_t bounded_strnlen(const char* str, size_t max_len) {
  const char* nul = (const char*)memchr(str, '\0', max_len);
  return nul == NULL ? max_len : (size_t)(nul - str);
}

/** @brief 计算 IEEE 802.3 CRC-32（多项式 0xEDB88320）。 */
static uint32_t crc32_compute(const uint8_t* data, size_t len) {
  uint32_t crc = 0xFFFFFFFFu;
  for (size_t i = 0u; i < len; ++i) {
    crc ^= (uint32_t)data[i];
    for (int bit = 0; bit < 8; ++bit) {
      if ((crc & 1u) != 0u) {
        crc = (crc >> 1) ^ kWifiCredCrc32Poly;
      } else {
        crc >>= 1;
      }
    }
  }
  return crc ^ 0xFFFFFFFFu;
}

/**
 * @brief 校验内存态凭据合法性并输出有效长度。
 *
 * @param cred         待校验凭据。
 * @param out_ssid_len 可选输出 SSID 字节数（1..32）。
 * @param out_psk_len  可选输出 PSK 字节数（0..63）。
 * @return true 表示合法。
 */
static bool wifi_cred_validate(const WifiCred* cred, size_t* out_ssid_len,
                               size_t* out_psk_len) {
  if (cred == NULL) {
    return false;
  }
  const size_t ssid_len = bounded_strnlen(cred->ssid, sizeof(cred->ssid));
  const size_t psk_len = bounded_strnlen(cred->psk, sizeof(cred->psk));
  if (ssid_len == 0u || ssid_len > kWifiCredSsidMax) {
    return false;
  }
  if (psk_len > kWifiCredPskMax) {
    return false;
  }
  if (out_ssid_len != NULL) {
    *out_ssid_len = ssid_len;
  }
  if (out_psk_len != NULL) {
    *out_psk_len = psk_len;
  }
  return true;
}

bool wifi_cred_pack(const WifiCred* cred, uint8_t* page, size_t size) {
  if (page == NULL || size < kWifiCredPageSize) {
    return false;
  }
  size_t ssid_len = 0u;
  size_t psk_len = 0u;
  if (!wifi_cred_validate(cred, &ssid_len, &psk_len)) {
    return false;
  }

  memset(page, 0, kWifiCredPageSize);
  put_u32_le(page, offsetof(PersistentWifiCred, magic), kWifiCredMagic);
  page[offsetof(PersistentWifiCred, version)] = (uint8_t)kWifiCredVersion;
  page[offsetof(PersistentWifiCred, flags)] = 0u;
  page[offsetof(PersistentWifiCred, ssid_len)] = (uint8_t)ssid_len;
  page[offsetof(PersistentWifiCred, psk_len)] = (uint8_t)psk_len;

  memcpy(page + offsetof(PersistentWifiCred, ssid), cred->ssid, ssid_len);
  page[offsetof(PersistentWifiCred, ssid) + ssid_len] = '\0';
  if (psk_len > 0u) {
    memcpy(page + offsetof(PersistentWifiCred, psk), cred->psk, psk_len);
  }
  page[offsetof(PersistentWifiCred, psk) + psk_len] = '\0';

  const uint32_t crc = crc32_compute(page, offsetof(PersistentWifiCred, crc32));
  put_u32_le(page, offsetof(PersistentWifiCred, crc32), crc);
  return true;
}

bool wifi_cred_parse(const uint8_t* page, size_t size, WifiCred* out_cred) {
  if (page == NULL || out_cred == NULL || size < kWifiCredPageSize) {
    return false;
  }

  const uint32_t magic = get_u32_le(page, offsetof(PersistentWifiCred, magic));
  const uint8_t version = page[offsetof(PersistentWifiCred, version)];
  const uint8_t flags = page[offsetof(PersistentWifiCred, flags)];
  const uint8_t ssid_len = page[offsetof(PersistentWifiCred, ssid_len)];
  const uint8_t psk_len = page[offsetof(PersistentWifiCred, psk_len)];
  const uint32_t stored_crc =
      get_u32_le(page, offsetof(PersistentWifiCred, crc32));

  if (magic != kWifiCredMagic) {
    return false;
  }
  if (version != kWifiCredVersion) {
    return false;
  }
  if (flags != 0u) {
    return false;
  }
  if (ssid_len == 0u || ssid_len > kWifiCredSsidMax) {
    return false;
  }
  if (psk_len > kWifiCredPskMax) {
    return false;
  }

  const uint32_t calc_crc =
      crc32_compute(page, offsetof(PersistentWifiCred, crc32));
  if (calc_crc != stored_crc) {
    return false;
  }

  const uint8_t* ssid_bytes = page + offsetof(PersistentWifiCred, ssid);
  const uint8_t* psk_bytes = page + offsetof(PersistentWifiCred, psk);
  if (ssid_bytes[ssid_len] != '\0' || psk_bytes[psk_len] != '\0') {
    return false;
  }
  if (memchr(ssid_bytes, '\0', ssid_len) != NULL) {
    return false;
  }
  if (psk_len > 0u && memchr(psk_bytes, '\0', psk_len) != NULL) {
    return false;
  }

  WifiCred parsed;
  memset(&parsed, 0, sizeof(parsed));
  memcpy(parsed.ssid, ssid_bytes, ssid_len);
  parsed.ssid[ssid_len] = '\0';
  if (psk_len > 0u) {
    memcpy(parsed.psk, psk_bytes, psk_len);
  }
  parsed.psk[psk_len] = '\0';

  *out_cred = parsed;
  secure_memzero(&parsed, sizeof(parsed));
  return true;
}

#if defined(PICO_ON_DEVICE) && PICO_ON_DEVICE

/** @brief 进入 flash_safe_execute 前要求的最小空闲堆字节数。 */
#define kWifiCredMinFreeHeapBytes 1536u

/** @brief flash_safe_execute enter/exit 握手超时（毫秒）。 */
#define kWifiCredFlashTimeoutMs 100u

/** @brief 等待渲染窗口空闲的最大时长（毫秒）。 */
#define kWifiCredRenderIdleMaxWaitMs 200u

/** @brief 轮询渲染窗口空闲的间隔（毫秒）。 */
#define kWifiCredRenderIdlePollMs 10u

/* 页缓冲必须在 SRAM 里且不能是 const：ROM 会在 XIP 关闭的窗口内通过 SSI
 * 读取它，const 会把数据放进 Flash。 */
static uint8_t s_flash_page[FLASH_PAGE_SIZE];

_Static_assert(sizeof(s_flash_page) == kWifiCredPageSize,
               "Flash 页大小必须与 Wi-Fi 凭据页（256 字节）一致");
_Static_assert((kWifiCredFlashOffset % FLASH_SECTOR_SIZE) == 0u,
               "Wi-Fi 凭据扇区偏移必须按 Flash 扇区对齐");

/* 回调是否真的执行过；区分 enter 超时与 exit 超时，每次调用前先清零。 */
static volatile bool s_callback_ran;

/* 静态互斥量：跨任务串行化 save/erase，保护 s_flash_page 与扇区擦写流程。 */
static StaticSemaphore_t s_store_mutex_buf;
static SemaphoreHandle_t s_store_mutex = NULL;

/** @brief 惰性创建静态互斥量，双核 SMP 下经临界区避免竞态初始化。 */
static SemaphoreHandle_t wifi_cred_store_mutex(void) {
  if (s_store_mutex == NULL) {
    taskENTER_CRITICAL();
    if (s_store_mutex == NULL) {
      s_store_mutex = xSemaphoreCreateMutexStatic(&s_store_mutex_buf);
    }
    taskEXIT_CRITICAL();
  }
  return s_store_mutex;
}

/**
 * @brief 等待渲染窗口空闲，避免 Flash 擦写打断 Core 1 SPI 切片刷屏。
 *
 * @return true 表示在 200 ms 内等到空闲；false 表示超时。
 */
static bool wait_render_idle(void) {
  uint32_t waited_ms = 0u;
  while (!render_window_is_idle()) {
    if (waited_ms >= kWifiCredRenderIdleMaxWaitMs) {
      return false;
    }
    vTaskDelay(pdMS_TO_TICKS(kWifiCredRenderIdlePollMs));
    waited_ms += kWifiCredRenderIdlePollMs;
  }
  return true;
}

/** @brief 避难回调：擦除 Sector 510 并烧录整页凭据，不打印、不分配。 */
static void __not_in_flash_func(wifi_cred_flash_program)(void* param) {
  s_callback_ran = true;
  (void)param;
  flash_range_erase(kWifiCredFlashOffset, FLASH_SECTOR_SIZE);
  flash_range_program(kWifiCredFlashOffset, s_flash_page, FLASH_PAGE_SIZE);
}

/** @brief 避难回调：擦除 Sector 510，清除已保存凭据。 */
static void __not_in_flash_func(wifi_cred_flash_erase)(void* param) {
  s_callback_ran = true;
  (void)param;
  flash_range_erase(kWifiCredFlashOffset, FLASH_SECTOR_SIZE);
}

/** @brief 回读 Sector 510 并比对是否与期望凭据完全一致，随即清零临时副本。 */
static bool wifi_cred_read_back_matches(const WifiCred* expected) {
  WifiCred readback;
  if (!wifi_cred_store_load(&readback)) {
    return false;
  }
  const bool match = strcmp(readback.ssid, expected->ssid) == 0 &&
                     strcmp(readback.psk, expected->psk) == 0;
  secure_memzero(&readback, sizeof(readback));
  return match;
}

/** @brief 直接从 XIP 回读 Sector 510 首页，确认所有字节已擦成 0xFF。 */
static bool wifi_cred_page_is_erased(void) {
  const volatile uint8_t* xip_page =
      (const volatile uint8_t*)(uintptr_t)(XIP_BASE + kWifiCredFlashOffset);
  for (size_t i = 0u; i < (size_t)kWifiCredPageSize; ++i) {
    if (xip_page[i] != 0xFFu) {
      return false;
    }
  }
  return true;
}

bool wifi_cred_store_load(WifiCred* out_cred) {
  if (out_cred == NULL) {
    return false;
  }
  const uint8_t* xip_page =
      (const uint8_t*)(uintptr_t)(XIP_BASE + kWifiCredFlashOffset);
  return wifi_cred_parse(xip_page, kWifiCredPageSize, out_cred);
}

/** @brief 持锁状态下执行凭据落盘与回读校验。 */
static WifiCredStorageResult wifi_cred_store_save_locked(const WifiCred* cred) {
  if (xPortGetFreeHeapSize() < kWifiCredMinFreeHeapBytes) {
    return kWifiCredErrNoHeap;
  }
  if (!wait_render_idle()) {
    return kWifiCredErrWindowBusy;
  }
  if (!wifi_cred_pack(cred, s_flash_page, sizeof(s_flash_page))) {
    return kWifiCredErrInvalidArg;
  }

  s_callback_ran = false;
  const int rc = flash_safe_execute(wifi_cred_flash_program, NULL,
                                    kWifiCredFlashTimeoutMs);
  secure_memzero(s_flash_page, sizeof(s_flash_page));

  WifiCredStorageResult result;
  if (rc == PICO_OK) {
    result =
        wifi_cred_read_back_matches(cred) ? kWifiCredOk : kWifiCredErrVerify;
  } else if (rc == PICO_ERROR_TIMEOUT) {
    if (!s_callback_ran) {
      result = kWifiCredErrEnterTimeout;
    } else {
      result = wifi_cred_read_back_matches(cred) ? kWifiCredOk
                                                 : kWifiCredErrExitTimeout;
    }
  } else if (rc == PICO_ERROR_INSUFFICIENT_RESOURCES) {
    result = kWifiCredErrNoResources;
  } else {
    result = kWifiCredErrVerify;
  }
  printf("wifi_cred: save rc=%d\n", (int)result);
  return result;
}

/** @brief 持锁状态下执行 Sector 510 擦除与回读确认。 */
static WifiCredStorageResult wifi_cred_store_erase_locked(void) {
  if (xPortGetFreeHeapSize() < kWifiCredMinFreeHeapBytes) {
    return kWifiCredErrNoHeap;
  }
  if (!wait_render_idle()) {
    return kWifiCredErrWindowBusy;
  }

  s_callback_ran = false;
  const int rc =
      flash_safe_execute(wifi_cred_flash_erase, NULL, kWifiCredFlashTimeoutMs);

  WifiCredStorageResult result;
  if (rc == PICO_OK) {
    result = wifi_cred_page_is_erased() ? kWifiCredOk : kWifiCredErrVerify;
  } else if (rc == PICO_ERROR_TIMEOUT) {
    if (!s_callback_ran) {
      result = kWifiCredErrEnterTimeout;
    } else {
      result =
          wifi_cred_page_is_erased() ? kWifiCredOk : kWifiCredErrExitTimeout;
    }
  } else if (rc == PICO_ERROR_INSUFFICIENT_RESOURCES) {
    result = kWifiCredErrNoResources;
  } else {
    result = kWifiCredErrVerify;
  }
  printf("wifi_cred: erase rc=%d\n", (int)result);
  return result;
}

WifiCredStorageResult wifi_cred_store_save(const WifiCred* cred) {
  if (!wifi_cred_validate(cred, NULL, NULL)) {
    return kWifiCredErrInvalidArg;
  }
  SemaphoreHandle_t mutex = wifi_cred_store_mutex();
  (void)xSemaphoreTake(mutex, portMAX_DELAY);
  const WifiCredStorageResult result = wifi_cred_store_save_locked(cred);
  (void)xSemaphoreGive(mutex);
  return result;
}

WifiCredStorageResult wifi_cred_store_erase(void) {
  SemaphoreHandle_t mutex = wifi_cred_store_mutex();
  (void)xSemaphoreTake(mutex, portMAX_DELAY);
  const WifiCredStorageResult result = wifi_cred_store_erase_locked();
  (void)xSemaphoreGive(mutex);
  return result;
}

#else /* !(defined(PICO_ON_DEVICE) && PICO_ON_DEVICE) */

bool wifi_cred_store_load(WifiCred* out_cred) {
  (void)out_cred;
  return false;
}

WifiCredStorageResult wifi_cred_store_save(const WifiCred* cred) {
  (void)cred;
  return kWifiCredErrVerify;
}

WifiCredStorageResult wifi_cred_store_erase(void) { return kWifiCredErrVerify; }

#endif /* defined(PICO_ON_DEVICE) && PICO_ON_DEVICE */
