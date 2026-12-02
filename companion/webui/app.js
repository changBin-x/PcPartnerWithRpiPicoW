/**
 * 电脑桌面伴侣 · 正式前端脚本。
 *
 * 运行环境是 pywebview 承载的本地页面：所有业务调用都经
 * `window.pywebview.api`（Python 侧 `companion.app.WebUiBridge`）转发到
 * 守护进程的本地回环 IPC，页面本身不直接访问设备、串口或网络。
 *
 * 设计约束：
 *
 * 1. 外部字符串（设备名、Wi-Fi 名称、诊断详情等）进入 innerHTML 前必须
 *    经过 `escHtml`，纯文本优先使用 textContent；
 * 2. 所有 RPC 结果都按 `{ok: ...}` 结构判定，绝不在 `ok: false` 时假定
 *    成功；`ok` 兼容布尔值与 0/1 数字；
 * 3. 1 秒轮询由 `refreshing` 闸门防止慢请求堆积；
 * 4. 配网成功后最多轮询 15 秒设备心跳，等待 `mode === 1`（已连网），
 *    随后退出设备热点并回连原网络。
 */

"use strict";

/** 状态轮询间隔（毫秒）。 */
const REFRESH_INTERVAL_MS = 1000;
/** 配网成功后等待设备上线的最长秒数。 */
const PROVISION_POLL_SECONDS = 15;
/** 每个 sparkline 保留的最大样本数。 */
const MAX_HISTORY = 40;
/** 串口/天气/主题等固定文案使用的等宽字体。 */
const MONO = "Consolas, 'Courier New', monospace";

/**
 * NOVA 01 设备主题色板。
 *
 * 数值与固件 `ui_theme.c` 的 RGB565 原值一致，按位精确展开后用于 canvas
 * 预览；固件只保留这一套主题，编号固定为 0。
 */
const THEMES = [
  {
    name: "NOVA 01",
    en: "Nova",
    bg: 0x0000,
    fg: 0xffff,
    muted: 0x9517,
    dim: 0x42ad,
    line: 0x18e5,
    surface: 0x0862,
    surface_hi: 0x10c4,
    accent: 0x073f,
    accent2: 0xaabe,
    warn: 0x3c1e,
    error: 0xfaa6,
    grid: 0x18e5,
    sun: 0xfe62
  }
];

if (THEMES.length === 1) {
  // 契约：唯一主题与固件 ui_theme.c 一一对应。
} else {
  console.error("主题数量应为 1，实际为 " + THEMES.length);
}

/** 设备返回的配网错误码 → 用户可执行的中文提示。 */
const PROVISION_ERRORS = {
  bad_otp: "配对码错误，请核对屏幕上的 6 位数字",
  locked: "配对码错误次数过多，请长按设备按键重新进入配网模式",
  otp_locked: "配对码错误次数过多，请重新进入配网模式",
  bad_ssid: "Wi-Fi 名称无效",
  bad_psk: "Wi-Fi 密码无效（8–63 位）",
  busy: "设备正在切换 Wi-Fi，请稍后再试",
  timeout: "等待设备响应超时",
  device_error: "设备返回错误，请重试"
};

/** 设备工作模式编号 → 文案（与 DeviceStatus.mode 一致）。 */
const MODE_LABELS = {
  0: "配网中",
  1: "已连网",
  2: "断线重试"
};

/** 页面全局状态快照。 */
const state = {
  view: "dash",
  page: "dash",
  settings: null,
  device: null,
  metrics: {},
  weather: null,
  weatherError: null,
  cities: [],
  lastStateAt: 0,
  lastSent: null,
  settingsDirty: false,
  gridTheme: null,
  history: { rate: [], sent: [], rssi: [], temp: [] }
};

/** 四步向导的瞬时状态。 */
const wizard = {
  open: false,
  step: 1,
  mode: null,
  ports: [],
  port: "",
  nets: [],
  wifiSsid: "",
  wifiOk: false,
  cityOk: false,
  apSsid: "",
  previousSsid: "",
  theme: 0,
  autostart: true,
  probeOnline: false,
  busy: false,
  firstRunOffered: false
};

/** 防止 1 秒轮询在慢请求上堆积。 */
let refreshing = false;

/** USB 固件升级的瞬时状态（不参与全局状态快照）。 */
const firmware = {
  info: null,
  polling: false
};

/**
 * 按 ID 取元素。
 *
 * @param {string} id 元素 ID。
 * @returns {HTMLElement|null} 元素或 null。
 */
const $ = (id) => document.getElementById(id);

/**
 * 按选择器取元素数组。
 *
 * @param {string} selector CSS 选择器。
 * @returns {HTMLElement[]} 匹配元素数组。
 */
const $$ = (selector) => Array.from(document.querySelectorAll(selector));

/**
 * 判断 pywebview 桥是否已经注入。
 *
 * @returns {boolean} 页面是否运行在 pywebview 内且 API 可用。
 */
function hasApi() {
  if (window.pywebview && window.pywebview.api) {
    return true;
  }
  return false;
}

/**
 * 返回 pywebview 桥对象。
 *
 * 调用方必须先通过 `hasApi()` 判定；直接调用 `api().<方法>` 便于静态
 * 契约测试逐一核对桥接方法。
 *
 * @returns {object} pywebview API 对象。
 */
function api() {
  return window.pywebview.api;
}

/**
 * 统一判定后端结果是否成功。
 *
 * Python 的 `True` 经 JSON 变成布尔 true，兼容 0/1 数字可避免旧版本桥接
 * 差异；`undefined`/`null` 一律视为失败。
 *
 * @param {object|null|undefined} result 后端返回值。
 * @returns {boolean} `ok` 为真时返回 true。
 */
function resultOk(result) {
  return Number(result && result.ok) === 1;
}

/**
 * HTML 转义，所有拼进 innerHTML 的外部字符串都必须经过它。
 *
 * @param {*} value 任意值；null/undefined 转为空串。
 * @returns {string} 可安全放入 HTML 文本与双引号属性的字符串。
 */
