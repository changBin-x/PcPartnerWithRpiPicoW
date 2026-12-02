// NOVA 01 渲染层回归测试：双页 + 配网页的底色、强调色、文字像素与脏区。

#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "asset_store.h"
#include "st7735s_driver.h"
#include "system_state.h"
#include "ui_font.h"
#include "ui_render.h"
#include "ui_theme.h"

static int g_failures;
static uint16_t g_frame[kDisplayWidth * kDisplayHeight];

#define CHECK(condition)                                                   \
  do {                                                                     \
    if (!(condition)) {                                                    \
      fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #condition); \
      ++g_failures;                                                        \
    }                                                                      \
  } while (0)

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
  if (count != (size_t)(kDisplayWidth * height)) {
    return false;
  }
  memcpy(&g_frame[y * kDisplayWidth], pixels, count * sizeof(uint16_t));
  return true;
}

static void mem_end(DisplayBackend* self) { (void)self; }

static DisplayBackend make_backend(void) {
  DisplayBackend backend = {"mem", mem_begin, mem_write, mem_end, NULL};
  return backend;
}

/** @brief 统计某个矩形内与底色不同的像素数。 */
static int count_ink(int x, int y, int w, int h, uint16_t bg) {
  int total = 0;
  for (int row = y; row < y + h; ++row) {
    for (int col = x; col < x + w; ++col) {
      if (g_frame[row * kDisplayWidth + col] != bg) {
        ++total;
      }
    }
  }
  return total;
}

/** @brief 统计整屏中等于某颜色的像素数。 */
static int count_color(uint16_t color) {
  int total = 0;
  for (int i = 0; i < kDisplayWidth * kDisplayHeight; ++i) {
    if (g_frame[i] == color) {
      ++total;
    }
  }
  return total;
}

static void fill_snapshot(SystemSnapshot* snap) {
  system_state_init();
  system_state_update_metrics(&(PcMetricsData){.seq = 7,
                                               .ts = 1,
                                               .cpu = 43.0f,
                                               .gpu = 0.0f,
                                               .gpu_valid = false,
                                               .ram = 61.0f,
                                               .rx_mbps = 1.2f,
                                               .tx_mbps = 0.4f,
                                               .cpu_label = "CPU",
                                               .gpu_label = "GPU",
                                               .ram_label = "16G"},
                              1000);
  system_state_update_clock(&(ClockData){.year = 2026,
                                         .month = 11,
                                         .day = 6,
                                         .hour = 12,
                                         .minute = 34,
                                         .second = 56,
                                         .weekday = 5,
                                         .time_synced = true});
  system_state_update_lunar(
      &(LunarData){.gz_year = "丙午年", .lunar_md = "十月初七", .valid = true});
  system_state_update_weather(&(WeatherData){.city = "宁波",
                                             .weather = "晴",
                                             .temperature = 23,
                                             .is_stale = false,
                                             .valid = true});
  system_state_set_wifi_status(true);
  system_state_get_snapshot(snap);
}

static void test_both_pages_render(void) {
  SystemSnapshot snap;
  fill_snapshot(&snap);
  const UiThemePalette* palette = ui_theme_get(snap.theme_id);
  for (int mode = 0; mode < 2; ++mode) {
    snap.ui_mode = (mode == 0) ? kUiModeDashboard : kUiModeClock;
    memset(g_frame, 0, sizeof(g_frame));
    DisplayBackend backend = make_backend();
    CHECK(ui_render_draw_frame(&backend, &snap));
    /* 底色必须占多数；卡片会覆盖大面积，但纯黑仍应保留足够像素。 */
    CHECK(count_color(palette->bg) >= 200);
    CHECK(count_ink(0, 0, kDisplayWidth, kDisplayHeight, palette->bg) > 200);
    CHECK(count_ink(0, 0, kDisplayWidth, kDisplayHeight, palette->bg) <
          kDisplayWidth * kDisplayHeight);
  }
}

