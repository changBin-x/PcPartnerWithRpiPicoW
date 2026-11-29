"""PC Partner 极简省钱 2 件套外壳 (v2 Lite) 全参数化 FreeCAD 建模脚本.

本脚本严格面向「最简结构、极致省钱、100% 绝对零支撑、简单美观」设计：
  - 仅 2 个单色 3D 打印零件（一体 15° 极简主壳 + 平板多功能后盖）；
  - 内部屏幕与倒扣带排针 Pico W 全靠卡槽/导轨 0 螺丝定位，合盖后自动压紧；
  - 背面仅 2 颗隐藏 M2.5×8 沉头自攻螺丝（免热熔铜母、免配重、免脚垫）；
  - 顶面开精致圆孔直露市售 6×6 带帽轻触微动开关，零额外打印件；
  - 导出 STL 已自动摆正到 100% 零支撑最佳打印朝向（主壳 15° 前脸贴热床）。
"""

import math
import os

import FreeCAD as App
import MeshPart
import Part


# ==============================================================================
# 1. 全局参数配置表（实测屏幕游标卡尺后修改此处即可一键重算）
# ==============================================================================
PARAMS = {
    # 极简 15° 单斜梯形外形
    "tilt_deg": 15.0,          # 屏幕后仰黄金可视角（度）
    "w_outer": 44.0,           # 整机总宽 (mm)
    "y_fbot": 34.0,            # 斜前脸底缘 Y 坐标 (mm)
    "y_back": -34.0,           # 后盖外表面 Y 坐标，总深 = 68.0 mm
    "l_front": 66.0,           # 斜前脸长度，总高 ≈ 63.75 mm
    "wall": 2.2,               # 最小壁厚 (mm)
    "front_t": 3.1,            # 斜前面板厚（与液晶玻璃 3.1 mm 齐平）
    "back_t": 2.2,             # 后盖平板厚 (mm)
    "clear_fit": 0.22,         # FDM 单边配合间隙 (mm)

    # 1.8" ST7735S 8-pin 窄板屏幕参数（齐平贴面 Flush-Mount）
    "scr_pcb_w": 35.0,         # 屏幕 PCB 宽 (mm)
    "scr_pcb_h": 56.0,         # 屏幕 PCB 高 (mm)
    "scr_pcb_t": 1.6,          # 屏幕 PCB 厚 (mm)
    "scr_glass_w": 33.8,       # 液晶玻璃外框宽 (mm)
    "scr_glass_h": 45.2,       # 液晶玻璃外框高 (mm)
    "scr_glass_t": 3.05,       # 液晶玻璃突出 PCB 正面高度 (mm)
    "scr_glass_offset_y": 0.5, # 玻璃相对 PCB 中心向上偏移 (mm)

    # Raspberry Pi Pico W（倒扣贴底，40 排针朝上）
    "pico_w": 21.0,            # Pico W 宽 (mm)
    "pico_l": 51.0,            # Pico W 长 (mm)
    "pico_t": 1.0,             # Pico W PCB 厚 (mm)
    "pico_rail_h": 3.8,        # 底板内面到倒扣 Pico 底面的支撑高（Z_pcb=6.0 mm）

    # 2 颗隐藏 M2.5×8 沉头自攻螺丝（位于左右内壁中上部）
    "screw_x": 16.6,           # 螺丝中心 X (mm)
    "screw_z": 42.0,           # 螺丝中心 Z (mm)
    "m25_pilot_d": 2.15,       # M2.5 自攻底孔直径 (mm)
    "m25_clear_d": 2.8,        # 后盖 M2.5 过孔直径 (mm)
    "m25_csk_d": 5.4,          # 沉头锥窝外径 (mm)
    "m25_csk_h": 1.6,          # 沉头锥窝深度 (mm)

    # 顶部 GP15 市售 6×6 带帽轻触微动开关（直露 Φ5.8 mm 成品小圆帽）
    "key_x": 10.0,             # 按键中心 X (mm)
    "key_y": 2.0,              # 按键中心 Y (mm)
    "key_hole_d": 6.6,         # 顶壁圆孔直径（适配 Φ5.8 mm 成品圆帽）
}

