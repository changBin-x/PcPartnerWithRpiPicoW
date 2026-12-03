/**
 * @file ui_render.c
 * @brief NOVA 01 渲染层：128×160 竖屏双页 + 配网引导页。
 *
 * 页面 A 是 CPU/RAM/GPU 监控仪表盘，页面 B 是时钟/农历/天气；主机离线
 * 超过 3 秒由 `system_state` 自动切到页面 B。渲染模型采用 10 条 16 行的
 * 水平条带双缓冲流式刷屏，绘图函数按条带 `origin_y` 自行裁剪。
 */

#include "ui_render.h"

#include <math.h>
#include <stdio.h>
#include <string.h>

#include "asset_store.h"
#include "firmware_checkin.h"
#include "render_window.h"
#include "ui_font.h"
#include "ui_gfx.h"
#include "ui_surface.h"
#include "ui_theme.h"
#include "theme_switch.h"

#ifdef PICO_ON_DEVICE
#include "FreeRTOS.h"
#include "task.h"
#endif

/** @brief 渲染任务参数与切片常量。 */
enum {
  kRenderPeriodMs = 20,                             /**< 渲染节拍 */
  kSliceCount = kDisplayHeight / kDisplaySliceRows, /**< 切片数 */
  kRenderStackWords = 768,                          /**< 渲染任务栈 */
  kRenderPriority = 3,                              /**< 渲染任务优先级 */
  kMaxDirtyRects = 8,                               /**< 单帧脏矩形上限 */
};

/** @brief 双缓冲条带。 */
static uint16_t s_slice_buffers[2][kDisplaySlicePixels];
/** @brief 按键输入源。 */
static const UiInputSource* s_input_source;
/** @brief 3 秒长按回调（在渲染任务节拍内调用）。 */
static void (*s_long_press_cb)(void);
/** @brief 字库是否就绪。 */
static bool s_initialized;

/* ---------------------------------------------------------------- 绘图小工具
 */

/** @brief 左对齐画一行文本。 */
static void text_at(const UiSurface* surface, int x, int y, int px, uint16_t fg,
                    uint16_t bg, const char* str) {
  (void)ui_font_draw(surface, x, y, px, str, fg, bg);
}

/** @brief 右对齐画一行文本，right 为右边界（不含）。 */
static void text_right(const UiSurface* surface, int right, int y, int px,
                       uint16_t fg, uint16_t bg, const char* str) {
  int width = ui_font_width(px, str);
  text_at(surface, right - width, y, px, fg, bg, str);
}

/** @brief 水平居中画一行文本（相对 128 px 屏幕）。 */
static void text_center(const UiSurface* surface, int y, int px, uint16_t fg,
                        uint16_t bg, const char* str) {
  int width = ui_font_width(px, str);
  text_at(surface, (kUiScreenWidth - width) / 2, y, px, fg, bg, str);
}

/** @brief 以 center_x 为中心水平居中画一行文本。 */
static void text_center_at(const UiSurface* surface, int center_x, int y,
                           int px, uint16_t fg, uint16_t bg, const char* str) {
  int width = ui_font_width(px, str);
  text_at(surface, center_x - width / 2, y, px, fg, bg, str);
}

/** @brief UTF-8 首字节对应的字节数。 */
static int utf8_bytes(unsigned char lead) {
  if (lead < 0x80u) {
    return 1;
  }
  if ((lead & 0xE0u) == 0xC0u) {
    return 2;
  }
  if ((lead & 0xF0u) == 0xE0u) {
    return 3;
  }
  return 4;
}

/** @brief 左对齐画一行文本，超出 right 的整字丢弃。 */
static void text_fit(const UiSurface* surface, int x, int y, int px, int right,
                     uint16_t fg, uint16_t bg, const char* str) {
  char clipped[96];
  int width = 0;
  size_t used = 0;
  size_t i = 0;
  while (str[i] != '\0') {
    int bytes = utf8_bytes((unsigned char)str[i]);
    if (bytes <= 0) {
      break;
    }
    int actual = 0;
    char one[8] = {0};
    while (actual < bytes && str[i + (size_t)actual] != '\0') {
      one[actual] = str[i + (size_t)actual];
      ++actual;
    }
    if (actual < bytes) {
      break;
    }
    if (used + (size_t)bytes >= sizeof clipped) {
      break;
    }
    int advance = ui_font_width(px, one);
    if (x + width + advance > right) {
      break;
    }
    for (int k = 0; k < bytes; ++k) {
      clipped[used++] = one[k];
    }
    width += advance;
    i += (size_t)bytes;
  }
  clipped[used] = '\0';
  text_at(surface, x, y, px, fg, bg, clipped);
}

