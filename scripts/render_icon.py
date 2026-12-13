# -*- coding: utf-8 -*-
"""Aulos 应用图标超采样矢量渲染脚本（现代极简几何风：冷调石墨底 + 银白双管 A + 冰蓝声波）。

构图坐标系（512x512 基准，与 static/loading.html 内联 SVG 严格同源）：
- 底板：512x512 超椭圆圆角矩形（R=114），冷调深石墨渐变 + 顶部微光内描边 + 核心冰蓝氛围光晕
- 双管 A 字：两支平顶平底微锥度斜管，顶端保留 8px 精密哨口中缝，向下外展构成稳健的几何字母 A
- 声学横桥：位于光学中心偏下（y=278..306）的冰蓝发光横梁，衔接双管内壁构成 A 字横画
- 谐波声弧：以 (256, 254) 为圆心的内外双层对称冰蓝圆弧（r=158 / r=196），呼应双管声律意象

通过 4x 超采样（2048x2048 母版）抗锯齿下采样生成全套桌面端与 Web 端图标资产。
"""
from __future__ import annotations

import math
import shutil
from pathlib import Path
from PIL import Image, ImageChops, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parent.parent
S = 512.0
R = 114.0

# ---- 调色板：冷调石墨暗底 + 银白阳极金属双管 + 冰蓝声波 ----
BG_TOP = (32, 35, 44)       # #20232C 顶部微冷板岩灰
BG_MID = (20, 22, 28)       # #14161C 中段深石墨（对齐 app.css --bg #18181c / --bg-side #151519）
BG_BOT = (12, 13, 18)       # #0C0D12 底部深邃暗底

GLOW_TOP = (164, 190, 240)  # 顶部棚灯微光
GLOW_CORE = (84, 150, 255)  # 声学横桥冰蓝核心辉光

# 左管（主受光银白）与右管（次受光冷银）渐变，塑造利落几何分面感
PIPE_L_TOP = (252, 253, 255)
PIPE_L_MID = (224, 232, 244)
PIPE_L_BOT = (168, 182, 204)

PIPE_R_TOP = (238, 244, 252)
PIPE_R_MID = (198, 211, 230)
PIPE_R_BOT = (142, 158, 184)

# 声学横桥与两侧声波弧（冰蓝 → 电光蓝）
BRIDGE_TOP = (176, 220, 255)
BRIDGE_BOT = (72, 136, 248)
WAVE_TOP = (166, 216, 255)
WAVE_BOT = (76, 138, 248)


def lerp(a: tuple[int, ...], b: tuple[int, ...], t: float) -> tuple[int, ...]:
    t = max(0.0, min(1.0, t))
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(len(a)))


def multi_lerp(stops: list[tuple[float, tuple[int, int, int]]], t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    for i in range(len(stops) - 1):
        t0, c0 = stops[i]
        t1, c1 = stops[i + 1]
        if t <= t1 or i == len(stops) - 2:
            local = (t - t0) / max(t1 - t0, 1e-6)
            return lerp(c0, c1, local)  # type: ignore[return-value]
    return stops[-1][1]


def make_squircle_mask(size: int, radius: float, inset: float = 0.0) -> Image.Image:
    mask = Image.new("L", (size, size), 0)
    d = ImageDraw.Draw(mask)
    d.rounded_rectangle(
        [inset, inset, size - 1 - inset, size - 1 - inset],
        radius=max(1.0, radius - inset),
        fill=255,
    )
    return mask


def add_radial_glow(
    base: Image.Image,
    cx: float,
    cy: float,
    radius: float,
    color: tuple[int, int, int],
    max_alpha: int,
    power: float = 2.0,
) -> None:
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    steps = 72
    for i in range(steps, 0, -1):
        t = i / steps
        a = int(round(max_alpha * ((1.0 - t) ** power)))
        if a <= 0:
            continue
        r = radius * t
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=color + (a,))
    base.alpha_composite(layer)


def make_vertical_gradient(
    size: int,
    stops: list[tuple[float, tuple[int, int, int]]],
    alpha: int = 255,
    y_min: float = 0.0,
    y_max: float | None = None,
) -> Image.Image:
    if y_max is None:
        y_max = float(size)
    strip = Image.new("RGBA", (1, size), (0, 0, 0, 0))
    px = strip.load()
    span = max(y_max - y_min, 1.0)
    for y in range(size):
        t = (y - y_min) / span
        px[0, y] = multi_lerp(stops, t) + (alpha,)
    return strip.resize((size, size), Image.Resampling.NEAREST)


