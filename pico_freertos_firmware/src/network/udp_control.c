/**
 * @file udp_control.c
 * @brief UDP 控制报文（theme / wx / probe）的严格校验解析器。
 */

#include "udp_control.h"

#include <string.h>

#include "cJSON.h"

/* 天气温度合法闭区间（摄氏度），与 weather_service 保持一致。 */
#define kWxTempMin -80.0
#define kWxTempMax 70.0

/* uint32_t 上界（double 精确表示）。 */
#define kUint32MaxD 4294967295.0

/* 判断 JSON 结束位置之后的剩余字节是否仅包含 RFC 8259 空白字符。 */
static bool tail_is_ws_only(const char* tail, const char* limit) {
  while (tail < limit) {
    const char c = *tail;
    if ((c != ' ') && (c != '\t') && (c != '\r') && (c != '\n')) {
      return false;
    }
    ++tail;
  }
  return true;
}

/* 读取严格正整数 uint32_t（1..UINT32_MAX），先做范围检查再强转。 */
static bool parse_uint32_positive(const cJSON* item, uint32_t* out_value) {
  double value;
  uint32_t casted;

  if (!cJSON_IsNumber(item)) {
    return false;
  }

  value = cJSON_GetNumberValue(item);
  if (!((value >= 1.0) && (value <= kUint32MaxD))) {
    return false;
  }

  casted = (uint32_t)value;
  if ((double)casted != value) {
    return false;
  }

  *out_value = casted;
  return true;
}

/* 读取主题枚举 ID（0..kThemeCount-1），拒绝小数、越界与非数字。 */
static bool parse_theme_id(const cJSON* item, UiThemeId* out_id) {
  double value;
  int id;

  if (!cJSON_IsNumber(item)) {
    return false;
  }

  value = cJSON_GetNumberValue(item);
  if (!((value >= 0.0) && (value <= (double)(kThemeCount - 1)))) {
    return false;
  }

  id = (int)value;
  if ((double)id != value) {
    return false;
  }

  *out_id = (UiThemeId)id;
  return true;
}

/* 读取温度并四舍五入为整数，要求落在 [kWxTempMin, kWxTempMax] 内。 */
static bool parse_temperature(const cJSON* item, int* out_temp) {
  double value;

  if (!cJSON_IsNumber(item)) {
    return false;
  }

  value = cJSON_GetNumberValue(item);
  if (!((value >= kWxTempMin) && (value <= kWxTempMax))) {
    return false;
  }

  if (value >= 0.0) {
    *out_temp = (int)(value + 0.5);
  } else {
    *out_temp = (int)(value - 0.5);
  }
  return true;
}

/* 校验非空 UTF-8 文本：字节数 1..kUdpControlTextMaxBytes，
 * 拒绝非法序列（过长编码、代理区、超 U+10FFFF、截断）与 ASCII 控制符。 */
