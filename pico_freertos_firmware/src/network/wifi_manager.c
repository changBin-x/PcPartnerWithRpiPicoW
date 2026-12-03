/**
 * @file wifi_manager.c
 * @brief CYW43439 联网管理：双源凭据、SoftAP 配网、试连回滚与退避重连。
 *
 * 所有无线模式切换与连接均在 Core 0 的独立任务中串行完成：
 *  - 启动时优先读取 Sector 510 持久化凭据，其次回退编译期密钥，皆空则进配网；
 *  - 支持 SoftAP/USB 提交新凭据试连，失败自动保留旧凭据回滚；
 *  - 支持 3 秒长按重配与 USB 恢复出厂设置。
 */

#include "wifi_manager.h"

#include <stdint.h>

#if defined(PICO_ON_DEVICE) && PICO_ON_DEVICE

#include <stddef.h>
#include <stdio.h>
#include <string.h>

#include "FreeRTOS.h"
#include "cyw43.h"
#include "firmware_checkin.h"
#include "firmware_secrets.h"
#include "pico/cyw43_arch.h"
#include "softap_portal.h"
#include "system_state.h"
#include "task.h"
#include "wifi_cred_store.h"

#endif /* defined(PICO_ON_DEVICE) && PICO_ON_DEVICE */

/* 单次连接尝试的超时时间。 */
#define kWifiConnectTimeoutMs 15000u
/* 已连接时的掉线轮询周期。 */
#define kWifiStatusPollMs 1000u
/* SoftAP 配网等待循环的轮询周期。 */
#define kWifiProvisionPollMs 500u
/* Wi-Fi 管理任务栈（字），4KB。 */
#define kWifiTaskStackWords 1024u
/* Wi-Fi 管理任务优先级，低于 UDP 接收任务。 */
#define kWifiTaskPriority 2u
/* 退避表长度，也是“之后固定 30 秒”的起点。 */
#define kWifiBackoffCount 4

static const uint32_t kBackoffDelaysMs[kWifiBackoffCount] = {
    1000u,
    3000u,
    10000u,
    30000u,
};

/* 任务之间只通过这个标志交流连接状态；bool 在 Cortex-M0+ 上是原子访问。 */
static volatile bool s_connected = false;
static volatile bool s_network_ready = false;
static volatile bool s_ap_active = false;
#if defined(PICO_ON_DEVICE) && PICO_ON_DEVICE
/* 通过 volatile 指针读取编译期凭据，避免空串时被常量折叠掉连接路径。 */
static const char* volatile s_wifi_ssid = kFirmwareWifiSsid;
static const char* volatile s_wifi_psk = kFirmwareWifiPassword;
static bool s_started = false;

/* 下列凭据与请求状态可能被 USB/UDP/UI 任务并发更新，均在临界区内短拷贝。 */
static WifiCred s_active_cred;
static volatile bool s_has_active_cred = false;
static WifiCred s_pending_cred;
static bool s_pending_persist = false;
static volatile bool s_has_pending_connect = false;
/* 每次恢复出厂设置自增，用来识别跨越 15 秒试连窗口的过期结果。 */
static uint32_t s_reset_gen = 0u;
static volatile bool s_provision_requested = false;
static volatile bool s_lockout_exit_requested = false;
#endif

uint32_t wifi_manager_backoff_delay_ms(int attempt) {
  if (attempt < 0) {
    return kBackoffDelaysMs[0];
  }
  if (attempt >= kWifiBackoffCount) {
    return kBackoffDelaysMs[kWifiBackoffCount - 1];
  }
  return kBackoffDelaysMs[attempt];
}

bool wifi_manager_is_connected(void) { return s_connected; }

bool wifi_manager_is_network_ready(void) { return s_network_ready; }

bool wifi_manager_is_ap_active(void) { return s_ap_active; }

#if defined(PICO_ON_DEVICE) && PICO_ON_DEVICE

/* 退避期间的分片长度：每 500 ms 醒一次签到并检查配网/试连请求。 */
#define kWifiBackoffSliceMs 500u