/** @brief 画一个实心圆点。 */
static void dot(const UiSurface* surface, int x, int y, int size,
                uint16_t color) {
  gfx_round_fill(surface, x, y, size, size, size / 2, color);
}

/** @brief 简洁 Wi-Fi 图标：三根递增信号条。 */
static void wifi_bars(const UiSurface* surface, int x, int y, uint16_t color) {
  gfx_fill(surface, x, y + 4, 2, 4, color);
  gfx_fill(surface, x + 3, y + 2, 2, 6, color);
  gfx_fill(surface, x + 6, y, 2, 8, color);
}

/** @brief 向上箭头（杆 + 实心三角）。 */
static void arrow_up(const UiSurface* surface, int x, int y, uint16_t color) {
  for (int row = 0; row < 4; ++row) {
    gfx_fill(surface, x + 3 - row, y + row, 1 + row * 2, 1, color);
  }
  gfx_fill(surface, x + 3, y + 4, 1, 5, color);
}

/** @brief 向下箭头（杆 + 实心三角）。 */
static void arrow_down(const UiSurface* surface, int x, int y, uint16_t color) {
  gfx_fill(surface, x + 3, y, 1, 5, color);
  for (int row = 0; row < 4; ++row) {
    gfx_fill(surface, x + row, y + 5 + row, 7 - row * 2, 1, color);
  }
}

/** @brief 把秒数格式化成 HH:MM:SS 或 HH:MM；未同步时画占位符。 */
static void format_clock(const ClockData* clock, char* out, size_t size,
                         bool with_seconds) {
  if (!clock->time_synced) {
    snprintf(out, size, "%s", with_seconds ? "--:--:--" : "--:--");
    return;
  }
  if (with_seconds) {
    snprintf(out, size, "%02d:%02d:%02d", clock->hour, clock->minute,
             clock->second);
  } else {
    snprintf(out, size, "%02d:%02d", clock->hour, clock->minute);
  }
}

/** @brief 星期的中文单字。 */
static const char* weekday_char(int weekday) {
  static const char* const kNames[7] = {"日", "一", "二", "三",
                                        "四", "五", "六"};
  if (weekday < 0 || weekday > 6) {
    return "?";
  }
  return kNames[weekday];
}

/** @brief 公历日期，形如 "11月06日 星期五"。 */
static void format_date(const ClockData* clock, char* out, size_t size) {
  snprintf(out, size, "%02d月%02d日 星期%s", clock->month, clock->day,
           weekday_char(clock->weekday));
}

/** @brief 农历，形如 "丙午年 十月初七"。 */
static void format_lunar(const LunarData* lunar, char* out, size_t size) {
  if (!lunar->valid) {
    snprintf(out, size, "农历未配置");
    return;
  }
  snprintf(out, size, "%s %s", lunar->gz_year, lunar->lunar_md);
}

/** @brief 百分比整数，无效时给 "--"。 */
static void format_percent(float value, bool valid, char* out, size_t size) {
  if (!valid) {
    snprintf(out, size, "--");
    return;
  }
  int rounded = (int)(value + 0.5f);
  if (rounded < 0) {
    rounded = 0;
  }
  if (rounded > 100) {
    rounded = 100;
  }
  snprintf(out, size, "%d", rounded);
}

