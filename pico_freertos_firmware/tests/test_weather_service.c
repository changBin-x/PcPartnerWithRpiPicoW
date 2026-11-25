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

static void expect_json(const char* json, const char* city, const char* weather,
                        int temperature) {
  WeatherData data;
  memset(&data, 0, sizeof(data));
  assert(weather_service_parse_json(json, &data));
  assert(strcmp(data.city, city) == 0);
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

  expect_json(
      "{\"status\":\"1\",\"lives\":[{\"province\":\"浙江\",\"city\":\"宁波\","
      "\"weather\":\"雾\",\"temperature\":\"16\"}]}",
      "宁波", "雾", 16);

  expect_json(
      "{\"status\":\"1\",\"lives\":[{\"province\":\"浙江\",\"city\":\"[]\","
      "\"weather\":\"晴\",\"temperature\":25.6}]}",
      "浙江", "晴", 25);

  WeatherData data;
  memset(&data, 0, sizeof(data));
  assert(!weather_service_parse_json("{\"status\":\"0\",\"lives\":[]}", &data));
  assert(!weather_service_parse_json("{\"status\":\"1\",\"lives\":[]} trailing",
                                     &data));
  assert(!weather_service_parse_json(
      "{\"status\":\"1\",\"lives\":[{\"city\":\"宁波\",\"weather\":\"\","
      "\"temperature\":\"16\"}]}",
      &data));
  assert(!weather_service_parse_json(
      "{\"status\":\"1\",\"lives\":[{\"city\":\"宁波\",\"weather\":\"雾\","
      "\"temperature\":\"100\"}]}",
      &data));
  assert(!weather_service_parse_json("not json", &data));
  assert(!weather_service_parse_json(NULL, &data));
  assert(!weather_service_parse_json("{}", NULL));

  /* 解析失败不得改写输出。 */
  memset(&data, 0, sizeof(data));
  data.temperature = 7;
  assert(!weather_service_parse_json("not json", &data));
  assert(data.temperature == 7);

  /* IP 定位解析测试 */
  char adcode[8] = {0};
  assert(weather_service_parse_ip_json(
      "{\"status\":\"1\",\"info\":\"OK\",\"infocode\":\"10000\",\"province\":\"浙江省\",\"city\":\"宁波市\",\"adcode\":\"330200\"}",
      adcode, sizeof(adcode)));
  assert(strcmp(adcode, "330200") == 0);

  /* 空字段、非数字或 status 为 0 应被拒绝 */
  assert(!weather_service_parse_ip_json(
      "{\"status\":\"1\",\"info\":\"OK\",\"infocode\":\"10000\",\"province\":\"[]\",\"city\":\"[]\",\"adcode\":\"[]\"}",
      adcode, sizeof(adcode)));
  assert(!weather_service_parse_ip_json("{\"status\":\"0\",\"info\":\"INVALID_KEY\"}",
                                        adcode, sizeof(adcode)));
  assert(!weather_service_parse_ip_json(NULL, adcode, sizeof(adcode)));
  assert(!weather_service_parse_ip_json("not json", adcode, sizeof(adcode)));

  /* 默认城市 adcode 必须与北京市朝阳区（110105）一致。 */
  assert(strcmp(kWeatherDefaultAdcode, "110105") == 0);

  /* 超长多字节 UTF-8 截断测试：11 个汉字（33 字节）截断在 32 字节边界内不得撕裂字符 */
  memset(&data, 0, sizeof(data));
  assert(weather_service_parse_json(
      "{\"status\":\"1\",\"lives\":[{\"city\":\"内蒙古呼伦贝尔海拉尔区\","
      "\"weather\":\"晴\",\"temperature\":\"20\"}]}",
      &data));
  assert(data.valid);
  /* 30 字节刚好是 10 个完整汉字，第 11 个汉字未被截半写入 */
  assert(strlen(data.city) == 30);
  assert(strcmp(data.city, "内蒙古呼伦贝尔海拉尔") == 0);

  /* IP JSON 带尾部非空垃圾应被 cJSON_ParseWithOpts 拒绝 */
  assert(!weather_service_parse_ip_json(
      "{\"status\":\"1\",\"adcode\":\"110105\"}\r\n0\r\n\r\n", adcode, sizeof(adcode)));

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
