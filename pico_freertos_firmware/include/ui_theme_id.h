/**
 * @file ui_theme_id.h
 * @brief 主题标识符：零依赖，供 system_state 与 UI 共用。
 *
 * 固件只保留 NOVA 01 一套视觉主题。旧的多套主题编号已全部移除；
 * 任何越界或历史遗留编号都会在入口处夹紧到 `kThemeNova01`，保证升级
 * 后仍能正常点亮。
 */

#ifndef PICO_FREERTOS_FIRMWARE_INCLUDE_UI_THEME_ID_H_
#define PICO_FREERTOS_FIRMWARE_INCLUDE_UI_THEME_ID_H_

/** @brief 主题标识；顺序即按键循环顺序。 */
typedef enum {
  kThemeNova01 = 0, /**< NOVA 01：纯黑底、霓虹青紫双强调色 */
  kThemeCount       /**< 主题总数，同时用作越界哨兵 */
} UiThemeId;

#endif /* PICO_FREERTOS_FIRMWARE_INCLUDE_UI_THEME_ID_H_ */
