/**
 * @file ui_theme.h
 * @brief NOVA 01 调色板：纯黑底、深炭卡片与霓虹青紫强调色。
 *
 * 调色板只描述颜色，不含字号与版式；版式由 `ui_render.c` 按 128×160
 * 竖屏双页统一绘制。全部颜色已换算成 RGB565。
 */

#ifndef PICO_FREERTOS_FIRMWARE_INCLUDE_UI_THEME_H_
#define PICO_FREERTOS_FIRMWARE_INCLUDE_UI_THEME_H_

#include <stdint.h>

#include "ui_theme_id.h"

/** @brief 一套主题用到的全部颜色（RGB565）。 */
typedef struct {
  uint16_t bg;         /**< 页面底色（#000000） */
  uint16_t fg;         /**< 主文字（#FFFFFF） */
  uint16_t muted;      /**< 次要文字（#94A3B8） */
  uint16_t dim;        /**< 最弱提示文字（#475569） */
  uint16_t line;       /**< 卡片描边与分割线（#181C28） */
  uint16_t surface;    /**< 卡片底色（#0A0C12） */
  uint16_t surface_hi; /**< 未激活分段/浅炭底（#141822） */
  uint16_t accent;     /**< 霓虹青：UP、CPU、日期（#00E5FF） */
  uint16_t accent_2;   /**< 霓虹紫：DOWN、RAM（#A855F7） */
  uint16_t warn;       /**< 亮蓝：GPU（#3B82F6） */
  uint16_t error;      /**< 告警橙红（#FF5533） */
  uint16_t grid;       /**< 网格与底纹（#181C28） */
  uint16_t sun;        /**< 天气图标太阳黄（#FACC15） */
} UiThemePalette;

/**
 * @brief 取主题调色板。
 *
 * @param theme 主题标识；任何越界或历史主题编号都夹回 `kThemeNova01`。
 * @return 指向 Flash 常量的调色板，永不为 NULL。
 */
const UiThemePalette* ui_theme_get(UiThemeId theme);

/**
 * @brief 取主题名（仅用于串口日志与调试，不经过字体引擎）。
 *
 * @param theme 主题标识；越界时返回 `kThemeNova01` 的名字。
 * @return UTF-8 常量字符串。
 */
const char* ui_theme_name(UiThemeId theme);

#endif /* PICO_FREERTOS_FIRMWARE_INCLUDE_UI_THEME_H_ */
