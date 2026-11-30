/**
 * @file ui_gfx.c
 * @brief v2 渲染层的矩形图元实现：全部按屏幕坐标调用，内部平移到条带并裁剪。
 */

#include "ui_gfx.h"

#include <stddef.h>

/** @brief 把屏幕 y 转成条带行号；越界返回 -1。 */
static int strip_row(const UiSurface* surface, int screen_y) {
  int row = screen_y - surface->origin_y;
  if (row < 0 || row >= surface->height) {
    return -1;
  }
  return row;
}

/** @brief 写一个像素；越界自动丢弃。 */
static void put_pixel(const UiSurface* surface, int x, int y, uint16_t color) {
  if (surface == NULL || surface->pixels == NULL || x < 0 ||
      x >= surface->width) {
    return;
  }
  int row = strip_row(surface, y);
  if (row < 0) {
    return;
  }
  surface->pixels[(size_t)row * (size_t)surface->width + (size_t)x] = color;
}

/** @brief 整数平方根（逐位法），避免链接浮点库。 */
static int isqrt(int value) {
  int result = 0;
  int bit = 1 << 14;
  while (bit > value) {
    bit >>= 2;
  }
  while (bit != 0) {
    if (value >= result + bit) {
      value -= result + bit;
      result = (result >> 1) + bit;
    } else {
      result >>= 1;
    }
    bit >>= 2;
  }
  return result;
}

void gfx_clear(const UiSurface* surface, uint16_t color) {
  if (surface == NULL || surface->pixels == NULL) {
    return;
  }
  size_t total = (size_t)surface->width * (size_t)surface->height;
  for (size_t i = 0; i < total; ++i) {
    surface->pixels[i] = color;
  }
}

void gfx_fill(const UiSurface* surface, int x, int y, int w, int h,
              uint16_t color) {
  if (surface == NULL || surface->pixels == NULL || w <= 0 || h <= 0) {
    return;
  }
  int x0 = (x < 0) ? 0 : x;
  int x1 = (x + w > surface->width) ? surface->width : (x + w);
  if (x0 >= x1) {
    return;
  }
  for (int screen_y = y; screen_y < y + h; ++screen_y) {
    int row = strip_row(surface, screen_y);
    if (row < 0) {
      continue;
    }
    uint16_t* line = &surface->pixels[(size_t)row * (size_t)surface->width];
    for (int col = x0; col < x1; ++col) {
      line[col] = color;
    }
  }
}

void gfx_stroke(const UiSurface* surface, int x, int y, int w, int h,
                uint16_t color) {
  if (w <= 0 || h <= 0) {
    return;
  }
  gfx_fill(surface, x, y, w, 1, color);
  gfx_fill(surface, x, y + h - 1, w, 1, color);
  gfx_fill(surface, x, y, 1, h, color);
  gfx_fill(surface, x + w - 1, y, 1, h, color);
}

void gfx_dashed_hline(const UiSurface* surface, int x, int y, int w,
                      uint16_t color, int dash, int gap) {
  if (dash <= 0 || gap < 0) {
    return;
  }
  int pen = x;
  int end = x + w;
  while (pen < end) {
    int run = (pen + dash > end) ? (end - pen) : dash;
    gfx_fill(surface, pen, y, run, 1, color);
    pen += dash + gap;
  }
}

void gfx_round_fill(const UiSurface* surface, int x, int y, int w, int h, int r,
                    uint16_t color) {
  if (r <= 0 || w <= 0 || h <= 0) {
    gfx_fill(surface, x, y, w, h, color);
    return;
  }
  int radius = r;
  if (radius * 2 > w) {
    radius = w / 2;
  }
  if (radius * 2 > h) {
    radius = h / 2;
  }
  for (int row = 0; row < h; ++row) {
    int inset = 0;
    int dy = -1;
    if (row < radius) {
      dy = radius - 1 - row;
    } else if (row >= h - radius) {
      dy = row - (h - radius);
    }
    if (dy >= 0) {
      inset = radius - isqrt(radius * radius - dy * dy);
      if (inset < 0) {
        inset = 0;
      }
    }
    gfx_fill(surface, x + inset, y + row, w - inset * 2, 1, color);
  }
}