function escHtml(value) {
  return String(value === null || value === undefined ? "" : value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/**
 * 从后端结果中提取一条可读错误。
 *
 * @param {object|null|undefined} result 后端返回值。
 * @returns {string} 错误文案。
 */
function errText(result) {
  if (!result) {
    return "后台没有响应";
  }
  if (result.error) {
    return String(result.error);
  }
  if (result.err) {
    return String(result.err);
  }
  const data = result.data;
  if (data && typeof data === "object" && data.message) {
    return String(data.message);
  }
  return "未知错误";
}

/**
 * 左侧补零到两位。
 *
 * @param {number} value 数字。
 * @returns {string} 两位字符串。
 */
function pad(value) {
  return String(value).padStart(2, "0");
}

/**
 * 格式化为 HH:MM:SS。
 *
 * @param {Date} date 时间对象。
 * @returns {string} 时间字符串。
 */
function clockText(date) {
  return pad(date.getHours()) + ":" + pad(date.getMinutes()) + ":" + pad(date.getSeconds());
}

/**
 * 格式化为 HH:MM。
 *
 * @param {Date} date 时间对象。
 * @returns {string} 时分字符串。
 */
function hmText(date) {
  return pad(date.getHours()) + ":" + pad(date.getMinutes());
}

/**
 * 格式化为 M月D日。
 *
 * @param {Date} date 时间对象。
 * @returns {string} 日期字符串。
 */
function dateText(date) {
  return date.getMonth() + 1 + "月" + date.getDate() + "日";
}

/**
 * 返回中文星期。
 *
 * @param {Date} date 时间对象。
 * @returns {string} 例如“周四”。
 */
function weekdayText(date) {
  return "周" + "日一二三四五六".charAt(date.getDay());
}

/**
 * 把主题编号收敛到合法范围。
 *
 * @param {*} value 候选编号。
 * @returns {number} 0（NOVA 01）或越界回退值 0。
 */
function clampTheme(value) {
  const index = Number(value);
  return Number.isInteger(index) && index >= 0 && index < THEMES.length ? index : 0;
}

/**
 * 返回主题显示名。
 *
 * @param {*} value 主题编号。
 * @returns {string} 中文主题名。
 */
function themeName(value) {
  return THEMES[clampTheme(value)].name;
}

/**
 * 把设备模式编号转换为文案。
 *
 * @param {*} mode 模式编号。
 * @returns {string} 中文模式名。
 */
function modeLabel(mode) {
  const key = Number(mode);
  return MODE_LABELS[key] || "--";
}

/**
 * 把 RGB565 数值展开为 CSS rgb() 颜色。
 *
 * @param {number} value RGB565 整数。
 * @returns {string} CSS 颜色。
 */
function rgb565(value) {
  const r = (value >> 11) & 31;
  const g = (value >> 5) & 63;
  const b = value & 31;
  return (
    "rgb(" +
    ((r << 3) | (r >> 2)) +
    "," +
    ((g << 2) | (g >> 4)) +
    "," +
    ((b << 3) | (b >> 2)) +
    ")"
  );
}

/**
 * 把 RGB565 数值展开为 #RRGGBB。
 *
 * @param {number} value RGB565 整数。
 * @returns {string} 十六进制颜色。
 */
function hex565(value) {
  const r = (value >> 11) & 31;
  const g = (value >> 5) & 63;
  const b = value & 31;
  const part = (v) => v.toString(16).padStart(2, "0").toUpperCase();
  return "#" + part((r << 3) | (r >> 2)) + part((g << 2) | (g >> 4)) + part((b << 3) | (b >> 2));
}

/**
 * 返回主题对应的 canvas 调色板。
 *
 * @param {object} theme 主题定义。
 * @returns {object} 各语义色的 CSS 字符串。
 */
function palette(theme) {
  return {
    bg: rgb565(theme.bg),
    fg: rgb565(theme.fg),
    muted: rgb565(theme.muted),
    dim: rgb565(theme.dim),
    line: rgb565(theme.line),
    surface: rgb565(theme.surface),
    surfaceHi: rgb565(theme.surface_hi),
    accent: rgb565(theme.accent),
    accent2: rgb565(theme.accent2),
    warn: rgb565(theme.warn),
    error: rgb565(theme.error),
    grid: rgb565(theme.grid),
    sun: rgb565(theme.sun || 0xfe62)
  };
}

/**
 * 弹出轻提示；消息只写入 textContent，避免二次注入。
 *
 * @param {string} message 提示文案。
 * @param {string} [type] 类型：info / ok / warn / err。
 * @param {number} [ms] 显示毫秒数。
 */
function toast(message, type, ms) {
  const host = $("toasts");
  if (!host) {
    return;
  }
  const element = document.createElement("div");
  element.className = "toast " + (type === "ok" || type === "warn" || type === "err" ? type : "info");
  element.textContent = String(message);
  host.appendChild(element);
  const duration = typeof ms === "number" ? ms : 3200;
  setTimeout(() => {
    element.classList.add("out");
    setTimeout(() => element.remove(), 280);
  }, duration);
}

/**
 * 返回最近一次失败/成功状态的可读文本。
 *
 * @returns {string} 状态描述。
 */
function weatherText() {
  const weather = state.weather;
  if (!weather) {
    return state.weatherError ? "抓取失败：" + String(state.weatherError) : "天气待更新";
  }
  const temp = Number(weather.temperature);
  const tempText = Number.isFinite(temp) ? Math.round(temp) + "℃" : "";
  return [weather.city, weather.weather, tempText].filter(Boolean).join(" ");
}

/**
 * 返回设备连接描述。
 *
 * @returns {string} 连接状态文本。
 */
function linkText() {
  const device = state.device || {};
  if (!device.online) {
    return "设备离线";
  }
  const rssi = Number(device.rssi);
  if (Number.isFinite(rssi) && rssi < 0) {
    return "在线 · " + rssi + " dBm";
  }
  return "在线";
}

/**
 * 把 RSSI 映射为 0..4 格信号强度。
 *
 * @param {*} rssi 信号强度 dBm。
 * @returns {number} 0..4。
 */
function signalLevel(rssi) {
  const value = Number(rssi);
  if (!Number.isFinite(value) || value >= 0) {
    return 0;
  }
  if (value >= -55) {
    return 4;
  }
  if (value >= -65) {
    return 3;
  }
  if (value >= -75) {
    return 2;
  }
  if (value >= -85) {
    return 1;
  }
  return 0;
}

/**
 * 把 RSSI 映射为 0..100 的环形表百分比。
 *
 * @param {*} rssi 信号强度 dBm。
 * @returns {number} 0..100。
 */
function signalPercent(rssi) {
  const value = Number(rssi);
  if (!Number.isFinite(value) || value >= 0) {
    return 0;
  }
  const ratio = ((value + 90) / 60) * 100;
  return Math.max(0, Math.min(100, Math.round(ratio)));
}

/**
 * 记录 sparkline 历史。
 *
 * @param {string} key history 中的键名。
 * @param {number} value 新样本。
 */
function pushHistory(key, value) {
  const list = state.history[key];
  if (!list || !Number.isFinite(Number(value))) {
    return;
  }
  list.push(Number(value));
  while (list.length > MAX_HISTORY) {
    list.shift();
  }
}

/**
 * 从新状态中提取 sparkline 样本。
 */
function trackHistory() {
  const metrics = state.metrics || {};
  const sent = Number(metrics.sent);
  if (Number.isFinite(sent)) {
    const rate = state.lastSent === null ? 0 : Math.max(0, sent - state.lastSent);
    pushHistory("rate", rate);
    pushHistory("sent", sent);
    state.lastSent = sent;
  }
  const device = state.device || {};
  const rssi = Number(device.rssi);
  if (device.online && Number.isFinite(rssi) && rssi < 0) {
    pushHistory("rssi", rssi);
  }
  const weather = state.weather;
  if (weather) {
    const temp = Number(weather.temperature);
    if (Number.isFinite(temp)) {
      pushHistory("temp", temp);
    }
  }
}

/**
 * 把后端状态应用到页面。
 *
 * @param {object} payload `get_state` 返回值。
 */
function applyState(payload) {
  if (!payload || typeof payload !== "object") {
    return;
  }
  if (payload.settings && typeof payload.settings === "object") {
    state.settings = payload.settings;
  }
  if (payload.device && typeof payload.device === "object") {
    state.device = payload.device;
  } else {
    state.device = null;
  }
  if (payload.metrics && typeof payload.metrics === "object") {
    state.metrics = payload.metrics;
  } else {
    state.metrics = {};
  }
  state.weather = payload.weather && typeof payload.weather === "object" ? payload.weather : null;
  state.weatherError = typeof payload.weather_error === "string" ? payload.weather_error : null;
  state.lastStateAt = Date.now();
  trackHistory();
  renderState();
  maybeOfferWizard();
}

/**
 * 标记后台桥不可用，保留页面已有数据。
 *
 * @param {string} message 状态提示。
 */
function setBridgeOffline(message) {
  const badge = $("devBadge");
  if (badge) {
    badge.className = "devbadge off";
    badge.textContent = "● 后台未连接";
  }
  const lamp = $("sbLamp");
  if (lamp) {
    lamp.className = "lb off";
  }
  const status = $("sbState");
  if (status) {
    status.textContent = String(message);
  }
}

/**
 * 轮询守护进程状态。
 *
 * `refreshing` 在请求期间保持 true，慢 IPC 不会因 1 秒定时器而并发堆积。
 */
async function refreshState() {
  if (refreshing || !hasApi()) {
    return;
  }
  refreshing = true;
  try {
    const result = await api().get_state();
    if (resultOk(result)) {
      applyState(result);
    } else {
      setBridgeOffline("后台返回异常状态");
    }
  } catch (error) {
    setBridgeOffline("后台服务未响应，正在重试…");
  } finally {
    refreshing = false;
  }
}

/**
 * 渲染所有依赖状态快照的区域。
 */
function renderState() {
  renderHeader();
  renderStatusBar();
  renderDash();
  renderDevice();
  syncThemeGrid();
  renderSettingsForm();
  redrawVisuals();
}

/**
 * 渲染标题栏设备徽标。
 */
function renderHeader() {
  const device = state.device || {};
  const online = !!device.online;
  const badge = $("devBadge");
  if (!badge) {
    return;
  }
  badge.className = "devbadge" + (online ? "" : " off");
  badge.textContent = online ? "● 设备在线" : "● 设备离线";
}

/**
 * 渲染状态栏。
 */
function renderStatusBar() {
  const metrics = state.metrics || {};
  const device = state.device || {};
  const paused = !!(state.settings && state.settings.pause);
  const sent = Number(metrics.sent);
  const seq = Number(metrics.seq);
  const sentEl = $("sbSent");
  if (sentEl) {
    sentEl.textContent = Number.isFinite(sent) ? String(sent) : "0";
  }
  const seqEl = $("sbSeq");
  if (seqEl) {
    seqEl.textContent = Number.isFinite(seq) ? String(seq) : "0";
  }

  const lamp = $("sbLamp");
  const status = $("sbState");
  let lampClass = "lb";
  let text = "等待后台状态…";
  if (paused) {
    lampClass += " amber";
    text = "监控已暂停，屏幕稍后显示时钟";
  } else if (metrics.last_error) {
    lampClass += " off";
    text = "发送异常：" + String(metrics.last_error);
  } else if (metrics.running) {
    text = "正在发送电脑数据 → " + (metrics.broadcast || "广播地址未知");
  } else if (device.online) {
    lampClass += " amber";
    text = "设备在线，等待采集线程启动";
  } else {
    lampClass += " off";
    text = "采集线程未运行";
  }
  if (lamp) {
    lamp.className = lampClass;
  }
  if (status) {
    status.textContent = text;
  }

  const pauseButton = $("hdrPause");
  if (pauseButton) {
    pauseButton.textContent = paused ? "恢复监控" : "暂停监控";
  }
}

/**
 * 渲染监控台指标卡与链路信息。
 */
function renderDash() {
  const metrics = state.metrics || {};
  const device = state.device || {};
  const settings = state.settings || {};
  const paused = !!settings.pause;
  const running = !!metrics.running;

  const runEl = $("mRun");
  if (runEl) {
    runEl.textContent = paused ? "已暂停" : running ? "运行中" : "未运行";
    runEl.className = "mval" + (paused ? " mwarn" : running ? "" : " mhi");
  }
  const runTag = $("mRunTag");
  if (runTag) {
    runTag.textContent = paused ? "暂停" : running ? "1 Hz" : "离线";
  }

  const sent = Number(metrics.sent);
  const sentEl = $("mSent");
  if (sentEl) {
    sentEl.textContent = Number.isFinite(sent) ? String(sent) : "0";
  }

  const rssi = Number(device.rssi);
  const rssiEl = $("mRssi");
  if (rssiEl) {
    rssiEl.textContent = device.online && Number.isFinite(rssi) && rssi < 0 ? String(rssi) : "--";
  }

  const temp = state.weather ? Number(state.weather.temperature) : NaN;
  const tempEl = $("mTemp");
  if (tempEl) {
    tempEl.textContent = Number.isFinite(temp) ? String(Math.round(temp)) : "--";
  }

  const themeTitle = $("dashThName");
  if (themeTitle) {
    themeTitle.textContent = "主题 · " + themeName(settings.theme);
  }
  const weatherEl = $("dashWx");
  if (weatherEl) {
    weatherEl.textContent = weatherText();
    weatherEl.className = "v " + (state.weather ? "g" : "a");
  }
  const linkEl = $("dashHb");
  if (linkEl) {
    linkEl.textContent = linkText();
    linkEl.className = "v " + (device.online ? "g" : "r");
  }
  const updatedEl = $("dashUpdated");
  if (updatedEl) {
    updatedEl.textContent = state.lastStateAt ? clockText(new Date(state.lastStateAt)) : "--";
  }
  const nicEl = $("dashNic");
  if (nicEl) {
    nicEl.textContent = metrics.active_nic || metrics.nic || "auto";
  }
  const ipEl = $("dashIp");
  if (ipEl) {
    ipEl.textContent = metrics.local_ip || "--";
  }
  const bcastEl = $("dashBcast");
  if (bcastEl) {
    bcastEl.textContent = metrics.broadcast || "--";
  }
  const errEl = $("dashErr");
  if (errEl) {
    const errorText = metrics.last_error || state.weatherError || "无";
    errEl.textContent = String(errorText);
    errEl.className = "v " + (metrics.last_error ? "r" : "g");
  }
}

/**
 * 渲染「我的屏幕」页面的设备信息。
 */
function renderDevice() {
  const settings = state.settings || {};
  const device = state.device || {};
  const themeIndex = clampTheme(settings.theme);

  const themeEl = $("shTheme");
  if (themeEl) {
    themeEl.textContent = "主题 " + THEMES[themeIndex].name;
  }
  const accentEl = $("shAccent");
  if (accentEl) {
    accentEl.textContent = "accent " + hex565(THEMES[themeIndex].accent).toLowerCase();
  }
  const railTheme = $("railTh");
  if (railTheme) {
    railTheme.textContent = THEMES[themeIndex].en;
  }

  const pill = $("syncPill");
  if (pill) {
    if (device.online && Number(device.theme_id) === themeIndex) {
      pill.className = "syncpill";
      pill.textContent = "已同步 ✓";
    } else if (device.online) {
      pill.className = "syncpill wait";
      pill.textContent = "同步中…";
    } else {
      pill.className = "syncpill wait";
      pill.textContent = "待同步（设备离线）";
    }
  }

  const stateEl = $("dvState");
  if (stateEl) {
    stateEl.textContent = device.online ? "在线" : "离线";
    stateEl.className = "v " + (device.online ? "g" : "r");
  }
  const modeEl = $("dvMode");
  if (modeEl) {
    modeEl.textContent = modeLabel(device.mode);
  }
  const rssi = Number(device.rssi);
  const rssiEl = $("dvRssi");
  if (rssiEl) {
    rssiEl.textContent = device.online && Number.isFinite(rssi) && rssi < 0 ? rssi + " dBm（" + signalLevel(rssi) + "/4）" : "--";
  }
  const fwEl = $("dvFw");
  if (fwEl) {
    fwEl.textContent = device.fw || "--";
  }
  const ipEl = $("dvIp");
  if (ipEl) {
    ipEl.textContent = device.ip || "--";
  }
  const lastEl = $("dvLast");
  if (lastEl) {
    lastEl.textContent = state.lastStateAt ? "更新于 " + clockText(new Date(state.lastStateAt)) : "尚未连接";
  }
}

/**
 * 渲染主题选择卡片。
 *
 * @param {HTMLElement|null} host 容器。
 * @param {number} selected 当前选中主题编号。
 * @param {Function} handler 点击回调，参数为主题编号。
 */
function renderThemeGrid(host, selected, handler) {
  if (!host) {
    return;
  }
  host.innerHTML = "";
  THEMES.forEach((theme, index) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "tcard" + (index === selected ? " sel" : "");
    button.dataset.theme = String(index);

    const preview = document.createElement("div");
    preview.className = "tvis";
    preview.style.background = rgb565(theme.bg);
    preview.innerHTML =
      '<span class="n" style="color:' +
      rgb565(theme.fg) +
      '">12:0' +
      index +
      "</span>" +
      '<span class="n2" style="color:' +
      rgb565(theme.muted) +
      '">' +
      escHtml(theme.en.toUpperCase()) +
      "</span>" +
      '<span class="bar" style="background:' +
      rgb565(theme.accent) +
      ";width:" +
      (28 + index * 14) +
      '%"></span>';

    const name = document.createElement("div");
    name.className = "tname";
    name.textContent = theme.name;
    const small = document.createElement("small");
    small.textContent = "唯一主题";
    name.appendChild(small);

    const tick = document.createElement("span");
    tick.className = "tick";
    tick.textContent = "✓";

    button.appendChild(preview);
    button.appendChild(name);
    button.appendChild(tick);
    button.addEventListener("click", () => handler(index));
    host.appendChild(button);
  });
}

/**
 * 按当前设置同步主界面的单主题网格。
 */
function syncThemeGrid() {
  const host = $("themeGrid");
  const selected = clampTheme((state.settings || {}).theme);
  if (!host) {
    return;
  }
  if (state.gridTheme === selected && host.childElementCount === THEMES.length) {
    return;
  }
  renderThemeGrid(host, selected, (index) => {
    applyTheme(index);
  });
  state.gridTheme = selected;
}

/**
 * 切换设备主题。
 *
 * @param {*} value 主题编号。
 * @param {object} [options] `silent: true` 时不弹成功提示。
 * @returns {Promise<boolean>} 保存成功返回 true。
 */
async function applyTheme(value, options) {
  const theme = Number(value);
  if (!Number.isInteger(theme) || theme < 0 || theme >= THEMES.length) {
    toast("主题编号无效", "err");
    return false;
  }
  if (!hasApi()) {
    toast("后台服务尚未就绪", "err");
    return false;
  }
  try {
    const result = await api().set_theme(theme);
    if (!resultOk(result)) {
      toast("主题保存失败：" + errText(result), "err", 4200);
      return false;
    }
  } catch (error) {
    toast("主题保存失败，后台无响应", "err", 4200);
    return false;
  }
  if (state.settings) {
    state.settings.theme = theme;
  }
  state.gridTheme = null;
  renderDevice();
  redrawVisuals();
  if (!options || !options.silent) {
    toast("主题已切换为「" + THEMES[theme].name + "」", "ok", 2200);
  }
  await refreshState();
  return true;
}

/**
 * 暂停或恢复指标推送。
 *
 * @param {boolean} paused 目标状态。
 * @returns {Promise<boolean>} 成功返回 true。
 */
async function setPaused(paused) {
  if (!hasApi()) {
    toast("后台服务尚未就绪", "err");
    return false;
  }
  try {
    const result = await api().set_paused(!!paused);
    if (!resultOk(result)) {
      toast("操作失败：" + errText(result), "err", 3600);
      return false;
    }
  } catch (error) {
    toast("操作失败，后台无响应", "err", 3600);
    return false;
  }
  toast(paused ? "已暂停，屏幕稍后改为显示时钟" : "已恢复监控", paused ? "warn" : "ok", 2400);
  await refreshState();
  return true;
}

/**
 * 保存设置补丁并刷新界面。
 *
 * @param {object} patch 设置补丁。
 * @param {string|null} successMessage 成功提示；null 表示静默。
 * @returns {Promise<boolean>} 保存成功返回 true。
 */
async function saveSettings(patch, successMessage) {
  if (!hasApi()) {
    state.settingsDirty = false;
    toast("后台服务尚未就绪", "err");
    return false;
  }
  if (!patch || typeof patch !== "object") {
    state.settingsDirty = false;
    return false;
  }
  try {
    const result = await api().save_settings(patch);
    if (!resultOk(result)) {
      state.settingsDirty = false;
      renderSettingsForm();
      toast("保存失败：" + settingsError(result), "err", 4200);
      return false;
    }
    if (result.settings && typeof result.settings === "object") {
      state.settings = result.settings;
    }
    state.settingsDirty = false;
    renderSettingsForm();
    if (successMessage) {
      toast(successMessage, "ok", 2200);
    }
    await refreshState();
    return true;
  } catch (error) {
    state.settingsDirty = false;
    renderSettingsForm();
    toast("保存失败，后台无响应", "err", 4200);
    return false;
  }
}

/**
 * 把设置接口错误码翻译成用户可读文案。
 *
 * @param {object|null|undefined} result 后端返回值。
 * @returns {string} 中文错误。
 */
function settingsError(result) {
  if (!result) {
    return "后台没有响应";
  }
  const code = String(result.err || "");
  const labels = {
    bad_theme: "主题编号无效",
    bad_type: "输入类型不正确",
    bad_refresh: "刷新间隔只支持 0.5 / 1 / 2 秒",
    bad_wx_min: "天气间隔只支持 15 / 30 / 60 分钟",
    bad_city: "城市不在内置列表中",
    save_failed: "设置文件写入失败"
  };
  return labels[code] || errText(result);
}

/**
 * 切换开关的视觉状态。
 *
 * @param {HTMLElement|null} element 开关元素。
 * @param {boolean} on 是否开启。
 */
function setSwitch(element, on) {
  if (!element) {
    return;
  }
  element.classList.toggle("on", !!on);
  element.setAttribute("aria-checked", on ? "true" : "false");
}

/**
 * 同步分段按钮选中态。
 *
 * @param {HTMLElement|null} host 容器。
 * @param {string} key dataset 键名（refresh / wx）。
 * @param {number} value 当前值。
 */
function syncSeg(host, key, value) {
  if (!host) {
    return;
  }
  host.querySelectorAll("button").forEach((button) => {
    const raw = button.dataset ? button.dataset[key] : undefined;
    button.classList.toggle("on", raw !== undefined && Number(raw) === value);
  });
}

/**
 * 渲染设置表单（不覆盖用户正在编辑的值）。
 */
function renderSettingsForm() {
  const settings = state.settings;
  if (!settings) {
    return;
  }
  if (!state.settingsDirty) {
    setSwitch($("swAutostart"), !!settings.autostart);
    syncSeg($("segRefresh"), "refresh", Number(settings.refresh_s));
    syncSeg($("segWx"), "wx", Number(settings.wx_min));
    updateNicOptions(settings);
    syncCitySelects(settings);
  }

  const weatherEl = $("wxState");
  if (weatherEl) {
    const weather = state.weather;
    if (weather) {
      const temp = Number(weather.temperature);
      const tempText = Number.isFinite(temp) ? Math.round(temp) + "℃" : "";
      weatherEl.textContent = [weather.weather, tempText, weather.city].filter(Boolean).join(" ") || "已刷新";
      weatherEl.style.color = "var(--green)";
    } else if (state.weatherError) {
      weatherEl.textContent = "抓取失败：" + String(state.weatherError);
      weatherEl.style.color = "var(--red)";
    } else {
      weatherEl.textContent = "等待首次刷新";
      weatherEl.style.color = "";
    }
  }
}

/**
 * 重建网卡下拉框，保留用户当前选择。
 *
 * @param {object} settings 当前设置。
 */
function updateNicOptions(settings) {
  const select = $("nicSelect");
  if (!select) {
    return;
  }
  const metrics = state.metrics || {};
  const values = ["auto"];
  [settings.nic, metrics.active_nic, metrics.nic].forEach((value) => {
    const text = typeof value === "string" ? value.trim() : "";
    if (text && values.indexOf(text) === -1) {
      values.push(text);
    }
  });
  const current = Array.from(select.options).map((option) => option.value);
  const changed =
    current.length !== values.length || values.some((value, index) => current[index] !== value);
  if (changed) {
    select.innerHTML = values
      .map((value) => {
        const label = value === "auto" ? "自动选择" : value;
        return '<option value="' + escHtml(value) + '">' + escHtml(label) + "</option>";
      })
      .join("");
  }
  if (document.activeElement !== select) {
    select.value = settings.nic || "auto";
  }
}

/**
 * 按设置同步城市级联选择。
 *
 * @param {object} settings 当前设置。
 */
function syncCitySelects(settings) {
  if (state.settingsDirty || !state.cities.length) {
    return;
  }
  const province = $("cityProv");
  const city = $("cityCity");
  if (!province || !city) {
    return;
  }
  const target = settings.city && typeof settings.city === "object" ? settings.city : {};
  if (document.activeElement === province || document.activeElement === city) {
    return;
  }
  if (target.p) {
    province.value = target.p;
    fillCities(target.c);
  }
}

/**
 * 用离线城市库填充省份下拉框。
 */
function fillProvinces() {
  const province = $("cityProv");
  if (!province) {
    return;
  }
  const current = province.value;
  province.innerHTML = state.cities
    .map((item) => {
      const name = String(item && item.p ? item.p : "");
      const short = item && item.p_short ? String(item.p_short) : name;
      return '<option value="' + escHtml(name) + '">' + escHtml(short) + "</option>";
    })
    .join("");
  if (current) {
    province.value = current;
  }
  fillCities();
}

/**
 * 按当前省份填充城市下拉框。
 *
 * @param {string} [preferred] 优先选中的城市简称。
 */
function fillCities(preferred) {
  const province = $("cityProv");
  const city = $("cityCity");
  if (!province || !city) {
    return;
  }
  const entry = state.cities.find((item) => item && item.p === province.value) || state.cities[0];
  const names = entry && Array.isArray(entry.cities) ? entry.cities : [];
  city.innerHTML = names
    .map((name) => '<option value="' + escHtml(name) + '">' + escHtml(name) + "</option>")
    .join("");
  if (preferred && names.indexOf(preferred) !== -1) {
    city.value = preferred;
  }
}

/**
 * 读取离线省-市列表。
 */
async function loadCities() {
  if (!hasApi()) {
    return;
  }
  try {
    const result = await api().get_cities();
    if (!resultOk(result)) {
      return;
    }
    state.cities = Array.isArray(result.provinces) ? result.provinces : [];
    fillProvinces();
    if (wizard.open && wizard.step === 3) {
      fillWizardCitySelects();
    }
  } catch (error) {
    // 城市库读取失败时保持空列表，界面提示用户稍后重试。
  }
}

/**
 * 把当前城市选择保存到设置。
 */
async function commitCity() {
  const province = $("cityProv");
  const city = $("cityCity");
  if (!province || !city || !province.value || !city.value) {
    return;
  }
  state.settingsDirty = true;
  const saved = await saveSettings(
    { city: { p: province.value, c: city.value } },
    "城市已切换到 " + city.value
  );
  if (saved) {
    const message = $("cityMsg");
    if (message) {
      message.textContent = "已保存：" + province.value + " · " + city.value;
    }
  }
}

/**
 * 立即测试一次天气。
 *
 * @param {HTMLElement|null} button 触发按钮，用于禁用重复点击。
 */
async function testWeather(button) {
  if (!hasApi()) {
    toast("后台服务尚未就绪", "err");
    return;
  }
  if (button) {
    button.disabled = true;
  }
  try {
    const result = await api().test_weather();
    if (!resultOk(result)) {
      toast("天气刷新失败：" + errText(result), "err", 4200);
    } else if (result.error) {
      toast("天气源返回错误：" + String(result.error), "warn", 4200);
    } else {
      const weather = result.weather;
      const temp = weather ? Number(weather.temperature) : NaN;
      const tempText = Number.isFinite(temp) ? Math.round(temp) + "℃" : "";
      const label = weather
        ? [weather.city, weather.weather, tempText].filter(Boolean).join(" ")
        : "已刷新";
      toast("天气已刷新：" + label, "ok", 2600);
    }
  } catch (error) {
    toast("天气刷新失败，后台无响应", "err", 4200);
  } finally {
    if (button) {
      button.disabled = false;
    }
    refreshState();
  }
}

/**
 * 主动探测设备在线状态。
 */
async function probeDevice() {
  if (!hasApi()) {
    toast("后台服务尚未就绪", "err");
    return;
  }
  try {
    const result = await api().probe_device();
    if (!resultOk(result)) {
      toast("探测失败：" + errText(result), "err", 3600);
      return;
    }
    toast(result.online ? "设备在线，心跳正常" : "未收到设备心跳，请检查供电与网络", result.online ? "ok" : "warn", 3200);
    await refreshState();
  } catch (error) {
    toast("探测失败，后台无响应", "err", 3600);
  }
}

/**
 * 把 USB 固件信息渲染到「我的屏幕」卡片。
 *
 * 所有字段都通过 textContent 写入，设备/MAC/错误文本不会被当作 HTML。
 *
 * @param {object|null} info 后端返回的结构化设备信息。
 */
function renderFirmwareInfo(info) {
  const portEl = $("fwPort");
  const versionEl = $("fwVersion");
  const cmdsetEl = $("fwCmdset");
  const supportEl = $("fwSupport");
  const subEl = $("fwSub");
  const hasInfo = !!(info && info.ok);
  if (portEl) {
    portEl.textContent = hasInfo ? String(info.port || "未检测") : "未检测";
  }
  if (versionEl) {
    versionEl.textContent = hasInfo ? String(info.fw || "未知") : "--";
  }
  if (cmdsetEl) {
    cmdsetEl.textContent = hasInfo ? String(info.cmdset) : "--";
  }
  if (supportEl) {
    const supported = hasInfo && !!info.supports_bootsel;
    supportEl.textContent = hasInfo ? (supported ? "支持（cmdset ≥ 2）" : "不支持，首次需开壳烧录") : "--";
    supportEl.className = "v " + (supported ? "g" : hasInfo ? "r" : "");
  }
  if (subEl) {
    subEl.textContent = hasInfo && info.port ? "已连接 " + String(info.port) : "免拆壳 · bootsel";
  }
}

/**
 * 更新固件卡片底部的状态文案。
 *
 * 动态文本一律写入 textContent，不经过 innerHTML，因此无需额外转义，
 * 安全强度等价于 `escHtml`。
 *
 * @param {string} message 文案。
 * @param {string} kind 样式：空串 / ok / err。
 */
function setFirmwareMessage(message, kind) {
  const element = $("fwMsg");
  if (!element) {
    return;
  }
  element.textContent = String(message || "");
  element.className = "formmsg" + (kind ? " " + kind : "");
}

/**
 * 更新固件升级进度条与阶段文案。
 *
 * @param {string} phase 阶段名。
 * @param {number} progress 0~100 的百分比。
 * @param {string} message 可读说明。
 */
function setFirmwareProgress(phase, progress, message) {
  const wrap = $("fwProgressWrap");
  const bar = $("fwBar");
  const label = $("fwPhase");
  const percent = Math.max(0, Math.min(100, Number(progress) || 0));
  if (wrap) {
    wrap.hidden = false;
  }
  if (bar) {
    bar.style.width = percent + "%";
  }
  if (label) {
    label.textContent = String(message || phase || "");
  }
}

/**
 * 把后端刷机状态映射到卡片控件。
 *
 * @param {object|null} payload `/api/firmware/status` 的返回值。
 */
function renderFirmwareStatus(payload) {
  if (!payload || typeof payload !== "object") {
    return;
  }
  const pathInput = $("fwPath");
  if (pathInput && !pathInput.value && payload.default_uf2) {
    pathInput.value = String(payload.default_uf2);
  }
  if (payload.old_info) {
    renderFirmwareInfo(payload.old_info);
  }
  if (payload.new_info) {
    renderFirmwareInfo(payload.new_info);
  }
  const running = !!payload.running;
  if (running) {
    setFirmwareProgress(payload.phase, payload.progress, payload.message);
    setFirmwareMessage("", "");
  } else if (payload.phase === "error") {
    setFirmwareProgress("error", payload.progress, payload.message || "升级失败");
    setFirmwareMessage(payload.error || "升级失败", "err");
  } else if (payload.phase === "done") {
    setFirmwareProgress("done", 100, payload.message || "升级完成");
    setFirmwareMessage(payload.message || "升级完成", "ok");
  }
  ["btnFwDetect", "btnFwPick", "btnFwFlash"].forEach((id) => {
    const button = $(id);
    if (button) {
      button.disabled = running;
    }
  });
}

/**
 * 轮询刷机状态，直到后台任务结束。
 */
async function pollFirmwareStatus() {
  if (!hasApi()) {
    firmware.polling = false;
    return;
  }
  try {
    const result = await api().get_firmware_status();
    if (!resultOk(result)) {
      firmware.polling = false;
      return;
    }
    renderFirmwareStatus(result);
    if (result.running) {
      window.setTimeout(pollFirmwareStatus, 700);
      return;
    }
    firmware.polling = false;
    if (result.phase === "done") {
      toast(result.message || "固件升级完成", "ok", 4200);
      refreshState();
    } else if (result.phase === "error") {
      toast("固件升级失败：" + String(result.error || result.message || "未知错误"), "err", 6000);
    }
  } catch (error) {
    firmware.polling = false;
    toast("读取刷机进度失败，请重新检测设备", "err", 5000);
  }
}

/**
 * 启动状态轮询（幂等）。
 */
function startFirmwarePolling() {
  if (firmware.polling) {
    return;
  }
  firmware.polling = true;
  pollFirmwareStatus();
}

/**
 * 读取一次刷机状态；页面启动时用于恢复后台任务的进度显示。
 */
async function loadFirmwareStatus() {
  if (!hasApi()) {
    return;
  }
  try {
    const result = await api().get_firmware_status();
    if (!resultOk(result)) {
      return;
    }
    renderFirmwareStatus(result);
    if (result.running) {
      startFirmwarePolling();
    }
  } catch (error) {
    // 状态接口失败不阻塞主轮询，用户重新检测时会再次尝试。
  }
}

/**
 * 检测 USB 设备并读取当前固件信息。
 *
 * @param {HTMLElement|null} button 触发按钮，用于临时禁用。
 */
async function detectUsbFirmware(button) {
  if (!hasApi()) {
    toast("后台服务尚未就绪", "err");
    return;
  }
  if (button) {
    button.disabled = true;
  }
  setFirmwareMessage("正在检测 USB 设备…", "");
  try {
    const result = await api().usb_firmware_info("");
    if (!resultOk(result)) {
      firmware.info = null;
      renderFirmwareInfo(null);
      setFirmwareMessage("未检测到可用的 Pico W：" + errText(result), "err");
      toast("未检测到 Pico W USB 设备", "err", 4000);
      return;
    }
    firmware.info = result.info || null;
    renderFirmwareInfo(firmware.info);
    const pathInput = $("fwPath");
    if (pathInput && !pathInput.value && result.default_uf2) {
      pathInput.value = String(result.default_uf2);
    }
    const supported = !!(firmware.info && firmware.info.supports_bootsel);
    setFirmwareMessage(
      supported
        ? "设备支持免拆壳升级"
        : "当前固件较旧：首次升级仍需拆后盖按住 BOOTSEL",
      supported ? "ok" : "err"
    );
  } catch (error) {
    setFirmwareMessage("检测失败：" + String(error && error.message ? error.message : error), "err");
  } finally {
    if (button) {
      button.disabled = false;
    }
  }
}

/**
 * 打开本地文件选择器挑选 .uf2；浏览器模式给出粘贴路径提示。
 */
async function pickFirmwareFile() {
  if (!hasApi()) {
    toast("后台服务尚未就绪", "err");
    return;
  }
  try {
    const result = await api().pick_firmware_file();
    if (result && result.unsupported) {
      toast("浏览器模式无法打开文件选择器，请直接粘贴本地 .uf2 路径", "info", 5200);
      return;
    }
    if (!resultOk(result)) {
      toast("选择文件失败：" + errText(result), "err", 4200);
      return;
    }
    if (result.path) {
      const pathInput = $("fwPath");
      if (pathInput) {
        pathInput.value = String(result.path);
      }
      setFirmwareMessage("已选择：" + String(result.path), "ok");
    }
  } catch (error) {
    toast("选择文件失败", "err", 4200);
  }
}

/**
 * 启动一键 USB 升级，并立即转入状态轮询。
 *
 * @param {HTMLElement|null} button 触发按钮。
 */
async function flashFirmware(button) {
  if (!hasApi()) {
    toast("后台服务尚未就绪", "err");
    return;
  }
  const pathInput = $("fwPath");
  const path = pathInput ? String(pathInput.value || "").trim() : "";
  if (!path) {
    setFirmwareMessage("请先选择或粘贴 .uf2 文件路径", "err");
    return;
  }
  const port = firmware.info && firmware.info.port ? String(firmware.info.port) : "";
  if (button) {
    button.disabled = true;
  }
  setFirmwareMessage("正在启动升级任务…", "");
  setFirmwareProgress("starting", 0, "正在启动刷机任务…");
  try {
    const result = await api().flash_firmware(path, port);
    if (!resultOk(result)) {
      if (result && result.err === "busy") {
        startFirmwarePolling();
        toast("已有刷机任务在进行，正在跟踪进度", "info", 4200);
        return;
      }
      if (button) {
        button.disabled = false;
      }
      const message = errText(result);
      setFirmwareMessage("无法启动升级：" + message, "err");
      toast("无法启动升级：" + message, "err", 5000);
      return;
    }
    startFirmwarePolling();
  } catch (error) {
    if (button) {
      button.disabled = false;
    }
    setFirmwareMessage("启动升级失败：" + String(error && error.message ? error.message : error), "err");
  }
}

/**
 * 关闭窗口并缩回托盘。
 */
async function closeToTray() {
  try {
    if (hasApi()) {
      await api().close_to_tray();
    }
  } catch (error) {
    // 后端未响应也允许关闭窗口，守护进程仍在托盘运行。
  }
  window.close();
}

/**
 * 退出整个应用。
 */
async function quitApp() {
  try {
    if (hasApi()) {
      await api().quit_app();
    }
  } catch (error) {
    // 后台可能已先退出，继续关闭窗口。
  }
  window.close();
}

/**
 * 切换主视图。
 *
 * @param {string} view 视图名：dash / device / settings / diag。
 */
function goto(view) {
  const name = String(view || "");
  if (["dash", "device", "settings", "diag"].indexOf(name) === -1) {
    return;
  }
  state.view = name;
  $$(".railbutton[data-view]").forEach((button) => {
    button.classList.toggle("active", button.dataset.view === name);
  });
  $$(".view").forEach((section) => {
    section.classList.toggle("active", section.id === "v-" + name);
  });
  redrawVisuals();
}

/**
 * 向诊断日志追加一行。
 *
 * @param {string} message 日志文本。
 * @param {string} [kind] 样式：ok / er。
 */
function diagLog(message, kind) {
  const log = $("diagLog");
  if (!log) {
    return;
  }
  const line = document.createElement("div");
  const stamp = document.createElement("span");
  stamp.className = "t";
  stamp.textContent = "[" + clockText(new Date()) + "] ";
  const text = document.createElement("span");
  if (kind) {
    text.className = kind;
  }
  text.textContent = String(message);
  line.appendChild(stamp);
  line.appendChild(text);
  log.appendChild(line);
  log.scrollTop = log.scrollHeight;
}

/**
 * 渲染诊断检查列表。
 *
 * @param {object} result `run_diagnostics` 返回值。
 * @returns {boolean} 全部检查是否通过。
 */
function renderDiagnostics(result) {
  const host = $("diagList");
  const checks = Array.isArray(result && result.checks) ? result.checks : [];
  if (!host) {
    return Number(result && result.ok) === 1;
  }
  if (!checks.length) {
    host.innerHTML =
      '<div class="diagrow"><div class="dico">!</div><div class="dmain"><div class="dt">没有检查结果</div><div class="dd">后台未返回任何检查项，请重试。</div></div><span class="dst err">失败</span></div>';
    return false;
  }
  host.innerHTML = checks
    .map((check) => {
      const ok = !!(check && check.ok);
      return (
        '<div class="diagrow">' +
        '<div class="dico">' +
        (ok ? "✓" : "!") +
        "</div>" +
        '<div class="dmain"><div class="dt">' +
        escHtml(check && check.name) +
        '</div><div class="dd">' +
        escHtml(check && check.detail) +
        "</div></div>" +
        '<span class="dst ' +
        (ok ? "ok" : "err") +
        '">' +
        (ok ? "通过" : "未通过") +
        "</span></div>"
      );
    })
    .join("");
  return Number(result && result.ok) === 1;
}

/**
 * 一键体检。
 */
async function runDiagnostics() {
  if (!hasApi()) {
    toast("后台服务尚未就绪", "err");
    return;
  }
  const button = $("btnDiag");
  const log = $("diagLog");
  if (button) {
    button.disabled = true;
  }
  if (log) {
    log.innerHTML = "";
  }
  diagLog("一键体检开始…");
  try {
    const result = await api().run_diagnostics();
    if (!result || !Array.isArray(result.checks)) {
      diagLog("体检失败：" + errText(result), "er");
      toast("体检失败：" + errText(result), "err", 4200);
      return;
    }
    const allOk = renderDiagnostics(result);
    result.checks.forEach((check) => {
      const name = check && check.name ? String(check.name) : "检查项";
      const detail = check && check.detail ? String(check.detail) : "";
      diagLog(name + "：" + detail, check && check.ok ? "ok" : "er");
    });
    diagLog(allOk ? "体检完成：全部通过" : "体检完成：存在未通过项", allOk ? "ok" : "er");
    toast(allOk ? "体检完成：全部通过" : "体检完成：存在未通过项", allOk ? "ok" : "err", 3200);
  } catch (error) {
    diagLog("体检失败：后台无响应", "er");
    toast("体检失败，后台无响应", "err", 4200);
  } finally {
    if (button) {
      button.disabled = false;
    }
  }
}

/**
 * 复制诊断日志到剪贴板。
 */
async function copyDiagnostics() {
  const log = $("diagLog");
  const text = log ? log.innerText : "";
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
      toast("诊断信息已复制", "ok", 1800);
      return;
    }
  } catch (error) {
    // 回退到手动复制提示。
  }
  toast("无法访问剪贴板，请手动选中日志复制", "warn", 3200);
}

