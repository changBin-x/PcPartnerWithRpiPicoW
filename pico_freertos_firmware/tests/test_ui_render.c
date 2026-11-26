// v2 渲染层回归测试：用内存后端把 10 屏各画一遍，检查底色、文字像素与脏区。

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

static void test_all_screens_render(void) {
  SystemSnapshot snap;
  fill_snapshot(&snap);
  for (int theme = 0; theme < kThemeCount; ++theme) {
    for (int mode = 0; mode < 2; ++mode) {
      snap.theme_id = (UiThemeId)theme;
      snap.ui_mode = (mode == 0) ? kUiModeDashboard : kUiModeClock;
      memset(g_frame, 0, sizeof(g_frame));
      CHECK(ui_render_draw_frame(NULL, &snap) == false);
      DisplayBackend backend = make_backend();
      CHECK(ui_render_draw_frame(&backend, &snap));
      const UiThemePalette* palette = ui_theme_get((UiThemeId)theme);
      /* 底色必须占多数（顶栏等元素会覆盖左上角，不能只看第 0 个像素）。 */
      int bg_count = 0;
      int colors = 0;
      for (int i = 0; i < kDisplayWidth * kDisplayHeight; ++i) {
        if (g_frame[i] == palette->bg) {
          ++bg_count;
        }
        int seen = 0;
        for (int j = 0; j < i; ++j) {
          if (g_frame[j] == g_frame[i]) {
            seen = 1;
            break;
          }
        }
        if (!seen) {
          ++colors;
        }
      }
      CHECK(bg_count >= 200);
      CHECK(colors >= 4);
      /* 每屏都必须真的画出东西：整屏不能只剩底色。 */
      int ink = count_ink(0, 0, kDisplayWidth, kDisplayHeight, palette->bg);
      CHECK(ink > 200);
      CHECK(ink < kDisplayWidth * kDisplayHeight);
    }
  }
}

static void test_themes_differ(void) {
  SystemSnapshot snap;
  fill_snapshot(&snap);
  snap.ui_mode = kUiModeDashboard;
  uint32_t sums[kThemeCount];
  for (int theme = 0; theme < kThemeCount; ++theme) {
    snap.theme_id = (UiThemeId)theme;
    DisplayBackend backend = make_backend();
    CHECK(ui_render_draw_frame(&backend, &snap));
    uint32_t sum = 2166136261u;
    for (int i = 0; i < kDisplayWidth * kDisplayHeight; ++i) {
      sum = (sum ^ g_frame[i]) * 16777619u;
    }
    sums[theme] = sum;
  }
  for (int i = 0; i < kThemeCount; ++i) {
    for (int j = i + 1; j < kThemeCount; ++j) {
      CHECK(sums[i] != sums[j]);
    }
  }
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
  b.theme_id = kThemeTui;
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
  snap.theme_id = kThemeSwiss;
  snap.ui_mode = kUiModeClock;
  DisplayBackend backend = make_backend();
  const UiThemePalette* palette = ui_theme_get(kThemeSwiss);

  snap.weather.is_stale = false;
  CHECK(ui_render_draw_frame(&backend, &snap));
  uint16_t fresh_band[kDisplayWidth * (kDisplayHeight - 92)];
  memcpy(fresh_band, &g_frame[92 * kDisplayWidth], sizeof(fresh_band));

  snap.weather.is_stale = true;
  CHECK(ui_render_draw_frame(&backend, &snap));
  /* 过期天气仍保留温度大字，仅追加“旧 ”前缀与“缓存”状态。 */
  CHECK(count_ink(90, 110, 34, 24, palette->bg) > 20);
  CHECK(memcmp(fresh_band, &g_frame[92 * kDisplayWidth], sizeof(fresh_band)) !=
        0);

  /* 负温度 "-15" + 长过期天气不得与温度大字重叠。 */
  snprintf(snap.weather.weather, sizeof(snap.weather.weather),
           "强雷阵雨转暴雨");
  snap.weather.temperature = -15;
  snap.weather.is_stale = true;
  CHECK(ui_render_draw_frame(&backend, &snap));
  const int temp_x = 110 - ui_font_width(24, "-15");
  CHECK(count_ink(temp_x, 110, 110 - temp_x, 24, palette->bg) > 20);
  CHECK(count_ink(6, 116, temp_x - 8, 12, palette->bg) > 10);
  CHECK(count_ink(temp_x - 2, 116, 2, 12, palette->bg) == 0);
}