# 单色暖米白极简方案（FreeCAD 视口展示色）
COLORS_LITE = {
    "main_body": (0.902, 0.875, 0.820),   # #E6DFD1 暖米白哑光 PLA
    "back_cover": (0.867, 0.839, 0.780),  # 同色一体后盖（微差便于区分接缝）
    "ref_pico": (0.059, 0.420, 0.227),    # Pico W 绿色参考 PCB
    "ref_tft": (0.086, 0.267, 0.533),     # 1.8" 屏幕蓝色参考 PCB
    "ref_switch": (0.941, 0.353, 0.157),  # 市售 6×6 轻触开关+橙色成品帽
}


def compute_derived(p):
    """根据全局参数计算派生几何锚点."""
    tilt_rad = math.radians(p["tilt_deg"])
    cos_t = math.cos(tilt_rad)
    sin_t = math.sin(tilt_rad)
    tan_t = math.tan(tilt_rad)
    z_ftop = p["l_front"] * cos_t
    y_ftop = p["y_fbot"] - p["l_front"] * sin_t
    y_fmid = p["y_fbot"] - (p["l_front"] / 2.0) * sin_t
    z_fmid = (p["l_front"] / 2.0) * cos_t
    y_join = p["y_back"] + p["back_t"]          # 主壳与后盖分型面 Y = -31.8
    # Pico W 中心 Y：后端在 -31.5（距后盖内面留 0.3 mm），前端在 +19.5
    pico_center_y = -6.0
    pico_pcb_z = p["wall"] + p["pico_rail_h"]   # 2.2 + 3.8 = 6.0 mm
    return {
        "tilt_rad": tilt_rad,
        "cos_t": cos_t,
        "sin_t": sin_t,
        "tan_t": tan_t,
        "z_ftop": z_ftop,
        "y_ftop": y_ftop,
        "y_fmid": y_fmid,
        "z_fmid": z_fmid,
        "y_join": y_join,
        "pico_center_y": pico_center_y,
        "pico_pcb_z": pico_pcb_z,
    }


def make_yz_prism(pts_yz, x_min, x_max):
    """用 YZ 平面闭合点列沿 X 轴从 x_min 拉伸至 x_max 生成 BRep 实体."""
    vecs = [App.Vector(x_min, y, z) for (y, z) in pts_yz]
    vecs.append(vecs[0])
    face = Part.Face(Part.Wire(Part.makePolygon(vecs)))
    return face.extrude(App.Vector(x_max - x_min, 0.0, 0.0))


def make_rounded_xy_prism(cx, cy, w, h, r, z_min, z_max):
    """在 XY 平面绘制 G1 连续圆角矩形并沿 Z 轴从 z_min 拉伸至 z_max."""
    hw = w / 2.0
    hh = h / 2.0
    r = min(r, hw - 0.05, hh - 0.05)
    pts = [
        App.Vector(cx - hw + r, cy - hh, z_min),
        App.Vector(cx + hw - r, cy - hh, z_min),
        App.Vector(cx + hw, cy - hh + r, z_min),
        App.Vector(cx + hw, cy + hh - r, z_min),
        App.Vector(cx + hw - r, cy + hh, z_min),
        App.Vector(cx - hw + r, cy + hh, z_min),
        App.Vector(cx - hw, cy + hh - r, z_min),
        App.Vector(cx - hw, cy - hh + r, z_min),
    ]
    c_br = App.Vector(cx + hw - r, cy - hh + r, z_min)
    c_tr = App.Vector(cx + hw - r, cy + hh - r, z_min)
    c_tl = App.Vector(cx - hw + r, cy + hh - r, z_min)
    c_bl = App.Vector(cx - hw + r, cy - hh + r, z_min)
    diag = r * math.sqrt(0.5)
    edges = [
        Part.makeLine(pts[0], pts[1]),
        Part.Arc(pts[1], c_br + App.Vector(diag, -diag, 0), pts[2]).toShape(),
        Part.makeLine(pts[2], pts[3]),
        Part.Arc(pts[3], c_tr + App.Vector(diag, diag, 0), pts[4]).toShape(),
        Part.makeLine(pts[4], pts[5]),
        Part.Arc(pts[5], c_tl + App.Vector(-diag, diag, 0), pts[6]).toShape(),
        Part.makeLine(pts[6], pts[7]),
        Part.Arc(pts[7], c_bl + App.Vector(-diag, -diag, 0), pts[0]).toShape(),
    ]
    face = Part.Face(Part.Wire(edges))
    return face.extrude(App.Vector(0.0, 0.0, z_max - z_min))


