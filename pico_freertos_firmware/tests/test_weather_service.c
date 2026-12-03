#include "weather_service.h"

#include <assert.h>
#include <stdio.h>
#include <string.h>

#include "system_state.h"

static void expect_body(char* response, const char* expected) {
  size_t length = strlen(response);
  size_t body_length = 0;
  const char* body = weather_service_http_body(response, length, &body_length);
  assert(body != NULL);
  assert(body_length == strlen(expected));
  assert(memcmp(body, expected, body_length) == 0);
  printf("  HTTP 响应体解析：%s\n", expected);
}

static void expect_json(const char* json, const char* weather,
                        int temperature) {
  WeatherData data;
  memset(&data, 0, sizeof(data));
  /* 城市名由定位阶段写入，解析天气 JSON 不应覆盖它。 */
  snprintf(data.city, sizeof(data.city), "%s", "测试市");
  assert(weather_service_parse_json(json, &data));
  assert(strcmp(data.city, "测试市") == 0);
  assert(strcmp(data.weather, weather) == 0);
  assert(data.temperature == temperature);
  assert(data.valid);
  assert(!data.is_stale);
  printf("  JSON -> %s %s %d℃\n", data.city, data.weather, data.temperature);
}

int main(void) {
  printf("== test_weather_service ==\n");

  char content_length[] = "HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello";
  expect_body(content_length, "hello");

  char chunked[] =
      "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
      "5\r\nhello\r\n0\r\n\r\n";
  expect_body(chunked, "hello");

  char not_found[] = "HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n";
  size_t body_length = 0;
  assert(weather_service_http_body(not_found, strlen(not_found),
                                   &body_length) == NULL);

  char truncated[] = "HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhi";
  assert(weather_service_http_body(truncated, strlen(truncated),
                                   &body_length) == NULL);

  char incomplete[] = "HTTP/1.1 200 OK\r\nContent-Length: 5\r\n";
  assert(weather_service_http_body(incomplete, strlen(incomplete),
                                   &body_length) == NULL);

  expect_json("{\"current\":{\"temperature_2m\":16,\"weather_code\":45}}", "雾",
              16);

  expect_json("{\"current\":{\"temperature_2m\":25.6,\"weather_code\":0}}",
              "晴", 25);

  /* WMO 码映射与未知码兜底。 */
  expect_json("{\"current\":{\"temperature_2m\":-2,\"weather_code\":95}}",
              "雷阵雨", -2);
  expect_json("{\"current\":{\"temperature_2m\":7,\"weather_code\":77}}",
              "毛毛雨", 7);
  expect_json("{\"current\":{\"temperature_2m\":7,\"weather_code\":42}}",
              "未知", 7);

  WeatherData data;
  memset(&data, 0, sizeof(data));
  assert(!weather_service_parse_json("{\"current\":{}}", &data));
  assert(!weather_service_parse_json("{\"current\":{}} trailing", &data));
  assert(!weather_service_parse_json("{\"current\":{\"temperature_2m\":16}}",
                                     &data));
  assert(!weather_service_parse_json(
      "{\"current\":{\"temperature_2m\":100,\"weather_code\":0}}", &data));
  assert(!weather_service_parse_json(
      "{\"current\":{\"temperature_2m\":-81,\"weather_code\":0}}", &data));
  assert(!weather_service_parse_json("not json", &data));
  assert(!weather_service_parse_json(NULL, &data));
  assert(!weather_service_parse_json("{}", NULL));

  /* 解析失败不得改写输出。 */
  memset(&data, 0, sizeof(data));
  data.temperature = 7;
  assert(!weather_service_parse_json("not json", &data));
  assert(data.temperature == 7);

  /* IP 定位解析测试（ipwho.is 兼容格式） */
  double lat = 0.0;
  double lon = 0.0;
  char city[32] = {0};
  assert(weather_service_parse_geo_json(
      "{\"success\":true,\"city\":\"宁波市\",\"latitude\":29.8683,"
      "\"longitude\":121.5440}",
      &lat, &lon, city, sizeof(city)));
  assert(lat > 29.86 && lat < 29.87);
  assert(lon > 121.54 && lon < 121.55);
  assert(strcmp(city, "宁波市") == 0);

  /* success=false、缺字段或越界经纬度应被拒绝 */
  lat = 1.0;
  lon = 2.0;
  assert(!weather_service_parse_geo_json(
      "{\"success\":false,\"latitude\":29.8,\"longitude\":121.5}", &lat, &lon,
      city, sizeof(city)));
  assert(lat == 1.0 && lon == 2.0);
  assert(!weather_service_parse_geo_json(
      "{\"success\":true,\"latitude\":100,\"longitude\":121.5}", &lat, &lon,
      city, sizeof(city)));
  assert(!weather_service_parse_geo_json(NULL, &lat, &lon, city, sizeof(city)));
  assert(!weather_service_parse_geo_json("not json", &lat, &lon, city,
                                         sizeof(city)));

  /* ipinfo.io 定位格式：坐标在 "纬度,经度" 的 loc 字段，没有 success。 */
  lat = 0.0;
  lon = 0.0;
  city[0] = '\0';
  assert(weather_service_parse_geo_json(
      "{\"city\":\"Hangzhou\",\"loc\":\"30.2936,120.1614\"}", &lat, &lon, city,
      sizeof(city)));
  assert(lat > 30.29 && lat < 30.30);
  assert(lon > 120.16 && lon < 120.17);
  assert(strcmp(city, "Hangzhou") == 0);

  /* 腾讯位置服务：中文城市 + result.location 坐标。 */
  lat = 0.0;
  lon = 0.0;
  city[0] = '\0';
  assert(weather_service_parse_tencent_geo_json(
      "{\"status\":0,\"result\":{\"location\":{\"lat\":29.89,"
      "\"lng\":121.79},\"ad_info\":{\"city\":\"宁波市\","
      "\"district\":\"北仑区\"}}}",
      &lat, &lon, city, sizeof(city), NULL));
  assert(lat > 29.88 && lat < 29.90);
  assert(lon > 121.78 && lon < 121.80);
  assert(strcmp(city, "宁波市") == 0);

  /* 城市名按“市 -> 区 -> 省”降级：部分 IP 只能定位到区或省，
   * 屏幕仍要显示中文地名，不能退回默认“北京”。 */
  city[0] = '\0';
  assert(weather_service_parse_tencent_geo_json(
      "{\"status\":0,\"result\":{\"location\":{\"lat\":29.89,\"lng\":121.79},"
      "\"ad_info\":{\"province\":\"浙江省\",\"district\":\"江北区\"}}}",
      &lat, &lon, city, sizeof(city), NULL));
  assert(strcmp(city, "江北区") == 0);

  city[0] = '\0';
  assert(weather_service_parse_tencent_geo_json(
      "{\"status\":0,\"result\":{\"location\":{\"lat\":29.89,\"lng\":121.79},"
      "\"ad_info\":{\"province\":\"浙江省\"}}}",
      &lat, &lon, city, sizeof(city), NULL));
  assert(strcmp(city, "浙江省") == 0);

  /* 中文判定：英文城市名必须被拒绝，否则 ip.sb / ipinfo.io 回退时
   * 会把 “Hangzhou” 直接刷到屏幕上。 */
  assert(weather_service_text_is_chinese("宁波"));
  assert(weather_service_text_is_chinese("Ningbo 宁波"));
  assert(!weather_service_text_is_chinese("Hangzhou"));
  assert(!weather_service_text_is_chinese(""));
  assert(!weather_service_text_is_chinese(NULL));
  {
    /* 截断的 UTF-8 三字节序列不得被误判为汉字。 */
    const char broken[] = {(char)0xE5, (char)0xAE, '\0'};
    assert(!weather_service_text_is_chinese(broken));
  }

  /* 离线城市表：坐标 -> 中文简称。表格式与 tools/gen_city_table.py 一致，
   * 这里只放宁波与北京两条，验证查找、阈值与损坏数据的处理。 */
  {
    static const uint8_t city_table[] = {
        0x43, 0x54, 0x59, 0x31, 0x02, 0x00, 0x2D, 0x8F, 0x04, 0x00, 0x19, 0x8C,
        0x12, 0x00, 0x06, 0xE5, 0xAE, 0x81, 0xE6, 0xB3, 0xA2, 0xC2, 0x16, 0x06,
        0x00, 0x2A, 0xC3, 0x11, 0x00, 0x06, 0xE5, 0x8C, 0x97, 0xE4, 0xBA, 0xAC,
    };
    char matched[32];

    assert(weather_service_lookup_city(city_table, sizeof(city_table), 29.8797,
                                       121.5513, matched, sizeof(matched)));
    assert(strcmp(matched, "宁波") == 0);

    assert(weather_service_lookup_city(city_table, sizeof(city_table), 39.95,
                                       116.35, matched, sizeof(matched)));
    assert(strcmp(matched, "北京") == 0);

    /* 太平洋中部：最近城市也远超 1.5° 阈值，必须不命中。 */
    assert(!weather_service_lookup_city(city_table, sizeof(city_table), 0.0,
                                        160.0, matched, sizeof(matched)));
    assert(matched[0] == '\0');

    /* 魔数错误、截断、非法坐标都要拒绝。 */
    assert(!weather_service_lookup_city(city_table, 5, 29.8797, 121.5513,
                                        matched, sizeof(matched)));
    assert(!weather_service_lookup_city(city_table, 12, 29.8797, 121.5513,
                                        matched, sizeof(matched)));
    assert(!weather_service_lookup_city(NULL, sizeof(city_table), 29.8797,
                                        121.5513, matched, sizeof(matched)));
    assert(!weather_service_lookup_city(city_table, sizeof(city_table), 200.0,
                                        121.5513, matched, sizeof(matched)));
  }

  /* status 非 0、缺坐标、越界都要拒绝，且不修改输出。
   * status 通过 out_status 回传：调用方据此区分“配额超限”与“报文损坏”。 */
  lat = 1.0;
  lon = 2.0;
  int status = 0;
  assert(!weather_service_parse_tencent_geo_json(
      "{\"status\":311,\"message\":\"key error\"}", &lat, &lon, city,
      sizeof(city), &status));
  assert(status == 311);
  assert(!weather_service_parse_tencent_geo_json(
      "{\"status\":0,\"result\":{\"ad_info\":{\"city\":\"宁波市\"}}}", &lat,
      &lon, city, sizeof(city), NULL));
  assert(!weather_service_parse_tencent_geo_json(
      "{\"status\":0,\"result\":{\"location\":{\"lat\":91,"
      "\"lng\":121.79}}}",
      &lat, &lon, city, sizeof(city), NULL));
  assert(lat == 1.0 && lon == 2.0);

  /* loc 缺分隔符、非数字、越界时必须拒绝，且不修改输出。 */
  lat = 1.0;
  lon = 2.0;
  assert(!weather_service_parse_geo_json("{\"loc\":\"30.2936\"}", &lat, &lon,
                                         city, sizeof(city)));
  assert(lat == 1.0 && lon == 2.0);
  assert(!weather_service_parse_geo_json("{\"loc\":\"30.2936,abc\"}", &lat,
                                         &lon, city, sizeof(city)));
  assert(!weather_service_parse_geo_json("{\"loc\":\"91,120.1\"}", &lat, &lon,
                                         city, sizeof(city)));
  assert(!weather_service_parse_geo_json("{\"loc\":\"30.29,181\"}", &lat, &lon,
                                         city, sizeof(city)));
  assert(lat == 1.0 && lon == 2.0);

  /* 城市名超长多字节 UTF-8 截断测试：截断在 32 字节边界内不得撕裂字符 */
  city[0] = '\0';
  assert(weather_service_parse_geo_json(
      "{\"success\":true,\"city\":\"内蒙古呼伦贝尔海拉尔区\","
      "\"latitude\":49.2,\"longitude\":119.7}",
      &lat, &lon, city, sizeof(city)));
  /* 30 字节刚好是 10 个完整汉字，第 11 个汉字未被截半写入 */
  assert(strlen(city) == 30);
  assert(strcmp(city, "内蒙古呼伦贝尔海拉尔") == 0);

  /* Geo JSON 带尾部非空垃圾应被 cJSON_ParseWithOpts 拒绝 */
  assert(!weather_service_parse_geo_json(
      "{\"success\":true,\"latitude\":1,\"longitude\":2}\r\n0\r\n\r\n", &lat,
      &lon, city, sizeof(city)));

  /* 主机天气推送测试 */
  system_state_init();
  assert(weather_service_feed_push("扬州", "雾", 9, 1764000000u));
  SystemSnapshot snap;
  system_state_get_snapshot(&snap);
  assert(snap.weather.valid);
  assert(!snap.weather.is_stale);
  assert(strcmp(snap.weather.city, "扬州") == 0);
  assert(strcmp(snap.weather.weather, "雾") == 0);
  assert(snap.weather.temperature == 9);

  /* 非法推送参数应被拒绝且不覆盖已有有效状态 */
  assert(!weather_service_feed_push("", "晴", 20, 1764000000u));
  assert(!weather_service_feed_push("扬州", "", 20, 1764000000u));
  assert(!weather_service_feed_push(NULL, "晴", 20, 1764000000u));
  assert(!weather_service_feed_push("扬州", NULL, 20, 1764000000u));
  assert(!weather_service_feed_push("扬州", "晴", 20, 0u));
  assert(!weather_service_feed_push("扬州", "晴", -81, 1764000000u));
  assert(!weather_service_feed_push("扬州", "晴", 100, 1764000000u));
  assert(!weather_service_feed_push("  \t ", "晴", 20, 1764000000u));
  assert(!weather_service_feed_push("扬州", " \r\n", 20, 1764000000u));
  assert(!weather_service_is_push_fresh(0u));
  weather_service_check_push_stale(0u);
  system_state_get_snapshot(&snap);
  assert(strcmp(snap.weather.city, "扬州") == 0);
  assert(snap.weather.temperature == 9);

  /* 首尾空白裁剪、温度边界值 (-80 / 70) 与新推送清除 is_stale。 */
  assert(weather_service_feed_push(" 扬州 ", " 多云\t", 12, 1764000001u));
  system_state_get_snapshot(&snap);
  assert(strcmp(snap.weather.city, "扬州") == 0);
  assert(strcmp(snap.weather.weather, "多云") == 0);
  assert(snap.weather.temperature == 12);

  assert(weather_service_feed_push("漠河", "暴雪", -80, 1764000002u));
  system_state_get_snapshot(&snap);
  assert(snap.weather.temperature == -80);

  assert(weather_service_feed_push("吐鲁番", "晴", 70, 1764000003u));
  system_state_get_snapshot(&snap);
  assert(snap.weather.temperature == 70);

  system_state_update_weather(&(WeatherData){.city = "旧城",
                                             .weather = "阴",
                                             .temperature = 5,
                                             .is_stale = true,
                                             .valid = true});
  assert(weather_service_feed_push("扬州", "晴", 18, 1764000004u));
  system_state_get_snapshot(&snap);
  assert(snap.weather.valid);
  assert(!snap.weather.is_stale);

  printf("test_weather_service PASS\n");
  return 0;
}