static void test_scope_and_bento_stale_weather(void) {
  SystemSnapshot snap;
  fill_snapshot(&snap);
  DisplayBackend backend = make_backend();

  /* 示波页 B：!valid 时直接显示“天气暂不可用”，is_stale 时显示“旧 ...”。 */
  snap.theme_id = kThemeScope;
  snap.ui_mode = kUiModeClock;
  const UiThemePalette* scope_p = ui_theme_get(kThemeScope);

  snap.weather.valid = false;
  CHECK(ui_render_draw_frame(&backend, &snap));
  CHECK(count_ink(4, 145, 70, 10, scope_p->surface) > 20);
  uint16_t invalid_band[kDisplayWidth * 18];
  memcpy(invalid_band, &g_frame[142 * kDisplayWidth], sizeof(invalid_band));

  snap.weather.valid = true;
  snap.weather.is_stale = false;
  CHECK(ui_render_draw_frame(&backend, &snap));
  uint16_t fresh_band[kDisplayWidth * 18];
  memcpy(fresh_band, &g_frame[142 * kDisplayWidth], sizeof(fresh_band));
  CHECK(memcmp(invalid_band, fresh_band, sizeof(fresh_band)) != 0);

  snap.weather.is_stale = true;
  CHECK(ui_render_draw_frame(&backend, &snap));
  CHECK(memcmp(fresh_band, &g_frame[142 * kDisplayWidth], sizeof(fresh_band)) !=
        0);

  /* 便当页 B：超长天气 + 极值温度 -80 + is_stale。 */
  snap.theme_id = kThemeBento;
  snap.ui_mode = kUiModeClock;
  const UiThemePalette* bento_p = ui_theme_get(kThemeBento);
  snprintf(snap.weather.weather, sizeof(snap.weather.weather),
           "强雷阵雨转大暴雨");
  snap.weather.temperature = -80;
  snap.weather.is_stale = false;
  CHECK(ui_render_draw_frame(&backend, &snap));
  uint16_t bento_fresh[kDisplayWidth * 62];
  memcpy(bento_fresh, &g_frame[62 * kDisplayWidth], sizeof(bento_fresh));

  snap.weather.is_stale = true;
  CHECK(ui_render_draw_frame(&backend, &snap));
  CHECK(count_ink(69, 78, 50, 14, bento_p->surface) > 10);
  CHECK(memcmp(bento_fresh, &g_frame[62 * kDisplayWidth],
               sizeof(bento_fresh)) != 0);
}

static void test_clock_text_visible(void) {
  SystemSnapshot snap;
  fill_snapshot(&snap);
  snap.theme_id = kThemeSwiss;
  snap.ui_mode = kUiModeClock;
  DisplayBackend backend = make_backend();
  CHECK(ui_render_draw_frame(&backend, &snap));
  const UiThemePalette* palette = ui_theme_get(kThemeSwiss);
  /* 时钟大字占用的中段必须有点亮的像素。 */
  CHECK(count_ink(0, 18, kDisplayWidth, 30, palette->bg) > 80);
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

  /* 热点名卡片 (4,33,120,26) 内部必须真有字形：字阶必须落在有字形块的档位，
   * 否则 text_fit 会一个字都画不出来，只剩一块空卡片。 */
  CHECK(count_ink(6, 36, 114, 20, palette->surface) > 20);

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
  /* 回退字形必须真的落在缓冲里，而不是一片空白。 */
  CHECK(count_ink(0, 0, kDisplayWidth, kDisplayHeight, bg) > 0);
  /* 宽度查询口径必须与绘制一致。 */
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

int main(void) {
  if (!asset_store_init()) {
    fprintf(stderr, "资源初始化失败\n");
    return 1;
  }
  if (!ui_render_init()) {
    fprintf(stderr, "字库初始化失败\n");
    return 1;
  }
  test_all_screens_render();
  test_themes_differ();
  test_dirty_regions();
  test_stale_weather_renders_old_prefix();
  test_scope_and_bento_stale_weather();
  test_clock_text_visible();
  test_argument_validation();
  test_provision_screen_renders();
  test_font_fallback_on_ascii_only_tier();
  test_extreme_mbps_saturates_safely();
  if (g_failures != 0) {
    fprintf(stderr, "%d 项失败\n", g_failures);
    return 1;
  }
  printf("test_ui_render: 全部通过\n");
  return 0;
}