def make_front_placement(p, d):
    """生成从 15° 斜前脸局部系（Z_p=0 为外表面，+Z_p 指向壳内）到世界系的 Placement."""
    rot = App.Rotation(App.Vector(1, 0, 0), 90.0 + p["tilt_deg"])
    origin = App.Vector(0.0, d["y_fmid"], d["z_fmid"])
    return App.Placement(origin, rot)


def build_main_body(p, d):
    """构建零件 1：一体 15° 极简斜切主壳 (MainBody)."""
    w = p["w_outer"]
    wall = p["wall"]
    ft = p["front_t"]
    y_join = d["y_join"]
    y_fbot = p["y_fbot"]
    y_ftop = d["y_ftop"]
    z_ftop = d["z_ftop"]

    # 1. 外壳梯形棱柱 + 顶面侧棱 1.5 mm 圆角（保持底面与后分型面平整锐利）
    outer = make_yz_prism(
        [(y_join, 0.0), (y_fbot, 0.0), (y_ftop, z_ftop), (y_join, z_ftop)],
        -w / 2.0,
        w / 2.0,
    )
    fillet_edges = [
        e for e in outer.Edges
        if abs(e.BoundBox.ZMin - z_ftop) < 0.1
        and abs(e.BoundBox.ZMax - z_ftop) < 0.1
        and abs(e.BoundBox.XMax - e.BoundBox.XMin) < 0.1
    ]
    if fillet_edges:
        try:
            outer = outer.makeFillet(1.5, fillet_edges)
        except Exception:
            pass

    # 2. 掏空内腔（左右壁 2.2、底顶壁 2.2、斜前壁 3.1，后背 Y=y_join 完全敞开）
    y_in_bot = y_fbot - ft / d["cos_t"] - wall * d["tan_t"]
    y_in_top = y_fbot - ft / d["cos_t"] - (z_ftop - wall) * d["tan_t"]
    cav = make_yz_prism(
        [
            (y_join - 1.0, wall),
            (y_in_bot, wall),
            (y_in_top, z_ftop - wall),
            (y_join - 1.0, z_ftop - wall),
        ],
        -(w / 2.0 - wall),
        (w / 2.0 - wall),
    )
    body = outer.cut(cav).removeSplitter()

    # 3. 斜前脸齐平开窗 + 0 螺丝 U 形屏幕限位围框（局部系构造后映射到 15° 斜前脸）
    f_pl = make_front_placement(p, d)
    # 齐平玻璃嵌穿直通窗（34.3 × 45.7 mm，容差 +0.25 mm/边）
    win_cut = make_rounded_xy_prism(
        0.0, p["scr_glass_offset_y"],
        p["scr_glass_w"] + 0.5, p["scr_glass_h"] + 0.5, 0.8,
        -1.0, ft + 1.0,
    )
    win_cut.Placement = f_pl
    body = body.cut(win_cut)

    # 屏幕 PCB 限位围框（容纳 35.4 × 56.4 mm PCB，外框宽 38.6 × 高 59.6 mm，向壳内凸起 2.2 mm）
    pcb_pocket_w = p["scr_pcb_w"] + 0.45
    pcb_pocket_h = p["scr_pcb_h"] + 0.45
    frame_outer = make_rounded_xy_prism(0.0, 0.0, pcb_pocket_w + 3.0, pcb_pocket_h + 3.0, 1.2, ft - 0.1, ft + 2.2)
    frame_inner = make_rounded_xy_prism(0.0, 0.0, pcb_pocket_w, pcb_pocket_h, 0.6, ft - 0.5, ft + 2.8)
    frame = frame_outer.cut(frame_inner)
    # 底部排针避让豁口（让 8 针焊盘区域与排针完全不受压）
    pin_relief = Part.makeBox(24.0, 8.0, 4.0, App.Vector(-12.0, -pcb_pocket_h / 2.0 - 3.0, ft - 0.2))
    frame = frame.cut(pin_relief)
    frame.Placement = f_pl
    body = body.fuse(frame)

    # 4. 倒扣 Pico W 滑入式双导轨（长在底板内面 Z=wall=2.2，前端 Y=+19.55 止位，后端敞开滑入）
    py_c = d["pico_center_y"]
    pico_y_max = py_c + p["pico_l"] / 2.0          # +19.5 mm
    rail_y_start = y_join + 2.6                    # -29.2 mm（留 2.6 mm 避让后盖嵌入式唇边）
    rail_len = pico_y_max - rail_y_start           # 48.7 mm
    rail_x_in = p["pico_w"] / 2.0 + 0.25           # 10.75 mm（内侧夹持半宽）
    rail_x_out = 13.6                              # 导轨外缘半宽
    for sign in (-1.0, 1.0):
        # 导轨底座支撑肩（Z: 2.2 -> 6.0，托住 Pico PCB 两长边，宽 1.6 mm）
        x_sup_in = p["pico_w"] / 2.0 - 1.35        # 9.15 mm（避开 Pico 排针外边缘 10.14? Wait: 排针中心 8.89 + 1.25 = 10.14!）
        # Pico 排针塑壳在 X=±7.64..±10.14（PCB 上表面即 Z=7.0..15.5），下表面贴导轨无排针阻挡！
        # 为防底面焊锡点碰撞，支撑肩只托住最外侧 1.1 mm (X ∈ [9.4, 10.75])
        x0 = (9.4 if sign > 0 else -rail_x_out)
        x1 = (rail_x_out if sign > 0 else -9.4)
        sup = Part.makeBox(x1 - x0, rail_len, p["pico_rail_h"] + 0.2,
                           App.Vector(x0, rail_y_start, wall - 0.2))
        # 导轨外侧限位墙（Z: 6.0 -> 7.4，夹持 1.0 mm 厚 PCB 左右边缘）
        wx0 = (rail_x_in if sign > 0 else -rail_x_out)
        wx1 = (rail_x_out if sign > 0 else -rail_x_in)
        wall_rail = Part.makeBox(wx1 - wx0, rail_len + 1.2, 1.6,
                                 App.Vector(wx0, rail_y_start, wall + p["pico_rail_h"] - 0.2))
        body = body.fuse(sup).fuse(wall_rail)

    # Pico 前端左右对称小挡块（位于 X=±(9.4..13.6), Y=19.55..20.5，完全避开屏幕居中排针 X∈[-9.2, 9.2]）
    for sign in (-1.0, 1.0):
        sx0 = 9.4 if sign > 0 else -rail_x_out
        sx1 = rail_x_out if sign > 0 else -9.4
        stop = Part.makeBox(sx1 - sx0, 1.1, p["pico_rail_h"] + 1.5,
                            App.Vector(sx0, pico_y_max + 0.05, wall - 0.2))
        body = body.fuse(stop)

    # 5. 顶面市售 6×6 带帽微动开关集成卡槽（+Y 侧带 45° 斜坡，正面朝下打印 100% 零悬空且避让屏幕 PCB）
    kx = p["key_x"]
    ky = p["key_y"]
    sw_top_z = z_ftop - wall - 0.6
    sw_bot_z = sw_top_z - 4.2
    sw_block = Part.makeBox(
        10.2,
        10.2,
        (z_ftop - wall + 0.4) - sw_bot_z,
        App.Vector(kx - 5.1, ky - 5.1, sw_bot_z),
    )
    ramp_h = (z_ftop - wall) - sw_bot_z
    sw_ramp = make_yz_prism(
        [
            (ky + 5.0, sw_bot_z),
            (ky + 5.0 + ramp_h, z_ftop - wall + 0.3),
            (ky + 5.0, z_ftop - wall + 0.3),
        ],
        kx - 5.1,
        kx + 5.1,
    )
    body = body.fuse(sw_block).fuse(sw_ramp)
    # 挖 6.3×6.3 mm 微动容纳槽 + 底部走线口 + 顶部 Φ6.6 mm 圆帽通孔
    sw_pocket = Part.makeBox(
        6.3, 6.3, 4.0,
        App.Vector(kx - 3.15, ky - 3.15, sw_bot_z + 0.3),
    )
    sw_wire_cut = Part.makeBox(
        4.4, 8.0, 2.5,
        App.Vector(kx - 2.2, ky - 7.5, sw_bot_z - 0.5),
    )
    key_hole = Part.makeCylinder(
        p["key_hole_d"] / 2.0,
        wall + 2.0,
        App.Vector(kx, ky, z_ftop - wall - 1.0),
    )
    body = body.cut(sw_pocket).cut(sw_wire_cut).cut(key_hole)

    # 6. 2 颗 M2.5 自攻螺丝柱（左右内壁中上部，+Y 端带 45° 斜坡融进侧壁确保 0 支撑）
    sx = p["screw_x"]
    sz = p["screw_z"]
    for sign in (-1.0, 1.0):
        cx = sign * sx
        boss = Part.makeCylinder(3.1, 10.0, App.Vector(cx, y_join, sz), App.Vector(0, 1, 0))
        # 横向连筋深入侧壁半壁厚，彻底融为单一实体并消除悬空
        side_in = sign * (w / 2.0 - wall / 2.0)
        x_rib0 = min(cx, side_in)
        x_rib1 = max(cx, side_in)
        rib = Part.makeBox(x_rib1 - x_rib0, 10.0, 6.2,
                           App.Vector(x_rib0, y_join, sz - 3.1))
        # +Y 端 45° 锥坡过渡（在正面朝下打印时防止水平悬空）
        cone_slope = Part.makeCone(3.1, 0.4, 3.2, App.Vector(cx, y_join + 10.0, sz), App.Vector(0, 1, 0))
        body = body.fuse(boss).fuse(rib).fuse(cone_slope)

    for sign in (-1.0, 1.0):
        pilot = Part.makeCylinder(
            p["m25_pilot_d"] / 2.0, 9.5,
            App.Vector(sign * sx, y_join - 0.5, sz), App.Vector(0, 1, 0),
        )
        body = body.cut(pilot)

    # 7. 底面隐蔽 BOOTSEL 卡针孔（对准倒扣 Pico W 的 BOOTSEL 微动）
    bootsel_y = py_c - 13.5
    pin_hole = Part.makeCylinder(1.3, wall + 1.0, App.Vector(-1.5, bootsel_y, -0.5))
    pin_cham = Part.makeCone(1.85, 1.3, 0.55, App.Vector(-1.5, bootsel_y, 0.0))
    body = body.cut(pin_hole).cut(pin_cham)

    return body.removeSplitter()


