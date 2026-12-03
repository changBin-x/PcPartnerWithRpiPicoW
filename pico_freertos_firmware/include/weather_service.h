/**
 * @file weather_service.h
 * @brief Open-Meteo 实况天气（免 API Key）：HTTPS 拉取、JSON 解析与状态刷新。
 */

#ifndef PICO_FREERTOS_FIRMWARE_INCLUDE_WEATHER_SERVICE_H_
#define PICO_FREERTOS_FIRMWARE_INCLUDE_WEATHER_SERVICE_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "system_state.h"

/* 启动天气任务；设备联网后自主按公网 IP 定位并拉取 Open-Meteo 天气。
 * 天气数据不依赖 API Key；IP 定位优先使用可选的腾讯位置服务 Key，
 * 未配置时回退免 Key 源。 */
bool weather_service_start(void);

/* 解析 IP 定位 JSON（纯函数，便于测试）。
 *
 * 兼容 api.ip.sb 的 latitude/longitude、ipinfo.io 的 loc（"纬度,经度"）
 * 以及 ipwho.is 的 success+latitude/longitude 三种格式。
 * 成功提取合法经纬度时返回 true，写入 out_lat/out_lon；若含 city 字段则
 * 一并写入 out_city。失败返回 false 且不修改经纬度。 */
bool weather_service_parse_geo_json(const char* json, double* out_lat,
                                    double* out_lon, char* out_city,
                                    size_t city_size);

/* 解析腾讯位置服务 IP 定位 JSON（纯函数，便于测试）。
 *
 * 读取 result.location.lat/lng 与 result.ad_info 中的城市名；城市名按
 * “city -> district -> province”降级取值，status 必须为 0，坐标越界或
 * 坐标缺失返回 false 且不修改输出。
 *
 * out_status 可为 NULL；非 NULL 时总是写入响应里的 status（解析失败也写），
 * 供调用方区分“Key 配额超限（121）”“Key 非法（311）”与真正的报文损坏。 */
bool weather_service_parse_tencent_geo_json(const char* json, double* out_lat,
                                            double* out_lon, char* out_city,
                                            size_t city_size, int* out_status);

/* 判断 UTF-8 文本中是否至少包含一个汉字（U+4E00–U+9FFF）。
 *
 * 用于阻止英文城市名（ip.sb / ipinfo.io 的 “Hangzhou”）覆盖屏幕上的中文
 * 城市；非法 UTF-8 一律返回 false，交由调用方使用“本地”兜底。 */
bool weather_service_text_is_chinese(const char* text);

/* 在离线城市表（magic "CTY1"，见 tools/gen_city_table.py）里按经纬度找
 * 最近的城市中文简称。
 *
 * 表随固件打包进 Flash，因此即使所有定位 API 都不可达，只要拿到 IP 坐标
 * 就能显示中文城市。距离超过约 165 公里（1.5° 加权）视为未命中，返回
 * false 且把 out_city 置空。 */
bool weather_service_lookup_city(const uint8_t* table, size_t size, double lat,
                                 double lon, char* out_city, size_t city_size);

/* 解析 Open-Meteo 实况天气 JSON（纯函数，便于宿主测试）。
 *
 * 读取 current.temperature_2m 与 current.weather_code，把 WMO 码翻译成中文
 * 词条写入 out.weather；城市名由定位阶段单独写入，此处不修改。
 * 成功时置 valid=true、is_stale=false；解析失败返回 false 且不修改 out。 */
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

/* 返回最近一次自主拉取的失败阶段短码（"none"/"init"/"dns"/"tcp"/"tls"/
 * "http"/"json"/"geo"）。其中 "geo" 表示天气本身拉取成功、但 IP 定位失败，
 * 设备仍在用默认北京坐标。宿主机桩恒返回 "none"。该字符串用于 USB @PRV
 * info 诊断，静态存储，调用方不得释放。 */
const char* weather_service_last_error(void);

/* 请求天气任务跳过退避、立即重试一次；任务未启动时返回 false。 */
bool weather_service_request_refresh(void);

#endif /* PICO_FREERTOS_FIRMWARE_INCLUDE_WEATHER_SERVICE_H_ */