/** @brief 网速短格式，形如 "0.0M"/"12M"/"1.2G"；无效时给 "--M"。 */
static void format_rate_short(float mbps, bool valid, char* out, size_t size) {
  if (!valid) {
    snprintf(out, size, "--M");
    return;
  }
  float clamped = isfinite(mbps) ? mbps : 0.0f;
  if (clamped < 0.0f) {
    clamped = 0.0f;
  } else if (clamped > 9999.0f) {
    clamped = 9999.0f;
  }
  const int whole = (int)clamped;
  if (whole >= 1000) {
    const int tenths = (int)((clamped / 1000.0f) * 10.0f) % 10;
    snprintf(out, size, "%d.%dG", whole / 1000, tenths);
    return;
  }
  if (whole >= 10) {
    snprintf(out, size, "%dM", whole);
    return;
  }
  int tenths = (int)((clamped - (float)whole) * 10.0f);
  if (tenths < 0) {
    tenths = 0;
  } else if (tenths > 9) {
    tenths = 9;
  }
  snprintf(out, size, "%d.%dM", whole, tenths);
}

/** @brief 取主机身份标签；空串时回退到中性占位。 */
static const char* metric_label(const char* value, const char* fallback) {
  return (value != NULL && value[0] != '\0') ? value : fallback;
}

/** @brief 显存占用百分比（0..100）；总量为 0 时按 0 处理。 */
static int vram_percent(uint32_t used_mb, uint32_t total_mb) {
  if (total_mb == 0U) {
    return 0;
  }
  const uint32_t pct = (used_mb * 100U + total_mb / 2U) / total_mb;
  return (pct > 100U) ? 100 : (int)pct;
}

/** @brief 显存用量短格式：10 GB 以下用 MiB，否则用一位小数的 GB。
 *
 * 屏幕状态行只有 53 px 可用（x=37..90，8 px 档 ASCII 步进 5 px），
 * 大显存必须换成 GB 才不会被截断成误导性的数字。
 */
static void format_vram(uint32_t used_mb, uint32_t total_mb, char* out,
                        size_t size) {
  if (total_mb >= 10240U) {
    const uint32_t used_tenths = (used_mb * 10U + 512U) / 1024U;
    const uint32_t total_tenths = (total_mb * 10U + 512U) / 1024U;
    snprintf(out, size, "%u.%u/%u.%uG", (unsigned)(used_tenths / 10U),
             (unsigned)(used_tenths % 10U), (unsigned)(total_tenths / 10U),
             (unsigned)(total_tenths % 10U));
    return;
  }
  snprintf(out, size, "%u/%uM", (unsigned)used_mb, (unsigned)total_mb);
}

/** @brief 12 段分段进度条；未激活段使用 surface_hi。 */
static void segment_bar(const UiSurface* surface, int x, int y, int w, int h,
                        int percent, uint16_t on, uint16_t off) {
  enum { kSegments = 12, kGap = 2 };
  int seg_w = (w - kGap * (kSegments - 1)) / kSegments;
  if (seg_w < 1) {
    seg_w = 1;
  }
  int clamped = percent;
  if (clamped < 0) {
    clamped = 0;
  } else if (clamped > 100) {
    clamped = 100;
  }
  const int active = (clamped * kSegments + 50) / 100;
  for (int i = 0; i < kSegments; ++i) {
    const int sx = x + i * (seg_w + kGap);
    gfx_fill(surface, sx, y, seg_w, h, (i < active) ? on : off);
  }
}

/** @brief 天气字符串是否包含某个 UTF-8 关键词。 */
static bool weather_has(const char* text, const char* keyword) {
  return (text != NULL) && (strstr(text, keyword) != NULL);
}

/** @brief 画太阳（实心圆 + 八方向短射线）。 */
static void draw_sun(const UiSurface* surface, int x, int y, uint16_t color) {
  const int cx = x + 9;
  const int cy = y + 9;
  gfx_round_fill(surface, cx - 5, cy - 5, 10, 10, 5, color);
  gfx_fill(surface, cx - 1, y, 2, 2, color);
  gfx_fill(surface, cx - 1, y + 16, 2, 2, color);
  gfx_fill(surface, x, cy - 1, 2, 2, color);
  gfx_fill(surface, x + 16, cy - 1, 2, 2, color);
}

