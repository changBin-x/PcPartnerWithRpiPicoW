/**
 * @file weather_service.c
 * @brief Open-Meteo 实况天气（免 API Key）：lwIP raw TCP + mbedTLS 自定义 BIO。
 *
 * 天气源两步查询：先向 api.ip.sb（失败再回退 ipinfo.io）按公网 IP 定位
 * 拿经纬度与城市名，再向
 * api.open-meteo.com 查该坐标的当前温度与 WMO 天气码。两者均为 HTTPS，
 * 共用一张合并根证书（ISRG Root X1/X2 + GTS Root R1/R4 + DigiCert Global
 * Root G2），全程校验证书链。
 *
 * 传输层说明：工程的 lwipopts.h 关闭了 socket/netconn，因此这里用 raw TCP
 * 建立一个连接，再由 mbedTLS 的 BIO 回调读写。TCP 回调运行在 tcpip 线程，
 * 只做「拷进环形缓冲 + tcp_recved + 释放信号量」，绝不在这里跑 TLS；
 * 握手、HTTP 与 JSON 解析都在天气任务里完成。
 */

#include "weather_service.h"

#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <math.h>
#include <string.h>

#include "cJSON.h"
#include "system_state.h"

/* 响应体上限与 companion/weather.py 保持一致，避免异常服务器把
 * 解析器拖进大内存分配。Open-Meteo 当前天气响应约 400 字节。 */
#define kWeatherMaxBodyBytes 4096u

/* ------------------------------------------------------------------ */
/* 纯函数：HTTP 响应体提取与 JSON 解析                               */
/* ------------------------------------------------------------------ */

static bool weather_region_contains_ci(const char* region, size_t length,
                                       const char* needle) {
  size_t needle_length = strlen(needle);
  if (needle_length == 0 || needle_length > length) {
    return false;
  }
  for (size_t i = 0; i + needle_length <= length; ++i) {
    size_t j = 0;
    while (j < needle_length && tolower((unsigned char)region[i + j]) ==
                                    tolower((unsigned char)needle[j])) {
      ++j;
    }
    if (j == needle_length) {
      return true;
    }
  }
  return false;
}

static int weather_hex_value(char c) {
  if (c >= '0' && c <= '9') {
    return c - '0';
  }
  if (c >= 'a' && c <= 'f') {
    return c - 'a' + 10;
  }
  if (c >= 'A' && c <= 'F') {
    return c - 'A' + 10;
  }
  return -1;
}

/* 解析 Content-Length 的值；找不到时返回 false。 */
static bool weather_content_length(const char* response, size_t header_end,
                                   size_t* out_length) {
  const char kName[] = "content-length:";
  size_t name_length = sizeof(kName) - 1;
  for (size_t i = 0; i + name_length <= header_end; ++i) {
    size_t j = 0;
    while (j < name_length && tolower((unsigned char)response[i + j]) ==
                                  tolower((unsigned char)kName[j])) {
      ++j;
    }
    if (j != name_length) {
      continue;
    }
    size_t pos = i + name_length;
    while (pos < header_end &&
           (response[pos] == ' ' || response[pos] == '\t')) {
      ++pos;
    }
    size_t value = 0;
    bool found = false;
    while (pos < header_end && response[pos] >= '0' && response[pos] <= '9') {
      value = value * 10 + (size_t)(response[pos] - '0');
      /* 超过业务上限后停止精确累加，防止恶意超长数字回绕后
       * 被误判成“响应完整”。后续统一按超限拒绝。 */
      if (value > kWeatherMaxBodyBytes) {
        value = kWeatherMaxBodyBytes + 1u;
      }
      ++pos;
      found = true;
    }
    if (found) {
      *out_length = value;
      return true;
    }
    return false;
  }
  return false;
}

const char* weather_service_http_body(char* response, size_t length,
                                      size_t* out_length) {
  if (response == NULL || out_length == NULL || length < 16) {
    return NULL;
  }

  size_t header_end = 0;
  for (size_t i = 0; i + 3 < length; ++i) {
    if (response[i] == '\r' && response[i + 1] == '\n' &&
        response[i + 2] == '\r' && response[i + 3] == '\n') {
      header_end = i + 4;
      break;
    }
  }
  if (header_end == 0 || header_end > 2048u) {
    return NULL;
  }

  if (strncmp(response, "HTTP/1.", 7) != 0) {
    return NULL;
  }
  const char* space = memchr(response, ' ', header_end);
  if (space == NULL || (size_t)(space - response) + 4 > header_end) {
    return NULL;
  }
  if (space[1] != '2' || space[2] != '0' || space[3] != '0') {
    return NULL;
  }

  size_t available = length - header_end;
  bool chunked =
      weather_region_contains_ci(response, header_end, "transfer-encoding:") &&
      weather_region_contains_ci(response, header_end, "chunked");
  char* body = response + header_end;

  if (!chunked) {
    size_t body_length = available;
    size_t declared = 0;
    if (weather_content_length(response, header_end, &declared)) {
      /* 声明长度大于实际可用字节说明响应被截断，不能当成功解析。 */
      if (declared > body_length) {
        return NULL;
      }
      body_length = declared;
    }
    if (body_length > kWeatherMaxBodyBytes) {
      return NULL;
    }
    *out_length = body_length;
    return body;
  }

  /* chunked：就地解码，输出指针始终不落后于输入指针。 */
  size_t read_pos = 0;
  size_t write_pos = 0;
  for (;;) {
    size_t line_end = read_pos;
    while (line_end + 1 < available &&
           !(body[line_end] == '\r' && body[line_end + 1] == '\n')) {
      ++line_end;
    }
    if (line_end + 1 >= available) {
      return NULL;
    }

    size_t chunk_size = 0;
    bool has_digit = false;
    for (size_t i = read_pos; i < line_end; ++i) {
      if (body[i] == ';' || body[i] == ' ' || body[i] == '\t') {
        break;
      }
      int value = weather_hex_value(body[i]);
      if (value < 0) {
        return NULL;
      }
      /* 先按可用长度限幅，避免超长十六进制数把 size_t 乘溢出。 */
      if (chunk_size > available / 16) {
        return NULL;
      }
      chunk_size = chunk_size * 16 + (size_t)value;
      if (chunk_size > available) {
        return NULL;
      }
      has_digit = true;
    }
    if (!has_digit) {
      return NULL;
    }

    read_pos = line_end + 2;
    if (chunk_size == 0) {
      if (write_pos > kWeatherMaxBodyBytes) {
        return NULL;
      }
      *out_length = write_pos;
      return body;
    }
    if (chunk_size > available - read_pos) {
      return NULL;
    }
    for (size_t i = 0; i < chunk_size; ++i) {
      body[write_pos + i] = body[read_pos + i];
    }
    write_pos += chunk_size;
    read_pos += chunk_size;
    if (read_pos + 1 >= available || body[read_pos] != '\r' ||
        body[read_pos + 1] != '\n') {
      return NULL;
    }
    read_pos += 2;
  }
}

/* 去掉首尾空白后复制；定位服务返回的 city 可能带空格。 */
static void weather_copy_trimmed(char* destination, size_t capacity,
                                 const char* source) {
  while (*source == ' ' || *source == '\t' || *source == '\r' ||
         *source == '\n') {
    ++source;
  }
  const char* end = source;
  while (*end != '\0') {
    ++end;
  }
  while (end > source && (end[-1] == ' ' || end[-1] == '\t' ||
                          end[-1] == '\r' || end[-1] == '\n')) {
    --end;
  }
  size_t length = (size_t)(end - source);
  if (length >= capacity) {
    length = capacity - 1;
    /* UTF-8 边界安全截断：避免多字节序列被截断产生非法编码 */
    while (length > 0 && ((unsigned char)source[length] & 0xC0u) == 0x80u) {
      --length;
    }
    if (length > 0 && ((unsigned char)source[length - 1] & 0x80u) != 0u) {
      unsigned char lead = (unsigned char)source[length - 1];
      int need = (lead >= 0xF0u)   ? 4
                 : (lead >= 0xE0u) ? 3
                 : (lead >= 0xC0u) ? 2
                                   : 1;
      if (need > 1) {
        --length;
      }
    }
  }
  memcpy(destination, source, length);
  destination[length] = '\0';
}

/* 判断文本中是否至少包含一个中日韩统一表意文字（U+4E00–U+9FFF）。
 *
 * 定位源的返回语言不受控：腾讯位置服务返回“宁波市”，而 ip.sb / ipinfo.io
 * 返回 “Hangzhou”。屏幕只留一行城市名，混入英文会破坏中文排版，因此这里
 * 用码点判断而不是简单的字节前缀猜测；遇到非法 UTF-8 直接返回 false，
 * 让调用方走“本地”兜底，避免把乱码显示出去。
 *
 * @param text 以 NUL 结尾的 UTF-8 文本，可为 NULL。
 * @return 含至少一个汉字返回 true，否则返回 false。
 */