def build_back_cover(p, d):
    """构建零件 2：平板多功能后盖 (BackCover)."""
    w = p["w_outer"]
    wall = p["wall"]
    bt = p["back_t"]
    fit = p["clear_fit"]
    z_ftop = d["z_ftop"]
    y_back = p["y_back"]
    y_join = d["y_join"]

    # 1. 后盖外板（外形与主壳后口完全对齐，仅顶面两横向棱做 1.5 mm 圆角）
    cover = Part.makeBox(w, bt, z_ftop, App.Vector(-w / 2.0, y_back, 0.0))
    fillet_edges = [
        e for e in cover.Edges
        if abs(e.BoundBox.ZMin - z_ftop) < 0.1
        and abs(e.BoundBox.ZMax - z_ftop) < 0.1
        and abs(e.BoundBox.XMax - e.BoundBox.XMin) < 0.1
    ]
    if fillet_edges:
        try:
            cover = cover.makeFillet(1.5, fillet_edges)
        except Exception:
            pass

    # 2. 嵌入式防漏光定位唇边（避让左右 2 颗自攻柱 Z ∈ [37.5, 46.5]）
    lip_w = w - 2.0 * (wall + fit)
    lip_h = z_ftop - 2.0 * (wall + fit)
    lip_outer = Part.makeBox(lip_w, 2.2, lip_h, App.Vector(-lip_w / 2.0, y_join - 0.1, wall + fit))
    lip_inner = Part.makeBox(lip_w - 3.6, 3.0, lip_h - 3.6,
                             App.Vector(-(lip_w / 2.0 - 1.8), y_join - 0.4, wall + fit + 1.8))
    lip = lip_outer.cut(lip_inner)
    boss_clear = Part.makeBox(w, 4.0, 9.0, App.Vector(-w / 2.0, y_join - 0.5, p["screw_z"] - 4.5))
    lip = lip.cut(boss_clear)
    cover = cover.fuse(lip)

    # 3. Pico W 后端止退凸台（Y 伸至 -31.55，插拔 USB 线时稳稳顶住 Pico PCB 后缘）
    for bx in (-7.2, 7.2):
        stop_tab = Part.makeBox(3.0, 0.35, 2.4, App.Vector(bx - 1.5, y_join - 0.1, d["pico_pcb_z"] - 0.7))
        cover = cover.fuse(stop_tab)

    # 4. 上部双道杜邦防脱压筋（在 Z=32.5 处向内伸 20 mm，压住杜邦线弧防快递脱线）
    for rx in (-8.89, 8.89):
        ret_rib = Part.makeBox(2.4, 20.0, 2.6, App.Vector(rx - 1.2, y_join - 0.1, 32.5))
        cover = cover.fuse(ret_rib)

    # 5. 底部居中 Micro-USB 水平直插口 (13.0 × 8.2 mm，贯穿外板与内唇边)
    usb_hole = make_rounded_xy_prism(0.0, 0.0, 13.0, 8.2, 2.5, 0.0, bt + 4.5)
    usb_hole.rotate(App.Vector(0, 0, 0), App.Vector(1, 0, 0), -90.0)
    usb_hole.translate(App.Vector(0.0, y_back - 1.0, 5.0))
    cover = cover.cut(usb_hole)

    # 6. 2 颗隐藏 M2.5 沉头自攻丝孔（背面沉头锥窝与背板齐平）
    for sign in (-1.0, 1.0):
        cx = sign * p["screw_x"]
        sz = p["screw_z"]
        thru = Part.makeCylinder(p["m25_clear_d"] / 2.0, bt + 2.0,
                                 App.Vector(cx, y_back - 1.0, sz), App.Vector(0, 1, 0))
        csk = Part.makeCone(p["m25_csk_d"] / 2.0, p["m25_clear_d"] / 2.0, p["m25_csk_h"],
                            App.Vector(cx, y_back, sz), App.Vector(0, 1, 0))
        cover = cover.cut(thru).cut(csk)

    return cover.removeSplitter()