static void test_dashboard_uses_nova_accents(void) {
  SystemSnapshot snap;
  fill_snapshot(&snap);
  snap.ui_mode = kUiModeDashboard;
  DisplayBackend backend = make_backend();
  CHECK(ui_render_draw_frame(&backend, &snap));
  const UiThemePalette* palette = ui_theme_get(snap.theme_id);
  CHECK(count_color(palette->surface) > 500);
  CHECK(count_color(palette->line) > 100);
  CHECK(count_color(palette->accent) > 30);   /* CPU 弧 + 分段条 + UP */
  CHECK(count_color(palette->accent_2) > 20); /* RAM 弧 + 分段条 + DOWN */
  CHECK(count_color(palette->warn) == 0);     /* GPU 无效时不画亮蓝 */

  /* CPU 分段进度条区域：高负载点亮的青色像素应明显多于 0%。 */
  snap.metrics.cpu = 0.0f;
  CHECK(ui_render_draw_frame(&backend, &snap));
  const int cpu_bar_zero = count_ink(37, 34, 85, 8, palette->surface_hi);
  snap.metrics.cpu = 85.0f;
  CHECK(ui_render_draw_frame(&backend, &snap));
  const int cpu_bar_high = count_ink(37, 34, 85, 8, palette->surface_hi);
  CHECK(cpu_bar_high > cpu_bar_zero + 100);

  snap.metrics.gpu = 72.0f;
  snap.metrics.gpu_valid = true;
  CHECK(ui_render_draw_frame(&backend, &snap));
  CHECK(count_color(palette->warn) > 20);

  /* RAM 超过 90%：弧与分段条必须改用告警橙红。 */
  snap.metrics.ram = 95.0f;
  CHECK(ui_render_draw_frame(&backend, &snap));
  CHECK(count_color(palette->error) > 10);
}

static void test_clock_text_visible(void) {
  SystemSnapshot snap;
  fill_snapshot(&snap);
  snap.ui_mode = kUiModeClock;
  DisplayBackend backend = make_backend();
  CHECK(ui_render_draw_frame(&backend, &snap));
  const UiThemePalette* palette = ui_theme_get(snap.theme_id);
  /* 18 px 时钟大字占用的中段必须有点亮的像素。 */
  CHECK(count_ink(6, 18, 116, 24, palette->surface) > 80);
  /* 青色日期与蓝色农历必须出现在卡片内（抗锯齿会让颜色不完全等于纯色）。 */
  CHECK(count_ink(12, 41, 104, 10, palette->surface) > 5);
  CHECK(count_ink(12, 57, 104, 8, palette->surface) > 5);
}

static void test_dirty_regions(void) {
  SystemSnapshot a;
  SystemSnapshot b;
  fill_snapshot(&a);
  b = a;
  UiRect rects[8];
  CHECK(ui_render_collect_dirty_regions(&a, &b, rects, 8) == 0);
  b.clock.second = (b.clock.second + 1) % 60;
  CHECK(ui_render_collect_dirty_regions(&a, &b, rects, 8) == 1);
  CHECK(rects[0].w == kDisplayWidth);
  CHECK(rects[0].h == kDisplayHeight);
  b = a;
  b.theme_id = (UiThemeId)1;
  CHECK(ui_render_collect_dirty_regions(&a, &b, rects, 8) == 1);
  b = a;
  b.ui_mode = kUiModeClock;
  CHECK(ui_render_collect_dirty_regions(&a, &b, rects, 8) == 1);
  b = a;
  b.weather.temperature = 24;
  CHECK(ui_render_collect_dirty_regions(&a, &b, rects, 8) == 1);
  b = a;
  snprintf(b.weather.city, sizeof(b.weather.city), "扬州");
  CHECK(ui_render_collect_dirty_regions(&a, &b, rects, 8) == 1);
  b = a;
  snprintf(b.weather.weather, sizeof(b.weather.weather), "小雨");
  CHECK(ui_render_collect_dirty_regions(&a, &b, rects, 8) == 1);
  b = a;
  b.weather.valid = false;
  CHECK(ui_render_collect_dirty_regions(&a, &b, rects, 8) == 1);
  b = a;
  b.weather.is_stale = true;
  CHECK(ui_render_collect_dirty_regions(&a, &b, rects, 8) == 1);
  b = a;
  b.clock.hour = (b.clock.hour + 1) % 24;
  CHECK(ui_render_collect_dirty_regions(&a, &b, rects, 8) == 1);
  b = a;
  b.clock.day = 7;
  CHECK(ui_render_collect_dirty_regions(&a, &b, rects, 8) == 1);
  b = a;
  snprintf(b.lunar.lunar_md, sizeof(b.lunar.lunar_md), "十月初八");
  CHECK(ui_render_collect_dirty_regions(&a, &b, rects, 8) == 1);
  CHECK(ui_render_collect_dirty_regions(NULL, &a, rects, 8) == 1);
  CHECK(ui_render_collect_dirty_regions(&a, &b, NULL, 8) == 0);
  CHECK(ui_render_collect_dirty_regions(&a, &b, rects, 0) == 0);
}