/**
 * 更新向导底部按钮状态。
 */
function updateWizardFooter() {
  const next = $("wNext");
  if (!next) {
    return;
  }
  if (wizard.step === 1) {
    const ready =
      wizard.mode === "online" ||
      (wizard.mode === "usb" && !!wizard.port) ||
      (wizard.mode === "softap" && !!wizard.apSsid);
    next.textContent = wizard.mode === "online" ? "直接开始使用" : "下一步";
    next.disabled = !ready || wizard.busy;
  } else if (wizard.step === 2) {
    next.textContent = "下一步";
    next.disabled = !wizard.wifiOk || wizard.busy;
  } else if (wizard.step === 3) {
    next.textContent = "下一步";
    next.disabled = wizard.busy;
  } else {
    next.textContent = "完成";
    next.disabled = wizard.busy;
  }
}

/**
 * 判断第一步是否已满足进入下一步的条件。
 *
 * @returns {boolean} 已选择可用连接方式时返回 true。
 */
function canAdvanceStep1() {
  return (
    wizard.mode === "online" ||
    (wizard.mode === "usb" && !!wizard.port) ||
    (wizard.mode === "softap" && !!wizard.apSsid)
  );
}

/**
 * 更新第一步的 USB 与在线状态文案。
 */
function updateWizardStepOneIndicators() {
  const usbStatus = $("cstUsb");
  if (usbStatus) {
    usbStatus.textContent = wizard.ports.length
      ? "● 已识别 " + (wizard.port || "Pico USB CDC")
      : "○ 等待插入设备…";
  }
  const usbCard = $("connUsb");
  if (usbCard) {
    usbCard.classList.toggle("ok", wizard.ports.length > 0);
  }
  const onlineStatus = $("cstOn");
  if (onlineStatus) {
    onlineStatus.textContent = wizard.probeOnline ? "● 在线，可跳过此步" : "○ 未发现";
  }
  const onlineCard = $("connOn");
  if (onlineCard) {
    onlineCard.classList.toggle("ok", !!wizard.probeOnline);
  }
  const skip = $("wSkip");
  if (skip) {
    skip.style.display = wizard.step === 1 && wizard.probeOnline ? "" : "none";
  }
  updateWizardFooter();
}