bool weather_service_text_is_chinese(const char* text) {
  if (text == NULL) {
    return false;
  }

  const unsigned char* cursor = (const unsigned char*)text;
  while (*cursor != 0u) {
    unsigned int code = 0u;
    int extra = 0;

    if (*cursor < 0x80u) {
      ++cursor;
      continue;
    }
    if ((*cursor & 0xE0u) == 0xC0u) {
      code = (unsigned int)(*cursor & 0x1Fu);
      extra = 1;
    } else if ((*cursor & 0xF0u) == 0xE0u) {
      code = (unsigned int)(*cursor & 0x0Fu);
      extra = 2;
    } else if ((*cursor & 0xF8u) == 0xF0u) {
      code = (unsigned int)(*cursor & 0x07u);
      extra = 3;
    } else {
      return false;
    }

    ++cursor;
    for (int i = 0; i < extra; ++i) {
      if ((*cursor & 0xC0u) != 0x80u) {
        return false;
      }
      code = (code << 6) | (unsigned int)(*cursor & 0x3Fu);
      ++cursor;
    }
    if (code >= 0x4E00u && code <= 0x9FFFu) {
      return true;
    }
  }
  return false;
}

/* 离线城市表魔数，与 tools/gen_city_table.py 的写出格式一一对应。 */
#define kCityTableMagic0 'C'
#define kCityTableMagic1 'T'
#define kCityTableMagic2 'Y'
#define kCityTableMagic3 '1'
/* 记录头长度：lat/lon 各 4 字节 + 名称长度 1 字节。 */
#define kCityRecordHeaderBytes 9u
/* 最近城市的最大加权距离平方（单位：度²）。1.5° 约 165 公里，足以覆盖
 * 地级市间距；超出说明坐标落在海上或境外，此时宁可显示“本地”，也不要
 * 硬套一个几百公里外的城市。 */
#define kCityMaxDistanceSq (1.5 * 1.5)
/* 表内名称上限，与生成脚本的 MAX_NAME_BYTES 一致。 */
#define kCityNameMaxBytes 63u

/* 读小端 int32；不用强制类型转换访问，避免未对齐地址在 Cortex-M0+ 上
 * 触发 HardFault。 */
static int32_t weather_read_le_i32(const uint8_t* bytes) {
  uint32_t value = (uint32_t)bytes[0] | ((uint32_t)bytes[1] << 8) |
                   ((uint32_t)bytes[2] << 16) | ((uint32_t)bytes[3] << 24);
  return (int32_t)value;
}

/* 在离线城市表里找距离 (lat, lon) 最近的城市简称。
 *
 * 表的生成与格式见 tools/gen_city_table.py：magic "CTY1" + uint16 条数 +
 * 定长记录。查找用加权平方距离（经度按 cos(纬度) 收缩），只做比较不做开方，
 * 353 条记录在 RP2040 上约几毫秒，每 30 分钟才执行一次。
 *
 * @param table     表起始地址，可为 NULL。
 * @param size      表字节数。
 * @param lat       目标纬度，必须在 [-90, 90]。
 * @param lon       目标经度，必须在 [-180, 180]。
 * @param out_city  输出缓冲区；失败时写空串。
 * @param city_size 输出缓冲区容量。
 * @return 命中（且距离在阈值内）返回 true。
 */
bool weather_service_lookup_city(const uint8_t* table, size_t size, double lat,
                                 double lon, char* out_city, size_t city_size) {
  if (table == NULL || out_city == NULL || city_size == 0u) {
    return false;
  }
  out_city[0] = '\0';
  if (!(lat >= -90.0 && lat <= 90.0) || !(lon >= -180.0 && lon <= 180.0)) {
    return false;
  }
  if (size < 6u || table[0] != (uint8_t)kCityTableMagic0 ||
      table[1] != (uint8_t)kCityTableMagic1 ||
      table[2] != (uint8_t)kCityTableMagic2 ||
      table[3] != (uint8_t)kCityTableMagic3) {
    return false;
  }

  const uint16_t count =
      (uint16_t)((uint16_t)table[4] | ((uint16_t)table[5] << 8));
  const double lon_scale = cos(lat * 3.14159265358979323846 / 180.0);
  const uint8_t* best_name = NULL;
  size_t best_length = 0;
  double best_distance = kCityMaxDistanceSq;
  size_t offset = 6u;

  for (uint16_t i = 0; i < count; ++i) {
    if (offset + kCityRecordHeaderBytes > size) {
      return false;
    }
    const int32_t lat_e4 = weather_read_le_i32(table + offset);
    const int32_t lon_e4 = weather_read_le_i32(table + offset + 4);
    const size_t name_length = table[offset + 8];
    offset += kCityRecordHeaderBytes;
    if (name_length == 0u || name_length > kCityNameMaxBytes ||
        offset + name_length > size) {
      return false;
    }

    const double delta_lat = lat - (double)lat_e4 / 10000.0;
    const double delta_lon = (lon - (double)lon_e4 / 10000.0) * lon_scale;
    const double distance = delta_lat * delta_lat + delta_lon * delta_lon;
    if (distance < best_distance) {
      best_distance = distance;
      best_name = table + offset;
      best_length = name_length;
    }
    offset += name_length;
  }

  if (best_name == NULL) {
    return false;
  }
  /* 表内名称不带 NUL，先落到定长缓冲再复用统一的 UTF-8 安全截断。 */
  char name[kCityNameMaxBytes + 1u];
  memcpy(name, best_name, best_length);
  name[best_length] = '\0';
  weather_copy_trimmed(out_city, city_size, name);
  return out_city[0] != '\0';
}

static bool weather_text_is_empty(const char* text) {
  while (*text != '\0') {
    if (*text != ' ' && *text != '\t' && *text != '\r' && *text != '\n') {
      return false;
    }
    ++text;
  }
  return true;
}

/* 温度字段既可能是数字（Open-Meteo），也可能是字符串，兼容两者。 */
static bool weather_temperature(const cJSON* item, double* out) {
  if (item == NULL) {
    return false;
  }
  if (cJSON_IsNumber(item)) {
    *out = item->valuedouble;
    return true;
  }
  if (!cJSON_IsString(item) || item->valuestring == NULL) {
    return false;
  }
  char* end = NULL;
  double value = strtod(item->valuestring, &end);
  if (end == item->valuestring) {
    return false;
  }
  while (*end == ' ' || *end == '\t') {
    ++end;
  }
  if (*end != '\0') {
    return false;
  }
  *out = value;
  return true;
}

/** WMO 天气码 -> 中文词条，与 companion/weather.py 的 WMO_WEATHER_MAP 一致。
 * 词条均为固件字库可渲染的字符，避免屏幕出现问号。 */
static const char* weather_wmo_text(int code) {
  switch (code) {
    case 0:
      return "晴";
    case 1:
      return "晴间多云";
    case 2:
      return "多云";
    case 3:
      return "阴";
    case 45:
    case 48:
      return "雾";
    case 51:
    case 53:
    case 55:
    case 77:
      return "毛毛雨";
    case 56:
    case 57:
    case 66:
    case 67:
      return "冻雨";
    case 61:
      return "小雨";
    case 63:
      return "中雨";
    case 65:
      return "大雨";
    case 71:
      return "小雪";
    case 73:
      return "中雪";
    case 75:
      return "大雪";
    case 80:
    case 81:
      return "阵雨";
    case 82:
      return "强阵雨";
    case 85:
    case 86:
      return "阵雪";
    case 95:
      return "雷阵雨";
    case 96:
    case 99:
      return "雷阵雨伴有冰雹";
    default:
      return "未知";
  }
}

bool weather_service_parse_json(const char* json, WeatherData* out) {
  if (json == NULL || out == NULL) {
    return false;
  }

  /* 要求整个字符串都是合法 JSON，拒绝尾部垃圾字节。 */
  cJSON* root = cJSON_ParseWithOpts(json, NULL, 1);
  if (root == NULL) {
    return false;
  }

  bool ok = false;
  const cJSON* current = cJSON_GetObjectItemCaseSensitive(root, "current");
  if (cJSON_IsObject(current)) {
    double temperature = 0.0;
    const cJSON* code =
        cJSON_GetObjectItemCaseSensitive(current, "weather_code");
    if (weather_temperature(
            cJSON_GetObjectItemCaseSensitive(current, "temperature_2m"),
            &temperature) &&
        temperature >= -80.0 && temperature <= 70.0 && cJSON_IsNumber(code)) {
      int wmo = (int)code->valuedouble;
      /* 城市名由 IP 定位阶段写入 out.city，这里只填天气字段，整体赋值会
       * 把调用方预设的城市名清掉。 */
      weather_copy_trimmed(out->weather, sizeof(out->weather),
                           weather_wmo_text(wmo));
      out->temperature = (int)temperature;
      out->is_stale = false;
      out->valid = true;
      ok = true;
    }
  }

  cJSON_Delete(root);
  return ok;
}

/* 解析 "纬度,经度" 文本；ipinfo.io 把坐标放在 loc 字段里。 */
static bool weather_parse_lat_lon_text(const char* text, double* out_lat,
                                       double* out_lon) {
  if (text == NULL) {
    return false;
  }
  char* end = NULL;
  const double latitude = strtod(text, &end);
  if (end == text || *end != ',') {
    return false;
  }
  const char* lon_text = end + 1;
  const double longitude = strtod(lon_text, &end);
  if (end == lon_text || *end != '\0') {
    return false;
  }
  if (latitude < -90.0 || latitude > 90.0 || longitude < -180.0 ||
      longitude > 180.0) {
    return false;
  }
  *out_lat = latitude;
  *out_lon = longitude;
  return true;
}