static void test_stale_weather_renders_old_prefix(void) {
  SystemSnapshot snap;
  fill_snapshot(&snap);
  snap.ui_mode = kUiModeClock;
  DisplayBackend backend = make_backend();
  const UiThemePalette* palette = ui_theme_get(snap.theme_id);

  snap.weather.is_stale = false;
  CHECK(ui_render_draw_frame(&backend, &snap));
  uint16_t fresh_band[kDisplayWidth * 77];
  memcpy(fresh_band, &g_frame[80 * kDisplayWidth], sizeof(fresh_band));

  snap.weather.is_stale = true;
  CHECK(ui_render_draw_frame(&backend, &snap));
  /* 过期天气仍保留温度大字，仅追加“旧 ”前缀与“缓存”状态。 */
  CHECK(count_ink(48, 96, 50, 24, palette->surface) > 20);
  CHECK(memcmp(fresh_band, &g_frame[80 * kDisplayWidth], sizeof(fresh_band)) !=
        0);

  /* 负温度 "-80" + 长过期天气不得越界或让整张卡片变空。 */
  snprintf(snap.weather.weather, sizeof(snap.weather.weather),
           "强雷阵雨转暴雨");
  snap.weather.temperature = -80;
  snap.weather.is_stale = true;
  CHECK(ui_render_draw_frame(&backend, &snap));
  CHECK(count_ink(48, 96, 70, 24, palette->surface) > 20);
  CHECK(count_ink(48, 120, 70, 16, palette->surface) > 5);

  /* 天气无效时必须优雅显示占位，而不是残留上一帧大字。 */
  snap.weather.valid = false;
  CHECK(ui_render_draw_frame(&backend, &snap));
  CHECK(count_ink(48, 108, 70, 30, palette->surface) > 10);
}

static void test_argument_validation(void) {
  SystemSnapshot snap;
  fill_snapshot(&snap);
  CHECK(ui_render_draw_frame(NULL, &snap) == false);
  DisplayBackend backend = make_backend();
  CHECK(ui_render_draw_frame(&backend, NULL) == false);
  UiRect rect = {0, 0, 1, 1};
  CHECK(ui_render_draw_dirty(&backend, &snap, NULL, 1) == false);
  CHECK(ui_render_draw_dirty(&backend, &snap, &rect, 0) == false);
}

static void test_provision_screen_renders(void) {
  SystemSnapshot snap;
  fill_snapshot(&snap);
  ProvisionUiData prv = {
      .ap_ssid = "桌面伴侣-A1B2",
      .otp = "583412",
      .state = kProvisionWaiting,
      .wrong_attempts = 0u,
      .status_msg = "等待连接热点或 USB",
  };
  system_state_set_provision(&prv);
  system_state_get_snapshot(&snap);
  CHECK(snap.ui_mode == kUiModeProvision);

  DisplayBackend backend = make_backend();
  const UiThemePalette* palette = ui_theme_get(snap.theme_id);
  memset(g_frame, 0, sizeof(g_frame));
  CHECK(ui_render_draw_frame(&backend, &snap));
  CHECK(count_ink(0, 0, kDisplayWidth, kDisplayHeight, palette->bg) > 300);

  /* 热点名卡片 (8,38,112,24) 与配对码卡片 (8,80,112,38) 内部必须有字形。 */
  CHECK(count_ink(12, 42, 100, 16, palette->surface_hi) > 20);
  CHECK(count_color(palette->accent) > 30);

  /* 配网脏区检测：状态文案变化时必须触发重绘。 */
  SystemSnapshot next_snap = snap;
  UiRect rects[8];
  CHECK(ui_render_collect_dirty_regions(&snap, &next_snap, rects, 8) == 0);
  snprintf(next_snap.provision.status_msg,
           sizeof(next_snap.provision.status_msg), "配对码错误 请重试");
  next_snap.provision.state = kProvisionFailed;
  CHECK(ui_render_collect_dirty_regions(&snap, &next_snap, rects, 8) == 1);

  /* 配网期间收到 PC 指标不得覆盖 kUiModeProvision。 */
  system_state_update_metrics(&(PcMetricsData){.seq = 8,
                                               .ts = 2,
                                               .cpu = 25.0f,
                                               .gpu = 0.0f,
                                               .gpu_valid = false,
                                               .ram = 50.0f,
                                               .rx_mbps = 0.5f,
                                               .tx_mbps = 0.2f},
                              2000u);
  system_state_get_snapshot(&snap);
  CHECK(snap.ui_mode == kUiModeProvision);

  /* pc_online 为 true 时退出配网应恢复 kUiModeDashboard。 */
  system_state_exit_provision();
  system_state_get_snapshot(&snap);
  CHECK(snap.ui_mode == kUiModeDashboard);

  /* pc_online 超时为 false 时，配网期间超时不覆盖模式，退出后恢复时钟页。 */
  system_state_set_provision(&prv);
  system_state_check_timeouts(10000u);
  system_state_get_snapshot(&snap);
  CHECK(snap.ui_mode == kUiModeProvision);
  CHECK(!snap.pc_online);
  system_state_exit_provision();
  system_state_get_snapshot(&snap);
  CHECK(snap.ui_mode == kUiModeClock);
}