/** @brief 使用 volatile 写入清零敏感凭据内存，防止被编译器优化掉。 */
static void secure_memzero(void* ptr, size_t len) {
  volatile uint8_t* p = (volatile uint8_t*)ptr;
  while (len-- > 0u) {
    *p++ = 0u;
  }
}

/** @brief 按密码是否为空选择 WPA2-AES 或开放认证方式。 */
static uint32_t auth_for_psk(const char* psk) {
  return (psk != NULL && psk[0] != '\0') ? CYW43_AUTH_WPA2_AES_PSK
                                         : CYW43_AUTH_OPEN;
}

/** @brief 按优先级加载初始凭据：Sector 510 > 编译期密钥 > 进入配网。 */
static void load_initial_cred(void) {
  WifiCred loaded;
  memset(&loaded, 0, sizeof(loaded));

  if (wifi_cred_store_load(&loaded)) {
    taskENTER_CRITICAL();
    s_active_cred = loaded;
    s_has_active_cred = true;
    taskEXIT_CRITICAL();
    printf("Wi-Fi 凭据来自 Flash Sector 510，SSID：%s\n", loaded.ssid);
    secure_memzero(&loaded, sizeof(loaded));
    return;
  }

  const char* ssid = s_wifi_ssid;
  const char* psk = s_wifi_psk;
  if (ssid != NULL && ssid[0] != '\0') {
    snprintf(loaded.ssid, sizeof(loaded.ssid), "%s", ssid);
    snprintf(loaded.psk, sizeof(loaded.psk), "%s", psk != NULL ? psk : "");
    taskENTER_CRITICAL();
    s_active_cred = loaded;
    s_has_active_cred = true;
    taskEXIT_CRITICAL();
    printf("Wi-Fi 凭据来自编译期配置，SSID：%s\n", loaded.ssid);
    secure_memzero(&loaded, sizeof(loaded));
    return;
  }

  taskENTER_CRITICAL();
  secure_memzero(&s_active_cred, sizeof(s_active_cred));
  s_has_active_cred = false;
  taskEXIT_CRITICAL();
  printf("未找到可用 Wi-Fi 凭据，将进入 SoftAP 配网模式。\n");
}

static void wifi_manager_sleep_with_check_in(uint32_t total_ms) {
  uint32_t remaining = total_ms;
  while (remaining > 0u) {
    if (s_has_pending_connect || s_provision_requested) {
      return;
    }
    uint32_t slice =
        remaining < kWifiBackoffSliceMs ? remaining : kWifiBackoffSliceMs;
    vTaskDelay(pdMS_TO_TICKS(slice));
    remaining -= slice;
    FIRMWARE_CHECK_IN(kSupervisorSlotWifi);
    if (s_has_pending_connect || s_provision_requested) {
      return;
    }
  }
}

/* 已连接时每秒检查一次链路；掉线或收到配网/试连请求后立即返回。 */
static void wifi_manager_wait_while_connected(void) {
  for (;;) {
    /* 已连接期间主循环停在这里，签到必须在这一层也有。 */
    FIRMWARE_CHECK_IN(kSupervisorSlotWifi);
    if (s_has_pending_connect || s_provision_requested) {
      s_connected = false;
      system_state_set_wifi_status(false);
      return;
    }
    vTaskDelay(pdMS_TO_TICKS(kWifiStatusPollMs));
    if (s_has_pending_connect || s_provision_requested) {
      s_connected = false;
      system_state_set_wifi_status(false);
      return;
    }
    /* 必须用 cyw43_tcpip_link_status：cyw43_wifi_link_status() 只会返回
     * CYW43_LINK_JOIN/DOWN/FAIL 等，永远不会返回 CYW43_LINK_UP（那是
     * 「netif 已启用 + 链路已通 + 已拿到 IP」的合成状态）。用错 API 会让
     * 每次轮询都判定「已断开」，进而每秒重连一次。 */
    const int status = cyw43_tcpip_link_status(&cyw43_state, CYW43_ITF_STA);
    if (status == CYW43_LINK_UP) {
      continue;
    }
    printf("Wi-Fi 连接已断开（链路状态码 %d），立即重连。\n", status);
    s_connected = false;
    system_state_set_wifi_status(false);
    return;
  }
}