bool weather_service_parse_geo_json(const char* json, double* out_lat,
                                    double* out_lon, char* out_city,
                                    size_t city_size) {
  if (json == NULL || out_lat == NULL || out_lon == NULL || out_city == NULL ||
      city_size == 0u) {
    return false;
  }
  out_city[0] = '\0';

  cJSON* root = cJSON_ParseWithOpts(json, NULL, 1);
  if (root == NULL) {
    return false;
  }

  bool ok = false;
  const cJSON* success = cJSON_GetObjectItemCaseSensitive(root, "success");
  /* ipwho.is 用 success 标记请求结果；ipinfo.io 没有这个字段，不能因为
   * 缺字段就判失败。只有 success 明确为 false 时才拒绝。 */
  const bool success_ok = !cJSON_IsBool(success) || cJSON_IsTrue(success);

  double latitude = 0.0;
  double longitude = 0.0;
  bool has_position = false;

  /* ipwho.is 直接给 latitude/longitude；ipinfo.io 给 "lat,lon" 的 loc。 */
  const cJSON* lat = cJSON_GetObjectItemCaseSensitive(root, "latitude");
  const cJSON* lon = cJSON_GetObjectItemCaseSensitive(root, "longitude");
  if (cJSON_IsNumber(lat) && cJSON_IsNumber(lon)) {
    latitude = lat->valuedouble;
    longitude = lon->valuedouble;
    has_position = latitude >= -90.0 && latitude <= 90.0 &&
                   longitude >= -180.0 && longitude <= 180.0;
  } else {
    const cJSON* loc = cJSON_GetObjectItemCaseSensitive(root, "loc");
    if (cJSON_IsString(loc) && loc->valuestring != NULL) {
      has_position =
          weather_parse_lat_lon_text(loc->valuestring, &latitude, &longitude);
    }
  }

  if (success_ok && has_position) {
    *out_lat = latitude;
    *out_lon = longitude;
    const cJSON* city = cJSON_GetObjectItemCaseSensitive(root, "city");
    if (cJSON_IsString(city) && city->valuestring != NULL) {
      weather_copy_trimmed(out_city, city_size, city->valuestring);
    }
    ok = true;
  }

  cJSON_Delete(root);
  return ok;
}

/* 解析腾讯位置服务 IP 定位 JSON（纯函数，便于测试）。
 *
 * 腾讯返回 result.location.lat/lng 与 result.ad_info.city（中文）。
 * status 必须为 0；坐标越界或字段缺失一律失败。
 * 成功时写入经纬度与城市名，失败不修改输出。 */
bool weather_service_parse_tencent_geo_json(const char* json, double* out_lat,
                                            double* out_lon, char* out_city,
                                            size_t city_size, int* out_status) {
  if (json == NULL || out_lat == NULL || out_lon == NULL || out_city == NULL ||
      city_size == 0u) {
    return false;
  }
  out_city[0] = '\0';
  if (out_status != NULL) {
    *out_status = 0;
  }

  cJSON* root = cJSON_ParseWithOpts(json, NULL, 1);
  if (root == NULL) {
    return false;
  }

  bool ok = false;
  const cJSON* status = cJSON_GetObjectItemCaseSensitive(root, "status");
  const cJSON* result = cJSON_GetObjectItemCaseSensitive(root, "result");
  if (out_status != NULL && cJSON_IsNumber(status)) {
    *out_status = status->valueint;
  }
  if (cJSON_IsNumber(status) && status->valueint == 0 &&
      cJSON_IsObject(result)) {
    const cJSON* location =
        cJSON_GetObjectItemCaseSensitive(result, "location");
    const cJSON* lat = cJSON_GetObjectItemCaseSensitive(location, "lat");
    const cJSON* lng = cJSON_GetObjectItemCaseSensitive(location, "lng");
    if (cJSON_IsNumber(lat) && cJSON_IsNumber(lng) &&
        lat->valuedouble >= -90.0 && lat->valuedouble <= 90.0 &&
        lng->valuedouble >= -180.0 && lng->valuedouble <= 180.0) {
      *out_lat = lat->valuedouble;
      *out_lon = lng->valuedouble;
      const cJSON* ad_info =
          cJSON_GetObjectItemCaseSensitive(result, "ad_info");
      /* 城市名按“市 -> 区 -> 省”降级取值：少数 IP 只能定位到省级，
       * 或直辖市只回 province；三级都缺时留空，由调用方决定兜底文案。 */
      static const char* const kCityFields[] = {"city", "district", "province"};
      for (size_t i = 0; i < sizeof(kCityFields) / sizeof(kCityFields[0]);
           ++i) {
        const cJSON* item =
            cJSON_GetObjectItemCaseSensitive(ad_info, kCityFields[i]);
        if (cJSON_IsString(item) && item->valuestring != NULL &&
            item->valuestring[0] != '\0') {
          weather_copy_trimmed(out_city, city_size, item->valuestring);
          break;
        }
      }
      ok = true;
    }
  }

  cJSON_Delete(root);
  return ok;
}

/* ------------------------------------------------------------------ */
/* 设备端：raw TCP + mbedTLS                                         */
/* ------------------------------------------------------------------ */

#ifdef PICO_ON_DEVICE

#include "FreeRTOS.h"
#include "asset_store.h"
#include "firmware_checkin.h"
#include "firmware_secrets.h"
#include "lwip/dns.h"
#include "lwip/ip_addr.h"
#include "lwip/pbuf.h"
#include "lwip/tcp.h"
#include "lwip/tcpip.h"
#include "mbedtls/ctr_drbg.h"
#include "mbedtls/entropy.h"
#include "mbedtls/error.h"
#include "mbedtls/ssl.h"
#include "mbedtls/x509_crt.h"
#include "mbedtls_time_source.h"
#include "pico/cyw43_arch.h"
#include "semphr.h"
#include "task.h"
#include "wifi_manager.h"

/* 两步查询共用一个 mbedTLS 上下文，SNI 主机名随请求切换。 */
#define kForecastHost "api.open-meteo.com"

/* 未配置腾讯 Key 或腾讯定位失败时的免 Key 回退源。api.ip.sb 的 /geoip
 * 直接返回 latitude/longitude 与 city；ipinfo.io 兜底。两者的根证书都在
 * weather_root_ca.pem 中。配置腾讯 Key 后优先走腾讯，城市名为中文。 */
typedef struct {
  const char* host;
  const char* path;
} WeatherGeoProvider;

static const WeatherGeoProvider kGeoProviders[] = {
    {"api.ip.sb", "/geoip"},
    {"ipinfo.io", "/json"},
};
static const char* s_request_host = kForecastHost;
#define kWeatherPort 443
#define kWeatherRefreshMs (30u * 60u * 1000u)
#define kWeatherPushTtlMs (90u * 60u * 1000u)
#define kWeatherPushTtlTicks \
  ((uint32_t)((uint64_t)kWeatherPushTtlMs * configTICK_RATE_HZ / 1000u))
#define kWeatherConnectTimeoutMs 10000u
/* IP 定位只是“锦上添花”：拿到坐标就用，拿不到就退回默认北京。定位源在
 * 部分网络下可能被黑洞，若沿用 10 秒连接超时，每次开机都要白等 10 秒，
 * 还会挤占监督任务的 30 秒窗口，因此单独给一个更短的超时。 */
#define kWeatherGeoConnectTimeoutMs 6000u
/* TLS 读等待：Wi-Fi 链路存在几十毫秒的 RTT 抖动，5 秒在握手阶段偶发超时
 * （实测腾讯定位与 Open-Meteo 同时报 “operation timed out”）。10 秒既能
 * 覆盖一次完整的证书链验签与重传，又不会让失败路径拖过监督窗口。 */
#define kWeatherTlsWaitMs 10000u
/* DNS 等待单独给 5 秒：与 TLS 读超时共用 10 秒会让「解析失败 + 连接超时 +
 * 握手超时」累计到 26 秒，逼近监督任务的 30 秒窗口。 */
#define kWeatherDnsWaitMs 5000u
#define kWeatherRequestBytes 512u
#define kWeatherResponseBytes 7168u
#define kWeatherRingBytes 8192u
#define kWeatherTaskStackWords 4096u

typedef struct {
  struct tcp_pcb* pcb;
  SemaphoreHandle_t connected_sem;
  SemaphoreHandle_t rx_sem;
  volatile bool connected;
  volatile bool closed;
  volatile bool error;
  /** 最近一次连接失败的 err_t；由 tcpip 线程写入、天气任务读取。
   *  tcpip 线程里不能调用 printf（stdio 互斥量不可用），所以只记值。 */
  volatile int last_error;
  uint32_t rx_head;
  uint32_t rx_tail;
  uint8_t rx_ring[kWeatherRingBytes];
} WeatherTlsConn;

static WeatherTlsConn s_conn;
static SemaphoreHandle_t s_dns_sem = NULL;
static volatile bool s_dns_done = false;
static ip_addr_t s_dns_address;

static mbedtls_ssl_context s_ssl;
static mbedtls_ssl_config s_conf;
static mbedtls_x509_crt s_ca;
static mbedtls_entropy_context s_entropy;
static mbedtls_ctr_drbg_context s_drbg;
static bool s_tls_ready = false;
/* 是否已经走过一次 TLS 初始化，用于决定重试前要不要先释放。 */
static bool s_tls_attempted = false;
static bool s_started = false;