void gfx_round_card(const UiSurface* surface, int x, int y, int w, int h, int r,
                    uint16_t fill, uint16_t border) {
  if (surface == NULL || surface->pixels == NULL || w <= 0 || h <= 0) {
    return;
  }
  gfx_round_fill(surface, x, y, w, h, r, border);
  if (w > 2 && h > 2) {
    const int inner_radius = (r > 1) ? (r - 1) : 0;
    gfx_round_fill(surface, x + 1, y + 1, w - 2, h - 2, inner_radius, fill);
  }
}

void gfx_grid(const UiSurface* surface, int x, int y, int w, int h,
              uint16_t color, int step) {
  if (step <= 0 || w <= 0 || h <= 0) {
    return;
  }
  for (int col = 0; col < w; col += step) {
    gfx_fill(surface, x + col, y, 1, h, color);
  }
  for (int row = 0; row < h; row += step) {
    gfx_fill(surface, x, y + row, w, 1, color);
  }
}

/** @brief 画一条 Bresenham 线段。 */
static void line(const UiSurface* surface, int x0, int y0, int x1, int y1,
                 uint16_t color) {
  int dx = (x1 > x0) ? (x1 - x0) : (x0 - x1);
  int sx = (x0 < x1) ? 1 : -1;
  int dy = (y1 > y0) ? -(y1 - y0) : -(y0 - y1);
  int sy = (y0 < y1) ? 1 : -1;
  int err = dx + dy;
  for (;;) {
    if (surface != NULL && x0 >= 0 && x0 < surface->width) {
      int row = strip_row(surface, y0);
      if (row >= 0) {
        surface->pixels[(size_t)row * (size_t)surface->width + (size_t)x0] =
            color;
      }
    }
    if (x0 == x1 && y0 == y1) {
      break;
    }
    int e2 = 2 * err;
    if (e2 >= dy) {
      err += dy;
      x0 += sx;
    }
    if (e2 <= dx) {
      err += dx;
      y0 += sy;
    }
  }
}

/** @brief 0..90° 的整数正弦表，幅度 256，覆盖四象限查表。 */
static const int16_t kSinDeg[91] = {
    0,   4,   9,   13,  18,  22,  27,  31,  36,  40,  44,  49,  53,
    58,  62,  66,  71,  75,  79,  83,  88,  92,  96,  100, 104, 108,
    112, 116, 120, 124, 128, 132, 136, 139, 143, 147, 150, 154, 158,
    161, 165, 168, 171, 175, 178, 181, 184, 187, 190, 193, 196, 199,
    202, 204, 207, 210, 212, 215, 217, 219, 222, 224, 226, 228, 230,
    232, 234, 236, 237, 239, 241, 242, 243, 245, 246, 247, 248, 249,
    250, 251, 252, 253, 254, 254, 255, 255, 255, 256, 256, 256, 256,
};

/** @brief 0..359° 的正弦，返回 -256..256。 */
static int sin_deg(int deg) {
  deg %= 360;
  if (deg < 0) {
    deg += 360;
  }
  if (deg <= 90) {
    return kSinDeg[deg];
  }
  if (deg <= 180) {
    return kSinDeg[180 - deg];
  }
  if (deg <= 270) {
    return -kSinDeg[deg - 180];
  }
  return -kSinDeg[360 - deg];
}

/** @brief 0..359° 的余弦，返回 -256..256。 */
static int cos_deg(int deg) { return sin_deg(deg + 90); }

/** @brief 从角度 deg 的内半径到外半径画一条径向线段。 */
static void arc_radial(const UiSurface* surface, int cx, int cy, int deg,
                       int inner, int outer, uint16_t color) {
  const int sx = sin_deg(deg);
  const int sy = cos_deg(deg);
  const int x0 = cx + (sx * inner) / 256;
  const int y0 = cy - (sy * inner) / 256;
  const int x1 = cx + (sx * outer) / 256;
  const int y1 = cy - (sy * outer) / 256;
  line(surface, x0, y0, x1, y1, color);
}