/** @brief 运行 SoftAP 配网循环，直到收到试连请求、重配请求或锁定退出。 */
static void wifi_manager_run_provision_loop(void) {
  taskENTER_CRITICAL();
  s_provision_requested = false;
  s_lockout_exit_requested = false;
  taskEXIT_CRITICAL();

  s_connected = false;
  system_state_set_wifi_status(false);

  /* 关掉残留的 STA 关联，避免旧连接与 SoftAP 抢信道或留下旧路由。 */
  cyw43_arch_disable_sta_mode();

  if (softap_portal_start()) {
    s_ap_active = true;
    s_network_ready = true;
  } else {
    /* 不进入无限等待，交给主循环 1 秒后重新开热点。 */
    printf("SoftAP 配网热点启动失败，1 秒后重试。\n");
    FIRMWARE_CHECK_IN(kSupervisorSlotWifi);
    vTaskDelay(pdMS_TO_TICKS(1000));
    FIRMWARE_CHECK_IN(kSupervisorSlotWifi);
    taskENTER_CRITICAL();
    s_provision_requested = true;
    taskEXIT_CRITICAL();
    return;
  }

  for (;;) {
    FIRMWARE_CHECK_IN(kSupervisorSlotWifi);
    if (s_has_pending_connect) {
      return;
    }
    if (s_provision_requested) {
      if (s_ap_active) {
        softap_portal_stop_radio_only();
        s_ap_active = false;
      }
      return;
    }
    if (s_lockout_exit_requested) {
      taskENTER_CRITICAL();
      s_lockout_exit_requested = false;
      const bool has_old_cred = s_has_active_cred;
      taskEXIT_CRITICAL();

      /* 留出 500 ms 让锁定应答包通过 lwIP 发完再关无线。 */
      vTaskDelay(pdMS_TO_TICKS(kWifiProvisionPollMs));
      FIRMWARE_CHECK_IN(kSupervisorSlotWifi);
      if (has_old_cred) {
        softap_portal_stop();
        s_ap_active = false;
        return;
      }
      softap_portal_stop_radio_only();
      s_ap_active = false;
      /* 无旧凭据时保留屏幕锁定提示，等待 USB 配网或长按 3 秒重入。 */
      while (!s_has_pending_connect && !s_provision_requested) {
        FIRMWARE_CHECK_IN(kSupervisorSlotWifi);
        vTaskDelay(pdMS_TO_TICKS(kWifiProvisionPollMs));
      }
      return;
    }
    vTaskDelay(pdMS_TO_TICKS(kWifiProvisionPollMs));
  }
}