/* 自主拉取的失败阶段码。设备封在外壳里，串口日志是唯一现场证据，把
 * “卡在哪一步”压缩成 6 个 ASCII 词，就能通过 USB `{"prv":"info"}` 直接读回，
 * 不必拆机接调试器。geo 表示天气本身成功、但 IP 定位失败（仍在用默认坐标）。 */
typedef enum {
  kWeatherErrorNone = 0,
  kWeatherErrorInit,
  kWeatherErrorDns,
  kWeatherErrorTcp,
  kWeatherErrorTls,
  kWeatherErrorHttp,
  kWeatherErrorJson,
  kWeatherErrorGeo,
} WeatherErrorCode;

static volatile int s_error_code = kWeatherErrorNone;
/* 最近一次定位链路里 mbedTLS 返回的原始错误码。串口日志可能因 supervisor
 * 刷屏丢行，把它附到“定位失败”那一行，才能一次看清失败原因。 */
static volatile int s_last_tls_error = 0;
/* 置位后天气任务跳过退避等待，立刻重试一次；由 USB 诊断指令触发。 */
static volatile bool s_refresh_requested = false;

/** @brief 把失败阶段码翻译成 USB info 里使用的固定短词。 */
static const char* weather_error_name(int code) {
  switch (code) {
    case kWeatherErrorInit:
      return "init";
    case kWeatherErrorDns:
      return "dns";
    case kWeatherErrorTcp:
      return "tcp";
    case kWeatherErrorTls:
      return "tls";
    case kWeatherErrorHttp:
      return "http";
    case kWeatherErrorJson:
      return "json";
    case kWeatherErrorGeo:
      return "geo";
    default:
      return "none";
  }
}

static char s_request[kWeatherRequestBytes];
static char s_response[kWeatherResponseBytes];
/* 互斥量保护 s_last_weather、s_has_last_weather、s_push_active、
 * s_last_push_tick 及伴随的 system_state_update_weather() 写入，避免
 * udp_listener_task 与 weather_task 交错覆盖天气状态。 */
static SemaphoreHandle_t s_weather_mutex = NULL;
static WeatherData s_last_weather;
static bool s_has_last_weather = false;
static bool s_push_active = false;
static uint32_t s_last_push_tick = 0u;
/* IP 定位结果：查询坐标与城市名。默认北京，定位成功后由定位源覆盖。 */
static double s_latitude = 39.9042;
static double s_longitude = 116.4074;
static char s_dynamic_city[32] = "北京";
/* 当前城市名是否来自中文定位源。为 false 时说明还在用默认值或只拿到英文
 * 城市名，此时不能用英文覆盖屏幕，否则天气行会变成 “Hangzhou”。 */
static bool s_city_is_chinese = false;
static bool s_ip_loc_done = false;
/* 最近一次定位是否失败；天气拉取成功时 s_error_code 会被清成 none，
 * 这个独立标志让 USB info 仍能报出 geo。 */
static volatile bool s_geo_failed = false;
static bool s_last_wifi_ready = false;
/* 腾讯定位返回配额/权限类错误后置位：本次运行不再请求，避免每个刷新周期
 * 都白打一次已超限的接口。重启后自动清零，配额恢复即可重新启用。 */
static bool s_tencent_blocked = false;

static void weather_mutex_init(void) {
  if (s_weather_mutex == NULL) {
    s_weather_mutex = xSemaphoreCreateMutex();
  }
}

static void weather_lock(void) {
  weather_mutex_init();
  if (s_weather_mutex != NULL) {
    (void)xSemaphoreTake(s_weather_mutex, portMAX_DELAY);
  }
}

static void weather_unlock(void) {
  if (s_weather_mutex != NULL) {
    (void)xSemaphoreGive(s_weather_mutex);
  }
}

static void weather_log_error(const char* stage, int error) {
  char text[128];
  text[0] = '\0';
  if (error < 0) {
    mbedtls_strerror(error, text, sizeof(text));
  }
  if (text[0] == '\0') {
    snprintf(text, sizeof(text), "错误码 %d", error);
  }
  printf("天气%s失败：%s。\n", stage, text);
}

static bool weather_ring_write(WeatherTlsConn* conn, const uint8_t* data,
                               uint16_t length) {
  uint32_t used = conn->rx_head - conn->rx_tail;
  if (used + length > kWeatherRingBytes) {
    conn->error = true;
    return false;
  }
  for (uint16_t i = 0; i < length; ++i) {
    conn->rx_ring[(conn->rx_head + i) & (kWeatherRingBytes - 1)] = data[i];
  }
  conn->rx_head += length;
  return true;
}

static size_t weather_ring_read(WeatherTlsConn* conn, uint8_t* buffer,
                                size_t length) {
  uint32_t available = conn->rx_head - conn->rx_tail;
  if (available == 0) {
    return 0;
  }
  size_t count = available < length ? available : length;
  for (size_t i = 0; i < count; ++i) {
    buffer[i] = conn->rx_ring[(conn->rx_tail + i) & (kWeatherRingBytes - 1)];
  }
  conn->rx_tail += (uint32_t)count;
  return count;
}

static err_t weather_tcp_recv(void* argument, struct tcp_pcb* pcb,
                              struct pbuf* packet, err_t error) {
  WeatherTlsConn* conn = (WeatherTlsConn*)argument;
  if (error != ERR_OK) {
    if (packet != NULL) {
      pbuf_free(packet);
    }
    conn->error = true;
    xSemaphoreGive(conn->rx_sem);
    return ERR_OK;
  }
  if (packet == NULL) {
    conn->closed = true;
    xSemaphoreGive(conn->rx_sem);
    return ERR_OK;
  }

  bool overflow = false;
  for (const struct pbuf* part = packet; part != NULL; part = part->next) {
    if (!weather_ring_write(conn, (const uint8_t*)part->payload, part->len)) {
      /* 环形缓冲已满：标记错误让等待中的 TLS 读取立刻失败，避免
       * 半截 TLS 记录把握手或响应解析卡到超时。 */
      overflow = true;
      break;
    }
  }
  if (overflow) {
    conn->error = true;
  }
  tcp_recved(pcb, packet->tot_len);
  pbuf_free(packet);
  xSemaphoreGive(conn->rx_sem);
  return ERR_OK;
}

static void weather_tcp_error(void* argument, err_t error) {
  WeatherTlsConn* conn = (WeatherTlsConn*)argument;
  /* err_t 是区分“对端 RST”“无路由”“超时”的唯一证据。回调运行在 tcpip
   * 线程，这里只记录数值，由天气任务在失败路径上打印。 */
  conn->last_error = (int)error;
  conn->error = true;
  conn->closed = true;
  conn->pcb = NULL;
  xSemaphoreGive(conn->connected_sem);
  xSemaphoreGive(conn->rx_sem);
}

static err_t weather_tcp_connected(void* argument, struct tcp_pcb* pcb,
                                   err_t error) {
  WeatherTlsConn* conn = (WeatherTlsConn*)argument;
  if (error == ERR_OK) {
    conn->pcb = pcb;
    conn->connected = true;
  } else {
    conn->last_error = (int)error;
    conn->error = true;
  }
  xSemaphoreGive(conn->connected_sem);
  return ERR_OK;
}

static void weather_dns_found(const char* name, const ip_addr_t* address,
                              void* argument) {
  (void)name;
  (void)argument;
  if (address != NULL) {
    s_dns_address = *address;
    s_dns_done = true;
  }
  xSemaphoreGive(s_dns_sem);
}

static bool weather_resolve(void) {
  s_dns_done = false;
  xSemaphoreTake(s_dns_sem, 0);

  err_t error = ERR_OK;
  LOCK_TCPIP_CORE();
  error = dns_gethostbyname(s_request_host, &s_dns_address, weather_dns_found,
                            NULL);
  UNLOCK_TCPIP_CORE();

  if (error == ERR_OK) {
    printf("DNS %s -> %s（缓存）\n", s_request_host,
           ipaddr_ntoa(&s_dns_address));
    return true;
  }
  if (error != ERR_INPROGRESS) {
    s_error_code = kWeatherErrorDns;
    weather_log_error("域名解析", (int)error);
    return false;
  }
  if (xSemaphoreTake(s_dns_sem, pdMS_TO_TICKS(kWeatherDnsWaitMs)) != pdTRUE) {
    s_error_code = kWeatherErrorDns;
    weather_log_error("域名解析超时", -1);
    return false;
  }
  if (!s_dns_done) {
    s_error_code = kWeatherErrorDns;
    weather_log_error("域名解析", -1);
    return false;
  }
  /* 打印解析结果：TLS 阶段“TCP 已连上但服务器不回包”时，唯一能区分
   * DNS 劫持与链路阻断的证据就是这里解析到的地址。 */
  printf("DNS %s -> %s\n", s_request_host, ipaddr_ntoa(&s_dns_address));
  return true;
}