def composite_masked(base: Image.Image, fill_img: Image.Image, mask: Image.Image) -> None:
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    layer.paste(fill_img, (0, 0), mask)
    base.alpha_composite(layer)


def draw_arc_mask(
    size: int,
    cx: float,
    cy: float,
    r: float,
    deg_start: float,
    deg_end: float,
    stroke_w: float,
) -> Image.Image:
    mask = Image.new("L", (size, size), 0)
    d = ImageDraw.Draw(mask)
    steps = max(96, int(abs(deg_end - deg_start) * 3))
    pts: list[tuple[float, float]] = []
    for i in range(steps + 1):
        ang = math.radians(deg_start + (deg_end - deg_start) * (i / steps))
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    hw = stroke_w / 2.0
    for i in range(len(pts) - 1):
        d.line([pts[i], pts[i + 1]], fill=255, width=int(round(stroke_w)))
    for x, y in pts[::2] + [pts[-1]]:
        d.ellipse([x - hw, y - hw, x + hw, y + hw], fill=255)
    return mask


def rounded_polygon_mask(
    size: int,
    pts: list[tuple[float, float]],
    corner_r: float,
) -> Image.Image:
    """对任意凸四边形计算精确内切圆弧导角，生成平顶平底利落几何斜管遮罩。"""
    n = len(pts)
    arc_points: list[tuple[float, float]] = []
    for i in range(n):
        p_prev = pts[(i - 1) % n]
        p_curr = pts[i]
        p_next = pts[(i + 1) % n]

        v1x, v1y = p_prev[0] - p_curr[0], p_prev[1] - p_curr[1]
        v2x, v2y = p_next[0] - p_curr[0], p_next[1] - p_curr[1]
        l1 = math.hypot(v1x, v1y)
        l2 = math.hypot(v2x, v2y)
        u1x, u1y = v1x / l1, v1y / l1
        u2x, u2y = v2x / l2, v2y / l2

        dot = max(-0.999, min(0.999, u1x * u2x + u1y * u2y))
        half_angle = math.acos(dot) / 2.0
        dist = corner_r / math.tan(half_angle)
        dist = min(dist, l1 * 0.45, l2 * 0.45)
        actual_r = dist * math.tan(half_angle)

        t1 = (p_curr[0] + u1x * dist, p_curr[1] + u1y * dist)
        t2 = (p_curr[0] + u2x * dist, p_curr[1] + u2y * dist)

        bx, by = u1x + u2x, u1y + u2y
        bl = math.hypot(bx, by)
        bux, buy = bx / bl, by / bl
        center_dist = actual_r / math.sin(half_angle)
        cx = p_curr[0] + bux * center_dist
        cy = p_curr[1] + buy * center_dist

        a1 = math.atan2(t1[1] - cy, t1[0] - cx)
        a2 = math.atan2(t2[1] - cy, t2[0] - cx)
        diff = (a2 - a1 + math.pi) % (2 * math.pi) - math.pi
        steps = 20
        for s in range(steps + 1):
            ang = a1 + diff * (s / steps)
            arc_points.append((cx + actual_r * math.cos(ang), cy + actual_r * math.sin(ang)))

    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).polygon(arc_points, fill=255)
    return mask