/** @brief 执行一次来自 SoftAP 或 USB 的试连；失败时保留原凭据回滚。 */
static void wifi_manager_handle_pending_connect(int* attempt) {
  WifiCred trial;
  bool persist = false;
  uint32_t start_gen = 0u;
  memset(&trial, 0, sizeof(trial));

  taskENTER_CRITICAL();
  trial = s_pending_cred;
  persist = s_pending_persist;
  start_gen = s_reset_gen;
  secure_memzero(&s_pending_cred, sizeof(s_pending_cred));
  s_pending_persist = false;
  s_has_pending_connect = false;
  taskEXIT_CRITICAL();

  /* 只关无线、不关配网页：15 秒试连期间屏幕保持「正在尝试连接 Wi-Fi...」。 */
  if (s_ap_active) {
    softap_portal_stop_radio_only();
    s_ap_active = false;
  }

  cyw43_arch_enable_sta_mode();
  printf("Wi-Fi 正在试连 SSID：%s\n", trial.ssid);
  const int result = cyw43_arch_wifi_connect_timeout_ms(
      trial.ssid, trial.psk, auth_for_psk(trial.psk), kWifiConnectTimeoutMs);
  FIRMWARE_CHECK_IN(kSupervisorSlotWifi);

  taskENTER_CRITICAL();
  const bool gen_ok = (s_reset_gen == start_gen);
  if (!gen_ok) {
    /* 试连期间收到恢复出厂设置：丢弃本次结果并退回配网。 */
    s_has_active_cred = false;
    s_provision_requested = true;
  }
  taskEXIT_CRITICAL();
  if (!gen_ok) {
    secure_memzero(&trial, sizeof(trial));
    s_connected = false;
    system_state_set_wifi_status(false);
    return;
  }

  if (result == 0) {
    taskENTER_CRITICAL();
    s_active_cred = trial;
    s_has_active_cred = true;
    taskEXIT_CRITICAL();
    if (persist) {
      const WifiCredStorageResult save_rc = wifi_cred_store_save(&trial);
      if (save_rc != kWifiCredOk) {
        printf("Wi-Fi 凭据落盘失败（错误码 %d），仅保留内存态。\n",
               (int)save_rc);
      }
    }
    printf("Wi-Fi 试连成功：%s\n", trial.ssid);
    secure_memzero(&trial, sizeof(trial));
    s_connected = true;
    system_state_set_wifi_status(true);
    /* 无论此前是否锁定，试连成功都必须离开配网页。 */
    system_state_exit_provision();
    *attempt = 0;
    wifi_manager_wait_while_connected();
    return;
  }

  secure_memzero(&trial, sizeof(trial));
  s_connected = false;
  system_state_set_wifi_status(false);
  printf("Wi-Fi 试连失败（错误码 %d），回滚既有凭据。\n", result);
  taskENTER_CRITICAL();
  const bool rollback = s_has_active_cred;
  if (!rollback) {
    s_provision_requested = true;
  }
  taskEXIT_CRITICAL();
  if (rollback) {
    /* 回滚到旧凭据也要离开配网页，否则锁定态会一直卡在配网屏。 */
    system_state_exit_provision();
  }
}

static void wifi_manager_task(void* argument) {
  (void)argument;

  softap_portal_init_sync();
  load_initial_cred();

  int result = cyw43_arch_init();
  if (result != 0) {
    printf("Wi-Fi 芯片初始化失败，错误码 %d；联网功能不可用。\n", result);
    s_connected = false;
    system_state_set_wifi_status(false);
    FIRMWARE_CHECK_IN_DISABLE(kSupervisorSlotWifi);
    vTaskDelete(NULL);
    return;
  }
  s_network_ready = true;

  /* 关闭 Wi-Fi 省电：这块屏由 USB 常供电，不需要省电。默认的 PM2 会在
   * 空闲后休眠，下行数据要等下一个 DTIM 才被唤醒，实测表现为 TLS 握手
   * 偶发 5 秒读超时（天气与 IP 定位同时失败）。关掉后链路延迟稳定。 */
  (void)cyw43_wifi_pm(&cyw43_state, CYW43_NONE_PM);

  int attempt = 0;
  for (;;) {
    FIRMWARE_CHECK_IN(kSupervisorSlotWifi);

    if (s_has_pending_connect) {
      wifi_manager_handle_pending_connect(&attempt);
      continue;
    }

    if (!s_has_active_cred || s_provision_requested) {
      wifi_manager_run_provision_loop();
      attempt = 0;
      continue;
    }

    WifiCred cur;
    bool has_cur = false;
    memset(&cur, 0, sizeof(cur));
    taskENTER_CRITICAL();
    if (s_has_active_cred) {
      cur = s_active_cred;
      has_cur = true;
    }
    taskEXIT_CRITICAL();
    if (!has_cur) {
      continue;
    }

    cyw43_arch_enable_sta_mode();
    result = cyw43_arch_wifi_connect_timeout_ms(
        cur.ssid, cur.psk, auth_for_psk(cur.psk), kWifiConnectTimeoutMs);
    if (result == 0) {
      printf("Wi-Fi 已连接：%s\n", cur.ssid);
      secure_memzero(&cur, sizeof(cur));
      s_connected = true;
      system_state_set_wifi_status(true);
      attempt = 0;
      wifi_manager_wait_while_connected();
      continue;
    }

    secure_memzero(&cur, sizeof(cur));
    uint32_t delay_ms = wifi_manager_backoff_delay_ms(attempt);
    if (attempt < kWifiBackoffCount) {
      ++attempt;
    }
    s_connected = false;
    system_state_set_wifi_status(false);
    printf("Wi-Fi 连接失败（错误码 %d），%u 毫秒后重试。\n", result,
           (unsigned)delay_ms);
    wifi_manager_sleep_with_check_in(delay_ms);
  }
}