void gfx_arc_gauge(const UiSurface* surface, int cx, int cy, int r,
                   int thickness, int percent, uint16_t color, uint16_t track) {
  if (surface == NULL || r <= 0 || thickness <= 0) {
    return;
  }
  int inner = r - thickness;
  if (inner < 0) {
    inner = 0;
  }
  int clamped = percent;
  if (clamped < 0) {
    clamped = 0;
  } else if (clamped > 100) {
    clamped = 100;
  }
  /* 底环每 6° 一段，14 px 半径下相邻端点仅 1.5 px，视觉上连续。 */
  for (int deg = 0; deg < 360; deg += 6) {
    arc_radial(surface, cx, cy, deg, inner, r, track);
  }
  const int sweep = (clamped * 360 + 50) / 100;
  if (clamped > 0) {
    for (int deg = 0; deg <= sweep; deg += 2) {
      arc_radial(surface, cx, cy, deg, inner, r, color);
    }
  }
}

/** @brief RGB565 按 num/den 向 bg 混合，用于发光渐隐。 */
static uint16_t mix565(uint16_t fg, uint16_t bg, int num, int den) {
  if (num <= 0) {
    return bg;
  }
  if (num >= den) {
    return fg;
  }
  const int inv = den - num;
  const uint32_t r = ((uint32_t)((fg >> 11) & 0x1Fu) * (uint32_t)num +
                      (uint32_t)((bg >> 11) & 0x1Fu) * (uint32_t)inv) /
                     (uint32_t)den;
  const uint32_t g = ((uint32_t)((fg >> 5) & 0x3Fu) * (uint32_t)num +
                      (uint32_t)((bg >> 5) & 0x3Fu) * (uint32_t)inv) /
                     (uint32_t)den;
  const uint32_t b = ((uint32_t)(fg & 0x1Fu) * (uint32_t)num +
                      (uint32_t)(bg & 0x1Fu) * (uint32_t)inv) /
                     (uint32_t)den;
  return (uint16_t)((r << 11) | (g << 5) | b);
}

void gfx_wave_graph(const UiSurface* surface, int x, int y, int w, int h,
                    const uint8_t* samples, int count, uint16_t color,
                    uint16_t bg) {
  if (surface == NULL || samples == NULL || count < 2 || w <= 0 || h <= 0) {
    return;
  }
  if (count > 32) {
    count = 32;
  }
  /* 8 级渐隐色，靠近曲线最亮、越往下越淡。 */
  static const int kFade[8] = {32, 24, 18, 13, 9, 6, 3, 1};
  uint16_t shades[8];
  for (int i = 0; i < 8; ++i) {
    shades[i] = mix565(color, bg, kFade[i], 100);
  }

  const int bottom = y + h - 1;
  const int span = h - 1;
  /* 逐列填充发光，保证任意采样密度下都没有横向空隙。 */
  for (int col = 0; col < w; ++col) {
    const int index = (col * (count - 1)) / (w > 1 ? (w - 1) : 1);
    int value = samples[index];
    if (value > 100) {
      value = 100;
    }
    int top = bottom - (value * span) / 100;
    if (top < y) {
      top = y;
    }
    const int glow = bottom - top;
    for (int yy = top + 1; yy <= bottom; ++yy) {
      int shade = 0;
      if (glow > 0) {
        shade = ((yy - top) * 8) / glow;
        if (shade > 7) {
          shade = 7;
        }
      }
      put_pixel(surface, x + col, yy, shades[shade]);
    }
  }

  int16_t points[32 * 2];
  for (int i = 0; i < count; ++i) {
    int value = samples[i];
    if (value > 100) {
      value = 100;
    }
    points[i * 2] = (int16_t)(x + (i * (w - 1)) / (count - 1));
    points[i * 2 + 1] = (int16_t)(bottom - (value * span) / 100);
  }
  gfx_polyline(surface, points, count, color);
}

void gfx_polyline(const UiSurface* surface, const int16_t* points, int count,
                  uint16_t color) {
  if (surface == NULL || points == NULL || count < 2) {
    return;
  }
  for (int i = 1; i < count; ++i) {
    line(surface, points[(i - 1) * 2], points[(i - 1) * 2 + 1], points[i * 2],
         points[i * 2 + 1], color);
  }
}