/** @brief 画云（三个圆 + 底边），用卡片底色抹平下缘。 */
static void draw_cloud(const UiSurface* surface, int x, int y, uint16_t color,
                       uint16_t surface_color) {
  gfx_round_fill(surface, x + 1, y + 9, 13, 13, 6, color);
  gfx_round_fill(surface, x + 6, y + 4, 15, 15, 7, color);
  gfx_round_fill(surface, x + 13, y + 9, 13, 13, 6, color);
  gfx_fill(surface, x + 3, y + 15, 21, 5, surface_color);
  gfx_fill(surface, x + 2, y + 20, 24, 2, color);
}

/** @brief 按天气关键词画 NOVA 01 风格矢量天气图标。 */
static void draw_weather_icon(const UiSurface* surface, int x, int y,
                              const char* weather,
                              const UiThemePalette* palette) {
  const bool rain = weather_has(weather, "雨") || weather_has(weather, "雷");
  const bool snow = weather_has(weather, "雪");
  const bool cloudy = weather_has(weather, "云") ||
                      weather_has(weather, "阴") ||
                      weather_has(weather, "雾") || weather_has(weather, "霾");
  const bool clear = weather_has(weather, "晴");

  if (rain || snow || cloudy) {
    draw_cloud(surface, x, y, palette->fg, palette->surface);
  } else if (clear) {
    draw_sun(surface, x + 2, y, palette->sun);
  } else {
    draw_sun(surface, x + 9, y, palette->sun);
    draw_cloud(surface, x, y + 5, palette->fg, palette->surface);
  }

  if (rain) {
    for (int i = 0; i < 3; ++i) {
      const int dx = x + 5 + i * 6;
      gfx_fill(surface, dx, y + 24, 1, 3, palette->warn);
      gfx_fill(surface, dx - 1, y + 27, 1, 2, palette->warn);
    }
  } else if (snow) {
    for (int i = 0; i < 3; ++i) {
      const int dx = x + 5 + i * 6;
      gfx_fill(surface, dx, y + 25, 2, 2, palette->fg);
    }
  }
}

/* ------------------------------------------------------------ 页面 A：监控 */

