/**
 * @file ui_theme.c
 * @brief NOVA 01 单主题调色板表；颜色取自 NOVA 01 设计稿。
 */

#include "ui_theme.h"

#include <stddef.h>

/** @brief 主题总数必须与枚举一致。 */
_Static_assert(kThemeCount == 1, "主题表长度与 kThemeCount 不一致");

/** @brief 唯一调色板，顺序与 UiThemeId 一致。 */
static const UiThemePalette kThemes[kThemeCount] = {
    /* NOVA 01：纯黑底、深炭卡片、霓虹青/紫/蓝三色强调。 */
    {
        .bg = 0x0000,
        .fg = 0xFFFF,
        .muted = 0x9517,
        .dim = 0x42AD,
        .line = 0x18E5,
        .surface = 0x0862,
        .surface_hi = 0x10C4,
        .accent = 0x073F,
        .accent_2 = 0xAABE,
        .warn = 0x3C1E,
        .error = 0xFAA6,
        .grid = 0x18E5,
        .sun = 0xFE62,
    },
};

/** @brief 主题名，仅用于日志。 */
static const char* const kThemeNames[kThemeCount] = {
    "NOVA 01",
};

const UiThemePalette* ui_theme_get(UiThemeId theme) {
  if ((unsigned)theme >= (unsigned)kThemeCount) {
    return &kThemes[kThemeNova01];
  }
  return &kThemes[theme];
}

const char* ui_theme_name(UiThemeId theme) {
  if ((unsigned)theme >= (unsigned)kThemeCount) {
    return kThemeNames[kThemeNova01];
  }
  return kThemeNames[theme];
}