static void weather_tcp_close(void) {
  /* 读取 pcb、解绑所有回调、清空字段和关闭必须在同一把核心锁内完成，
   * 避免后续异步 RST/error 回调使用已失效的全局上下文。 */
  LOCK_TCPIP_CORE();
  struct tcp_pcb* pcb = s_conn.pcb;
  s_conn.pcb = NULL;
  if (pcb != NULL) {
    tcp_arg(pcb, NULL);
    tcp_err(pcb, NULL);
    tcp_recv(pcb, NULL);
    tcp_poll(pcb, NULL, 0);
    tcp_sent(pcb, NULL);
    if (tcp_close(pcb) != ERR_OK) {
      tcp_abort(pcb);
    }
  }
  UNLOCK_TCPIP_CORE();
}

static bool weather_tcp_open(uint32_t connect_timeout_ms) {
  if (!weather_resolve()) {
    return false;
  }

  s_conn.connected = false;
  s_conn.closed = false;
  s_conn.error = false;
  s_conn.last_error = 0;
  s_conn.rx_head = 0;
  s_conn.rx_tail = 0;
  xSemaphoreTake(s_conn.connected_sem, 0);
  xSemaphoreTake(s_conn.rx_sem, 0);

  struct tcp_pcb* pcb = NULL;
  const TickType_t connect_started = xTaskGetTickCount();
  LOCK_TCPIP_CORE();
  pcb = tcp_new_ip_type(IPADDR_TYPE_V4);
  if (pcb != NULL) {
    tcp_arg(pcb, &s_conn);
    tcp_err(pcb, weather_tcp_error);
    tcp_recv(pcb, weather_tcp_recv);
    s_conn.pcb = pcb;
    if (tcp_connect(pcb, &s_dns_address, kWeatherPort, weather_tcp_connected) !=
        ERR_OK) {
      s_conn.pcb = NULL;
      tcp_abort(pcb);
      pcb = NULL;
    }
  }
  UNLOCK_TCPIP_CORE();

  if (pcb == NULL) {
    s_error_code = kWeatherErrorTcp;
    weather_log_error("创建 TCP 连接", -1);
    return false;
  }

  if (xSemaphoreTake(s_conn.connected_sem, pdMS_TO_TICKS(connect_timeout_ms)) !=
          pdTRUE ||
      !s_conn.connected || s_conn.error) {
    s_error_code = kWeatherErrorTcp;
    weather_log_error("TCP 连接超时", -1);
    /* 打印目标地址与等待耗时：SYN 被丢弃会等到超时，收到 RST 则在
     * 一个 RTT 内就返回，两者对应完全不同的现场处置方式。 */
    printf(
        "TCP 连接失败：目标 %s:%d，等待 %u ms，err=%d"
        "（-14=RST -13=ABRT -11=CONN -4=RTE）\n",
        ipaddr_ntoa(&s_dns_address), (int)kWeatherPort,
        (unsigned)pdTICKS_TO_MS(xTaskGetTickCount() - connect_started),
        (int)s_conn.last_error);
    weather_tcp_close();
    return false;
  }
  return true;
}

static int weather_tls_send(void* context, const unsigned char* buffer,
                            size_t length) {
  WeatherTlsConn* conn = (WeatherTlsConn*)context;
  size_t sent = 0;
  TickType_t start = xTaskGetTickCount();

  while (sent < length) {
    u16_t space = 0;
    err_t error = ERR_OK;
    bool wrote = false;

    /* pcb 的读取与使用都在核心锁内，避免 tcpip 线程的 error 回调
     * 在两者之间释放 pcb，造成 use-after-free。 */
    LOCK_TCPIP_CORE();
    struct tcp_pcb* pcb = conn->pcb;
    if (conn->error || pcb == NULL) {
      UNLOCK_TCPIP_CORE();
      return conn->error ? MBEDTLS_ERR_SSL_INTERNAL_ERROR
                         : MBEDTLS_ERR_SSL_CONN_EOF;
    }
    space = tcp_sndbuf(pcb);
    if (space > 0) {
      size_t chunk = length - sent;
      if (chunk > space) {
        chunk = space;
      }
      error = tcp_write(pcb, buffer + sent, (u16_t)chunk, TCP_WRITE_FLAG_COPY);
      if (error == ERR_OK) {
        /* tcp_write 已把数据放进发送队列，无论 tcp_output 现在能否
         * 立刻发出，都不能重写这一段，否则会重复发送。 */
        sent += chunk;
        wrote = true;
        err_t output_error = tcp_output(pcb);
        if (output_error != ERR_OK && output_error != ERR_MEM) {
          error = output_error;
        }
      }
    }
    UNLOCK_TCPIP_CORE();

    if (error == ERR_MEM) {
      if ((xTaskGetTickCount() - start) > pdMS_TO_TICKS(10000)) {
        return MBEDTLS_ERR_SSL_TIMEOUT;
      }
      vTaskDelay(pdMS_TO_TICKS(10));
      continue;
    }
    if (error != ERR_OK) {
      return MBEDTLS_ERR_SSL_INTERNAL_ERROR;
    }
    if (!wrote) {
      if ((xTaskGetTickCount() - start) > pdMS_TO_TICKS(10000)) {
        return MBEDTLS_ERR_SSL_TIMEOUT;
      }
      vTaskDelay(pdMS_TO_TICKS(10));
    }
  }
  return (int)sent;
}

/* 握手诊断：记录 TLS 读取次数与等待超时次数，串口据此区分“等数据”
 * 与“证书验签计算慢”。仅在设备端使用。 */
static uint32_t s_tls_recv_calls = 0;
static uint32_t s_tls_recv_timeouts = 0;

static int weather_tls_recv(void* context, unsigned char* buffer, size_t length,
                            uint32_t timeout) {
  WeatherTlsConn* conn = (WeatherTlsConn*)context;
  TickType_t wait =
      timeout == 0 ? pdMS_TO_TICKS(kWeatherTlsWaitMs) : pdMS_TO_TICKS(timeout);
  ++s_tls_recv_calls;

  for (;;) {
    size_t count = weather_ring_read(conn, buffer, length);
    if (count > 0) {
      return (int)count;
    }
    if (conn->error) {
      return MBEDTLS_ERR_SSL_INTERNAL_ERROR;
    }
    if (conn->closed) {
      return 0;
    }
    if (xSemaphoreTake(conn->rx_sem, wait) != pdTRUE) {
      ++s_tls_recv_timeouts;
      return MBEDTLS_ERR_SSL_TIMEOUT;
    }
  }
}

static bool weather_tls_init(void) {
  if (s_tls_ready) {
    return true;
  }

  /* 上一次初始化可能半途失败，重试前必须先释放，否则会对同一组上下文
   * 重复 init 造成泄漏。首次进入时这些上下文还是 BSS 里的全零，不需要
   * （也不应该）释放。 */
  if (s_tls_attempted) {
    mbedtls_ssl_free(&s_ssl);
    mbedtls_ssl_config_free(&s_conf);
    mbedtls_x509_crt_free(&s_ca);
    mbedtls_ctr_drbg_free(&s_drbg);
    mbedtls_entropy_free(&s_entropy);
  }
  s_tls_attempted = true;
  s_tls_ready = false;

  mbedtls_ssl_init(&s_ssl);
  mbedtls_ssl_config_init(&s_conf);
  mbedtls_x509_crt_init(&s_ca);
  mbedtls_entropy_init(&s_entropy);
  mbedtls_ctr_drbg_init(&s_drbg);

  static const char kPersonalization[] = "pico-weather";
  int error = mbedtls_ctr_drbg_seed(&s_drbg, mbedtls_entropy_func, &s_entropy,
                                    (const unsigned char*)kPersonalization,
                                    sizeof(kPersonalization) - 1);
  if (error != 0) {
    weather_log_error("初始化随机数", error);
    return false;
  }

  const AssetBlob* ca = asset_store_weather_root_ca();
  if (ca == NULL || ca->data == NULL || ca->size == 0) {
    weather_log_error("读取天气根证书", -1);
    return false;
  }
  /* mbedtls_x509_crt_parse() 的返回值语义有两套：负数表示整包失败，正数
   * 表示“成功解析了一部分、另有 N 张证书失败”。证书包是我们自己随固件
   * 打包的可信数据，出现正数说明固件裁剪配置缺了某张证书用到的算法，
   * 属于必须修的配置缺陷。这里把它翻译成人能看懂的提示，而不是只打一
   * 个孤立的“错误码 1”。 */
  error = mbedtls_x509_crt_parse(&s_ca, ca->data, ca->size + 1);
  if (error > 0) {
    printf(
        "天气证书包中有 %d 张证书解析失败：请检查 mbedtls_project_config.h "
        "是否缺少对应算法（SHA-384 需单独打开 MBEDTLS_SHA384_C）。\n",
        error);
    return false;
  }
  if (error < 0) {
    weather_log_error("解析天气根证书", error);
    return false;
  }

  error = mbedtls_ssl_config_defaults(&s_conf, MBEDTLS_SSL_IS_CLIENT,
                                      MBEDTLS_SSL_TRANSPORT_STREAM,
                                      MBEDTLS_SSL_PRESET_DEFAULT);
  if (error != 0) {
    weather_log_error("初始化 TLS 配置", error);
    return false;
  }
  mbedtls_ssl_conf_authmode(&s_conf, MBEDTLS_SSL_VERIFY_REQUIRED);
  mbedtls_ssl_conf_ca_chain(&s_conf, &s_ca, NULL);
  /* ECDHE 只提供 P-256：P-384 点乘在 RP2040 上没有硬件加速，会把 TLS
   * 握手拖到几十秒。证书链里的 P-384 验签仍由配置中的曲线宏支持。 */
  static const mbedtls_ecp_group_id kEcdheCurves[] = {MBEDTLS_ECP_DP_SECP256R1,
                                                      MBEDTLS_ECP_DP_NONE};
  mbedtls_ssl_conf_curves(&s_conf, kEcdheCurves);
  mbedtls_ssl_conf_rng(&s_conf, mbedtls_ctr_drbg_random, &s_drbg);
  mbedtls_ssl_conf_read_timeout(&s_conf, kWeatherTlsWaitMs);

  error = mbedtls_ssl_setup(&s_ssl, &s_conf);
  if (error != 0) {
    weather_log_error("初始化 TLS 会话", error);
    return false;
  }
  error = mbedtls_ssl_set_hostname(&s_ssl, s_request_host);
  if (error != 0) {
    weather_log_error("设置 TLS 主机名", error);
    return false;
  }
  mbedtls_ssl_set_bio(&s_ssl, &s_conn, weather_tls_send, NULL,
                      weather_tls_recv);

  s_tls_ready = true;
  return true;
}

