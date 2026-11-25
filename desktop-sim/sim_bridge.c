/**
 * sim_bridge.c — PC 桌面仿真桥接 DLL。
 *
 * 链接的渲染/解析/状态机/农历/时间换算全部是 pico_freertos_firmware 的
 * 原始源码（零改动），仅由本文件做三件事：
 *   1. 提供 C ABI 供 Python ctypes 调用；
 *   2. 用内存 DisplayBackend 收固件渲染出的 RGB565 切片，转 RGB888 缓冲；
 *   3. 用本机墙钟代替 NTP / 用注入数据代替高德 HTTPS 天气（界面口径不变）。
 */

#include <math.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
#include <windows.h>

#include "asset_store.h"
#include "cJSON.h"
#include "lunar_service.h"
#include "metrics_parser.h"
#include "ntp_service.h"
#include "st7735s_driver.h"
#include "system_state.h"
#include "theme_switch.h"
#include "ui_render.h"
#include "weather_service.h"

#ifdef _WIN32
#define SIM_EXPORT __declspec(dllexport)
#else
#define SIM_EXPORT
#endif

static uint16_t s_frame[kDisplayWidth * kDisplayHeight];
static unsigned char s_rgb[kDisplayWidth * kDisplayHeight * 3];

static long long s_fed_packets = 0;
static long long s_invalid_packets = 0;
static int s_last_second = -1;

/* ---------------------------------------------------------------- 内存后端 */

static bool mem_begin(DisplayBackend* self) {
  (void)self;
  return true;
}

static bool mem_write(DisplayBackend* self, int y, int height,
                      const uint16_t* pixels, size_t count) {
  (void)self;
  if (y < 0 || y + height > kDisplayHeight) {
    return false;
  }
  memcpy(&s_frame[y * kDisplayWidth], pixels, count * sizeof(uint16_t));
  return true;
}

static void mem_end(DisplayBackend* self) { (void)self; }

/* ---------------------------------------------------------------- 导出接口 */

SIM_EXPORT int sim_init(void) {
  if (!asset_store_init()) {
    fprintf(stderr, "[sim] 资源初始化失败（需设置 PICO_ASSETS_DIR）\n");
    return -1;
  }
  if (!ui_render_init()) {
    fprintf(stderr, "[sim] 字库初始化失败\n");
    return -2;
  }
  const AssetBlob* lunar_blob = asset_store_lunar_table();
  if (lunar_blob == NULL) {
    fprintf(stderr, "[sim] 农历表缺失\n");
    return -3;
  }
  lunar_service_init_from_memory(lunar_blob->data, lunar_blob->size);

  system_state_init();
  system_state_set_theme(kThemeSwiss);

  /* WiFi 真实路径是 wifi_manager 异步回调；仿真视为已连接。 */
  system_state_set_wifi_status(true);

  /* 天气不再注入：与真机开机一致，valid=false 显示「天气暂不可用」，
   * 由 Python 侧高德 HTTP 线程经 sim_feed_weather_json() 填入真实数据。 */
  return 0;
}

/**
 * 高德 IP 定位 JSON → 6 位 adcode（复用固件 weather_service_parse_ip_json）。
 * 成功返回 1。
 */
SIM_EXPORT int sim_ip_json_to_adcode(const char* json, char* out,
                                     unsigned int size) {
  return weather_service_parse_ip_json(json, out, (size_t)size) ? 1 : 0;
}

/**
 * 高德实况天气 JSON → 状态机（复用固件 weather_service_parse_json，
 * 内含 city/weather/temperature 提取与 valid/is_stale 规则）。
 * 成功返回 0。
 */
SIM_EXPORT int sim_feed_weather_json(const char* json, unsigned int length) {
  (void)length;
  WeatherData weather;
  if (!weather_service_parse_json(json, &weather)) {
    return -1;
  }
  system_state_update_weather(&weather);
  return 0;
}

/** 长时间拉取失败后把天气标记为过期（与固件 weather_mark_stale 同义）。 */
SIM_EXPORT void sim_mark_weather_stale(void) {
  SystemSnapshot snap;
  system_state_get_snapshot(&snap);
  WeatherData stale = snap.weather;
  if (!stale.valid) {
    return;
  }
  stale.is_stale = true;
  system_state_update_weather(&stale);
}