/** @brief NOVA 01 页面 A：顶栏网速 + CPU/RAM/GPU 三张圆角卡片。 */
static void nova01_page_a(const UiSurface* surface, const SystemSnapshot* snap,
                          const UiThemePalette* p) {
  char rate[16];
  char value[16];
  char text[48];
  const bool online = snap->pc_online;
  const uint16_t live = online ? p->fg : p->dim;

  gfx_clear(surface, p->bg);

  /* 顶栏：UP / DOWN / Wi-Fi 图标。 */
  arrow_up(surface, 4, 4, online ? p->accent : p->dim);
  format_rate_short(snap->metrics.tx_mbps, online, rate, sizeof rate);
  text_at(surface, 13, 5, 8, online ? p->accent : p->dim, p->bg, rate);
  arrow_down(surface, 55, 4, online ? p->accent_2 : p->dim);
  format_rate_short(snap->metrics.rx_mbps, online, rate, sizeof rate);
  text_at(surface, 64, 5, 8, online ? p->accent_2 : p->dim, p->bg, rate);
  wifi_bars(surface, 112, 5, live);

  /* CPU 卡片；分段进度条与 RAM/GPU 卡片视觉对齐。 */
  gfx_round_card(surface, 3, 20, 122, 44, 6, p->surface, p->line);
  const int cpu_pct = online ? (int)(snap->metrics.cpu + 0.5f) : 0;
  gfx_arc_gauge(surface, 20, 42, 14, 3, cpu_pct, p->accent, p->line);
  format_percent(snap->metrics.cpu, online, value, sizeof value);
  snprintf(text, sizeof text, "%s%%", value);
  text_center_at(surface, 20, 38, 8, p->fg, p->surface, text);
  text_fit(surface, 37, 23, 8, 121, p->muted, p->surface, "CPU");
  segment_bar(surface, 37, 34, 85, 8, cpu_pct, p->accent, p->surface_hi);
  snprintf(text, sizeof text, "占用 %s%%", value);
  text_fit(surface, 37, 47, 8, 90, p->dim, p->surface, text);
  text_right(surface, 121, 47, 8, p->dim, p->surface,
             metric_label(snap->metrics.cpu_label, "CPU"));

  /* RAM 卡片；超过 90% 时弧与分段条切到告警橙红。 */
  gfx_round_card(surface, 3, 67, 122, 44, 6, p->surface, p->line);
  const int ram_pct = online ? (int)(snap->metrics.ram + 0.5f) : 0;
  const uint16_t ram_color = (ram_pct > 90) ? p->error : p->accent_2;
  gfx_arc_gauge(surface, 20, 89, 14, 3, ram_pct, ram_color, p->line);
  format_percent(snap->metrics.ram, online, value, sizeof value);
  snprintf(text, sizeof text, "%s%%", value);
  text_center_at(surface, 20, 85, 8, p->fg, p->surface, text);
  text_fit(surface, 37, 70, 8, 121, p->muted, p->surface, "RAM");
  segment_bar(surface, 37, 81, 85, 8, ram_pct, ram_color, p->surface_hi);
  snprintf(text, sizeof text, "占用 %s%%", value);
  text_fit(surface, 37, 94, 8, 90, p->dim, p->surface, text);
  text_right(surface, 121, 94, 8, p->dim, p->surface,
             metric_label(snap->metrics.ram_label, "RAM"));

  /* GPU 卡片；利用率不可用（独显运行时挂起）时改显存占用比例，两者都
   * 拿不到才显示 --。 */
  gfx_round_card(surface, 3, 114, 122, 44, 6, p->surface, p->line);
  const bool gpu_live = online && snap->metrics.gpu_valid;
  const bool gpu_vram = online && !gpu_live && snap->metrics.gpu_mem_valid;
  const bool gpu_shown = gpu_live || gpu_vram;
  const int gpu_pct =
      gpu_live ? (int)(snap->metrics.gpu + 0.5f)
               : (gpu_vram ? vram_percent(snap->metrics.gpu_mem_used_mb,
                                          snap->metrics.gpu_mem_total_mb)
                           : 0);
  const uint16_t gpu_color = gpu_shown ? p->warn : p->dim;
  gfx_arc_gauge(surface, 20, 136, 14, 3, gpu_pct, gpu_color, p->line);
  if (gpu_live) {
    format_percent(snap->metrics.gpu, true, value, sizeof value);
    snprintf(text, sizeof text, "%s%%", value);
  } else if (gpu_vram) {
    snprintf(text, sizeof text, "%d%%", gpu_pct);
  } else {
    snprintf(text, sizeof text, "--");
  }
  text_center_at(surface, 20, 132, 8, p->fg, p->surface, text);
  text_fit(surface, 37, 117, 8, 121, gpu_shown ? p->muted : p->dim, p->surface,
           gpu_vram ? "GPU VRAM" : "GPU");
  segment_bar(surface, 37, 128, 85, 8, gpu_pct, gpu_color, p->surface_hi);
  if (gpu_vram) {
    format_vram(snap->metrics.gpu_mem_used_mb, snap->metrics.gpu_mem_total_mb,
                text, sizeof text);
  } else {
    snprintf(text, sizeof text, "%s", gpu_live ? "在线" : "待机");
  }
  text_fit(surface, 37, 141, 8, 90, gpu_shown ? p->muted : p->dim, p->surface,
           text);
  text_right(surface, 121, 141, 8, p->dim, p->surface,
             metric_label(snap->metrics.gpu_label, "GPU"));
}

/* ------------------------------------------------------- 页面 B：时钟/天气 */