static bool weather_send_request(void) {
  int length = snprintf(s_request, sizeof(s_request),
                        "GET /v1/forecast?latitude=%.4f&longitude=%.4f"
                        "&current=temperature_2m,weather_code"
                        "&timezone=Asia%%2FShanghai HTTP/1.1\r\n"
                        "Host: " kForecastHost
                        "\r\n"
                        "User-Agent: Pico-W-Weather/1.0\r\n"
                        "Accept: application/json\r\n"
                        "Accept-Encoding: identity\r\n"
                        "Connection: close\r\n"
                        "\r\n",
                        s_latitude, s_longitude);
  if (length <= 0 || (size_t)length >= sizeof(s_request)) {
    weather_log_error("构造请求", -1);
    return false;
  }

  size_t sent = 0;
  while (sent < (size_t)length) {
    int count = mbedtls_ssl_write(
        &s_ssl, (const unsigned char*)s_request + sent, (size_t)length - sent);
    if (count <= 0) {
      weather_log_error("发送 HTTPS 请求", count);
      return false;
    }
    sent += (size_t)count;
  }
  return true;
}

static bool weather_read_response(size_t* out_length) {
  size_t total = 0;
  for (;;) {
    if (total + 1 >= sizeof(s_response)) {
      break;
    }
    int count = mbedtls_ssl_read(&s_ssl, (unsigned char*)s_response + total,
                                 sizeof(s_response) - 1 - total);
    if (count > 0) {
      total += (size_t)count;
      continue;
    }
    if (count == 0 || count == MBEDTLS_ERR_SSL_PEER_CLOSE_NOTIFY ||
        count == MBEDTLS_ERR_SSL_CONN_EOF) {
      break;
    }
    if (count == MBEDTLS_ERR_SSL_WANT_READ ||
        count == MBEDTLS_ERR_SSL_WANT_WRITE) {
      continue;
    }
    if (count == MBEDTLS_ERR_SSL_TIMEOUT && total > 0) {
      /* 服务器可能不立即关闭连接；已经收到的数据先交给 HTTP 解析器，
       * 由 Content-Length/chunked 校验完整性，避免白等 5 秒。 */
      break;
    }
    weather_log_error("读取 HTTPS 响应", count);
    return false;
  }
  s_response[total] = '\0';
  *out_length = total;
  return true;
}

/* 构造并发送一次 IP 定位 GET；host 与 path 由调用方给出。 */
static bool weather_send_geo_request(const char* host, const char* path) {
  int length = snprintf(s_request, sizeof(s_request),
                        "GET %s HTTP/1.1\r\n"
                        "Host: %s\r\n"
                        "User-Agent: Pico-W-Weather/1.0\r\n"
                        "Accept: application/json\r\n"
                        "Accept-Encoding: identity\r\n"
                        "Connection: close\r\n"
                        "\r\n",
                        path, host);
  if (length <= 0 || (size_t)length >= sizeof(s_request)) {
    weather_log_error("构造IP定位请求", -1);
    return false;
  }

  size_t sent = 0;
  while (sent < (size_t)length) {
    int count = mbedtls_ssl_write(
        &s_ssl, (const unsigned char*)s_request + sent, (size_t)length - sent);
    if (count <= 0) {
      weather_log_error("发送 IP 定位请求", count);
      return false;
    }
    sent += (size_t)count;
  }
  return true;
}

/* 与定位主机完成 TCP + TLS + HTTP，返回响应体指针（位于 s_response）。
 * 连接、握手、请求、读取的失败分支统一在这里关闭 TCP。 */
static char* weather_geo_fetch_body(const char* host, const char* path,
                                    size_t* out_length) {
  s_tls_recv_calls = 0;
  s_tls_recv_timeouts = 0;
  s_last_tls_error = 0;
  int error = mbedtls_ssl_session_reset(&s_ssl);
  if (error != 0) {
    s_error_code = kWeatherErrorTls;
    s_last_tls_error = error;
    weather_log_error("重置 IP 定位 TLS 会话", error);
    return NULL;
  }
  s_request_host = host;
  error = mbedtls_ssl_set_hostname(&s_ssl, s_request_host);
  if (error != 0) {
    s_error_code = kWeatherErrorTls;
    s_last_tls_error = error;
    weather_log_error("设置定位 TLS 主机名", error);
    return NULL;
  }
  mbedtls_ssl_set_bio(&s_ssl, &s_conn, weather_tls_send, NULL,
                      weather_tls_recv);

  if (!weather_tcp_open(kWeatherGeoConnectTimeoutMs)) {
    return NULL;
  }

  error = mbedtls_ssl_handshake(&s_ssl);
  if (error != 0) {
    s_error_code = kWeatherErrorTls;
    s_last_tls_error = error;
    weather_log_error("IP 定位 TLS 握手", error);
    printf("定位握手诊断：TLS 读取 %u 次，等待超时 %u 次。\n",
           (unsigned)s_tls_recv_calls, (unsigned)s_tls_recv_timeouts);
    weather_tcp_close();
    return NULL;
  }
  FIRMWARE_CHECK_IN(kSupervisorSlotWeather);

  if (!weather_send_geo_request(host, path)) {
    s_error_code = kWeatherErrorHttp;
    weather_tcp_close();
    return NULL;
  }

  size_t length = 0;
  if (!weather_read_response(&length)) {
    s_error_code = kWeatherErrorHttp;
    weather_tcp_close();
    return NULL;
  }
  weather_tcp_close();
  FIRMWARE_CHECK_IN(kSupervisorSlotWeather);

  size_t body_length = 0;
  char* body =
      (char*)weather_service_http_body(s_response, length, &body_length);
  if (body == NULL || body_length == 0) {
    /* 这是定位链路上唯一的静默失败点：TCP 与 TLS 都成功、但响应体取不到
     * 时，上层只会看到“定位失败”，无法判断是代理拦截还是服务器异常。 */
    s_error_code = kWeatherErrorHttp;
    weather_log_error("解析定位 HTTP 响应", -1);
    return NULL;
  }
  body[body_length] = '\0';
  if (out_length != NULL) {
    *out_length = body_length;
  }
  return body;
}

static bool weather_fetch_geo_provider(const WeatherGeoProvider* provider) {
  char* body = weather_geo_fetch_body(provider->host, provider->path, NULL);
  if (body == NULL) {
    return false;
  }

  char city[32] = {0};
  if (!weather_service_parse_geo_json(body, &s_latitude, &s_longitude, city,
                                      sizeof(city))) {
    return false;
  }
  /* 中文城市名才允许上屏：免 Key 源（ip.sb / ipinfo.io）返回 “Hangzhou”
   * 这类英文名，直接覆盖会让天气行变成英文。此时先用坐标查随固件打包的
   * 离线城市表——这是唯一不依赖外网、也不受定位 API 可达性影响的兜底。 */
  if (city[0] != '\0' && weather_service_text_is_chinese(city)) {
    snprintf(s_dynamic_city, sizeof(s_dynamic_city), "%s", city);
    s_city_is_chinese = true;
  } else {
    if (city[0] != '\0') {
      printf("定位源 %s 返回非中文城市名“%s”，改用离线城市表。\n",
             provider->host, city);
    }
    char matched[32] = {0};
    const AssetBlob* table = asset_store_city_table();
    if (table != NULL &&
        weather_service_lookup_city(table->data, table->size, s_latitude,
                                    s_longitude, matched, sizeof(matched))) {
      snprintf(s_dynamic_city, sizeof(s_dynamic_city), "%s", matched);
      s_city_is_chinese = true;
      printf("离线城市表匹配：%.4f, %.4f -> %s\n", s_latitude, s_longitude,
             matched);
    } else if (!s_city_is_chinese && strcmp(s_dynamic_city, "北京") == 0) {
      snprintf(s_dynamic_city, sizeof(s_dynamic_city), "本地");
    }
  }
  printf("IP 定位成功（%s）：%.4f, %.4f，城市 %s\n", provider->host, s_latitude,
         s_longitude, s_dynamic_city);
  return true;
}