def render_master(canvas_size: int = 2048) -> Image.Image:
    k = canvas_size / S
    img = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))

    # 1. 石墨底板 + 棚灯光晕 + 中央冰蓝声波光晕
    bg_grad = make_vertical_gradient(
        canvas_size,
        [(0.0, BG_TOP), (0.54, BG_MID), (1.0, BG_BOT)],
    )
    chassis_mask = make_squircle_mask(canvas_size, R * k)
    composite_masked(img, bg_grad, chassis_mask)

    glow_canvas = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    add_radial_glow(glow_canvas, 256 * k, 68 * k, 320 * k, GLOW_TOP, max_alpha=28, power=1.9)
    add_radial_glow(glow_canvas, 256 * k, 282 * k, 240 * k, GLOW_CORE, max_alpha=52, power=2.1)
    clipped_glow = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    clipped_glow.paste(glow_canvas, (0, 0), chassis_mask)
    img.alpha_composite(clipped_glow)

    # 2. 左右双层谐波声弧（圆心 (256, 254)，与加宽后的 A 字外沿保持充足呼吸留白）
    wave_cx, wave_cy = 256 * k, 254 * k
    wave_specs = [
        (158.0, 13.5, 27.5, 226, 8.0),
        (196.0, 10.5, 18.5, 118, 5.0),
    ]
    for r_u, w_u, half_ang, alpha, blur_u in wave_specs:
        m_left = draw_arc_mask(
            canvas_size, wave_cx, wave_cy, r_u * k, 180.0 - half_ang, 180.0 + half_ang, w_u * k
        )
        m_right = draw_arc_mask(
            canvas_size, wave_cx, wave_cy, r_u * k, -half_ang, half_ang, w_u * k
        )
        m_both = ImageChops.lighter(m_left, m_right)

        bloom_mask = m_both.filter(ImageFilter.GaussianBlur(radius=blur_u * k))
        bloom_fill = make_vertical_gradient(
            canvas_size,
            [(0.0, WAVE_TOP), (1.0, WAVE_BOT)],
            alpha=int(alpha * 0.28),
            y_min=166 * k,
            y_max=346 * k,
        )
        composite_masked(img, bloom_fill, bloom_mask)

        wave_fill = make_vertical_gradient(
            canvas_size,
            [(0.0, WAVE_TOP), (1.0, WAVE_BOT)],
            alpha=alpha,
            y_min=172 * k,
            y_max=340 * k,
        )
        composite_masked(img, wave_fill, m_both)

    # 3. 声学横桥（冰蓝发光中梁 y=278..306，衔接双管内壁形成字母 A 横杠）
    bridge_x0, bridge_y0 = 190 * k, 278 * k
    bridge_x1, bridge_y1 = 322 * k, 306 * k
    bridge_mask = Image.new("L", (canvas_size, canvas_size), 0)
    ImageDraw.Draw(bridge_mask).rounded_rectangle(
        [bridge_x0, bridge_y0, bridge_x1, bridge_y1], radius=14 * k, fill=255
    )
    bridge_glow = bridge_mask.filter(ImageFilter.GaussianBlur(radius=11 * k))
    composite_masked(
        img,
        make_vertical_gradient(
            canvas_size, [(0.0, BRIDGE_TOP), (1.0, BRIDGE_BOT)], alpha=105, y_min=bridge_y0, y_max=bridge_y1
        ),
        bridge_glow,
    )
    composite_masked(
        img,
        make_vertical_gradient(
            canvas_size, [(0.0, BRIDGE_TOP), (1.0, BRIDGE_BOT)], alpha=255, y_min=bridge_y0, y_max=bridge_y1
        ),
        bridge_mask,
    )

    # 4. 平顶平底微锥度几何双管（顶端 8px 精密中缝 252..260，底部稳健张开至 130..382）
    left_quad = [
        (212 * k, 110 * k),
        (252 * k, 110 * k),
        (178 * k, 396 * k),
        (130 * k, 396 * k),
    ]
    right_quad = [
        (260 * k, 110 * k),
        (300 * k, 110 * k),
        (382 * k, 396 * k),
        (334 * k, 396 * k),
    ]
    mask_l = rounded_polygon_mask(canvas_size, left_quad, corner_r=9.0 * k)
    mask_r = rounded_polygon_mask(canvas_size, right_quad, corner_r=9.0 * k)
    mask_pipes = ImageChops.lighter(mask_l, mask_r)

    # 双管柔和投影（使银白双管浮于冰蓝横桥与暗底之上）
    shadow_mask = mask_pipes.filter(ImageFilter.GaussianBlur(radius=9.5 * k))
    shadow_layer = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    shadow_black = Image.new("RGBA", (canvas_size, canvas_size), (4, 6, 11, 135))
    shadow_layer.paste(shadow_black, (0, int(6 * k)), shadow_mask)
    clipped_shadow = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    clipped_shadow.paste(shadow_layer, (0, 0), chassis_mask)
    img.alpha_composite(clipped_shadow)

    fill_l = make_vertical_gradient(
        canvas_size,
        [(0.0, PIPE_L_TOP), (0.5, PIPE_L_MID), (1.0, PIPE_L_BOT)],
        y_min=110 * k,
        y_max=396 * k,
    )
    fill_r = make_vertical_gradient(
        canvas_size,
        [(0.0, PIPE_R_TOP), (0.5, PIPE_R_MID), (1.0, PIPE_R_BOT)],
        y_min=110 * k,
        y_max=396 * k,
    )
    composite_masked(img, fill_l, mask_l)
    composite_masked(img, fill_r, mask_r)

    # 双管精密阳极高光内沿
    for pm, alpha_hi in ((mask_l, 155), (mask_r, 115)):
        eroded = pm.filter(ImageFilter.MinFilter(size=max(3, int(round(2.2 * k)) | 1)))
        rim_m = ImageChops.subtract(pm, eroded)
        rim_grad = make_vertical_gradient(
            canvas_size,
            [(0.0, (255, 255, 255)), (0.55, (224, 236, 252)), (1.0, (162, 180, 208))],
            alpha=alpha_hi,
            y_min=110 * k,
            y_max=396 * k,
        )
        composite_masked(img, rim_grad, rim_m)

    # 5. 底板 1px 顶部微光内描边
    outer_inset = make_squircle_mask(canvas_size, R * k, inset=1.0 * k)
    inner_inset = make_squircle_mask(canvas_size, R * k, inset=2.8 * k)
    border_mask = ImageChops.subtract(outer_inset, inner_inset)
    border_grad = make_vertical_gradient(
        canvas_size,
        [(0.0, (255, 255, 255)), (0.45, (160, 176, 206)), (1.0, (96, 148, 245))],
        alpha=56,
    )
    composite_masked(img, border_grad, border_mask)

    return img