/** @brief NOVA 01 页面 B：主时钟卡片 + 天气卡片。 */
static void nova01_page_b(const UiSurface* surface, const SystemSnapshot* snap,
                          const UiThemePalette* p) {
  char clock_text[16];
  char date[32];
  char lunar[40];
  char text[48];

  gfx_clear(surface, p->bg);

  /* 顶栏：无线状态点 + 文字 + Wi-Fi 图标。 */
  if (snap->wifi_connected) {
    dot(surface, 4, 4, 5, p->accent);
    text_at(surface, 11, 1, 8, p->muted, p->bg, "无线连接");
  } else {
    dot(surface, 4, 4, 5, p->dim);
    text_at(surface, 11, 1, 8, p->dim, p->bg, "无线未连");
  }
  wifi_bars(surface, 112, 4, snap->wifi_connected ? p->fg : p->dim);

  /* 主时钟卡片。 */
  gfx_round_card(surface, 3, 16, 122, 60, 6, p->surface, p->line);
  format_clock(&snap->clock, clock_text, sizeof clock_text, true);
  text_center(surface, 20, 18, p->fg, p->surface, clock_text);
  format_date(&snap->clock, date, sizeof date);
  text_center(surface, 41, 9, p->accent, p->surface, date);
  gfx_fill(surface, 12, 53, 104, 1, p->line);
  format_lunar(&snap->lunar, lunar, sizeof lunar);
  text_center(surface, 57, 8, snap->lunar.valid ? p->warn : p->dim, p->surface,
              lunar);

  /* 天气卡片。 */
  gfx_round_card(surface, 3, 80, 122, 77, 6, p->surface, p->line);
  if (snap->weather.valid) {
    draw_weather_icon(surface, 10, 92, snap->weather.weather, p);
    const char* city =
        (snap->weather.city[0] != '\0') ? snap->weather.city : "--";
    text_fit(surface, 48, 85, 8, 122, p->muted, p->surface, city);
    snprintf(text, sizeof text, "%d", snap->weather.temperature);
    text_at(surface, 48, 96, 24, p->fg, p->surface, text);
    text_at(surface, 48 + ui_font_width(24, text) + 2, 108, 10, p->muted,
            p->surface, "度");
    if (snap->weather.is_stale) {
      snprintf(text, sizeof text, "旧 %s", snap->weather.weather);
    } else {
      snprintf(text, sizeof text, "%s", snap->weather.weather);
    }
    text_fit(surface, 48, 124, 9, 122, p->fg, p->surface, text);
    text_at(surface, 48, 139, 8, p->muted, p->surface, "实时气象");
    text_right(surface, 122, 139, 8, p->muted, p->surface,
               snap->weather.is_stale ? "缓存" : "已同步");
  } else {
    draw_weather_icon(surface, 10, 92, "云", p);
    text_at(surface, 48, 112, 9, p->dim, p->surface, "天气暂不可用");
    text_at(surface, 48, 130, 8, p->dim, p->surface, "正在联网同步...");
  }
}

/* -------------------------------------------------------------- 配网引导页 */

/** @brief 绘制 Wi-Fi 配网引导页（热点名、6 位配对码与状态提示）。 */
static void ui_render_provision(const UiSurface* surface,
                                const SystemSnapshot* snap,
                                const UiThemePalette* p) {
  const char* ap_ssid = (snap->provision.ap_ssid[0] != '\0')
                            ? snap->provision.ap_ssid
                            : "桌面伴侣-0000";
  const char* otp =
      (snap->provision.otp[0] != '\0') ? snap->provision.otp : "000000";
  const char* status_msg = (snap->provision.status_msg[0] != '\0')
                               ? snap->provision.status_msg
                               : "等待配网...";
  const uint16_t status_color = (snap->provision.state == kProvisionFailed ||
                                 snap->provision.state == kProvisionLockedOut)
                                    ? p->error
                                    : p->muted;

  gfx_clear(surface, p->bg);
  gfx_round_card(surface, 3, 3, 122, 154, 8, p->surface, p->line);

  text_center(surface, 9, 8, p->accent, p->surface, "NOVA 01 / WIFI SETUP");
  text_center(surface, 24, 8, p->muted, p->surface, "连接热点或插入 USB");

  gfx_round_card(surface, 8, 38, 112, 24, 5, p->surface_hi, p->line);
  text_fit(surface, 12, 46, 9, 116, p->fg, p->surface_hi, ap_ssid);

  text_at(surface, 9, 69, 8, p->muted, p->surface, "配对码");
  gfx_round_card(surface, 8, 80, 112, 38, 6, p->surface_hi, p->accent);
  text_center_at(surface, 64, 87, 24, p->accent, p->surface_hi, otp);

  text_fit(surface, 9, 126, 8, 119, status_color, p->surface, status_msg);
  text_center(surface, 143, 8, p->dim, p->surface, "长按按键 3 秒重新配网");
}