def build_reference_electronics(p, d):
    """构建 2 个内部电子件与 1 颗微动开关参考体（用于干涉校验与装配可视化）."""
    py_c = d["pico_center_y"]
    pz = d["pico_pcb_z"]
    pico_pcb = Part.makeBox(p["pico_w"], p["pico_l"], p["pico_t"],
                            App.Vector(-p["pico_w"] / 2.0, py_c - p["pico_l"] / 2.0, pz))
    hdr_l = Part.makeBox(2.5, 50.8, 8.5, App.Vector(-8.89 - 1.25, py_c - 25.4, pz + p["pico_t"]))
    hdr_r = Part.makeBox(2.5, 50.8, 8.5, App.Vector(8.89 - 1.25, py_c - 25.4, pz + p["pico_t"]))
    usb_sock = Part.makeBox(7.6, 5.8, 2.8, App.Vector(-3.8, py_c - p["pico_l"] / 2.0 - 0.8, pz - 2.8))
    ref_pico = pico_pcb.fuse(hdr_l).fuse(hdr_r).fuse(usb_sock)

    ft = p["front_t"]
    tft_pcb = Part.makeBox(
        p["scr_pcb_w"], p["scr_pcb_h"], p["scr_pcb_t"],
        App.Vector(-p["scr_pcb_w"] / 2.0, -p["scr_pcb_h"] / 2.0, ft + 0.05),
    )
    tft_glass = Part.makeBox(
        p["scr_glass_w"], p["scr_glass_h"], p["scr_glass_t"],
        App.Vector(
            -p["scr_glass_w"] / 2.0,
            p["scr_glass_offset_y"] - p["scr_glass_h"] / 2.0,
            ft + 0.05 - p["scr_glass_t"],
        ),
    )
    ref_tft = tft_pcb.fuse(tft_glass)
    ref_tft.Placement = make_front_placement(p, d)

    # 市售 6×6×9.5 带帽轻触微动开关参考体
    sw_top_z = d["z_ftop"] - p["wall"] - 0.6
    sw_body = Part.makeBox(6.0, 6.0, 3.5, App.Vector(p["key_x"] - 3.0, p["key_y"] - 3.0, sw_top_z - 3.5))
    sw_cap = Part.makeCylinder(2.9, 5.2, App.Vector(p["key_x"], p["key_y"], sw_top_z))
    ref_sw = sw_body.fuse(sw_cap)
    return ref_pico, ref_tft, ref_sw