def main() -> None:
    print("Rendering 2048x2048 supersampled master icon...")
    hi = render_master(2048)

    icon_1024 = hi.resize((1024, 1024), Image.Resampling.LANCZOS)
    icon_512 = hi.resize((512, 512), Image.Resampling.LANCZOS)
    icon_256 = hi.resize((256, 256), Image.Resampling.LANCZOS)
    icon_128 = hi.resize((128, 128), Image.Resampling.LANCZOS)
    icon_32 = hi.resize((32, 32), Image.Resampling.LANCZOS)

    # 1) static/ 出厂母版与运行副本（必须逐字节一致，避免触发 server.py 旧版迁移）
    static_dir = ROOT / "static"
    out_default = static_dir / "icon-default.png"
    out_icon = static_dir / "icon.png"
    out_256 = static_dir / "icon-256.png"

    icon_512.save(out_default, format="PNG", optimize=True)
    shutil.copyfile(out_default, out_icon)
    icon_256.save(out_256, format="PNG", optimize=True)
    print(f"Saved {out_default.relative_to(ROOT)} & {out_icon.relative_to(ROOT)} (byte-identical)")
    print(f"Saved {out_256.relative_to(ROOT)}")

    # 2) website/assets/icon-default.png
    web_icon = ROOT / "website" / "assets" / "icon-default.png"
    if web_icon.parent.is_dir():
        shutil.copyfile(out_default, web_icon)
        print(f"Saved {web_icon.relative_to(ROOT)}")

    # 3) src-tauri/icons/ 全套
    tauri_icons = ROOT / "src-tauri" / "icons"
    tauri_icons.mkdir(parents=True, exist_ok=True)
    icon_32.save(tauri_icons / "32x32.png", format="PNG", optimize=True)
    icon_128.save(tauri_icons / "128x128.png", format="PNG", optimize=True)
    icon_256.save(tauri_icons / "128x128@2x.png", format="PNG", optimize=True)
    shutil.copyfile(out_default, tauri_icons / "icon.png")
    icon_1024.save(tauri_icons / "icon@2x.png", format="PNG", optimize=True)

    ico_sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    icon_1024.save(tauri_icons / "icon.ico", format="ICO", bitmap_format="bmp", sizes=ico_sizes)
    print("Saved src-tauri/icons/{32x32,128x128,128x128@2x,icon,icon@2x,icon.ico} (BMP DIB)")

    try:
        icon_1024.save(tauri_icons / "icon.icns", format="ICNS")
        print("Saved src-tauri/icons/icon.icns")
    except Exception as exc:
        print(f"Skipped icon.icns ({exc})")

    # 4) build/ 打包资源目录同步
    build_dir = ROOT / "build"
    if build_dir.is_dir():
        icon_1024.save(build_dir / "icon-1024.png", format="PNG", optimize=True)
        shutil.copyfile(tauri_icons / "icon.ico", build_dir / "icon.ico")
        print("Saved build/{icon-1024.png,icon.ico}")


if __name__ == "__main__":
    main()