/**
 * 重新填充 USB 串口下拉框。
 */
function updateUsbPorts() {
  const select = $("wUsbPort");
  if (!select) {
    updateWizardStepOneIndicators();
    return;
  }
  if (!wizard.ports.length) {
    select.innerHTML = '<option value="">未检测到设备</option>';
    select.disabled = true;
    wizard.port = "";
    updateWizardStepOneIndicators();
    return;
  }
  select.disabled = false;
  select.innerHTML = wizard.ports
    .map((port) => {
      const device = String(port && port.device ? port.device : "");
      const description = String(port && port.description ? port.description : "");
      const label = device + (description ? " · " + description : "");
      return '<option value="' + escHtml(device) + '">' + escHtml(label) + "</option>";
    })
    .join("");
  if (!wizard.port) {
    wizard.port = String((wizard.ports[0] && wizard.ports[0].device) || "");
  }
  select.value = wizard.port;
  updateWizardStepOneIndicators();
}

/**
 * 扫描 Pico USB CDC 串口。
 */
async function loadUsbPorts() {
  if (!hasApi()) {
    return;
  }
  try {
    const result = await api().usb_scan();
    if (resultOk(result) && Array.isArray(result.ports)) {
      wizard.ports = result.ports;
      wizard.port = wizard.ports.length ? String((wizard.ports[0] && wizard.ports[0].device) || "") : "";
    } else {
      wizard.ports = [];
      wizard.port = "";
    }
  } catch (error) {
    wizard.ports = [];
    wizard.port = "";
  }
  updateUsbPorts();
}

/**
 * 向导内探测设备在线状态。
 */
async function probeForWizard() {
  if (!hasApi()) {
    return;
  }
  try {
    const result = await api().probe_device();
    wizard.probeOnline = resultOk(result) && !!result.online;
  } catch (error) {
    wizard.probeOnline = false;
  }
  if (wizard.probeOnline && !wizard.mode) {
    wizard.mode = "online";
  }
  updateWizardStepOneIndicators();
}

/**
 * 读取设备和热点相关信息后打开向导。
 *
 * @param {number} [step] 初始步骤，默认 1。
 */
function openWizard(step) {
  wizard.open = true;
  wizard.step = typeof step === "number" ? Math.max(1, Math.min(4, step)) : 1;
  wizard.mode = null;
  wizard.wifiOk = false;
  wizard.cityOk = false;
  wizard.nets = [];
  wizard.probeOnline = false;
  wizard.busy = false;
  wizard.theme = clampTheme((state.settings || {}).theme);
  wizard.autostart = !!(state.settings && state.settings.autostart);
  const host = $("wizard");
  if (host) {
    host.classList.add("open");
  }
  renderWizard();
  if (wizard.step === 1) {
    loadUsbPorts();
    probeForWizard();
  }
  if (!state.cities.length) {
    loadCities();
  }
}

/**
 * 关闭向导；若仍停留在设备热点，先回连原网络。
 */
async function closeWizard() {
  if (wizard.apSsid) {
    await restoreSoftAp(true);
  }
  wizard.open = false;
  const host = $("wizard");
  if (host) {
    host.classList.remove("open");
  }
}

/**
 * 退出设备热点并回连原网络。
 *
 * @param {boolean} quiet 成功时不弹提示。
 * @returns {Promise<boolean>} 恢复成功返回 true。
 */
async function restoreSoftAp(quiet) {
  if (!wizard.apSsid) {
    return true;
  }
  const apSsid = wizard.apSsid;
  const previous = wizard.previousSsid;
  wizard.apSsid = "";
  wizard.previousSsid = "";
  if (!hasApi()) {
    return false;
  }
  try {
    const result = await api().softap_restore(apSsid, previous || "");
    if (!resultOk(result)) {
      toast("恢复原网络失败：" + errText(result), "err", 5000);
      return false;
    }
    if (!quiet) {
      toast("已恢复原网络", "ok", 2000);
    }
    return true;
  } catch (error) {
    toast("恢复原网络失败，请手动切回常用 Wi-Fi", "err", 5000);
    return false;
  }
}

/**
 * 连接设备热点。
 */
