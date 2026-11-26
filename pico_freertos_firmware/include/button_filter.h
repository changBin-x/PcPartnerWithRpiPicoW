#ifndef PICO_FREERTOS_FIRMWARE_INCLUDE_BUTTON_FILTER_H_
#define PICO_FREERTOS_FIRMWARE_INCLUDE_BUTTON_FILTER_H_

#include <stdbool.h>
#include <stdint.h>

/** @brief 按键消抖与长按检测事件。 */
typedef enum {
  kButtonNone = 0,  /**< 本拍无按键事件 */
  kButtonClick,     /**< 消抖确认的有效单击 */
  kButtonLongPress, /**< 连续按住满 3 秒（150 拍）触发一次长按 */
} ButtonEvent;

/** @brief 2/2 采样消抖与 3 秒长按状态。 */
typedef struct {
  uint8_t low_samples;  /**< 连续低电平计数 */
  uint8_t high_samples; /**< 连续高电平计数 */
  bool pressed;         /**< 是否处于已按下状态 */
  uint16_t hold_ticks;  /**< 已持续按住的采样拍数（每拍 20 ms） */
  bool long_fired;      /**< 本次按住是否已触发过长按事件 */
} ButtonFilter;

/** @brief 复位到空闲态（IDLE）。 */
void button_filter_reset(ButtonFilter* filter);

/**
 * @brief 喂一拍采样并返回按键事件（单击 / 3 秒长按 / 无事件）。
 *
 * @param filter    滤波器状态指针。
 * @param level_low 当前采样是否为低电平（按下）。
 * @return 本拍产生的按键事件。
 */
ButtonEvent button_filter_update_ex(ButtonFilter* filter, bool level_low);

/** @brief 喂一拍采样，返回 true 表示本拍产生一次有效单击。 */
bool button_filter_update(ButtonFilter* filter, bool level_low);

#endif /* PICO_FREERTOS_FIRMWARE_INCLUDE_BUTTON_FILTER_H_ */
