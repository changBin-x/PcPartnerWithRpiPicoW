/**
 * @file weather_service.h
 * @brief 高德实况天气：HTTPS 拉取、JSON 解析与状态刷新。
 */

#ifndef PICO_FREERTOS_FIRMWARE_INCLUDE_WEATHER_SERVICE_H_
#define PICO_FREERTOS_FIRMWARE_INCLUDE_WEATHER_SERVICE_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "system_state.h"

/* 默认城市 adcode：北京市朝阳区（110105）。 */
#define kWeatherDefaultAdcode "110105"

/* 启动天气任务；未配置高德 Key 时保持每 5 秒签到并维护主机推送超时。 */
bool weather_service_start(void);

/* 解析高德 IP 定位 JSON（纯函数，便于测试）。
 *
 * 成功提取 6 位数字 adcode 时返回 true 并写入 out_adcode；失败返回 false。 */
bool weather_service_parse_ip_json(const char* json, char* out_adcode,
                                   size_t adcode_size);

/* 解析高德实况天气 JSON（纯函数，便于宿主测试）。
 *
 * 成功时把 city / weather / temperature 写入 out，并置 valid=true、
 * is_stale=false；解析失败返回 false 且不修改 out。 */
bool weather_service_parse_json(const char* json, WeatherData* out);

/* 从完整 HTTP 响应中取出响应体，处理 Content-Length 与 chunked 两种
 * 编码。返回响应体起始指针并写入长度；失败返回 NULL。
 * 该函数会就地解码 chunked（响应体指针总在头部之后，前向解码安全）。 */
const char* weather_service_http_body(char* response, size_t length,
                                      size_t* out_length);

/* 喂入主机推送天气；校验城市、现象非空、时间戳非零及温度范围 [-80, 70]。
 * 成功写入状态机并刷新推送时间戳（设备端）后返回 true。 */
bool weather_service_feed_push(const char* city, const char* weather,
                               int temperature, uint32_t ts);

/* 判断最近一次主机推送天气是否在 90 分钟有效期内（now_ticks 为系统 tick）。
 * 宿主单测桩恒返回 false。 */
bool weather_service_is_push_fresh(uint32_t now_ticks);

/* 检查主机推送天气是否超过 90 分钟未更新；超时则将天气标记为过期缓存。 */
void weather_service_check_push_stale(uint32_t now_ms);

#endif /* PICO_FREERTOS_FIRMWARE_INCLUDE_WEATHER_SERVICE_H_ */