def export_stl(shape, filepath):
    """以高精度网格参数（弦误差 0.05 mm）导出可直接切片的 STL 文件."""
    mesh = MeshPart.meshFromShape(
        Shape=shape,
        LinearDeflection=0.05,
        AngularDeflection=0.1,
        Relative=False,
    )
    mesh.write(filepath)
    return mesh.CountFacets


def orient_main_body_for_print(shape, p, d):
    """将主壳绕 X 轴旋转使 15° 斜前脸正面朝下贴 Z=0 热床，实现 100% 绝对零支撑打印."""
    s = shape.copy()
    # make_front_placement 将局部 Z_p=0 映射到斜前脸；其逆变换恰好把斜前脸压平到 Z=0 且壳体长在 +Z！
    s.transformShape(make_front_placement(p, d).inverse().toMatrix())
    bb = s.BoundBox
    s.translate(App.Vector(-(bb.XMin + bb.XMax) / 2.0, -(bb.YMin + bb.YMax) / 2.0, -bb.ZMin))
    return s


def orient_back_cover_for_print(shape):
    """将后盖绕 X 轴旋转 +90° 使平整背面贴 Z=0 热床，唇边与压筋向上生长实现 0 支撑打印."""
    s = shape.copy()
    s.rotate(App.Vector(0, 0, 0), App.Vector(1, 0, 0), 90.0)
    bb = s.BoundBox
    s.translate(App.Vector(-(bb.XMin + bb.XMax) / 2.0, -(bb.YMin + bb.YMax) / 2.0, -bb.ZMin))
    return s