/** 喂一个「UDP 报文」：走固件真实 metrics_parser（含全部校验与丢包规则）。 */
SIM_EXPORT int sim_feed_packet(const unsigned char* data, unsigned int length) {
  static MetricsParser parser;
  static int parser_ready = 0;
  if (!parser_ready) {
    metrics_parser_init(&parser);
    parser_ready = 1;
  }
  PcMetricsData metrics;
  const MetricsParseResult result =
      metrics_parser_parse(&parser, (const char*)data, (size_t)length, &metrics);
  if (result != kMetricsParseOk) {
    ++s_invalid_packets;
    return (int)result;
  }
  /* 与固件 udp_listener_task 相同：合法包带当前毫秒 tick 写入状态机。 */
  system_state_update_metrics(&metrics, (uint32_t)GetTickCount64());
  ++s_fed_packets;
  return 0;
}

/**
 * 每一帧调用（约 20 ms 一次）：
 *  - 秒变化时用真实 ntp_service 换算函数推进墙钟（UTC+8）；
 *  - 日期变化时用真实农历表换算（实际上随秒一起查，与固件节奏一致）；
 *  - 推进 3 秒断流状态机（真实超时逻辑）。
 */
SIM_EXPORT void sim_tick(void) {
  const long long now_ms = GetTickCount64();
  system_state_check_timeouts((uint32_t)now_ms);

  const time_t unix_utc = time(NULL);
  const uint32_t local =
      ntp_service_local_unix((uint32_t)unix_utc) % 86400u;
  (void)local; /* 仅证明换算路径可用；真正使用在下面 civil 换算 */

  ClockData clock;
  if (!ntp_service_civil_from_unix(
          ntp_service_local_unix((uint32_t)unix_utc), &clock)) {
    return;
  }
  clock.time_synced = true;
  if (clock.second != s_last_second) {
    s_last_second = clock.second;
    system_state_update_clock(&clock);

    LunarDate lunar;
    if (lunar_service_lookup(clock.year, clock.month, clock.day, &lunar)) {
      LunarData data;
      memset(&data, 0, sizeof(data));
      data.valid = true;
      strcpy(data.gz_year, lunar.ganzhi_year);
      strcpy(data.lunar_md, lunar.lunar_month_day);
      system_state_update_lunar(&data);
    }
  }
}

/** 直选主题（供键盘 1-5）；越界值由 system_state_set_theme 夹紧。 */
SIM_EXPORT void sim_set_theme(int theme) {
  system_state_set_theme((UiThemeId)theme);
}

/** 真实 theme_switch_advance：按键循环五套主题，返回新主题。 */
SIM_EXPORT int sim_advance_theme(void) {
  SystemSnapshot snap;
  system_state_get_snapshot(&snap);
  const UiThemeId next = theme_switch_advance(snap.theme_id, true);
  system_state_set_theme(next);
  return (int)next;
}

SIM_EXPORT int sim_current_theme(void) {
  SystemSnapshot snap;
  system_state_get_snapshot(&snap);
  return (int)snap.theme_id;
}

SIM_EXPORT int sim_ui_mode(void) {
  SystemSnapshot snap;
  system_state_get_snapshot(&snap);
  return (int)snap.ui_mode;
}

/* RGB565 帧缓冲 → RGB888 静态缓冲。 */
static const unsigned char* frame_to_rgb(void) {
  for (int i = 0; i < kDisplayWidth * kDisplayHeight; ++i) {
    const uint16_t px = s_frame[i];
    s_rgb[i * 3 + 0] = (unsigned char)(((px >> 11) & 0x1Fu) * 255u / 31u);
    s_rgb[i * 3 + 1] = (unsigned char)(((px >> 5) & 0x3Fu) * 255u / 63u);
    s_rgb[i * 3 + 2] = (unsigned char)((px & 0x1Fu) * 255u / 31u);
  }
  return s_rgb;
}

/** 渲染当前快照全帧，返回 128*160*3 RGB888 静态缓冲指针。 */
SIM_EXPORT const unsigned char* sim_render_frame(void) {
  static DisplayBackend backend = {"sim", mem_begin, mem_write, mem_end, NULL};
  SystemSnapshot snap;
  system_state_get_snapshot(&snap);
  if (!ui_render_draw_frame(&backend, &snap)) {
    return NULL;
  }
  return frame_to_rgb();
}

/**
 * 按指定页面渲染当前快照（0=仪表盘 1=时钟），不改动全局状态机。
 * 供双面板同屏展示：左面板永远画仪表盘、右面板永远画时钟，
 * 页面选择只覆盖局部快照字段，真实 ui_mode/超时逻辑照常运转。
 */
