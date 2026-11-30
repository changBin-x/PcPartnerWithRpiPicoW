/**
 * @file ui_gfx.h
 * @brief v2 渲染层的矩形图元：填充、描边、虚线、圆角、卡片、环形仪表、
 *        发光波浪与折线。
 *
 * 全部函数以屏幕坐标调用，内部把 y 平移到条带的 `origin_y` 并裁剪到条带
 * 边界；越界像素直接丢弃，不写越界内存。所有实现零堆分配，仅使用少量
 * 栈上定点运算，适合 RP2040 的 10 条 16 行条带渲染。
 */

#ifndef PICO_FREERTOS_FIRMWARE_INCLUDE_UI_GFX_H_
#define PICO_FREERTOS_FIRMWARE_INCLUDE_UI_GFX_H_

#include <stdint.h>

#include "ui_surface.h"

/**
 * @brief 用颜色填满整个条带。
 */
void gfx_clear(const UiSurface* surface, uint16_t color);

/**
 * @brief 填充矩形（含边界）。
 */
void gfx_fill(const UiSurface* surface, int x, int y, int w, int h,
              uint16_t color);

/**
 * @brief 1 px 内描边矩形。
 */
void gfx_stroke(const UiSurface* surface, int x, int y, int w, int h,
                uint16_t color);

/**
 * @brief 水平虚线：先画 dash 个像素，再空 gap 个像素。
 */
void gfx_dashed_hline(const UiSurface* surface, int x, int y, int w,
                      uint16_t color, int dash, int gap);

/**
 * @brief 填充圆角矩形，半径 r（0 等价于 gfx_fill）。
 */
void gfx_round_fill(const UiSurface* surface, int x, int y, int w, int h, int r,
                    uint16_t color);

/**
 * @brief 画 NOVA 01 圆角描边卡片：外圈 border、内缩 1 px 的 fill。
 *
 * @param surface 目标条带。
 * @param x       卡片左上角 x。
 * @param y       卡片左上角 y。
 * @param w       卡片宽度。
 * @param h       卡片高度。
 * @param r       圆角半径。
 * @param fill    卡片底色（NOVA 01 为 #0A0C12）。
 * @param border  描边色（NOVA 01 为 #181C28）。
 */
void gfx_round_card(const UiSurface* surface, int x, int y, int w, int h, int r,
                    uint16_t fill, uint16_t border);

/**
 * @brief 环形进度仪表：先画整圈深炭底环，再从 12 点钟方向顺时针画亮色弧。
 *
 * 使用 90° 整数正弦表与逐度径向线段，不调用浮点三角函数；半径与环宽
 * 按像素给出，所有像素都经过条带裁剪。
 *
 * @param surface   目标条带。
 * @param cx        圆心 x。
 * @param cy        圆心 y。
 * @param r         外半径（像素）。
 * @param thickness 环宽（像素）。
 * @param percent   进度 0..100，越界自动夹紧。
 * @param color     已填充弧的颜色。
 * @param track     底环颜色。
 */
void gfx_arc_gauge(const UiSurface* surface, int cx, int cy, int r,
                   int thickness, int percent, uint16_t color, uint16_t track);

/**
 * @brief 发光波浪曲线：在矩形内画折线，并在折线下方做垂直渐隐填充。
 *
 * 采样数组按 0..100 解释，`samples[0]` 映射到最左列、最后一个采样映射
 * 到最右列；无效采样按 0 处理。采样数少于 2 时不绘制。
 *
 * @param surface 目标条带。
 * @param x       绘图区左上角 x。
 * @param y       绘图区左上角 y。
 * @param w       绘图区宽度。
 * @param h       绘图区高度。
 * @param samples 0..100 的历史采样。
 * @param count   采样个数，最多使用 64 个。
 * @param color   曲线与发光主色。
 * @param bg      发光渐隐的底色（卡片 surface）。
 */
void gfx_wave_graph(const UiSurface* surface, int x, int y, int w, int h,
                    const uint8_t* samples, int count, uint16_t color,
                    uint16_t bg);

/**
 * @brief 在矩形内画 step 像素间距的网格线（示波器底纹）。
 */
void gfx_grid(const UiSurface* surface, int x, int y, int w, int h,
              uint16_t color, int step);

/**
 * @brief Bresenham 折线，points 为 (x0,y0,x1,y1,...) 屏幕坐标。
 *
 * @param count 点的个数（不是坐标个数）。
 */
void gfx_polyline(const UiSurface* surface, const int16_t* points, int count,
                  uint16_t color);

#endif /* PICO_FREERTOS_FIRMWARE_INCLUDE_UI_GFX_H_ */