static bool validate_utf8_text(const cJSON* item, char* out_buf,
                               size_t out_cap) {
  const unsigned char* bytes;
  size_t length;
  size_t i = 0U;

  if (!cJSON_IsString(item) || (item->valuestring == NULL)) {
    return false;
  }

  length = strlen(item->valuestring);
  if ((length == 0U) || (length > (size_t)kUdpControlTextMaxBytes) ||
      (length >= out_cap)) {
    return false;
  }

  bytes = (const unsigned char*)item->valuestring;
  while (i < length) {
    const unsigned char b0 = bytes[i];
    if (b0 < 0x80U) {
      if ((b0 < 0x20U) || (b0 == 0x7FU)) {
        return false;
      }
      i += 1U;
    } else if ((b0 >= 0xC2U) && (b0 <= 0xDFU)) {
      if ((i + 1U) >= length) {
        return false;
      }
      if ((bytes[i + 1U] & 0xC0U) != 0x80U) {
        return false;
      }
      i += 2U;
    } else if ((b0 >= 0xE0U) && (b0 <= 0xEFU)) {
      unsigned char b1;
      unsigned char b2;
      if ((i + 2U) >= length) {
        return false;
      }
      b1 = bytes[i + 1U];
      b2 = bytes[i + 2U];
      if (((b1 & 0xC0U) != 0x80U) || ((b2 & 0xC0U) != 0x80U)) {
        return false;
      }
      if ((b0 == 0xE0U) && (b1 < 0xA0U)) {
        return false;
      }
      if ((b0 == 0xEDU) && (b1 >= 0xA0U)) {
        return false;
      }
      i += 3U;
    } else if ((b0 >= 0xF0U) && (b0 <= 0xF4U)) {
      unsigned char b1;
      unsigned char b2;
      unsigned char b3;
      if ((i + 3U) >= length) {
        return false;
      }
      b1 = bytes[i + 1U];
      b2 = bytes[i + 2U];
      b3 = bytes[i + 3U];
      if (((b1 & 0xC0U) != 0x80U) || ((b2 & 0xC0U) != 0x80U) ||
          ((b3 & 0xC0U) != 0x80U)) {
        return false;
      }
      if ((b0 == 0xF0U) && (b1 < 0x90U)) {
        return false;
      }
      if ((b0 == 0xF4U) && (b1 > 0x8FU)) {
        return false;
      }
      i += 4U;
    } else {
      return false;
    }
  }

  memcpy(out_buf, item->valuestring, length);
  out_buf[length] = '\0';
  return true;
}

static bool parse_wx_payload(const cJSON* root, UdpControlWx* out_wx) {
  const cJSON* item_t = cJSON_GetObjectItemCaseSensitive(root, "t");
  const cJSON* item_wt = cJSON_GetObjectItemCaseSensitive(root, "wt");
  const cJSON* item_city = cJSON_GetObjectItemCaseSensitive(root, "city");
  const cJSON* item_ts = cJSON_GetObjectItemCaseSensitive(root, "ts");

  return parse_temperature(item_t, &out_wx->temperature) &&
         validate_utf8_text(item_wt, out_wx->weather,
                            sizeof(out_wx->weather)) &&
         validate_utf8_text(item_city, out_wx->city, sizeof(out_wx->city)) &&
         parse_uint32_positive(item_ts, &out_wx->ts);
}

bool udp_control_parse(const char* buffer, size_t length,
                       UdpControlAction* out_action) {
  cJSON* root = NULL;
  const cJSON* cmd = NULL;
  const char* parse_end = NULL;
  UdpControlAction action;
  bool ok = false;

  if ((buffer == NULL) || (out_action == NULL) || (length == 0U) ||
      (length > (size_t)kUdpControlMaxBytes)) {
    return false;
  }

  root = cJSON_ParseWithLengthOpts(buffer, length, &parse_end, 0);
  if ((root == NULL) || !cJSON_IsObject(root) || (parse_end == NULL) ||
      (parse_end < buffer) || (parse_end > (buffer + length)) ||
      !tail_is_ws_only(parse_end, buffer + length)) {
    cJSON_Delete(root);
    return false;
  }

  memset(&action, 0, sizeof(action));
  cmd = cJSON_GetObjectItemCaseSensitive(root, "c");
  if (cJSON_IsString(cmd) && (cmd->valuestring != NULL)) {
    if (strcmp(cmd->valuestring, "theme") == 0) {
      const cJSON* id_item = cJSON_GetObjectItemCaseSensitive(root, "id");
      if (parse_theme_id(id_item, &action.theme_id)) {
        action.type = kUdpCtlTheme;
        ok = true;
      }
    } else if (strcmp(cmd->valuestring, "wx") == 0) {
      if (parse_wx_payload(root, &action.wx)) {
        action.type = kUdpCtlWx;
        ok = true;
      }
    } else if (strcmp(cmd->valuestring, "probe") == 0) {
      action.type = kUdpCtlProbe;
      ok = true;
    }
  }

  if (ok) {
    *out_action = action;
  }
  cJSON_Delete(root);
  return ok;
}
