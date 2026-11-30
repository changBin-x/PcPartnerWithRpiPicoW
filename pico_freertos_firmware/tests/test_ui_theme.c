// NOVA 01 单主题调色板回归测试：数量、越界夹紧、关键取值与可读性。

#include <math.h>
#include <stdio.h>

#include "ui_theme.h"
#include "ui_theme_id.h"

static int g_failures = 0;

#define CHECK(condition)                                                   \
  do {                                                                     \
    if (!(condition)) {                                                    \
      fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #condition); \
      ++g_failures;                                                        \
    }                                                                      \
  } while (0)

static void test_count(void) {
  CHECK(kThemeCount == 1);
  CHECK(kThemeNova01 == 0);
}

static void test_non_null(void) {
  const UiThemePalette* palette = ui_theme_get(kThemeNova01);
  CHECK(palette != NULL);
  CHECK(palette->bg != palette->fg);
  CHECK(ui_theme_name(kThemeNova01)[0] != '\0');
}

static void test_clamp(void) {
  CHECK(ui_theme_get((UiThemeId)kThemeCount) == ui_theme_get(kThemeNova01));
  CHECK(ui_theme_get((UiThemeId)99) == ui_theme_get(kThemeNova01));
  CHECK(ui_theme_name((UiThemeId)99) == ui_theme_name(kThemeNova01));
}

/** @brief RGB565 展开到 8 位分量。 */
static void rgb565_to_888(uint16_t color, double* r, double* g, double* b) {
  *r = (double)((color >> 11) & 0x1f) * 255.0 / 31.0;
  *g = (double)((color >> 5) & 0x3f) * 255.0 / 63.0;
  *b = (double)(color & 0x1f) * 255.0 / 31.0;
}

/** @brief sRGB 分量转线性光（WCAG 2.x 使用 2.4 指数）。 */
static double linearize(double channel) {
  double c = channel / 255.0;
  return (c <= 0.04045) ? (c / 12.92) : pow((c + 0.055) / 1.055, 2.4);
}

/** @brief WCAG 相对亮度。 */
static double relative_luminance(uint16_t color) {
  double r, g, b;
  rgb565_to_888(color, &r, &g, &b);
  return 0.2126 * linearize(r) + 0.7152 * linearize(g) + 0.0722 * linearize(b);
}

/** @brief WCAG 对比度。 */
static double contrast_ratio(uint16_t a, uint16_t b) {
  double la = relative_luminance(a);
  double lb = relative_luminance(b);
  double hi = (la > lb) ? la : lb;
  double lo = (la > lb) ? lb : la;
  return (hi + 0.05) / (lo + 0.05);
}

/** @brief 主文字与次要文字的可读性门禁；dim 是弱提示，只要求 2.5:1。 */
static void test_contrast(void) {
  const UiThemePalette* p = ui_theme_get(kThemeNova01);
  const double fg_bg = contrast_ratio(p->fg, p->bg);
  const double muted_bg = contrast_ratio(p->muted, p->bg);
  const double muted_surface = contrast_ratio(p->muted, p->surface);
  const double dim_bg = contrast_ratio(p->dim, p->bg);
  const double dim_surface = contrast_ratio(p->dim, p->surface);
  printf("nova01: fg %.2f muted %.2f/%.2f dim %.2f/%.2f\n", fg_bg, muted_bg,
         muted_surface, dim_bg, dim_surface);
  CHECK(fg_bg >= 12.0);
  CHECK(muted_bg >= 4.5);
  CHECK(muted_surface >= 4.5);
  CHECK(dim_bg >= 2.5);
  CHECK(dim_surface >= 2.5);
  CHECK(contrast_ratio(p->accent, p->bg) >= 4.5);
  CHECK(contrast_ratio(p->accent_2, p->bg) >= 4.5);
  CHECK(contrast_ratio(p->warn, p->bg) >= 4.5);
  CHECK(contrast_ratio(p->error, p->bg) >= 4.5);
}

static void test_known_values(void) {
  const UiThemePalette* p = ui_theme_get(kThemeNova01);
  CHECK(p->bg == 0x0000);
  CHECK(p->surface == 0x0862);
  CHECK(p->line == 0x18e5);
  CHECK(p->surface_hi == 0x10c4);
  CHECK(p->fg == 0xffff);
  CHECK(p->muted == 0x9517);
  CHECK(p->dim == 0x42ad);
  CHECK(p->accent == 0x073f);
  CHECK(p->accent_2 == 0xaabe);
  CHECK(p->warn == 0x3c1e);
  CHECK(p->error == 0xfaa6);
  CHECK(p->grid == 0x18e5);
}

int main(void) {
  test_count();
  test_non_null();
  test_clamp();
  test_contrast();
  test_known_values();
  if (g_failures != 0) {
    fprintf(stderr, "%d 项失败\n", g_failures);
    return 1;
  }
  printf("test_ui_theme: 全部通过\n");
  return 0;
}