/* -------------------------------------------------------------- 分发与切片 */

/** @brief 按页面分发：配网引导 / 页面 A / 页面 B。 */
static void render_frame(const UiSurface* surface,
                         const SystemSnapshot* snapshot) {
  const UiThemePalette* palette = ui_theme_get(snapshot->theme_id);
  if (snapshot->ui_mode == kUiModeProvision) {
    ui_render_provision(surface, snapshot, palette);
    return;
  }
  if (snapshot->ui_mode == kUiModeDashboard) {
    nova01_page_a(surface, snapshot, palette);
  } else {
    nova01_page_b(surface, snapshot, palette);
  }
}

bool ui_render_init(void) {
  const AssetBlob* blob = asset_store_font_cn();
  s_initialized = ui_font_init(blob);
  return s_initialized;
}

void ui_render_set_input_source(const UiInputSource* source) {
  s_input_source = source;
}

void ui_render_set_long_press_cb(void (*cb)(void)) { s_long_press_cb = cb; }

bool ui_render_draw_dirty(DisplayBackend* backend,
                          const SystemSnapshot* snapshot, const UiRect* rects,
                          int rect_count) {
  if (backend == NULL || backend->begin_frame == NULL ||
      backend->write_slice == NULL || backend->end_frame == NULL ||
      snapshot == NULL || rects == NULL || rect_count <= 0) {
    return false;
  }
  if (!s_initialized) {
    return false;
  }
  if (!backend->begin_frame(backend)) {
    return false;
  }
  render_window_enter();
  bool slices[kSliceCount] = {false};
  for (int i = 0; i < rect_count; ++i) {
    int first_row = rects[i].y;
    int last_row = rects[i].y + rects[i].h;
    if (first_row < 0) {
      first_row = 0;
    }
    if (last_row > kDisplayHeight) {
      last_row = kDisplayHeight;
    }
    for (int row = first_row; row < last_row; ++row) {
      slices[row / kDisplaySliceRows] = true;
    }
  }
  UiSurface surface = {NULL, kUiScreenWidth, kDisplaySliceRows, 0};
  bool ok = true;
  for (int slice = 0; slice < kSliceCount && ok; ++slice) {
    if (!slices[slice]) {
      continue;
    }
    surface.pixels = s_slice_buffers[slice & 1];
    surface.origin_y = slice * kDisplaySliceRows;
    render_frame(&surface, snapshot);
    ok = backend->write_slice(backend, surface.origin_y, kDisplaySliceRows,
                              surface.pixels, kDisplaySlicePixels);
  }
  render_window_leave();
  backend->end_frame(backend);
  return ok;
}

bool ui_render_draw_frame(DisplayBackend* backend,
                          const SystemSnapshot* snapshot) {
  UiRect full = {0, 0, kUiScreenWidth, kUiScreenHeight};
  return ui_render_draw_dirty(backend, snapshot, &full, 1);
}

/** @brief 判断两份快照是否需要重画整屏。 */
static bool snapshot_changed(const SystemSnapshot* a, const SystemSnapshot* b) {
  return a->theme_id != b->theme_id || a->ui_mode != b->ui_mode ||
         a->pc_online != b->pc_online ||
         a->wifi_connected != b->wifi_connected ||
         a->metrics.seq != b->metrics.seq ||
         a->clock.second != b->clock.second ||
         a->clock.minute != b->clock.minute || a->clock.hour != b->clock.hour ||
         a->clock.day != b->clock.day || a->clock.month != b->clock.month ||
         a->clock.weekday != b->clock.weekday ||
         a->clock.time_synced != b->clock.time_synced ||
         a->lunar.valid != b->lunar.valid ||
         strcmp(a->lunar.gz_year, b->lunar.gz_year) != 0 ||
         strcmp(a->lunar.lunar_md, b->lunar.lunar_md) != 0 ||
         a->weather.valid != b->weather.valid ||
         a->weather.is_stale != b->weather.is_stale ||
         a->weather.temperature != b->weather.temperature ||
         strcmp(a->weather.city, b->weather.city) != 0 ||
         strcmp(a->weather.weather, b->weather.weather) != 0 ||
         a->provision.state != b->provision.state ||
         a->provision.wrong_attempts != b->provision.wrong_attempts ||
         strcmp(a->provision.ap_ssid, b->provision.ap_ssid) != 0 ||
         strcmp(a->provision.otp, b->provision.otp) != 0 ||
         strcmp(a->provision.status_msg, b->provision.status_msg) != 0;
}

