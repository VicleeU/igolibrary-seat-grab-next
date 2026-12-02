#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""空座识别诊断 —— 出问题时跑一次，看程序到底把每一格判成了什么。

和抢座时用的是同一套标定、同一套阈值，但会把「被判成什么」和「依据的四个数」
全部打印出来，并把结果画到 /tmp/seatvision_diag.png 上：

    绿圈 = 判成空座    红点 = 判成有人/暂离等占用    蓝叉 = 特征太弱，直接被当成"不是座位"丢了

蓝色叉子最多的一块，就是「页面明明有空座、程序说 0」的真凶：
空座是细描边 + 小字，特征本来就比"有人"的大色块弱，阈值一偏就先丢空座。

用法（微信里先把该场馆座位图打开，不要缩放、不要盖住窗口）：
    python3 tools/diag_seats.py                 # 自动挑第一个已标定场馆
    python3 tools/diag_seats.py --lib 123456    # 指定场馆
    python3 tools/diag_seats.py --img a.png --lib 123456 --scale 2 --win 780,33
"""

import argparse
import json
import os
import subprocess
import sys

import numpy as np
from PIL import Image, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import seatvision as sv  # noqa: E402  复用同一套颜色常量、_masks、_classify

CAL_FILE = os.path.expanduser("~/.ti_wxcal.json")
UI_SEATS_FILE = os.path.expanduser("~/.ti_ui_seats.json")
OUT_PNG = "/tmp/seatvision_diag.png"

COLOR = {"free": (40, 160, 80), "red": (220, 60, 60), "orange": (240, 150, 40),
         "blue": (60, 110, 230), "green": (30, 150, 110), "gray": (150, 150, 150),
         "empty": (120, 120, 240)}
CN = {"free": "空座", "red": "有人", "orange": "监督", "blue": "被选中/蓝",
      "green": "已预约", "gray": "暂离", "empty": "特征太弱(丢弃)"}


def load_calib(lib=None):
    with open(CAL_FILE, encoding="utf-8") as f:
        d = json.load(f)
    libs = d.get("libs") or {}
    if lib:
        c = libs.get(str(lib))
        if not c:
            raise SystemExit("没有 %s 的标定（已有：%s）" % (lib, ", ".join(libs) or "无"))
        return str(lib), c
    if not libs:
        raise SystemExit("一个场馆都还没标定")
    k = sorted(libs, key=lambda x: int(x) if x.isdigit() else 0)[0]
    return k, libs[k]


def load_table(lib):
    try:
        with open(UI_SEATS_FILE, encoding="utf-8") as f:
            d = json.load(f)
        row = d.get(str(lib)) or {}
        return {(int(s["x"]), int(s["y"])): s for s in (row.get("seats") or [])}
    except Exception:
        return {}


def grab_window(win_id):
    tmp = "/tmp/seatvision_diag_shot.png"
    try:
        os.remove(tmp)
    except OSError:
        pass
    r = subprocess.run(["screencapture", "-x", "-o", "-l", str(win_id), tmp],
                       capture_output=True)
    if r.returncode != 0 or not os.path.exists(tmp):
        raise SystemExit("截不到窗口 %s（微信那个座位图窗口可能已经关了）\n%s"
                         % (win_id, r.stderr.decode("utf-8", "ignore").strip()))
    return Image.open(tmp).convert("RGB")


def scan(im, cal, win, ox, oy, scale, half=9, x_range=(0, 140), y_range=(0, 50)):
    """逐格复算：返回每一格的四个特征值与判定（包括被丢弃的 EMPTY）。"""
    a = np.asarray(im).astype(np.int16)
    h, w, _ = a.shape
    m = sv._masks(a)
    out = []
    for y in range(*y_range):
        for x in range(*x_range):
            sx = cal["ax"] * x + cal["bx"]
            sy = cal["ay"] * y + cal["by"]
            ix, iy = (sx - ox) * scale, (sy - oy) * scale
            x0, x1 = int(round(ix)) - half, int(round(ix)) + half + 1
            y0, y1 = int(round(iy)) - half, int(round(iy)) + half + 1
            if x0 < 0 or y0 < 0 or x1 > w or y1 > h:
                continue
            fill = {k: float(m[k][y0:y1, x0:x1].mean()) for k in sv.SEAT_COLORS}
            brd = float(m["_border"][y0:y1, x0:x1].mean())
            ink = float(m["_ink"][y0:y1, x0:x1].mean())
            st = sv._classify(fill, brd, ink)
            out.append({"x": x, "y": y, "state": st, "fill": fill, "brd": brd,
                        "ink": ink, "ix": ix, "iy": iy, "sx": sx, "sy": sy})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--lib", default="")
    ap.add_argument("--img", default="", help="离线验证：用现成截图")
    ap.add_argument("--scale", type=float, default=0)
    ap.add_argument("--win", default="", help="离线验证：窗口原点 x,y")
    ap.add_argument("--out", default=OUT_PNG)
    args = ap.parse_args()

    lib, cal = load_calib(args.lib or None)
    win = cal.get("win") or {}
    table = load_table(lib)

    if args.img:
        im = Image.open(args.img).convert("RGB")
        ox, oy = (float(v) for v in (args.win or "%s,%s" % (win.get("x", 0), win.get("y", 0))).split(","))
        scale = args.scale or (im.size[0] / float(win.get("w") or im.size[0]))
    else:
        if not win.get("id"):
            raise SystemExit("这份标定没记窗口 id，请重新标定")
        im = grab_window(win["id"])
        ox, oy = float(win.get("x", 0)), float(win.get("y", 0))
        scale = im.size[0] / float(win.get("w") or im.size[0])

    cells = scan(im, cal, win, ox, oy, scale)
    print("场馆 lib=%s  窗口 %s  截图 %dx%d  scale=%.2f  标定 ax=%.2f ay=%.2f"
          % (lib, win.get("id"), im.size[0], im.size[1], scale, cal["ax"], cal["ay"]))
    print("网格扫描到 %d 个格子；本地座位表 %d 个" % (len(cells), len(table)))

    # 和抢座时一样：有座位表就只认真实坐标
    if table:
        cells = [c for c in cells if (c["x"], c["y"]) in table]
        print("与座位表对齐后 %d 个（抢座日志里的「屏上」就是这个数）" % len(cells))

    cnt = {}
    for c in cells:
        cnt[c["state"]] = cnt.get(c["state"], 0) + 1
    print("\n判定结果：")
    for k in ("free", "red", "gray", "blue", "green", "orange", "empty"):
        if cnt.get(k):
            print("  %-14s %3d 格" % (CN[k], cnt[k]))
    print("  ---- 程序会认为空座 %d 个 ----" % cnt.get("free", 0))

    # 被丢掉的格子（最可能是误判的空座）：把它们的四个数摆出来
    dropped = [c for c in cells if c["state"] == "empty"]
    if dropped:
        print("\n被当成「不是座位」丢掉的 %d 格（空座被漏最可能出在这里）：" % len(dropped))
        print("   坐标        描边   墨迹   蓝    灰    红    门槛: 描边>0.10 且 墨迹>0.010")
        for c in sorted(dropped, key=lambda z: (z["y"], z["x"]))[:25]:
            f = c["fill"]
            print("  (%3d,%2d)   %.3f  %.3f  %.3f %.3f %.3f   %s"
                  % (c["x"], c["y"], c["brd"], c["ink"], f["blue"], f["gray"], f["red"],
                     "← 描边够、墨迹不够" if c["brd"] > 0.10 and c["ink"] <= 0.010
                     else ("← 墨迹够、描边不够" if c["ink"] > 0.010 and c["brd"] <= 0.10
                           else "← 两者都差一点")))
        if len(dropped) > 25:
            print("  ... 还有 %d 格，见图片" % (len(dropped) - 25))

    # 判成占用的格子里，最"勉强"的几个（贴近阈值 = 可能其实是空座）
    occ = [c for c in cells if c["state"] in ("red", "gray", "blue", "green", "orange")]
    if occ:
        def margin(c):
            f = c["fill"]
            return max(f["red"] / 0.20, f["gray"] / 0.25, f["blue"] / 0.28, f["green"] / 0.20,
                       f["orange"] / 0.20)
        weak = sorted(occ, key=margin)[:8]
        print("\n最「勉强」的 8 个占用格（数值越接近 1.0 越可疑，可能是空座被判成占用）:")
        for c in weak:
            f = c["fill"]
            print("  (%3d,%2d) 判为%-6s 红%.2f 灰%.2f 蓝%.2f 绿%.2f 橙%.2f  余量%.2f"
                  % (c["x"], c["y"], CN[c["state"]], f["red"], f["gray"], f["blue"],
                     f["green"], f["orange"], margin(c)))

    # 画图
    dr = ImageDraw.Draw(im)
    for c in cells:
        col = COLOR[c["state"]]
        cx, cy = c["ix"], c["iy"]
        if c["state"] == "empty":
            dr.line([cx - 7, cy - 7, cx + 7, cy + 7], fill=col, width=2)
            dr.line([cx - 7, cy + 7, cx + 7, cy - 7], fill=col, width=2)
        elif c["state"] == "free":
            dr.ellipse([cx - 8, cy - 8, cx + 8, cy + 8], outline=col, width=3)
        else:
            dr.ellipse([cx - 3, cy - 3, cx + 3, cy + 3], fill=col)
    im.save(OUT_PNG)
    print("\n标注图已存：%s（绿圈=空座，蓝叉=被丢弃，彩点=判成占用）" % args.out)


if __name__ == "__main__":
    main()