async function connectSoftAp() {
  const input = $("wApSsid");
  const message = $("wApMsg");
  const apSsid = input ? input.value.trim() : "";
  if (!apSsid) {
    if (message) {
      message.className = "formmsg err";
      message.textContent = "请先输入屏幕显示的热点名";
    }
    if (input) {
      input.focus();
    }
    return;
  }
  if (!hasApi()) {
    toast("后台服务尚未就绪", "err");
    return;
  }
  wizard.busy = true;
  updateWizardFooter();
  if (message) {
    message.className = "formmsg";
    message.textContent = "正在切换本机 Wi-Fi…";
  }
  try {
    const result = await api().softap_connect(apSsid);
    const data = result && result.data && typeof result.data === "object" ? result.data : {};
    if (resultOk(result)) {
      wizard.mode = "softap";
      wizard.apSsid = apSsid;
      wizard.previousSsid = typeof data.previous_ssid === "string" ? data.previous_ssid : "";
      if (message) {
        message.className = "formmsg ok";
        message.textContent = data.message ? String(data.message) : "已连接设备热点";
      }
      toast("已连上设备热点", "ok", 2600);
      renderWizard();
    } else if (data.manual_required) {
      wizard.mode = "softap";
      wizard.apSsid = apSsid;
      wizard.previousSsid = typeof data.previous_ssid === "string" ? data.previous_ssid : "";
      if (message) {
        message.className = "formmsg err";
        message.textContent = data.message ? String(data.message) : "未检测到无线网卡，请手动连接热点";
      }
      toast("请手动把电脑 Wi-Fi 连到 " + apSsid + "，再继续", "warn", 6000);
      renderWizard();
    } else {
      const detail = data.message ? String(data.message) : errText(result);
      if (message) {
        message.className = "formmsg err";
        message.textContent = detail;
      }
      toast("连接热点失败：" + detail, "err", 4800);
    }
  } catch (error) {
    if (message) {
      message.className = "formmsg err";
      message.textContent = "切换热点失败，后台无响应";
    }
    toast("连接热点失败，后台无响应", "err", 4800);
  } finally {
    wizard.busy = false;
    updateWizardFooter();
  }
}

/**
 * 在 SoftAP 模式下扫描附近 Wi-Fi。
 */
async function scanSoftAp() {
  if (!hasApi()) {
    return;
  }
  const status = $("wScanState");
  if (status) {
    status.textContent = "正在扫描…";
  }
  try {
    const result = await api().softap_scan();
    if (!resultOk(result)) {
      if (status) {
        status.textContent = "扫描失败：" + errText(result);
      }
      return;
    }
    const data = result.data && typeof result.data === "object" ? result.data : {};
    const list = Array.isArray(data.networks)
      ? data.networks
      : Array.isArray(data.aps)
        ? data.aps
        : Array.isArray(data.list)
          ? data.list
          : [];
    wizard.nets = list;
    renderWizard();
  } catch (error) {
    if (status) {
      status.textContent = "扫描失败，后台无响应";
    }
  }
}

/**
 * 把配网错误码翻译成用户可读提示。
 *
 * @param {object|null|undefined} result 后端返回值。
 * @returns {string} 中文错误。
 */
function provisionErrorMessage(result) {
  const data = result && result.data && typeof result.data === "object" ? result.data : {};
  const code = String((result && (result.error || result.err)) || data.err || "");
  if (code === "bad_otp") {
    const left = Number(data.left);
    const suffix = Number.isFinite(left) && left >= 0 ? "（剩余 " + left + " 次）" : "";
    return PROVISION_ERRORS.bad_otp + suffix;
  }
  if (PROVISION_ERRORS[code]) {
    return PROVISION_ERRORS[code];
  }
  if (data.message) {
    return String(data.message);
  }
  return "发送失败：" + (code || "设备未响应");
}

/**
 * 标记表单输入错误并聚焦。
 *
 * @param {HTMLElement|null} input 输入框。
 * @param {string} message 错误提示。
 */
function setFormError(input, message) {
  if (input) {
    input.classList.add("err");
    input.focus();
  }
  toast(message, "err", 3200);
}

/**
 * 等待设备心跳进入已连网模式。
 *
 * 每 1 秒读取一次状态，最多等待 `seconds` 秒；只有 `mode === 1` 才视为
 * 配网成功。单次 IPC 失败不会终止窗口，剩余秒数会写入状态行。
 *
 * @param {number} seconds 最长等待秒数。
 * @param {HTMLElement|null} statusEl 状态文本元素。
 * @returns {Promise<boolean>} 15 秒内收到模式 1 心跳返回 true。
 */
async function waitForDeviceOnline(seconds, statusEl) {
  const deadline = Date.now() + Number(seconds) * 1000;
  while (Date.now() < deadline) {
    await sleep(1000);
    if (!hasApi()) {
      return false;
    }
    try {
      const result = await api().get_state();
      const device = result && result.device && typeof result.device === "object" ? result.device : null;
      const mode = Number(device ? device.mode : NaN);
      if (resultOk(result) && mode === 1) {
        return true;
      }
      if (statusEl) {
        const left = Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
        statusEl.textContent = "等待屏幕上线…剩余 " + left + " 秒";
      }
    } catch (error) {
      // 单次轮询失败不终止 15 秒窗口。
    }
  }
  return false;
}

/**
 * 延时辅助。
 *
 * @param {number} ms 毫秒。
 * @returns {Promise<void>} 到时完成的 Promise。
 */
function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/**
 * 提交 Wi-Fi 凭据（USB 或 SoftAP 通道）。
 */
async function submitWifi() {
  const ssidInput = $("wSsid");
  const pskInput = $("wPsk");
  const status = $("wPollState");
  const ssid = ssidInput ? ssidInput.value.trim() : "";
  const psk = pskInput ? pskInput.value : "";

  if (!ssid) {
    setFormError(ssidInput, "请输入 Wi-Fi 名称");
    return;
  }
  if (psk.length < 8 || psk.length > 63) {
    setFormError(pskInput, "密码长度应为 8–63 位");
    return;
  }

  let otp = "";
  if (wizard.mode === "softap") {
    const otpInput = $("wOtp");
    otp = otpInput ? otpInput.value.trim() : "";
    if (!/^\d{6}$/.test(otp)) {
      setFormError(otpInput, "请输入屏幕上的 6 位数字");
      return;
    }
  }

  if (!hasApi()) {
    toast("后台服务尚未就绪", "err");
    return;
  }
  if (wizard.mode === "usb" && !wizard.port) {
    toast("请先选择 USB 串口", "err");
    return;
  }

  const button = $("wSubmitWifi");
  wizard.busy = true;
  if (button) {
    button.disabled = true;
    button.textContent = "发送中…";
  }
  if (status) {
    status.className = "wstatus";
    status.textContent = "正在把 Wi-Fi 凭据写入屏幕…";
  }
  updateWizardFooter();

  try {
    const result =
      wizard.mode === "usb"
        ? await api().usb_set_wifi(wizard.port, ssid, psk)
        : await api().softap_set_wifi(ssid, psk, otp);

    if (!resultOk(result)) {
      const message = provisionErrorMessage(result);
      if (status) {
        status.className = "wstatus err";
        status.textContent = message;
      }
      toast(message, "err", 5200);
      return;
    }

    wizard.wifiSsid = ssid;
    if (status) {
      status.className = "wstatus";
      status.textContent = "凭据已发送，等待屏幕连上 Wi-Fi（最多 15 秒）…";
    }
    const connected = await waitForDeviceOnline(PROVISION_POLL_SECONDS, status);

    if (wizard.mode === "softap") {
      await restoreSoftAp(true);
    }
    if (connected) {
      wizard.wifiOk = true;
      if (status) {
        status.className = "wstatus ok";
        status.textContent = "配网成功：屏幕已连上 " + ssid + "。";
      }
      toast("配网成功，屏幕已连上 Wi-Fi", "ok", 3200);
    } else if (status) {
      status.className = "wstatus warn";
      status.textContent = "15 秒内未收到屏幕上线心跳。可再次点击「发送到屏幕」重试，或到诊断页复查。";
      toast("15 秒内未收到屏幕上线心跳", "warn", 5200);
    }
  } catch (error) {
    const message = error && error.message ? String(error.message) : "发送失败，请重试";
    if (status) {
      status.className = "wstatus err";
      status.textContent = message;
    }
    toast(message, "err", 4800);
  } finally {
    wizard.busy = false;
    if (button) {
      button.disabled = false;
      button.textContent = "发送到屏幕";
    }
    updateWizardFooter();
  }
}

/**
 * 填充向导第三步的省市下拉框。
 */
function fillWizardCitySelects() {
  const province = $("wProv");
  const city = $("wCity");
  if (!province || !city) {
    return;
  }
  const currentProvince = province.value || ((state.settings && state.settings.city && state.settings.city.p) || "");
  const currentCity = (state.settings && state.settings.city && state.settings.city.c) || "";
  province.innerHTML = state.cities
    .map((item) => {
      const name = String(item && item.p ? item.p : "");
      const short = item && item.p_short ? String(item.p_short) : name;
      return '<option value="' + escHtml(name) + '">' + escHtml(short) + "</option>";
    })
    .join("");
  if (currentProvince) {
    province.value = currentProvince;
  }
  fillWizardCities(currentCity);
}

/**
 * 按向导当前省份填充城市下拉框。
 *
 * @param {string} [preferred] 优先选中的城市简称。
 */
function fillWizardCities(preferred) {
  const province = $("wProv");
  const city = $("wCity");
  if (!province || !city) {
    return;
  }
  const entry = state.cities.find((item) => item && item.p === province.value) || state.cities[0];
  const names = entry && Array.isArray(entry.cities) ? entry.cities : [];
  city.innerHTML = names
    .map((name) => '<option value="' + escHtml(name) + '">' + escHtml(name) + "</option>")
    .join("");
  if (preferred && names.indexOf(preferred) !== -1) {
    city.value = preferred;
  }
}

/**
 * 渲染当前向导步骤。
 */
function renderWizard() {
  if (!wizard.open) {
    return;
  }
  $$(".wstep").forEach((element) => {
    const index = Number(element.dataset.ws);
    element.classList.toggle("on", index === wizard.step);
    element.classList.toggle("done", index < wizard.step);
  });

  const body = $("wBody");
  const hint = $("wHint");
  const skip = $("wSkip");
  const next = $("wNext");
  if (!body || !hint || !skip || !next) {
    return;
  }
  next.style.display = "";
  skip.style.display = "none";

  if (wizard.step === 1) {
    hint.textContent = "第一次使用：给屏幕接好电源，选一种方式和电脑连上。推荐 USB 数据线。";
    const online = !!wizard.probeOnline;
    const usbReady = wizard.ports.length > 0;
    const portOptions = wizard.ports.length
      ? wizard.ports
          .map((port) => {
            const device = String(port && port.device ? port.device : "");
            const description = String(port && port.description ? port.description : "");
            const label = device + (description ? " · " + description : "");
            return '<option value="' + escHtml(device) + '">' + escHtml(label) + "</option>";
          })
          .join("")
      : '<option value="">未检测到设备</option>';
    body.innerHTML =
      '<div class="wlead">连接你的屏幕设备</div>' +
      '<p class="wsub">屏幕出厂已装好固件，只需要连一次网，以后都不用电脑管它。</p>' +
      '<div class="conncards">' +
      '  <button class="conncard ' +
      (usbReady ? "ok " : "") +
      (wizard.mode === "usb" ? "sel" : "") +
      '" id="connUsb" type="button">' +
      '    <div class="cico">USB</div>' +
      '    <div class="ct">USB 数据线（推荐）</div>' +
      '    <div class="cd">插上就能配，最稳，不用配对码</div>' +
      '    <div class="cst" id="cstUsb">' +
      (usbReady ? "● 已识别 " + escHtml(wizard.port) : "○ 等待插入设备…") +
      "</div>" +
      "  </button>" +
      '  <button class="conncard ' +
      (wizard.mode === "softap" ? "sel" : "") +
      '" id="connAp" type="button">' +
      '    <div class="cico">SOFTAP</div>' +
      '    <div class="ct">无线直连</div>' +
      '    <div class="cd">屏幕显示热点名和 6 位配对码时，连它的热点来配网</div>' +
      '    <div class="cst">' +
      (wizard.apSsid ? "● 已连接 " + escHtml(wizard.apSsid) : "○ 等待连接设备热点") +
      "</div>" +
      "  </button>" +
      '  <button class="conncard ' +
      (online ? "ok " : "") +
      (wizard.mode === "online" ? "sel" : "") +
      '" id="connOn" type="button">' +
      '    <div class="cico">ONLINE</div>' +
      '    <div class="ct">设备已经在线</div>' +
      '    <div class="cd">检测到屏幕已联网，不用再配</div>' +
      '    <div class="cst" id="cstOn">' +
      (online ? "● 在线，可跳过此步" : "○ 未发现") +
      "</div>" +
      "  </button>" +
      "</div>" +
      '<div class="field"><span class="flabel">USB 串口</span>' +
      '<select class="sel" id="wUsbPort"' +
      (usbReady ? "" : " disabled") +
      ">" +
      portOptions +
      "</select></div>" +
      '<div class="field"><span class="flabel">设备热点名（屏幕配网页显示的名称）</span>' +
      '<div style="display:flex;gap:8px">' +
      '<input class="inp" id="wApSsid" style="flex:1" value="' +
      escHtml(wizard.apSsid) +
      '" placeholder="例如 桌面伴侣-A1B2" autocomplete="off">' +
      '<button class="btn ghost sm" type="button" id="wApConnect">连接热点</button>' +
      "</div>" +
      '<div class="formmsg" id="wApMsg"></div></div>' +
      '<div class="wactions">' +
      '<button class="btn ghost sm" type="button" id="wRescan">重新扫描 USB</button>' +
      '<button class="btn ghost sm" type="button" id="wReprobe">重新探测在线状态</button>' +
      "</div>";
    bindWizardStepOne();
  } else if (wizard.step === 2) {
    hint.textContent =
      wizard.mode === "usb"
        ? "密码只写入设备本身，不会上传到任何服务器。"
        : "密码只写入设备本身；配对码在屏幕配网页上。";
    const networks = wizard.nets.length
      ? wizard.nets
          .map((network, index) => {
            const ssid = typeof network === "string" ? network : String(network && network.ssid ? network.ssid : "");
            const rawRssi = network && typeof network === "object" ? Number(network.rssi) : NaN;
            const tag = Number.isFinite(rawRssi) ? rawRssi + " dBm" : "已发现";
            return (
              '<button class="wifiitem' +
              (wizard.wifiSsid === ssid ? " sel" : "") +
              '" type="button" data-index="' +
              index +
              '">' +
              '<span class="ssid">' +
              escHtml(ssid) +
              '</span><span class="wtag">' +
              escHtml(tag) +
              "</span></button>"
            );
          })
          .join("")
      : '<div class="empty">还没有扫描结果，可以直接在下方手动输入 Wi-Fi 名称。</div>';
    body.innerHTML =
      '<div class="wlead">给屏幕连上家里的 Wi-Fi</div>' +
      '<p class="wsub">' +
      (wizard.mode === "usb"
        ? "通过 USB 数据线写入，最稳定。"
        : "屏幕自己扫到的网络（仅 2.4G）。密码只写入设备本身。") +
      "</p>" +
      (wizard.mode === "softap"
        ? '<div class="wifi-list" id="wWifiList">' +
          networks +
          "</div>" +
          '<div class="wactions">' +
          '<button class="btn ghost sm" type="button" id="wScanWifi">扫描附近 Wi-Fi</button>' +
          '<span class="wstatus" id="wScanState">' +
          (wizard.nets.length ? "已发现 " + wizard.nets.length + " 个网络" : "等待扫描") +
          "</span></div>"
        : "") +
      '<div class="field-row">' +
      '<label class="field"><span class="flabel">Wi-Fi 名称</span>' +
      '<input class="inp" id="wSsid" value="' +
      escHtml(wizard.wifiSsid) +
      '" placeholder="家庭 Wi-Fi 名称" autocomplete="off"></label>' +
      '<label class="field"><span class="flabel">Wi-Fi 密码</span>' +
      '<input class="inp" id="wPsk" type="password" placeholder="8–63 位" autocomplete="new-password"></label>' +
      "</div>" +
      (wizard.mode === "softap"
        ? '<label class="field"><span class="flabel">配对码（屏幕上的 6 位数字）</span>' +
          '<input class="inp" id="wOtp" inputmode="numeric" maxlength="6" placeholder="000000" autocomplete="off"></label>'
        : "") +
      '<div class="wactions">' +
      '<button class="btn primary" type="button" id="wSubmitWifi">发送到屏幕</button>' +
      '<label class="hintline" style="display:flex;align-items:center;gap:6px">' +
      '<input type="checkbox" id="wEye"> 显示密码</label>' +
      "</div>" +
      '<div class="wstatus" id="wPollState"></div>';
    bindWizardStepTwo();
  } else if (wizard.step === 3) {
    hint.textContent = "城市列表内置，不用联网；选好即可。";
    body.innerHTML =
      '<div class="wlead">你在哪座城市？</div>' +
      '<p class="wsub">屏幕会显示这座城市的天气。数据由电脑取好后发过去，免费、不用申请 Key。</p>' +
      '<div class="field-row">' +
      '<label class="field"><span class="flabel">省份</span><select class="sel" id="wProv"></select></label>' +
      '<label class="field"><span class="flabel">城市</span><select class="sel" id="wCity"></select></label>' +
      "</div>" +
      '<div class="wactions">' +
      '<button class="btn ghost" type="button" id="wWxTry">测试一次天气</button>' +
      '<span class="wstatus" id="wWxRes">尚未测试</span>' +
      "</div>";
    bindWizardStepThree();
  } else {
    hint.textContent = "最后一步：确认 NOVA 01 主题，就可以开始用了。";
    body.innerHTML =
      '<div class="wlead">屏幕主题 · NOVA 01</div>' +
      '<p class="wsub">固件内置单主题，无需额外选择。</p>' +
      '<div class="tgrid" id="wThemeGrid"></div>' +
      '<div class="srow" style="margin-top:16px;border:1px solid var(--line);border-radius:10px;padding:12px 16px">' +
      '<div class="sl">开机自动启动<div class="sd">开电脑自动点亮屏幕，不弹窗不打扰；随时可以关</div></div>' +
      '<div class="sright"><div class="switch' +
      (wizard.autostart ? " on" : "") +
      '" id="wSwAuto" role="switch" aria-checked="' +
      (wizard.autostart ? "true" : "false") +
      '" tabindex="0"></div></div>' +
      "</div>";
    bindWizardStepFour();
  }

  updateWizardFooter();
}

