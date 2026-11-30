/**
 * @file theme_switch.c
 * @brief 单击推进主题：单主题下始终停留在 NOVA 01。
 */

#include "theme_switch.h"

UiThemeId theme_switch_advance(UiThemeId current, bool clicked) {
  (void)current;
  (void)clicked;
  /* 仅剩一套主题，任何点击与历史编号都收敛到 NOVA 01。 */
  return kThemeNova01;
}