def run_build(out_dir=r"d:\Projects\pc_partner\enclosure"):
    """主构建入口：建文档、生成 2 件套、跑全量干涉检测、导出 FCStd/STL/STEP."""
    os.makedirs(out_dir, exist_ok=True)
    stl_dir = os.path.join(out_dir, "stl")
    step_dir = os.path.join(out_dir, "step")
    os.makedirs(stl_dir, exist_ok=True)
    os.makedirs(step_dir, exist_ok=True)

    doc_name = "PCPartnerEnclosure"
    if doc_name in App.listDocuments():
        App.closeDocument(doc_name)
    doc = App.newDocument(doc_name)

    sheet = doc.addObject("Spreadsheet::Sheet", "Params")
    sheet.set("A1", "Parameter")
    sheet.set("B1", "Value_mm_or_deg")
    row = 2
    for k, v in PARAMS.items():
        sheet.set(f"A{row}", k)
        sheet.set(f"B{row}", str(v))
        row += 1

    d = compute_derived(PARAMS)
    print("=== 极简 2 件套 (v2 Lite) 几何锚点 ===")
    print(f"整机尺寸 W×D×H = {PARAMS['w_outer']:.1f} × {PARAMS['y_fbot'] - PARAMS['y_back']:.1f} × {d['z_ftop']:.2f} mm (tilt={PARAMS['tilt_deg']}°)")

    main_body = build_main_body(PARAMS, d)
    back_cover = build_back_cover(PARAMS, d)
    ref_pico, ref_tft, ref_sw = build_reference_electronics(PARAMS, d)

    def add_obj(name, shape, color, transparency=0):
        obj = doc.addObject("Part::Feature", name)
        obj.Shape = shape
        if App.GuiUp:
            obj.ViewObject.ShapeColor = color
            obj.ViewObject.Transparency = transparency
        return obj

    obj_body = add_obj("01_MainBody_Lite", main_body, COLORS_LITE["main_body"], 0)
    obj_back = add_obj("02_BackCover_Lite", back_cover, COLORS_LITE["back_cover"], 0)
    add_obj("Ref_PicoW_Inverted", ref_pico, COLORS_LITE["ref_pico"], 35)
    add_obj("Ref_TFT18_Flush", ref_tft, COLORS_LITE["ref_tft"], 35)
    add_obj("Ref_TactSwitch_Cap", ref_sw, COLORS_LITE["ref_switch"], 0)
    doc.recompute()

    # 1. BRep 实体有效性、水密性与耗材省钱对比
    print("\n=== 1. 零件实体有效性、水密性与体积对比 ===")
    main_print = orient_main_body_for_print(main_body, PARAMS, d)
    back_print = orient_back_cover_for_print(back_cover)
    printable = [
        ("01_main_body", main_body, main_print),
        ("02_back_cover", back_cover, back_print),
    ]
    total_vol = 0.0
    for fname, _, p_shape in printable:
        valid = p_shape.isValid()
        solids = len(p_shape.Solids)
        vol_cm3 = p_shape.Volume / 1000.0
        total_vol += vol_cm3
        bb = p_shape.BoundBox
        print(f"  {fname}: valid={valid}, solids={solids}, vol={vol_cm3:.2f} cm³, "
              f"solid_mass≈{vol_cm3 * 1.24:.1f}g, "
              f"print_bbox={bb.XLength:.1f}×{bb.YLength:.1f}×{bb.ZLength:.1f} mm")
        if not valid or solids != 1:
            raise RuntimeError(f"零件 {fname} 校验失败: valid={valid}, solids={solids}")

    print(f"  极简 2 件总实体体积: {total_vol:.2f} cm³ (较原 4 件套 56.39 cm³ 降耗 {(1 - total_vol / 56.39) * 100:.1f}%)")

    # 2. 全量布尔干涉自动校核
    print("\n=== 2. 装配体两两布尔干涉自动校核 ===")
    pairs = [
        ("MainBody vs BackCover", main_body, back_cover),
        ("MainBody vs Ref_PicoW", main_body, ref_pico),
        ("MainBody vs Ref_TFT18", main_body, ref_tft),
        ("MainBody vs Ref_TactSw", main_body, ref_sw),
        ("BackCover vs Ref_PicoW", back_cover, ref_pico),
        ("BackCover vs Ref_TFT18", back_cover, ref_tft),
        ("Ref_PicoW vs Ref_TFT18", ref_pico, ref_tft),
    ]
    max_interf = 0.0
    for label, s1, s2 in pairs:
        vol = s1.common(s2).Volume
        max_interf = max(max_interf, vol)
        status = "PASS (零干涉)" if vol < 0.05 else f"WARN ({vol:.4f} mm³)"
        print(f"  {label:<26}: {vol:.4f} mm³ -> {status}")

    # 3. 导出 FCStd、已摆正 0 支撑打印朝向的 STL 与 STEP
    fcstd_path = os.path.join(out_dir, "pc_partner_enclosure.FCStd")
    doc.saveAs(fcstd_path)

    print("\n=== 3. 导出极简 0 支撑 3D 打印文件 (STL & STEP) ===")
    for fname, _, p_shape in printable:
        stl_path = os.path.join(stl_dir, f"{fname}.stl")
        step_path = os.path.join(step_dir, f"{fname}.step")
        facets = export_stl(p_shape, stl_path)
        p_shape.exportStep(step_path)
        print(f"  导出 {fname}.stl ({facets} 三角面) + .step 完成")

    asm_step = os.path.join(step_dir, "pc_partner_enclosure_assembly.step")
    Part.export([obj_body, obj_back], asm_step)
    print(f"  导出总装配 STEP: {asm_step}")
    print(f"  保存 FreeCAD 工程: {fcstd_path}")
    print(f"\nBUILD_DONE | max_interference={max_interf:.4f} mm³")
    return doc


if __name__ == "__main__":
    run_build()