/**
 * 绑定第一步的交互。
 */
function bindWizardStepOne() {
  const usbCard = $("connUsb");
  if (usbCard) {
    usbCard.addEventListener("click", () => {
      if (!wizard.ports.length) {
        toast("请先用数据线连接屏幕，再点「重新扫描 USB」", "info", 3200);
        return;
      }
      wizard.mode = "usb";
      const select = $("wUsbPort");
      if (select && select.value) {
        wizard.port = select.value;
      }
      renderWizard();
    });
  }
  const portSelect = $("wUsbPort");
  if (portSelect) {
    portSelect.addEventListener("change", () => {
      wizard.port = portSelect.value;
      if (wizard.port) {
        wizard.mode = "usb";
      }
      updateWizardStepOneIndicators();
    });
  }
  const apCard = $("connAp");
  if (apCard) {
    apCard.addEventListener("click", () => {
      const input = $("wApSsid");
      if (input) {
        input.focus();
      }
      toast("先用手机或电脑连上屏幕热点，再输入热点名", "info", 3200);
    });
  }
  const apConnect = $("wApConnect");
  if (apConnect) {
    apConnect.addEventListener("click", connectSoftAp);
  }
  const onlineCard = $("connOn");
  if (onlineCard) {
    onlineCard.addEventListener("click", () => {
      if (!wizard.probeOnline) {
        toast("还没有收到屏幕心跳，先确认它已联网", "info", 3200);
        return;
      }
      wizard.mode = "online";
      renderWizard();
    });
  }
  const rescan = $("wRescan");
  if (rescan) {
    rescan.addEventListener("click", loadUsbPorts);
  }
  const reprobe = $("wReprobe");
  if (reprobe) {
    reprobe.addEventListener("click", probeForWizard);
  }
}

/**
 * 绑定第二步的交互。
 */
function bindWizardStepTwo() {
  $$("#wWifiList .wifiitem").forEach((button) => {
    button.addEventListener("click", () => {
      const index = Number(button.dataset.index);
      const network = wizard.nets[index];
      const ssid = typeof network === "string" ? network : String(network && network.ssid ? network.ssid : "");
      wizard.wifiSsid = ssid;
      const input = $("wSsid");
      if (input) {
        input.value = ssid;
      }
      $$("#wWifiList .wifiitem").forEach((item) => {
        item.classList.toggle("sel", item === button);
      });
    });
  });

  const scan = $("wScanWifi");
  if (scan) {
    scan.addEventListener("click", scanSoftAp);
  }
  const eye = $("wEye");
  if (eye) {
    eye.addEventListener("change", () => {
      const psk = $("wPsk");
      if (psk) {
        psk.type = eye.checked ? "text" : "password";
      }
    });
  }
  const submit = $("wSubmitWifi");
  if (submit) {
    submit.addEventListener("click", submitWifi);
  }
  ["wSsid", "wPsk", "wOtp"].forEach((id) => {
    const input = $(id);
    if (input) {
      input.addEventListener("input", () => input.classList.remove("err"));
    }
  });
}

/**
 * 绑定第三步的交互。
 */
function bindWizardStepThree() {
  const province = $("wProv");
  const city = $("wCity");
  if (!province || !city) {
    return;
  }
  fillWizardCitySelects();
  province.addEventListener("change", () => {
    fillWizardCities();
  });
  const tryButton = $("wWxTry");
  if (tryButton) {
    tryButton.addEventListener("click", async () => {
      const resultEl = $("wWxRes");
      if (!hasApi()) {
        if (resultEl) {
          resultEl.className = "wstatus err";
          resultEl.textContent = "后台服务尚未就绪";
        }
        return;
      }
      if (resultEl) {
        resultEl.className = "wstatus";
        resultEl.textContent = "正在获取天气…";
      }
      tryButton.disabled = true;
      try {
        const result = await api().test_weather();
        const weather = result && result.weather;
        if (resultOk(result) && weather) {
          const temp = Number(weather.temperature);
          const tempText = Number.isFinite(temp) ? Math.round(temp) + "℃" : "";
          if (resultEl) {
            resultEl.className = "wstatus ok";
            resultEl.textContent =
              "已连通：" + [weather.city, weather.weather, tempText].filter(Boolean).join(" ") + "，已发到屏幕";
          }
        } else if (resultOk(result) && result.error) {
          if (resultEl) {
            resultEl.className = "wstatus warn";
            resultEl.textContent = "天气源暂时不可用：" + String(result.error);
          }
        } else {
          if (resultEl) {
            resultEl.className = "wstatus err";
            resultEl.textContent = "测试失败：" + errText(result);
          }
        }
      } catch (error) {
        if (resultEl) {
          resultEl.className = "wstatus err";
          resultEl.textContent = "测试失败，后台无响应";
        }
      } finally {
        tryButton.disabled = false;
      }
    });
  }
}

/**
 * 绑定第四步的交互。
 */
function bindWizardStepFour() {
  const grid = $("wThemeGrid");
  renderThemeGrid(grid, clampTheme(wizard.theme), (index) => {
    wizard.theme = index;
    renderWizard();
    applyTheme(index, { silent: true });
  });

  const toggle = $("wSwAuto");
  if (toggle) {
    toggle.addEventListener("click", () => {
      wizard.autostart = !wizard.autostart;
      setSwitch(toggle, wizard.autostart);
    });
    toggle.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        toggle.click();
      }
    });
  }
}

/**
 * 进入向导的指定步骤（只允许向后推进到已满足条件的步骤）。
 *
 * @param {number} target 目标步骤 1..4。
 */
function gotoWizardStep(target) {
  const step = Number(target);
  if (!Number.isInteger(step) || step < 1 || step > 4 || step === wizard.step) {
    return;
  }
  if (step > wizard.step) {
    if (wizard.step === 1 && !canAdvanceStep1()) {
      return;
    }
    if (wizard.step === 1 && step > 2) {
      return;
    }
    if (wizard.step === 2 && step > 2 && !wizard.wifiOk) {
      return;
    }
    if (wizard.step === 3 && step > 3) {
      return;
    }
  }
  wizard.step = step;
  renderWizard();
  if (step === 2 && wizard.mode === "softap" && !wizard.nets.length) {
    scanSoftAp();
  }
}

/**
 * 向导「下一步 / 完成」。
 */
async function advanceWizard() {
  if (wizard.busy) {
    return;
  }
  if (wizard.step === 1) {
    if (wizard.mode === "online") {
      const saved = await saveSettings({ setup_done: true }, null);
      if (!saved) {
        return;
      }
      wizard.open = false;
      const host = $("wizard");
      if (host) {
        host.classList.remove("open");
      }
      toast("屏幕已在线，可以开始使用", "ok", 2600);
      return;
    }
    if (!canAdvanceStep1()) {
      toast("请先选择一种连接方式", "info", 3200);
      return;
    }
    wizard.step = 2;
    renderWizard();
    if (wizard.mode === "softap") {
      scanSoftAp();
    }
    return;
  }
  if (wizard.step === 2) {
    if (!wizard.wifiOk) {
      toast("请先完成 Wi-Fi 配置并等待屏幕上线", "warn", 3200);
      return;
    }
    wizard.step = 3;
    renderWizard();
    return;
  }
  if (wizard.step === 3) {
    const province = $("wProv");
    const city = $("wCity");
    if (!province || !city || !province.value || !city.value) {
      toast("请选择省份和城市", "warn", 3200);
      return;
    }
    wizard.busy = true;
    updateWizardFooter();
    const saved = await saveSettings({ city: { p: province.value, c: city.value } }, null);
    wizard.busy = false;
    if (!saved) {
      updateWizardFooter();
      return;
    }
    wizard.cityOk = true;
    wizard.step = 4;
    renderWizard();
    return;
  }
  await finishWizard();
}

/**
 * 完成向导：保存主题、自启与首启标记。
 */
async function finishWizard() {
  wizard.busy = true;
  updateWizardFooter();
  const saved = await saveSettings(
    {
      setup_done: true,
      theme: clampTheme(wizard.theme),
      autostart: !!wizard.autostart
    },
    null
  );
  wizard.busy = false;
  if (!saved) {
    updateWizardFooter();
    return;
  }
  if (wizard.apSsid) {
    await restoreSoftAp(true);
  }
  wizard.open = false;
  const host = $("wizard");
  if (host) {
    host.classList.remove("open");
  }
  goto("dash");
  toast("配置完成，屏幕正在显示你的电脑状态", "ok", 3200);
}

/**
 * 首次运行时自动打开向导，但每页只提示一次。
 */
function maybeOfferWizard() {
  if (wizard.firstRunOffered || !state.settings) {
    return;
  }
  wizard.firstRunOffered = true;
  if (state.settings.setup_done !== true && !wizard.open) {
    openWizard(1);
  }
}

/**
 * 绘制 sparkline。
 *
 * @param {HTMLCanvasElement|null} canvas 目标画布。
 * @param {number[]} values 样本序列。
 * @param {string} color 线条颜色。
 * @param {number|null} min 固定下限；null 表示按样本自适应。
 * @param {number|null} max 固定上限；null 表示按样本自适应。
 */
function drawSpark(canvas, values, color, min, max) {
  if (!canvas) {
    return;
  }
  const width = canvas.clientWidth || 240;
  const height = 28;
  if (canvas.width !== width) {
    canvas.width = width;
  }
  canvas.height = height;
  const ctx = canvas.getContext("2d");
  if (!ctx) {
    return;
  }
  ctx.clearRect(0, 0, width, height);
  ctx.strokeStyle = "rgba(139,160,189,.16)";
  ctx.beginPath();
  ctx.moveTo(0, height - 1);
  ctx.lineTo(width, height - 1);
  ctx.stroke();
  if (!values || values.length < 2) {
    return;
  }
  let low = min;
  let high = max;
  if (low === null || low === undefined) {
    low = Math.min.apply(null, values);
  }
  if (high === null || high === undefined) {
    high = Math.max.apply(null, values);
  }
  if (!Number.isFinite(low) || !Number.isFinite(high) || high <= low) {
    high = Number(low) + 1;
  }
  ctx.strokeStyle = color;
  ctx.lineWidth = 1.6;
  ctx.beginPath();
  values.forEach((value, index) => {
    const x = (index / (values.length - 1)) * width;
    const ratio = Math.max(0, Math.min(1, (value - low) / (high - low)));
    const y = height - 3 - ratio * (height - 8);
    if (index === 0) {
      ctx.moveTo(x, y);
    } else {
      ctx.lineTo(x, y);
    }
  });
  ctx.stroke();
  const last = values[values.length - 1];
  const lastRatio = Math.max(0, Math.min(1, (last - low) / (high - low)));
  ctx.fillStyle = color;
  ctx.beginPath();
  ctx.arc(width - 1.5, height - 3 - lastRatio * (height - 8), 2.4, 0, Math.PI * 2);
  ctx.fill();
}