/** @brief 无中文块的档位画中文必须回退成 '?'，不能读相邻档位的 ASCII 字形。 */
static void test_font_fallback_on_ascii_only_tier(void) {
  static uint16_t cjk_frame[kDisplayWidth * kDisplayHeight];
  const UiSurface surface = {g_frame, kDisplayWidth, kDisplayHeight, 0};
  const uint16_t fg = 0xFFFFu;
  const uint16_t bg = 0x0000u;

  /* 14 px 档位只含 ASCII 块，画中文必须与画 '?' 完全一致且不越界。 */
  memset(g_frame, 0, sizeof(g_frame));
  int cjk_width = ui_font_draw(&surface, 8, 20, 14, "中", fg, bg);
  memcpy(cjk_frame, g_frame, sizeof(g_frame));

  memset(g_frame, 0, sizeof(g_frame));
  int fallback_width = ui_font_draw(&surface, 8, 20, 14, "?", fg, bg);

  CHECK(cjk_width > 0);
  CHECK(fallback_width > 0);
  CHECK(cjk_width == fallback_width);
  CHECK(memcmp(cjk_frame, g_frame, sizeof(g_frame)) == 0);
  CHECK(count_ink(0, 0, kDisplayWidth, kDisplayHeight, bg) > 0);
  CHECK(ui_font_width(14, "中") == ui_font_width(14, "?"));
}

/** @brief 极端超大浮点网速（如 3e38）不得触发整数溢出或花屏。 */
static void test_extreme_mbps_saturates_safely(void) {
  SystemSnapshot snap;
  fill_snapshot(&snap);
  snap.ui_mode = kUiModeDashboard;
  snap.metrics.rx_mbps = 3.0e38f;
  snap.metrics.tx_mbps = -5.0f;
  DisplayBackend backend = make_backend();
  CHECK(ui_render_draw_frame(&backend, &snap));
}

/** @brief 利用率 N/A 时 GPU 卡片改显存比例；两项都缺失才回到 -- / 待机。 */
static void test_gpu_vram_fallback(void) {
  SystemSnapshot snap;
  fill_snapshot(&snap);
  snap.ui_mode = kUiModeDashboard;
  DisplayBackend backend = make_backend();
  const UiThemePalette* palette = ui_theme_get(snap.theme_id);

  /* 只有显存、没有利用率：弧与分段条必须点亮 GPU 强调色。 */
  snap.metrics.gpu_valid = false;
  snap.metrics.gpu_mem_valid = true;
  snap.metrics.gpu_mem_used_mb = 963U;
  snap.metrics.gpu_mem_total_mb = 2004U;
  CHECK(ui_render_draw_frame(&backend, &snap));
  CHECK(count_color(palette->warn) > 20);
  /* 状态行（x=37..90）必须写出「963/2004M」，而不是「待机」。 */
  CHECK(count_ink(37, 141, 53, 8, palette->surface) > 10);

  /* 空载与满载的分段条长度必须不同，证明画的是显存比例。 */
  snap.metrics.gpu_mem_used_mb = 0U;
  CHECK(ui_render_draw_frame(&backend, &snap));
  const int empty_ink = count_ink(37, 128, 85, 8, palette->surface_hi);
  snap.metrics.gpu_mem_used_mb = 2004U;
  CHECK(ui_render_draw_frame(&backend, &snap));
  const int full_ink = count_ink(37, 128, 85, 8, palette->surface_hi);
  CHECK(full_ink > empty_ink + 100);

  /* 显存也不可用：回到 -- / 待机，且不点亮 GPU 强调色。 */
  snap.metrics.gpu_mem_valid = false;
  snap.metrics.gpu_mem_used_mb = 0U;
  snap.metrics.gpu_mem_total_mb = 0U;
  CHECK(ui_render_draw_frame(&backend, &snap));
  CHECK(count_color(palette->warn) == 0);
}

int main(void) {
  if (!asset_store_init()) {
    fprintf(stderr, "资源初始化失败\n");
    return 1;
  }
  if (!ui_render_init()) {
    fprintf(stderr, "字库初始化失败\n");
    return 1;
  }
  test_both_pages_render();
  test_dashboard_uses_nova_accents();
  test_clock_text_visible();
  test_dirty_regions();
  test_stale_weather_renders_old_prefix();
  test_argument_validation();
  test_provision_screen_renders();
  test_font_fallback_on_ascii_only_tier();
  test_extreme_mbps_saturates_safely();
  test_gpu_vram_fallback();
  if (g_failures != 0) {
    fprintf(stderr, "%d 项失败\n", g_failures);
    return 1;
  }
  printf("test_ui_render: 全部通过\n");
  return 0;
}
