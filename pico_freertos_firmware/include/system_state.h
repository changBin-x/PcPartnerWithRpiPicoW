#ifndef PICO_FREERTOS_FIRMWARE_INCLUDE_SYSTEM_STATE_H_
#define PICO_FREERTOS_FIRMWARE_INCLUDE_SYSTEM_STATE_H_

#include <stdbool.h>
#include <stdint.h>

#include "ui_theme_id.h"

typedef enum {
  kUiModeDashboard = 0, /**< 电脑指标仪表盘模式。 */
  kUiModeClock = 1,     /**< 时钟/农历/天气模式。 */
  kUiModeProvision = 2  /**< Wi-Fi 配网引导模式。 */
} UiMode;

/** UDP v2 身份标签最大长度（不含结尾 NUL）。 */
#define kPcMetricsLabelMax 16

typedef struct {
  uint32_t seq;
  uint32_t ts;
  float cpu;
  float gpu;
  bool gpu_valid; /**< false 表示主机拿不到利用率（独显运行时挂起）。 */
  /** 显存数据是否可用；可用时渲染层改用「已用/总量」展示 GPU 卡片。 */
  bool gpu_mem_valid;
  uint32_t gpu_mem_used_mb;  /**< 已用显存（MiB）。 */
  uint32_t gpu_mem_total_mb; /**< 显存总量（MiB），有效时必然大于 0。 */
  float ram;
  float rx_mbps;
  float tx_mbps;
  char cpu_label[kPcMetricsLabelMax + 1];
  char gpu_label[kPcMetricsLabelMax + 1];
  char ram_label[kPcMetricsLabelMax + 1];
} PcMetricsData;

typedef struct {
  int year;
  int month;
  int day;
  int hour;
  int minute;
  int second;
  int weekday; /* 0 = Sunday .. 6 = Saturday */
  bool time_synced;
} ClockData;

typedef struct {
  char gz_year[16];  /* 干支年, e.g. "甲辰年" */
  char lunar_md[16]; /* 农历月日, e.g. "九月十五" */
  bool valid;
} LunarData;

/** 每秒指标历史槽数（与 1Hz UDP 指标包节奏对齐，约 24 秒趋势）。 */
#define kMetricHistorySlots 24
/** 历史槽未写入时的占位值（区别于合法的 0%）。 */
#define kMetricHistoryInvalid 0xFFu

typedef struct {
  char city[32];
  char weather[32];
  int temperature;
  bool is_stale;
  bool valid;
} WeatherData;

/** @brief 配网引导页面子状态。 */
typedef enum {
  kProvisionIdle = 0,   /**< 未进入配网 */
  kProvisionWaiting,    /**< 等待热点或 USB 接入 */
  kProvisionConnecting, /**< 正在试连目标 Wi-Fi */
  kProvisionFailed,     /**< 配对码错误或连接失败 */
  kProvisionLockedOut,  /**< 连续输错 5 次已锁定 */
} ProvisionUiState;

/** @brief 配网引导界面所需的快照数据。 */
typedef struct {
  char ap_ssid[32];       /**< 热点名（如 "桌面伴侣-A1B2"） */
  char otp[8];            /**< 6 位配对码（NUL 结尾） */
  ProvisionUiState state; /**< 当前配网子状态 */
  uint8_t wrong_attempts; /**< 连续输错配对码次数 */
  char status_msg[48];    /**< 底部状态提示文案 */
} ProvisionUiData;

typedef struct {
  UiMode ui_mode;
  UiThemeId theme_id; /**< 当前主题，渲染层据此选择调色板。 */
  bool pc_online;
  bool wifi_connected;
  PcMetricsData metrics;
  ClockData clock;
  LunarData lunar;
  WeatherData weather;
  /** 最近一次有效指标包到达时刻（毫秒，来自 xTaskGetTickCount 换算）。
   *  与 system_state_check_timeouts 的入参单位必须一致，否则离线判定会
   *  按错误的时间基准计算。 */
  uint32_t last_pc_metric_ms;
  /** 每秒一次的 CPU 历史环形缓冲（0..100，或 kMetricHistoryInvalid）。
   *  由 system_state 按秒推进，供示波流波形等需要趋势的界面消费。 */
  uint8_t cpu_history[kMetricHistorySlots];
  uint8_t ram_history[kMetricHistorySlots];
  /** 年 0..4095，月 1..12，日 1..31（公历）。 */
  uint16_t history_year;
  uint8_t history_month;
  uint8_t history_day;
  /** ring_next：下一个写入槽位（0..kMetricHistorySlots-1）。 */
  uint8_t history_next;
  bool history_valid;
  ProvisionUiData provision; /**< 配网引导页展示数据。 */
} SystemSnapshot;

void system_state_init(void);
/** @brief 写入一帧指标并刷新在线时间戳（毫秒）。 */
void system_state_update_metrics(const PcMetricsData* metrics,
                                 uint32_t current_ms);
void system_state_update_clock(const ClockData* clock);
void system_state_update_lunar(const LunarData* lunar);
void system_state_update_weather(const WeatherData* weather);
void system_state_set_wifi_status(bool connected);
/** @brief 写入当前主题；越界值夹紧到 kThemeNova01，写入受锁保护。 */
void system_state_set_theme(UiThemeId theme_id);
/** @brief 写入配网展示数据并将界面切入 kUiModeProvision。 */
void system_state_set_provision(const ProvisionUiData* provision);
/** @brief 清空配网展示数据并按 pc_online 恢复仪表盘或时钟页。 */
void system_state_exit_provision(void);
/** @brief 按毫秒时间戳检查主机是否超时；超时后切到时钟页。 */
void system_state_check_timeouts(uint32_t current_ms);
void system_state_get_snapshot(SystemSnapshot* out_snapshot);

#endif /* PICO_FREERTOS_FIRMWARE_INCLUDE_SYSTEM_STATE_H_ */