/**
 * 绘制设备屏预览（128×160）。
 *
 * @param {HTMLCanvasElement|null} canvas 目标画布。
 * @param {number} themeIndex 主题编号。
 * @param {string} page dash / clock。
 */
function drawDevicePane(canvas, themeIndex, page) {
  if (!canvas) {
    return;
  }
  const ctx = canvas.getContext("2d");
  if (!ctx) {
    return;
  }
  canvas.width = 128;
  canvas.height = 160;
  const theme = THEMES[clampTheme(themeIndex)];
  const colors = palette(theme);
  const now = new Date();
  const device = state.device || {};
  const rssi = Number(device.rssi);
  const weather = state.weather || {};
  const metrics = state.metrics || {};
  const temperature = Number(weather.temperature);
  const info = {
    time: clockText(now),
    hm: hmText(now),
    date: dateText(now),
    weekday: weekdayText(now),
    weather: weatherText(),
    condition: weather.weather || "云",
    city: weather.city || "--",
    temperature: Number.isFinite(temperature) ? Math.round(temperature) : null,
    link: linkText(),
    online: !!device.online,
    rssiText: device.online && Number.isFinite(rssi) && rssi < 0 ? rssi + " dBm" : "--",
    signal: signalLevel(rssi),
    percent: signalPercent(rssi),
    mode: modeLabel(device.mode),
    sent: Number.isFinite(Number(metrics.sent)) ? Number(metrics.sent) : 0,
    seq: Number.isFinite(Number(metrics.seq)) ? Number(metrics.seq) : 0,
    cpu: Number.isFinite(Number(metrics.cpu)) ? Number(metrics.cpu) : null,
    ram: Number.isFinite(Number(metrics.ram)) ? Number(metrics.ram) : null,
    gpu: Number.isFinite(Number(metrics.gpu)) ? Number(metrics.gpu) : null,
    gpuValid: !!metrics.gpu_valid,
    cpuLabel: metrics.cpu_label || "CPU",
    ramLabel: metrics.ram_label || "RAM",
    gpuLabel: metrics.gpu_label || "GPU",
    up: metrics.tx_mbps,
    down: metrics.rx_mbps,
    rate: state.history.rate.length ? state.history.rate[state.history.rate.length - 1] : 0
  };

  ctx.fillStyle = colors.bg;
  ctx.fillRect(0, 0, 128, 160);
  ctx.textAlign = "left";
  ctx.textBaseline = "top";

  if (page === "clock") {
    drawClockPage(ctx, colors, info, clampTheme(themeIndex));
  } else {
    drawDashPage(ctx, colors, info, clampTheme(themeIndex));
  }
}

/**
 * 画圆角矩形路径。
 *
 * @param {CanvasRenderingContext2D} ctx 画布上下文。
 * @param {number} x 左上角 x。
 * @param {number} y 左上角 y。
 * @param {number} w 宽度。
 * @param {number} h 高度。
 * @param {number} r 圆角半径。
 */
function roundRectPath(ctx, x, y, w, h, r) {
  const radius = Math.max(0, Math.min(r, Math.min(w, h) / 2));
  ctx.beginPath();
  ctx.moveTo(x + radius, y);
  ctx.lineTo(x + w - radius, y);
  ctx.quadraticCurveTo(x + w, y, x + w, y + radius);
  ctx.lineTo(x + w, y + h - radius);
  ctx.quadraticCurveTo(x + w, y + h, x + w - radius, y + h);
  ctx.lineTo(x + radius, y + h);
  ctx.quadraticCurveTo(x, y + h, x, y + h - radius);
  ctx.lineTo(x, y + radius);
  ctx.quadraticCurveTo(x, y, x + radius, y);
  ctx.closePath();
}

/**
 * 画 NOVA 01 圆角描边卡片。
 *
 * @param {CanvasRenderingContext2D} ctx 画布上下文。
 * @param {object} colors 调色板。
 * @param {number} x 左上角 x。
 * @param {number} y 左上角 y。
 * @param {number} w 宽度。
 * @param {number} h 高度。
 * @param {number} r 圆角半径。
 */
function roundCard(ctx, colors, x, y, w, h, r) {
  roundRectPath(ctx, x, y, w, h, r);
  ctx.fillStyle = colors.surface;
  ctx.fill();
  ctx.strokeStyle = colors.line;
  ctx.lineWidth = 1;
  ctx.stroke();
}

/**
 * 画环形进度仪表。
 *
 * @param {CanvasRenderingContext2D} ctx 画布上下文。
 * @param {object} colors 调色板。
 * @param {number} cx 圆心 x。
 * @param {number} cy 圆心 y。
 * @param {number} radius 外半径。
 * @param {number} thickness 环宽。
 * @param {number} percent 0..100。
 * @param {string} color 进度色。
 */
function arcGauge(ctx, colors, cx, cy, radius, thickness, percent, color) {
  const value = Math.max(0, Math.min(100, Number(percent) || 0));
  ctx.lineWidth = thickness;
  ctx.lineCap = "butt";
  ctx.strokeStyle = colors.line;
  ctx.beginPath();
  ctx.arc(cx, cy, radius, 0, Math.PI * 2);
  ctx.stroke();
  if (value > 0) {
    ctx.strokeStyle = color;
    ctx.beginPath();
    ctx.arc(cx, cy, radius, -Math.PI / 2, -Math.PI / 2 + Math.PI * 2 * value / 100);
    ctx.stroke();
  }
}

/**
 * 画 12 段进度条。
 *
 * @param {CanvasRenderingContext2D} ctx 画布上下文。
 * @param {object} colors 调色板。
 * @param {number} x 左上角 x。
 * @param {number} y 左上角 y。
 * @param {number} w 宽度。
 * @param {number} h 高度。
 * @param {number} percent 0..100。
 * @param {string} color 激活段颜色。
 */
function segmentBar(ctx, colors, x, y, w, h, percent, color) {
  const total = 12;
  const gap = 2;
  const segW = Math.max(1, Math.floor((w - gap * (total - 1)) / total));
  const active = Math.max(0, Math.min(total, Math.round((Number(percent) || 0) / 100 * total)));
  for (let i = 0; i < total; i += 1) {
    ctx.fillStyle = i < active ? color : colors.surfaceHi;
    ctx.fillRect(x + i * (segW + gap), y, segW, h);
  }
}

/**
 * 按像素宽度截断文本。
 *
 * @param {CanvasRenderingContext2D} ctx 画布上下文。
 * @param {string} text 原始文本。
 * @param {number} maxWidth 最大宽度。
 * @returns {string} 截断后的文本。
 */
function fitText(ctx, text, maxWidth) {
  const source = String(text || "");
  if (ctx.measureText(source).width <= maxWidth) {
    return source;
  }
  let clipped = source;
  while (clipped.length > 0 && ctx.measureText(clipped + "...").width > maxWidth) {
    clipped = clipped.slice(0, -1);
  }
  return clipped ? clipped + "..." : "";
}

/**
 * 画发光波浪曲线。
 *
 * @param {CanvasRenderingContext2D} ctx 画布上下文。
 * @param {number} x 左上角 x。
 * @param {number} y 左上角 y。
 * @param {number} w 宽度。
 * @param {number} h 高度。
 * @param {number[]} values 采样序列。
 * @param {string} color 曲线颜色。
 * @param {string} bg 卡片底色。
 */
function waveGraph(ctx, x, y, w, h, values, color, bg) {
  let data = Array.isArray(values) ? values.filter((v) => Number.isFinite(Number(v))) : [];
  if (data.length < 2) {
    data = [28, 34, 40, 46, 50, 46, 40, 34, 28, 32, 36, 32];
  }
  const max = Math.max(1, Math.max.apply(null, data));
  const points = data.map((value, index) => {
    const px = x + (index / (data.length - 1)) * (w - 1);
    const ratio = Math.max(0, Math.min(1, Number(value) / max));
    return [px, y + h - 2 - ratio * (h - 4)];
  });
  ctx.save();
  ctx.beginPath();
  ctx.moveTo(points[0][0], points[0][1]);
  points.slice(1).forEach((point) => ctx.lineTo(point[0], point[1]));
  ctx.lineTo(points[points.length - 1][0], y + h - 1);
  ctx.lineTo(points[0][0], y + h - 1);
  ctx.closePath();
  ctx.globalAlpha = 0.22;
  ctx.fillStyle = color;
  ctx.fill();
  ctx.restore();
  ctx.strokeStyle = color;
  ctx.lineWidth = 1.4;
  ctx.beginPath();
  ctx.moveTo(points[0][0], points[0][1]);
  points.slice(1).forEach((point) => ctx.lineTo(point[0], point[1]));
  ctx.stroke();
  ctx.fillStyle = bg;
}

/**
 * 画 Wi-Fi 信号条。
 *
 * @param {CanvasRenderingContext2D} ctx 画布上下文。
 * @param {object} colors 调色板。
 * @param {number} x 左上角 x。
 * @param {number} y 左上角 y。
 * @param {boolean} online 是否在线。
 */
function wifiIcon(ctx, colors, x, y, online) {
  const color = online ? colors.fg : colors.dim;
  ctx.fillStyle = color;
  ctx.fillRect(x, y + 4, 2, 4);
  ctx.fillRect(x + 3, y + 2, 2, 6);
  ctx.fillRect(x + 6, y, 2, 8);
}

/**
 * 画上下箭头。
 *
 * @param {CanvasRenderingContext2D} ctx 画布上下文。
 * @param {string} color 箭头颜色。
 * @param {number} x 左上角 x。
 * @param {number} y 左上角 y。
 * @param {boolean} up true 表示上行箭头。
 */
function arrowIcon(ctx, color, x, y, up) {
  ctx.fillStyle = color;
  if (up) {
    ctx.fillRect(x + 3, y + 4, 1, 5);
    ctx.beginPath();
    ctx.moveTo(x + 3.5, y);
    ctx.lineTo(x + 7, y + 4);
    ctx.lineTo(x, y + 4);
    ctx.closePath();
    ctx.fill();
  } else {
    ctx.fillRect(x + 3, y, 1, 5);
    ctx.beginPath();
    ctx.moveTo(x + 3.5, y + 9);
    ctx.lineTo(x + 7, y + 5);
    ctx.lineTo(x, y + 5);
    ctx.closePath();
    ctx.fill();
  }
}

/**
 * 画 NOVA 01 天气矢量图标。
 *
 * @param {CanvasRenderingContext2D} ctx 画布上下文。
 * @param {object} colors 调色板。
 * @param {number} x 左上角 x。
 * @param {number} y 左上角 y。
 * @param {string} condition 天气描述。
 */
function weatherIcon(ctx, colors, x, y, condition) {
  const text = String(condition || "");
  const rain = text.indexOf("雨") !== -1 || text.indexOf("雷") !== -1;
  const snow = text.indexOf("雪") !== -1;
  const cloudy = text.indexOf("云") !== -1 || text.indexOf("阴") !== -1 || text.indexOf("雾") !== -1;
  const clear = text.indexOf("晴") !== -1;
  const sun = colors.sun || "#FACC15";
  if (clear && !cloudy && !rain && !snow) {
    ctx.fillStyle = sun;
    ctx.beginPath();
    ctx.arc(x + 10, y + 10, 5, 0, Math.PI * 2);
    ctx.fill();
    return;
  }
  if (!rain && !snow && !cloudy) {
    ctx.fillStyle = sun;
    ctx.beginPath();
    ctx.arc(x + 18, y + 7, 4, 0, Math.PI * 2);
    ctx.fill();
  }
  ctx.fillStyle = colors.fg;
  ctx.beginPath();
  ctx.arc(x + 8, y + 15, 7, 0, Math.PI * 2);
  ctx.arc(x + 16, y + 11, 8, 0, Math.PI * 2);
  ctx.arc(x + 24, y + 15, 7, 0, Math.PI * 2);
  ctx.fill();
  ctx.fillStyle = colors.surface;
  ctx.fillRect(x + 2, y + 16, 28, 6);
  ctx.fillStyle = colors.fg;
  ctx.fillRect(x + 3, y + 21, 26, 2);
  if (rain) {
    ctx.fillStyle = colors.warn;
    for (let i = 0; i < 3; i += 1) {
      ctx.fillRect(x + 7 + i * 6, y + 24, 1, 4);
    }
  } else if (snow) {
    ctx.fillStyle = colors.fg;
    for (let i = 0; i < 3; i += 1) {
      ctx.fillRect(x + 7 + i * 6, y + 25, 2, 2);
    }
  }
}

/**
 * 把 MB/s 格式化成顶栏短文本。
 *
 * @param {*} value 原始速率。
 * @returns {string} 形如 0.0M / 12M / 1.2G。
 */
function rateText(value) {
  const rate = Number(value);
  if (!Number.isFinite(rate) || rate < 0) {
    return "--M";
  }
  if (rate >= 1000) {
    return (rate / 1000).toFixed(1) + "G";
  }
  if (rate >= 10) {
    return Math.round(rate) + "M";
  }
  return rate.toFixed(1) + "M";
}

/**
 * 绘制 NOVA 01 仪表页。
 *
 * @param {CanvasRenderingContext2D} ctx 画布上下文。
 * @param {object} colors 调色板。
 * @param {object} info 状态数据。
 */