int ui_render_collect_dirty_regions(const SystemSnapshot* previous,
                                    const SystemSnapshot* current,
                                    UiRect* out_rects, int max_rects) {
  if (current == NULL || out_rects == NULL || max_rects <= 0) {
    return 0;
  }
  if (previous != NULL && !snapshot_changed(previous, current)) {
    return 0;
  }
  out_rects[0].x = 0;
  out_rects[0].y = 0;
  out_rects[0].w = kUiScreenWidth;
  out_rects[0].h = kUiScreenHeight;
  return 1;
}

#if defined(PICO_ON_DEVICE) && PICO_ON_DEVICE

/** @brief 渲染任务：20 ms 一拍，推进状态机、采样按键、按脏区刷屏。 */
static void vTaskUIRender(void* context) {
  (void)context;
  DisplayBackend* backend = st7735s_backend();
  if (!st7735s_init() || !ui_render_init()) {
    printf("显示初始化失败\n");
    FIRMWARE_CHECK_IN_DISABLE(kSupervisorSlotUi);
    vTaskDelete(NULL);
    return;
  }
  SystemSnapshot previous;
  system_state_get_snapshot(&previous);
  (void)ui_render_draw_frame(backend, &previous);
  for (;;) {
    FIRMWARE_CHECK_IN(kSupervisorSlotUi);
    vTaskDelay(pdMS_TO_TICKS(kRenderPeriodMs));
    /* 指标超时后要把界面切回时钟页；状态机由渲染任务推进。 */
    system_state_check_timeouts((uint32_t)pdTICKS_TO_MS(xTaskGetTickCount()));
    SystemSnapshot current;
    system_state_get_snapshot(&current);
    /* 掉线瞬间把“距上一包多久”打出来：5 秒出头说明只是丢包，几十秒说明
     * 主机停发或链路断开，两者现场处理方式完全不同。 */
    if (previous.pc_online && !current.pc_online) {
      const uint32_t now_ms = (uint32_t)pdTICKS_TO_MS(xTaskGetTickCount());
      printf("主机离线：距上一指标包 %u ms，切回时钟页。\n",
             (unsigned)(now_ms - current.last_pc_metric_ms));
    }
    /* 按键与渲染共用 20 ms 节拍：消抖需要稳定采样周期。 */
    if (s_input_source != NULL && s_input_source->poll_click != NULL &&
        s_input_source->poll_click()) {
      system_state_set_theme(theme_switch_advance(current.theme_id, true));
      system_state_get_snapshot(&current);
    }
    if (s_input_source != NULL && s_input_source->poll_long_press != NULL &&
        s_input_source->poll_long_press() && s_long_press_cb != NULL) {
      s_long_press_cb();
    }
    UiRect dirty_rects[kMaxDirtyRects];
    const int dirty_count = ui_render_collect_dirty_regions(
        &previous, &current, dirty_rects, kMaxDirtyRects);
    if (dirty_count > 0) {
      (void)ui_render_draw_dirty(backend, &current, dirty_rects, dirty_count);
    }
    previous = current;
  }
}

bool ui_render_start_task(void) {
  TaskHandle_t handle = NULL;
  const BaseType_t created =
      xTaskCreate(vTaskUIRender, "vTaskUIRender", kRenderStackWords, NULL,
                  kRenderPriority, &handle);
  if (created != pdPASS || handle == NULL) {
    printf("显示任务创建失败\n");
    return false;
  }
  vTaskCoreAffinitySet(handle, (UBaseType_t)(1u << 1));
  return true;
}

#else

bool ui_render_start_task(void) { return true; }

#endif
