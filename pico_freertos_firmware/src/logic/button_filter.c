/**
 * @file button_filter.c
 * @brief 2/2 采样消抖与 3 秒长按检测：连续两拍同电平才改变按键状态。
 */

#include "button_filter.h"

#include <stddef.h>

/** @brief 消抖与长按阈值常量（采样周期 20 ms）。 */
enum {
  kSamplesRequired = 2,  /**< 有效状态切换所需的连续采样拍数 */
  kLongPressTicks = 150, /**< 150 * 20 ms = 3000 ms 长按阈值 */
};

void button_filter_reset(ButtonFilter* filter) {
  if (filter == NULL) {
    return;
  }
  filter->low_samples = 0;
  filter->high_samples = 0;
  filter->pressed = false;
  filter->hold_ticks = 0;
  filter->long_fired = false;
}

ButtonEvent button_filter_update_ex(ButtonFilter* filter, bool level_low) {
  if (filter == NULL) {
    return kButtonNone;
  }
  if (level_low) {
    filter->high_samples = 0;
    if (filter->low_samples < kSamplesRequired) {
      ++filter->low_samples;
    }
    if (!filter->pressed && filter->low_samples >= kSamplesRequired) {
      filter->pressed = true;
      filter->hold_ticks = kSamplesRequired;
      filter->long_fired = false;
      return kButtonClick;
    }
    if (filter->pressed && !filter->long_fired) {
      if (filter->hold_ticks < kLongPressTicks) {
        ++filter->hold_ticks;
      }
      if (filter->hold_ticks >= kLongPressTicks) {
        filter->long_fired = true;
        return kButtonLongPress;
      }
    }
    return kButtonNone;
  }
  filter->low_samples = 0;
  if (filter->high_samples < kSamplesRequired) {
    ++filter->high_samples;
  }
  if (filter->pressed && filter->high_samples >= kSamplesRequired) {
    filter->pressed = false;
    filter->hold_ticks = 0;
    filter->long_fired = false;
  }
  return kButtonNone;
}

bool button_filter_update(ButtonFilter* filter, bool level_low) {
  return button_filter_update_ex(filter, level_low) == kButtonClick;
}