function drawDashPage(ctx, colors, info) {
  const online = !!info.online;
  const cpu = info.cpu === null ? 0 : info.cpu;
  const ram = info.ram === null ? 0 : info.ram;
  const gpuValid = !!info.gpuValid;
  const gpu = gpuValid && info.gpu !== null ? info.gpu : 0;
  const ramColor = Number(ram) > 90 ? colors.error : colors.accent2;

  ctx.textAlign = "left";
  ctx.textBaseline = "top";

  /* 顶栏：UP / DOWN / Wi-Fi。 */
  arrowIcon(ctx, online ? colors.accent : colors.dim, 4, 4, true);
  ctx.font = "8px " + MONO;
  ctx.fillStyle = online ? colors.accent : colors.dim;
  ctx.fillText(rateText(info.up), 13, 4);
  arrowIcon(ctx, online ? colors.accent2 : colors.dim, 55, 4, false);
  ctx.fillStyle = online ? colors.accent2 : colors.dim;
  ctx.fillText(rateText(info.down), 64, 4);
  wifiIcon(ctx, colors, 112, 5, online);

  /* CPU 卡片。 */
  roundCard(ctx, colors, 3, 20, 122, 44, 6);
  arcGauge(ctx, colors, 20, 42, 14, 3, cpu, colors.accent);
  ctx.textAlign = "center";
  ctx.fillStyle = colors.fg;
  ctx.font = "8px " + MONO;
  ctx.fillText(info.cpu === null ? "--" : Math.round(cpu) + "%", 20, 38);
  ctx.textAlign = "left";
  ctx.fillStyle = colors.muted;
  ctx.fillText(fitText(ctx, info.cpuLabel, 84), 37, 23);
  waveGraph(ctx, 37, 33, 85, 26, state.history.rate, colors.accent, colors.surface);

  /* RAM 卡片。 */
  roundCard(ctx, colors, 3, 67, 122, 44, 6);
  arcGauge(ctx, colors, 20, 89, 14, 3, ram, ramColor);
  ctx.textAlign = "center";
  ctx.fillStyle = colors.fg;
  ctx.font = "8px " + MONO;
  ctx.fillText(info.ram === null ? "--" : Math.round(ram) + "%", 20, 85);
  ctx.textAlign = "left";
  ctx.fillStyle = colors.muted;
  ctx.fillText(fitText(ctx, info.ramLabel, 84), 37, 70);
  segmentBar(ctx, colors, 37, 81, 85, 8, ram, ramColor);
  ctx.fillStyle = colors.dim;
  ctx.fillText("占用 " + (info.ram === null ? "--" : Math.round(ram)) + "%", 37, 94);
  ctx.textAlign = "right";
  ctx.fillText(fitText(ctx, info.ramLabel, 30), 121, 94);
  ctx.textAlign = "left";

  /* GPU 卡片。 */
  roundCard(ctx, colors, 3, 114, 122, 44, 6);
  arcGauge(ctx, colors, 20, 136, 14, 3, gpu, gpuValid ? colors.warn : colors.dim);
  ctx.textAlign = "center";
  ctx.fillStyle = colors.fg;
  ctx.font = "8px " + MONO;
  ctx.fillText(gpuValid ? Math.round(gpu) + "%" : "--", 20, 132);
  ctx.textAlign = "left";
  ctx.fillStyle = gpuValid ? colors.muted : colors.dim;
  ctx.fillText(fitText(ctx, info.gpuLabel, 84), 37, 117);
  segmentBar(ctx, colors, 37, 128, 85, 8, gpu, gpuValid ? colors.warn : colors.surfaceHi);
  ctx.fillStyle = gpuValid ? colors.muted : colors.dim;
  ctx.fillText(gpuValid ? "在线" : "待机", 37, 141);
  ctx.textAlign = "right";
  ctx.fillStyle = colors.dim;
  ctx.fillText(fitText(ctx, info.gpuLabel, 30), 121, 141);
  ctx.textAlign = "left";
}

/**
 * 绘制 NOVA 01 时钟页。
 *
 * @param {CanvasRenderingContext2D} ctx 画布上下文。
 * @param {object} colors 调色板。
 * @param {object} info 状态数据。
 */
function drawClockPage(ctx, colors, info) {
  ctx.textAlign = "left";
  ctx.textBaseline = "top";

  /* 顶栏：状态点 + 文字 + Wi-Fi。 */
  ctx.fillStyle = info.online ? colors.accent : colors.dim;
  ctx.beginPath();
  ctx.arc(6.5, 6.5, 2.5, 0, Math.PI * 2);
  ctx.fill();
  ctx.font = "8px " + MONO;
  ctx.fillStyle = info.online ? colors.muted : colors.dim;
  ctx.fillText(info.online ? "主机在线" : "本地时钟", 11, 1);
  wifiIcon(ctx, colors, 112, 4, info.online);

  /* 主时钟卡片。 */
  roundCard(ctx, colors, 3, 16, 122, 60, 6);
  ctx.textAlign = "center";
  ctx.fillStyle = colors.fg;
  ctx.font = "bold 18px " + MONO;
  ctx.fillText(info.time, 64, 20);
  ctx.fillStyle = colors.accent;
  ctx.font = "9px " + MONO;
  ctx.fillText(info.date + " " + info.weekday, 64, 41);
  ctx.fillStyle = colors.line;
  ctx.fillRect(12, 53, 104, 1);
  ctx.fillStyle = colors.warn;
  ctx.font = "8px " + MONO;
  ctx.fillText(info.link, 64, 57);

  /* 天气卡片。 */
  roundCard(ctx, colors, 3, 80, 122, 77, 6);
  weatherIcon(ctx, colors, 10, 92, info.condition);
  ctx.textAlign = "left";
  ctx.fillStyle = colors.muted;
  ctx.font = "8px " + MONO;
  ctx.fillText(fitText(ctx, info.city, 72), 48, 85);
  ctx.fillStyle = colors.fg;
  ctx.font = "bold 24px " + MONO;
  const tempText = info.temperature === null ? "--" : String(info.temperature);
  ctx.fillText(tempText, 48, 96);
  ctx.fillStyle = colors.muted;
  ctx.font = "10px " + MONO;
  ctx.fillText("度", 48 + ctx.measureText(tempText).width + 2, 108);
  ctx.fillStyle = colors.fg;
  ctx.font = "9px " + MONO;
  ctx.fillText(fitText(ctx, info.condition, 72), 48, 124);
  ctx.fillStyle = colors.muted;
  ctx.font = "8px " + MONO;
  ctx.fillText(info.temperature === null ? "天气暂不可用" : "实时气象", 48, 139);
  ctx.textAlign = "right";
  ctx.fillText(info.temperature === null ? "正在同步" : "已同步", 122, 139);
  ctx.textAlign = "left";
}

/**
 * 重绘两个设备画布与全部 sparkline。
 */
function redrawVisuals() {
  const theme = clampTheme((state.settings || {}).theme);
  drawDevicePane($("dashCanvas"), theme, state.page);
  drawDevicePane($("devCanvas"), theme, state.page);
  drawSpark($("skRate"), state.history.rate, "#22D3EE", 0, null);
  drawSpark($("skSeq"), state.history.sent, "#8BA0BD", null, null);
  drawSpark($("skSignal"), state.history.rssi, "#4ADE80", -90, -30);
  drawSpark($("skTemp"), state.history.temp, "#F5B542", null, null);
}

/**
 * 绑定所有静态 DOM 事件。
 */
function bindStaticEvents() {
  $$(".railbutton[data-view]").forEach((button) => {
    button.addEventListener("click", () => goto(button.dataset.view));
  });
  $$("[data-goto]").forEach((button) => {
    button.addEventListener("click", () => goto(button.dataset.goto));
  });
  const railWizard = $("railWizard");
  if (railWizard) {
    railWizard.addEventListener("click", () => openWizard(1));
  }
  const closeButton = $("btnClose");
  if (closeButton) {
    closeButton.addEventListener("click", closeToTray);
  }
  const quitButton = $("btnQuit");
  if (quitButton) {
    quitButton.addEventListener("click", quitApp);
  }
  const pauseButton = $("hdrPause");
  if (pauseButton) {
    pauseButton.addEventListener("click", () => {
      setPaused(!(state.settings && state.settings.pause));
    });
  }
  const quickPause = $("qaPause");
  if (quickPause) {
    quickPause.addEventListener("click", () => {
      setPaused(!(state.settings && state.settings.pause));
    });
  }
  const quickTheme = $("qaTheme");
  if (quickTheme) {
    quickTheme.addEventListener("click", () => {
      goto("device");
      applyTheme((clampTheme((state.settings || {}).theme) + 1) % THEMES.length);
    });
  }
  const probeButton = $("btnProbe");
  if (probeButton) {
    probeButton.addEventListener("click", probeDevice);
  }
  const rewifiButton = $("btnReWifi");
  if (rewifiButton) {
    rewifiButton.addEventListener("click", () => openWizard(1));
  }
  const firmwareDetect = $("btnFwDetect");
  if (firmwareDetect) {
    firmwareDetect.addEventListener("click", () => detectUsbFirmware(firmwareDetect));
  }
  const firmwarePick = $("btnFwPick");
  if (firmwarePick) {
    firmwarePick.addEventListener("click", pickFirmwareFile);
  }
  const firmwareFlash = $("btnFwFlash");
  if (firmwareFlash) {
    firmwareFlash.addEventListener("click", () => flashFirmware(firmwareFlash));
  }
  const weatherButton = $("btnTestWeather");
  if (weatherButton) {
    weatherButton.addEventListener("click", () => testWeather(weatherButton));
  }
  const diagButton = $("btnDiag");
  if (diagButton) {
    diagButton.addEventListener("click", runDiagnostics);
  }
  const copyButton = $("btnCopy");
  if (copyButton) {
    copyButton.addEventListener("click", copyDiagnostics);
  }

  const autostart = $("swAutostart");
  if (autostart) {
    autostart.addEventListener("click", () => {
      const next = !(state.settings && state.settings.autostart);
      setSwitch(autostart, next);
      saveSettings({ autostart: next }, next ? "已开启开机自启动" : "已关闭开机自启动");
    });
    autostart.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        autostart.click();
      }
    });
  }

  const refreshSeg = $("segRefresh");
  if (refreshSeg) {
    refreshSeg.addEventListener("click", (event) => {
      const button = event.target.closest("button[data-refresh]");
      if (!button) {
        return;
      }
      const value = Number(button.dataset.refresh);
      if ([0.5, 1, 2].indexOf(value) === -1) {
        toast("刷新间隔无效", "err");
        return;
      }
      saveSettings({ refresh_s: value }, "刷新间隔已保存");
    });
  }

  const wxSeg = $("segWx");
  if (wxSeg) {
    wxSeg.addEventListener("click", (event) => {
      const button = event.target.closest("button[data-wx]");
      if (!button) {
        return;
      }
      const value = Number(button.dataset.wx);
      if ([15, 30, 60].indexOf(value) === -1) {
        toast("天气间隔无效", "err");
        return;
      }
      saveSettings({ wx_min: value }, "天气刷新周期已保存");
    });
  }

  const nicSelect = $("nicSelect");
  if (nicSelect) {
    nicSelect.addEventListener("change", () => {
      const value = nicSelect.value;
      saveSettings({ nic: value }, value === "auto" ? "已改为自动选择网卡" : "已切换到网卡 " + value);
    });
  }

  const cityProvince = $("cityProv");
  if (cityProvince) {
    cityProvince.addEventListener("change", () => {
      fillCities();
      commitCity();
    });
  }
  const cityCity = $("cityCity");
  if (cityCity) {
    cityCity.addEventListener("change", commitCity);
  }

  $$("#pageSeg button").forEach((button) => {
    button.addEventListener("click", () => {
      state.page = button.dataset.page === "clock" ? "clock" : "dash";
      $$("#pageSeg button").forEach((item) => {
        item.classList.toggle("on", item === button);
      });
      redrawVisuals();
    });
  });

  $$(".wstep").forEach((element) => {
    element.addEventListener("click", () => gotoWizardStep(element.dataset.ws));
  });
  const nextButton = $("wNext");
  if (nextButton) {
    nextButton.addEventListener("click", advanceWizard);
  }
  const skipButton = $("wSkip");
  if (skipButton) {
    skipButton.addEventListener("click", async () => {
      const saved = await saveSettings({ setup_done: true }, null);
      if (!saved) {
        return;
      }
      await closeWizard();
      toast("已跳过向导，左侧随时可以重新打开", "info", 2600);
    });
  }
  const wizardClose = $("wClose");
  if (wizardClose) {
    wizardClose.addEventListener("click", closeWizard);
  }

  window.addEventListener("resize", redrawVisuals);
  document.addEventListener("keydown", handleKeydown);
}

/**
 * 全局快捷键：1 回到 NOVA 01、P 暂停、Esc 关闭向导。
 *
 * @param {KeyboardEvent} event 键盘事件。
 */
function handleKeydown(event) {
  const tag = event.target && event.target.tagName ? event.target.tagName.toUpperCase() : "";
  if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA") {
    return;
  }
  if (event.key === "Escape" && wizard.open) {
    closeWizard();
    return;
  }
  if (wizard.open) {
    return;
  }
  if (event.key === "1") {
    applyTheme(0);
  }
  if (event.key.toLowerCase() === "p") {
    setPaused(!(state.settings && state.settings.pause));
  }
}

/**
 * 启动页面。
 */
function boot() {
  bindStaticEvents();
  syncThemeGrid();
  goto("dash");
  loadCities();
  refreshState();
  setInterval(refreshState, REFRESH_INTERVAL_MS);
  setInterval(redrawVisuals, REFRESH_INTERVAL_MS);
  waitForBridge();
}

/**
 * 等待 pywebview 注入 API；超时后给出明确提示而不是空白页面。
 */
function waitForBridge() {
  if (hasApi()) {
    refreshState();
    loadCities();
    loadFirmwareStatus();
    return;
  }
  let attempts = 0;
  const timer = setInterval(() => {
    attempts += 1;
    if (hasApi()) {
      clearInterval(timer);
      refreshState();
      loadCities();
      loadUsbPorts();
      loadFirmwareStatus();
    } else if (attempts >= 40) {
      clearInterval(timer);
      setBridgeOffline("未检测到桌面桥接：请通过「电脑桌面伴侣」启动界面");
    }
  }, 250);
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", boot);
} else {
  boot();
}
