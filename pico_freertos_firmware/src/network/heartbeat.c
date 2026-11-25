/**
 * @file heartbeat.c
 * @brief 心跳目标源学习、周期节拍判定与 HBEAT JSON 序列化实现。
 */

#include "heartbeat.h"

#include <stdio.h>
#include <string.h>

/* 校验固件版本字符串是否为非空可打印 ASCII 且不含引号与反斜杠。 */
static bool is_valid_fw_version(const char* fw_version) {
  size_t i = 0u;

  if ((fw_version == NULL) || (fw_version[0] == '\0')) {
    return false;
  }

  for (i = 0u; fw_version[i] != '\0'; ++i) {
    const unsigned char ch = (unsigned char)fw_version[i];
    if ((ch < 0x20u) || (ch >= 0x7Fu) || (ch == '"') || (ch == '\\')) {
      return false;
    }
  }
  return true;
}

void heartbeat_init(HeartbeatState* state, uint32_t interval_ms) {
  if (state == NULL) {
    return;
  }

  memset(state, 0, sizeof(*state));
  state->interval_ms =
      (interval_ms > 0u) ? interval_ms : (uint32_t)kHeartbeatDefaultIntervalMs;
}

bool heartbeat_record_peer(HeartbeatState* state, uint32_t peer_ip,
                           uint16_t peer_port) {
  if ((state == NULL) || (peer_ip == 0u) || (peer_ip == 0xFFFFFFFFu) ||
      (peer_port == 0u)) {
    return false;
  }

  if (state->has_peer && (state->peer_ip == peer_ip) &&
      (state->peer_port == peer_port)) {
    return true;
  }

  state->peer_ip = peer_ip;
  state->peer_port = peer_port;
  state->has_peer = true;
  state->has_sent = false;
  return true;
}

bool heartbeat_has_peer(const HeartbeatState* state) {
  if (state == NULL) {
    return false;
  }
  return state->has_peer;
}

bool heartbeat_should_send(HeartbeatState* state, uint32_t now_tick,
                           bool force_probe, uint32_t* out_ip,
                           uint16_t* out_port) {
  bool due;

  if ((state == NULL) || (out_ip == NULL) || (out_port == NULL)) {
    return false;
  }
  if (!state->has_peer) {
    return false;
  }

  due = force_probe || !state->has_sent ||
        ((uint32_t)(now_tick - state->last_send_tick) >= state->interval_ms);
  if (!due) {
    return false;
  }

  state->last_send_tick = now_tick;
  state->has_sent = true;
  *out_ip = state->peer_ip;
  *out_port = state->peer_port;
  return true;
}

int heartbeat_format_json(const SystemSnapshot* snap, const char* fw_version,
                          int rssi, char* out_buf, size_t out_cap) {
  int mode;
  int written;

  if ((out_buf == NULL) || (out_cap == 0u)) {
    return -1;
  }
  if ((snap == NULL) || !is_valid_fw_version(fw_version)) {
    out_buf[0] = '\0';
    return -1;
  }

  if (snap->ui_mode == kUiModeProvision) {
    mode = 0;
  } else if (snap->wifi_connected) {
    mode = 1;
  } else {
    mode = 2;
  }

  written =
      snprintf(out_buf, out_cap,
               "{\"hb\":1,\"th\":%d,\"fw\":\"%s\",\"rssi\":%d,\"mode\":%d}",
               (int)snap->theme_id, fw_version, rssi, mode);
  if ((written < 0) || ((size_t)written >= out_cap)) {
    out_buf[0] = '\0';
    return -1;
  }
  return written;
}
