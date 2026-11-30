/**
 * @file theme_switch.h
 * @brief 单击推进主题：单主题下始终停留在 NOVA 01。
 */

#ifndef PICO_FREERTOS_FIRMWARE_INCLUDE_THEME_SWITCH_H_
#define PICO_FREERTOS_FIRMWARE_INCLUDE_THEME_SWITCH_H_

#include <stdbool.h>

#include "ui_theme_id.h"

/**
 * @brief 返回当前唯一主题 NOVA 01。
 *
 * @param current 当前主题（保留形参以维持旧调用点契约）。
 * @param clicked 本次消抖后是否判定为单击。
 * @return 恒为 kThemeNova01。
 */
UiThemeId theme_switch_advance(UiThemeId current, bool clicked);

#endif /* PICO_FREERTOS_FIRMWARE_INCLUDE_THEME_SWITCH_H_ */