int wifi_manager_get_rssi(void) {
  if (!s_connected) {
    return 0;
  }
  int32_t rssi = 0;
  if (cyw43_wifi_get_rssi(&cyw43_state, &rssi) == 0) {
    return (int)rssi;
  }
  return 0;
}

bool wifi_manager_request_connect(const char* ssid, const char* psk,
                                  bool persist) {
  if (ssid == NULL || ssid[0] == '\0') {
    return false;
  }
  const size_t ssid_len = strlen(ssid);
  if (ssid_len == 0u || ssid_len > kWifiCredSsidMax) {
    return false;
  }
  const char* safe_psk = (psk != NULL) ? psk : "";
  const size_t psk_len = strlen(safe_psk);
  if (psk_len != 0u && (psk_len < 8u || psk_len > kWifiCredPskMax)) {
    return false;
  }

  taskENTER_CRITICAL();
  memset(&s_pending_cred, 0, sizeof(s_pending_cred));
  memcpy(s_pending_cred.ssid, ssid, ssid_len);
  memcpy(s_pending_cred.psk, safe_psk, psk_len);
  s_pending_persist = persist;
  s_has_pending_connect = true;
  s_lockout_exit_requested = false;
  taskEXIT_CRITICAL();
  return true;
}

void wifi_manager_request_provision(void) {
  taskENTER_CRITICAL();
  s_provision_requested = true;
  s_lockout_exit_requested = false;
  taskEXIT_CRITICAL();
}

void wifi_manager_request_lockout_exit(void) {
  taskENTER_CRITICAL();
  s_lockout_exit_requested = true;
  taskEXIT_CRITICAL();
}

bool wifi_manager_factory_reset(void) {
  const WifiCredStorageResult rc = wifi_cred_store_erase();
  taskENTER_CRITICAL();
  secure_memzero(&s_active_cred, sizeof(s_active_cred));
  s_has_active_cred = false;
  secure_memzero(&s_pending_cred, sizeof(s_pending_cred));
  s_pending_persist = false;
  s_has_pending_connect = false;
  ++s_reset_gen;
  s_provision_requested = true;
  s_lockout_exit_requested = false;
  taskEXIT_CRITICAL();
  return rc == kWifiCredOk;
}

bool wifi_manager_start(void) {
  if (s_started) {
    return true;
  }
  s_connected = false;
  s_network_ready = false;
  s_ap_active = false;
  system_state_set_wifi_status(false);
  TaskHandle_t task = NULL;
  BaseType_t created =
      xTaskCreate(wifi_manager_task, "wifi_manager", kWifiTaskStackWords, NULL,
                  kWifiTaskPriority, &task);
  if (created != pdPASS || task == NULL) {
    printf("Wi-Fi 管理任务创建失败。\n");
    return false;
  }
#if (configNUMBER_OF_CORES > 1)
  vTaskCoreAffinitySet(task, 1u << 0);
#endif
  s_started = true;
  return true;
}

#else /* !(defined(PICO_ON_DEVICE) && PICO_ON_DEVICE) */

int wifi_manager_get_rssi(void) { return 0; }

bool wifi_manager_request_connect(const char* ssid, const char* psk,
                                  bool persist) {
  (void)ssid;
  (void)psk;
  (void)persist;
  return false;
}

void wifi_manager_request_provision(void) {}

void wifi_manager_request_lockout_exit(void) {}

bool wifi_manager_factory_reset(void) { return false; }

bool wifi_manager_start(void) { return false; }

#endif /* defined(PICO_ON_DEVICE) && PICO_ON_DEVICE */