/* 显示层只显示城市名：去掉“市 / 省”后缀（腾讯的省级兜底会给“浙江省”）。 */
static void weather_trim_city_suffix(char* city) {
  const size_t length = strlen(city);
  if (length < 3) {
    return;
  }
  if (strcmp(city + length - 3, "市") == 0 ||
      strcmp(city + length - 3, "省") == 0) {
    city[length - 3] = '\0';
  }
}

/* 腾讯位置服务 IP 定位：中文省市区 + 区县中心坐标。Key 为空时调用方跳过。 */
static bool weather_fetch_tencent_location(void) {
  char path[160];
  const int written = snprintf(path, sizeof(path), "/ws/location/v1/ip?key=%s",
                               kFirmwareTencentMapKey);
  if (written <= 0 || (size_t)written >= sizeof(path)) {
    weather_log_error("构造腾讯定位请求", -1);
    return false;
  }

  char* body = weather_geo_fetch_body("apis.map.qq.com", path, NULL);
  if (body == NULL) {
    return false;
  }

  char city[32] = {0};
  int status = 0;
  if (!weather_service_parse_tencent_geo_json(body, &s_latitude, &s_longitude,
                                              city, sizeof(city), &status)) {
    /* 解析失败说明 HTTP 与 TLS 都已成功，问题在响应内容本身（Key 被拒、
     * 配额超限或返回了错误页）。打印截断后的响应体，一次就能看清 status。 */
    s_error_code = kWeatherErrorJson;
    printf("腾讯定位响应解析失败（status=%d），响应体：%.200s\n", status, body);
    /* 121=日调用量超限，111=签名校验失败，311=Key 非法：这类错误重试
     * 没有意义，本次运行内不再请求腾讯，直接走离线城市表，避免继续消耗
     * 本就已耗尽的配额。 */
    if (status == 121 || status == 111 || status == 311) {
      s_tencent_blocked = true;
      printf("腾讯定位暂停（status=%d），本次运行改用离线城市表。\n", status);
    }
    return false;
  }
  if (city[0] != '\0') {
    weather_trim_city_suffix(city);
    snprintf(s_dynamic_city, sizeof(s_dynamic_city), "%s", city);
    s_city_is_chinese = true;
  } else if (strcmp(s_dynamic_city, "北京") == 0) {
    snprintf(s_dynamic_city, sizeof(s_dynamic_city), "本地");
  }
  printf("IP 定位成功（腾讯位置服务）：%.4f, %.4f，城市 %s\n", s_latitude,
         s_longitude, s_dynamic_city);
  return true;
}

/* 优先腾讯位置服务（配置 Key 时），失败再回退免 Key 源。 */
static bool weather_fetch_ip_location(void) {
  if (kFirmwareTencentMapKey[0] != '\0' && !s_tencent_blocked) {
    FIRMWARE_CHECK_IN(kSupervisorSlotWeather);
    if (weather_fetch_tencent_location()) {
      return true;
    }
    /* 带上失败阶段码：串口日志在 supervisor 刷屏时可能丢行，阶段码是
     * 唯一还能确认“卡在 DNS / TCP / TLS / HTTP 哪一步”的信息。 */
    printf("腾讯位置服务定位失败（阶段 %s，err=%d），回退免 Key 源。\n",
           weather_error_name(s_error_code), s_last_tls_error);
  }

  for (size_t i = 0; i < sizeof(kGeoProviders) / sizeof(kGeoProviders[0]);
       ++i) {
    FIRMWARE_CHECK_IN(kSupervisorSlotWeather);
    if (weather_fetch_geo_provider(&kGeoProviders[i])) {
      return true;
    }
    printf("IP 定位源 %s 失败。\n", kGeoProviders[i].host);
  }
  return false;
}

static void weather_mark_stale(void) {
  weather_lock();
  if (!s_push_active) {
    WeatherData stale;
    if (s_has_last_weather) {
      stale = s_last_weather;
      stale.valid = true;
    } else {
      memset(&stale, 0, sizeof(stale));
      stale.valid = false;
    }
    stale.is_stale = true;
    system_state_update_weather(&stale);
  }
  weather_unlock();
}

static int weather_fetch_once(void) {
  const TickType_t started = xTaskGetTickCount();
  s_tls_recv_calls = 0;
  s_tls_recv_timeouts = 0;
  int error = mbedtls_ssl_session_reset(&s_ssl);
  if (error != 0) {
    s_error_code = kWeatherErrorTls;
    weather_log_error("重置 TLS 会话", error);
    return -1;
  }
  s_request_host = kForecastHost;
  error = mbedtls_ssl_set_hostname(&s_ssl, s_request_host);
  if (error != 0) {
    s_error_code = kWeatherErrorTls;
    weather_log_error("设置天气 TLS 主机名", error);
    return -1;
  }
  mbedtls_ssl_set_bio(&s_ssl, &s_conn, weather_tls_send, NULL,
                      weather_tls_recv);

  if (!weather_tcp_open(kWeatherConnectTimeoutMs)) {
    return -1;
  }
  const TickType_t connected_at = xTaskGetTickCount();

  error = mbedtls_ssl_handshake(&s_ssl);
  if (error != 0) {
    s_error_code = kWeatherErrorTls;
    /* 证书链/主机名校验失败与普通握手失败分开打，串口才能定位。 */
    uint32_t verify_result = mbedtls_ssl_get_verify_result(&s_ssl);
    if (verify_result != 0 && verify_result != 0xFFFFFFFFu) {
      weather_log_error("证书校验", (int)verify_result);
    } else {
      weather_log_error("TLS 握手", error);
    }
    /* 读取次数与超时次数是区分“服务器不回包”和“验签计算慢”的唯一依据：
     * 超时次数接近读取次数说明一直在等数据（链路/中间设备问题）。 */
    printf("握手诊断：连接 %u ms，TLS 读取 %u 次，等待超时 %u 次。\n",
           (unsigned)pdTICKS_TO_MS(xTaskGetTickCount() - connected_at),
           (unsigned)s_tls_recv_calls, (unsigned)s_tls_recv_timeouts);
    weather_tcp_close();
    return -1;
  }
  FIRMWARE_CHECK_IN(kSupervisorSlotWeather);
  const TickType_t handshaked_at = xTaskGetTickCount();

  if (!weather_send_request()) {
    s_error_code = kWeatherErrorHttp;
    weather_tcp_close();
    return -1;
  }

  size_t response_length = 0;
  if (!weather_read_response(&response_length)) {
    s_error_code = kWeatherErrorHttp;
    weather_tcp_close();
    return -1;
  }
  const TickType_t responded_at = xTaskGetTickCount();
  weather_tcp_close();
  FIRMWARE_CHECK_IN(kSupervisorSlotWeather);
  if (response_length == 0) {
    s_error_code = kWeatherErrorHttp;
    weather_log_error("读取 HTTPS 响应", -1);
    return -1;
  }

  size_t body_length = 0;
  char* body = (char*)weather_service_http_body(s_response, response_length,
                                                &body_length);
  if (body == NULL || body_length == 0) {
    s_error_code = kWeatherErrorHttp;
    weather_log_error("解析 HTTP 响应", -1);
    weather_tcp_close();
    return -1;
  }
  body[body_length] = '\0';

  WeatherData weather;
  if (!weather_service_parse_json(body, &weather)) {
    s_error_code = kWeatherErrorJson;
    weather_log_error("解析天气 JSON", -1);
    weather_tcp_close();
    return -1;
  }

  /* 城市名来自 IP 定位阶段，Open-Meteo 响应本身不含城市字段。 */
  snprintf(weather.city, sizeof(weather.city), "%s", s_dynamic_city);
  s_error_code = kWeatherErrorNone;

  bool committed = false;
  weather_lock();
  if (!s_push_active) {
    s_last_weather = weather;
    s_has_last_weather = true;
    system_state_update_weather(&weather);
    committed = true;
  }
  weather_unlock();
  /* 三段耗时是现场判断“慢在 DNS/TCP、TLS 握手还是响应”的唯一依据。 */
  printf(
      "天气阶段耗时：连接 %u ms，握手 %u ms，请求+响应 %u ms；"
      "TLS 读取 %u 次，等待超时 %u 次。\n",
      (unsigned)pdTICKS_TO_MS(connected_at - started),
      (unsigned)pdTICKS_TO_MS(handshaked_at - connected_at),
      (unsigned)pdTICKS_TO_MS(responded_at - handshaked_at),
      (unsigned)s_tls_recv_calls, (unsigned)s_tls_recv_timeouts);
  if (committed) {
    printf("天气更新：%s %s %d℃。\n", weather.city, weather.weather,
           weather.temperature);
  } else {
    printf("收到主机推送天气，丢弃本次 Open-Meteo 覆盖。\n");
  }

  mbedtls_ssl_close_notify(&s_ssl);
  weather_tcp_close();
  return 0;
}

static void weather_commit_push(const WeatherData* data) {
  weather_lock();
  s_last_push_tick = (uint32_t)xTaskGetTickCount();
  s_push_active = true;
  s_last_weather = *data;
  s_has_last_weather = true;
  system_state_update_weather(data);
  weather_unlock();
}