SIM_EXPORT const unsigned char* sim_render_frame_mode(int mode) {
  static DisplayBackend backend = {"sim", mem_begin, mem_write, mem_end, NULL};
  SystemSnapshot snap;
  system_state_get_snapshot(&snap);
  snap.ui_mode = (mode == 1) ? kUiModeClock : kUiModeDashboard;
  if (!ui_render_draw_frame(&backend, &snap)) {
    return NULL;
  }
  return frame_to_rgb();
}

SIM_EXPORT long long sim_stat_packets(void) { return s_fed_packets; }
SIM_EXPORT long long sim_stat_invalid(void) { return s_invalid_packets; }

/**
 * @brief 校验字符串是否为非空合法 UTF-8 且不含 ASCII 控制字符。
 *
 * 拒绝孤立续字节、过长编码、代理区码位 (U+D800..U+DFFF)、越界码位
 * (> U+10FFFF)、截断多字节序列以及 < 0x20 或 0x7F 的控制字符。
 *
 * @param s         待校验的以 NUL 结尾的字节串。
 * @param max_bytes 允许的最大字节长度（不含结尾 NUL）。
 * @return 合法返回 true，否则返回 false。
 */
static bool sim_valid_utf8_text(const char* s, size_t max_bytes) {
  if (s == NULL || s[0] == '\0') {
    return false;
  }
  const size_t len = strlen(s);
  if (len > max_bytes) {
    return false;
  }
  size_t i = 0u;
  while (i < len) {
    const unsigned char b0 = (unsigned char)s[i];
    if (b0 < 0x80u) {
      if (b0 < 0x20u || b0 == 0x7Fu) {
        return false;
      }
      i += 1u;
    } else if ((b0 & 0xE0u) == 0xC0u) {
      if (b0 < 0xC2u || i + 1u >= len) {
        return false;
      }
      const unsigned char b1 = (unsigned char)s[i + 1u];
      if ((b1 & 0xC0u) != 0x80u) {
        return false;
      }
      i += 2u;
    } else if ((b0 & 0xF0u) == 0xE0u) {
      if (i + 2u >= len) {
        return false;
      }
      const unsigned char b1 = (unsigned char)s[i + 1u];
      const unsigned char b2 = (unsigned char)s[i + 2u];
      if ((b1 & 0xC0u) != 0x80u || (b2 & 0xC0u) != 0x80u) {
        return false;
      }
      if ((b0 == 0xE0u && b1 < 0xA0u) || (b0 == 0xEDu && b1 >= 0xA0u)) {
        return false;
      }
      i += 3u;
    } else if ((b0 & 0xF8u) == 0xF0u) {
      if (b0 > 0xF4u || i + 3u >= len) {
        return false;
      }
      const unsigned char b1 = (unsigned char)s[i + 1u];
      const unsigned char b2 = (unsigned char)s[i + 2u];
      const unsigned char b3 = (unsigned char)s[i + 3u];
      if ((b1 & 0xC0u) != 0x80u || (b2 & 0xC0u) != 0x80u ||
          (b3 & 0xC0u) != 0x80u) {
        return false;
      }
      if ((b0 == 0xF0u && b1 < 0x90u) || (b0 == 0xF4u && b1 > 0x8Fu)) {
        return false;
      }
      i += 4u;
    } else {
      return false;
    }
  }
  return true;
}

/**
 * @brief 喂入主机天气推送快照，直接更新系统状态机。
 *
 * @param city        城市名称（UTF-8，1..24 字节）。
 * @param weather     天气现象（UTF-8，1..24 字节）。
 * @param temperature 温度摄氏度，合法范围 [-80, 70]。
 * @param ts          Unix 时间戳，必须非零。
 * @return 成功返回 0；任一参数非法返回 -1。
 */
SIM_EXPORT int sim_feed_weather_push(const char* city, const char* weather,
                                     int temperature, unsigned int ts) {
  if (!sim_valid_utf8_text(city, 24u) ||
      !sim_valid_utf8_text(weather, 24u) || ts == 0u ||
      temperature < -80 || temperature > 70) {
    return -1;
  }
  WeatherData data;
  memset(&data, 0, sizeof(data));
  snprintf(data.city, sizeof(data.city), "%s", city);
  snprintf(data.weather, sizeof(data.weather), "%s", weather);
  data.temperature = temperature;
  data.is_stale = false;
  data.valid = true;
  system_state_update_weather(&data);
  return 0;
}