bool weather_service_is_push_fresh(uint32_t now_ticks) {
  weather_lock();
  bool fresh = false;
  if (s_push_active) {
    const int32_t elapsed = (int32_t)(now_ticks - s_last_push_tick);
    /* 若调用方读取 tick 后发生抢占导致 now_ticks 略早于 s_last_push_tick，
     * 负差值仍视为刚收到推送、处于有效期内。 */
    if (elapsed <= 0 || (uint32_t)elapsed < kWeatherPushTtlTicks) {
      fresh = true;
    }
  }
  weather_unlock();
  return fresh;
}

void weather_service_check_push_stale(uint32_t now_ms) {
  (void)now_ms;
  weather_lock();
  if (s_push_active) {
    const uint32_t now_ticks = (uint32_t)xTaskGetTickCount();
    if ((uint32_t)(now_ticks - s_last_push_tick) >= kWeatherPushTtlTicks) {
      s_push_active = false;
      WeatherData stale;
      if (s_has_last_weather) {
        stale = s_last_weather;
        stale.valid = true;
      } else {
        memset(&stale, 0, sizeof(stale));
        stale.valid = false;
      }
      stale.is_stale = true;
      system_state_update_weather(&stale);
    }
  }
  weather_unlock();
}

static void weather_task(void* argument) {
  (void)argument;

  mbedtls_time_source_init();

  /* TLS 初始化失败在实机上意味着堆不够或证书表异常。这种情况多数是瞬时
   * 的（还有别的模块正在申请内存），所以退避重试，而不是永久关闭天气，
   * 更不能让任务直接消失——那会拖垮监督任务。等待期间照常签到。 */
  while (!weather_tls_init()) {
    /* 初始化阶段失败不会走到任何 fetch 分支，必须单独打码并带上剩余堆：
     * 证书解析、DRBG 与 ssl_setup 失败都表现为这里反复重试。 */
    s_error_code = kWeatherErrorInit;
    printf("天气 TLS 初始化失败，剩余堆 %u 字节。\n",
           (unsigned)xPortGetFreeHeapSize());
    if (!weather_service_is_push_fresh((uint32_t)xTaskGetTickCount())) {
      weather_mark_stale();
    }
    for (int i = 0; i < 12; ++i) {
      FIRMWARE_CHECK_IN(kSupervisorSlotWeather);
      weather_service_check_push_stale(
          (uint32_t)pdTICKS_TO_MS(xTaskGetTickCount()));
      vTaskDelay(pdMS_TO_TICKS(5000));
    }
    printf("天气模块初始化重试中。\n");
  }

  /* 失败退避上限 10 分钟。Open-Meteo 免费接口的偶发失败（证书链轮换、DNS
   * 抖动）通常几分钟内自愈；退到 30 分钟会让用户以为“永远同步不上”。 */
  static const uint32_t kRetryDelaysMs[] = {60000u, 300000u, 600000u, 600000u};
  TickType_t next_attempt = 0;
  uint32_t retry_index = 0;

  for (;;) {
    FIRMWARE_CHECK_IN(kSupervisorSlotWeather);
    weather_service_check_push_stale(
        (uint32_t)pdTICKS_TO_MS(xTaskGetTickCount()));
    /* 必须用 is_connected 而不是 is_network_ready：后者在 CYW43 初始化
     * 完成时就为真，此时 STA 还没关联上 AP，DNS/TCP 必然失败并把首次
     * 天气拉取推进 60 秒退避。 */
    bool net_ready = wifi_manager_is_connected();
    if (!net_ready || !mbedtls_time_source_is_valid()) {
      s_last_wifi_ready = false;
      vTaskDelay(pdMS_TO_TICKS(5000));
      continue;
    }

    TickType_t now = xTaskGetTickCount();

    /* 新的 Wi-Fi 连接建立：重新定位以支持漫游换网，但保留 LKG 有效天气。 */
    if (!s_last_wifi_ready) {
      s_last_wifi_ready = true;
      s_ip_loc_done = false;
      next_attempt = now;
    }

    /* 诊断指令要求立即重试：跳过退避，但保留已缓存的 LKG 天气。 */
    if (s_refresh_requested) {
      s_refresh_requested = false;
      next_attempt = now;
      retry_index = 0;
    }

    if (weather_service_is_push_fresh((uint32_t)now)) {
      vTaskDelay(pdMS_TO_TICKS(5000));
      continue;
    }

    if ((int32_t)(now - next_attempt) < 0) {
      vTaskDelay(pdMS_TO_TICKS(1000));
      continue;
    }

    /* 每次天气刷新都重试定位，直到成功。定位服务可能在上电时短暂不可用，
     * 原来“失败 3 次就永久放弃”会让设备整个运行期都显示默认北京。 */
    if (!s_ip_loc_done) {
      FIRMWARE_CHECK_IN(kSupervisorSlotWeather);
      s_geo_failed = !weather_fetch_ip_location();
      if (!s_geo_failed) {
        s_ip_loc_done = true;
      }
    }

    FIRMWARE_CHECK_IN(kSupervisorSlotWeather);
    int result = weather_fetch_once();
    TickType_t finished = xTaskGetTickCount();
    printf("天气刷新后剩余堆：%u 字节。\n", (unsigned)xPortGetFreeHeapSize());

    if (result == 0) {
      next_attempt = finished + pdMS_TO_TICKS(kWeatherRefreshMs);
      retry_index = 0;
    } else {
      weather_mark_stale();
      if (retry_index >= sizeof(kRetryDelaysMs) / sizeof(kRetryDelaysMs[0])) {
        retry_index = sizeof(kRetryDelaysMs) / sizeof(kRetryDelaysMs[0]) - 1;
      }
      next_attempt = finished + pdMS_TO_TICKS(kRetryDelaysMs[retry_index]);
      if (retry_index + 1 <
          sizeof(kRetryDelaysMs) / sizeof(kRetryDelaysMs[0])) {
        ++retry_index;
      }
    }
  }
}

bool weather_service_start(void) {
  if (s_started) {
    return true;
  }

  weather_mutex_init();
  s_dns_sem = xSemaphoreCreateBinary();
  s_conn.connected_sem = xSemaphoreCreateBinary();
  s_conn.rx_sem = xSemaphoreCreateBinary();
  if (s_weather_mutex == NULL || s_dns_sem == NULL ||
      s_conn.connected_sem == NULL || s_conn.rx_sem == NULL) {
    if (s_dns_sem != NULL) {
      vSemaphoreDelete(s_dns_sem);
    }
    if (s_conn.connected_sem != NULL) {
      vSemaphoreDelete(s_conn.connected_sem);
    }
    if (s_conn.rx_sem != NULL) {
      vSemaphoreDelete(s_conn.rx_sem);
    }
    s_dns_sem = NULL;
    s_conn.connected_sem = NULL;
    s_conn.rx_sem = NULL;
    printf("天气模块信号量创建失败。\n");
    return false;
  }

  TaskHandle_t task = NULL;
  BaseType_t created = xTaskCreate(weather_task, "weather_service",
                                   kWeatherTaskStackWords, NULL, 1, &task);
  if (created != pdPASS || task == NULL) {
    vSemaphoreDelete(s_dns_sem);
    vSemaphoreDelete(s_conn.connected_sem);
    vSemaphoreDelete(s_conn.rx_sem);
    s_dns_sem = NULL;
    s_conn.connected_sem = NULL;
    s_conn.rx_sem = NULL;
    printf("天气任务创建失败。\n");
    return false;
  }
#if (configNUMBER_OF_CORES > 1)
  vTaskCoreAffinitySet(task, 1u << 0);
#endif
  s_started = true;
  return true;
}

const char* weather_service_last_error(void) {
  /* 天气拉取成功会把 s_error_code 清成 none；此时若定位失败，仍要把
   * geo 报出来，否则现场只能看到“天气正常”，却不知道城市一直是默认值。 */
  if (s_error_code == kWeatherErrorNone && s_geo_failed) {
    return "geo";
  }
  return weather_error_name(s_error_code);
}

bool weather_service_request_refresh(void) {
  if (!s_started) {
    return false;
  }
  s_refresh_requested = true;
  return true;
}

#else /* PICO_ON_DEVICE */

static void weather_commit_push(const WeatherData* data) {
  system_state_update_weather(data);
}

bool weather_service_start(void) { return false; }

const char* weather_service_last_error(void) { return "none"; }

bool weather_service_request_refresh(void) { return false; }

bool weather_service_is_push_fresh(uint32_t now_ticks) {
  (void)now_ticks;
  return false;
}

void weather_service_check_push_stale(uint32_t now_ms) { (void)now_ms; }

#endif /* PICO_ON_DEVICE */

bool weather_service_feed_push(const char* city, const char* weather,
                               int temperature, uint32_t ts) {
  if (city == NULL || weather == NULL || ts == 0u ||
      weather_text_is_empty(city) || weather_text_is_empty(weather) ||
      temperature < -80 || temperature > 70) {
    return false;
  }

  WeatherData data;
  memset(&data, 0, sizeof(data));
  weather_copy_trimmed(data.city, sizeof(data.city), city);
  weather_copy_trimmed(data.weather, sizeof(data.weather), weather);
  if (data.city[0] == '\0' || data.weather[0] == '\0') {
    return false;
  }
  data.temperature = temperature;
  data.is_stale = false;
  data.valid = true;

  weather_commit_push(&data);
  return true;
}