/**
 * @brief 喂入 CTL 控制 JSON（支持 theme / wx / probe 指令）。
 *
 * @param json   指向 JSON 字节缓冲区的指针。
 * @param length 缓冲区字节长度。
 * @return 0 成功；-1 空指针或零长度；-2 非法 JSON、非对象或尾部有非空白字符；
 *         -3 缺少字符串字段 c；-4 theme id 非法；-5 wx 字段非法；-6 未知指令。
 */
SIM_EXPORT int sim_feed_ctl_json(const char* json, unsigned int length) {
  if (json == NULL || length == 0u) {
    return -1;
  }
  const char* parse_end = NULL;
  cJSON* root = cJSON_ParseWithLengthOpts(json, (size_t)length, &parse_end, 0);
  if (root == NULL || !cJSON_IsObject(root) || parse_end == NULL ||
      parse_end < json || parse_end > json + length) {
    cJSON_Delete(root);
    return -2;
  }
  for (const char* p = parse_end; p < json + length; ++p) {
    if (*p != ' ' && *p != '\t' && *p != '\r' && *p != '\n') {
      cJSON_Delete(root);
      return -2;
    }
  }
  const cJSON* cmd = cJSON_GetObjectItemCaseSensitive(root, "c");
  if (!cJSON_IsString(cmd) || cmd->valuestring == NULL) {
    cJSON_Delete(root);
    return -3;
  }
  int rc = 0;
  if (strcmp(cmd->valuestring, "theme") == 0) {
    const cJSON* id = cJSON_GetObjectItemCaseSensitive(root, "id");
    if (!cJSON_IsNumber(id) || !isfinite(id->valuedouble) ||
        id->valuedouble < 0.0 || id->valuedouble >= (double)kThemeCount ||
        (double)(int)id->valuedouble != id->valuedouble) {
      rc = -4;
    } else {
      system_state_set_theme((UiThemeId)(int)id->valuedouble);
    }
  } else if (strcmp(cmd->valuestring, "wx") == 0) {
    const cJSON* t = cJSON_GetObjectItemCaseSensitive(root, "t");
    const cJSON* wt = cJSON_GetObjectItemCaseSensitive(root, "wt");
    const cJSON* city = cJSON_GetObjectItemCaseSensitive(root, "city");
    const cJSON* ts = cJSON_GetObjectItemCaseSensitive(root, "ts");
    if (!cJSON_IsNumber(t) || !isfinite(t->valuedouble) ||
        t->valuedouble < -80.0 || t->valuedouble > 70.0 ||
        !cJSON_IsString(wt) || !sim_valid_utf8_text(wt->valuestring, 24u) ||
        !cJSON_IsString(city) ||
        !sim_valid_utf8_text(city->valuestring, 24u) ||
        !cJSON_IsNumber(ts) || !isfinite(ts->valuedouble) ||
        ts->valuedouble < 1.0 || ts->valuedouble > 4294967295.0 ||
        (double)(uint32_t)ts->valuedouble != ts->valuedouble) {
      rc = -5;
    } else {
      const double tv = t->valuedouble;
      const int temp_i = (int)(tv >= 0.0 ? tv + 0.5 : tv - 0.5);
      rc = sim_feed_weather_push(city->valuestring, wt->valuestring, temp_i,
                                 (unsigned int)(uint32_t)ts->valuedouble);
    }
  } else if (strcmp(cmd->valuestring, "probe") == 0) {
    rc = 0;
  } else {
    rc = -6;
  }
  cJSON_Delete(root);
  return rc;
}

/**
 * @brief 生成当前状态的 HBEAT JSON 字符串。
 *
 * @param out 输出字符缓冲区。
 * @param cap 输出缓冲区容量（字节，含结尾 NUL）。
 * @return 写入长度（不含结尾 NUL）；指针为空、容量不足或格式化失败返回 -1。
 */
SIM_EXPORT int sim_poll_heartbeat(char* out, unsigned int cap) {
  if (out == NULL || cap == 0u) {
    return -1;
  }
  SystemSnapshot snap;
  system_state_get_snapshot(&snap);
  const int mode = snap.wifi_connected ? 1 : 2;
  int n = snprintf(
      out, (size_t)cap,
      "{\"hb\":1,\"th\":%d,\"fw\":\"1.5.0-sim\",\"rssi\":-55,\"mode\":%d}",
      (int)snap.theme_id, mode);
  if (n < 0 || (unsigned int)n >= cap) {
    return -1;
  }
  return n;
}
