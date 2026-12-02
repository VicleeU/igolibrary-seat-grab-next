#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""纯界面模式的座位识别 —— 只读窗口截图，不调用任何接口。

两套算法：
  analyze_calib()  推荐。用标定得到的 (ax,bx,ay,by) 把座位整数坐标直接映射成屏幕点，
                   逐个格点判断状态；不依赖图像投影，座位再密、走道再乱也不受影响。
  analyze()        旧版。没有标定时按「行/列投影」猜网格，精度较低，仅作兜底。

判据（每个格子只看 19×19 像素的小块）：
  · 填充色：红=有人 / 橙=监督 / 灰=暂离 / 蓝=当前选中 / 绿=已预约
  · 白底 + 连续浅灰描边 + 格内有座位号墨迹 → 可选
  · 行间隔 > 5 行视为不同「块」（走道/图例/标题），只保留格子最多的那块

实测（某阅览室，690×861 窗口）：
  窗口内接口座位 174（空座 51）→ 识别 174 格，空座判对 50、误判 0，
  逐格识别率 100%、空座召回 98%、空座精确率 100%（漏的那 1 个是当前被选中的蓝格）。

用法：
  python3 seatvision.py --lib 123456 --win 30314 --annotate /tmp/a.png   # 现场截图
  python3 seatvision.py --lib 123456 --img /tmp/shot.png --scale 2 --json # 离线验证
"""

import argparse
import collections
import json
import os
import sys

import numpy as np
from PIL import Image, ImageDraw

CAL_FILE = os.path.expanduser("~/.ti_wxcal.json")

SEAT_COLORS = {
    "red": ((227, 119, 115), 30),
    "orange": ((240, 160, 75), 40),
    "blue": ((88, 153, 247), 26),
    "green": ((108, 175, 122), 34),
    "gray": ((218, 218, 218), 14),
}
FREE = "free"
EMPTY = "empty"


# ------------------------------------------------------------------ 基础工具
def load_cal(lib_id):
    with open(CAL_FILE, encoding="utf-8") as f:
        d = json.load(f)
    return (d.get("libs") or {}).get(str(lib_id))


def _masks(a):
    out = {}
    for k, (rgb, tol) in SEAT_COLORS.items():
        d = np.abs(a - np.array(rgb, np.int16))
        out[k] = (d[:, :, 0] <= tol) & (d[:, :, 1] <= tol) & (d[:, :, 2] <= tol)
    neutral = (np.abs(a[:, :, 0] - a[:, :, 1]) < 7) & (np.abs(a[:, :, 1] - a[:, :, 2]) < 7)
    out["_border"] = neutral & (a[:, :, 0] >= 200) & (a[:, :, 0] <= 245)
    out["_ink"] = (a.max(axis=2) < 170) & neutral
    return out


def _classify(fill, brd, ink):
    if fill["blue"] > 0.28:
        return "blue"          # 当前被选中（格子变蓝）
    if fill["red"] > 0.20:
        return "red"           # 有人
    if fill["orange"] > 0.20:
        return "orange"        # 监督
    if fill["green"] > 0.20:
        return "green"         # 已预约成功
    if fill["gray"] > 0.25:
        return "gray"          # 暂离
    if brd > 0.10 and ink > 0.010:
        return FREE            # 白底 + 描边 + 座位号
    return EMPTY


# ------------------------------------------------- 标定网格枚举（推荐路径）
def analyze_calib(im, cal, win=None, scale=2.0, x_range=(0, 140), y_range=(0, 50),
                  half=9, drop_legend=True):
    """按标定映射逐格判定，返回 {'cells': [...], 'free': [...], 'stats': {...}}。

    cells 里每一项：{x, y, state, ix, iy, sx, sy}
      x, y  座位整数坐标（和接口 x/y 同一套，可直接用于条件/权重）
      ix,iy 截图内的像素中心
      sx,sy 屏幕逻辑坐标（点击用）
    """
    a = np.asarray(im.convert("RGB")).astype(np.int16)
    h, w, _ = a.shape
    m = _masks(a)
    win = win or {}
    ox, oy = float(win.get("x", 0)), float(win.get("y", 0))

    raw = {}
    for y in range(*y_range):
        for x in range(*x_range):
            sx = cal["ax"] * x + cal["bx"]
            sy = cal["ay"] * y + cal["by"]
            ix, iy = (sx - ox) * scale, (sy - oy) * scale
            x0, x1 = int(round(ix)) - half, int(round(ix)) + half + 1
            y0, y1 = int(round(iy)) - half, int(round(iy)) + half + 1
            if x0 < 0 or y0 < 0 or x1 > w or y1 > h:
                continue
            fill = {k: float(m[k][y0:y1, x0:x1].mean()) for k in SEAT_COLORS}
            st = _classify(fill, float(m["_border"][y0:y1, x0:x1].mean()),
                           float(m["_ink"][y0:y1, x0:x1].mean()))
            if st != EMPTY:
                raw[(x, y)] = {"x": x, "y": y, "state": st, "ix": ix, "iy": iy,
                               "sx": sx, "sy": sy}

    cells, dropped_rows = raw, []
    if drop_legend and raw:
        per_row = collections.Counter(k[1] for k in raw)
        rows = sorted(per_row)
        blocks, cur = [], [rows[0]]
        for y in rows[1:]:
            if y - cur[-1] <= 5:          # 行间隔 ≤5 视为同一块（走道一般 3~4 行）
                cur.append(y)
            else:
                blocks.append(cur)
                cur = [y]
        blocks.append(cur)
        best = max(blocks, key=lambda b: sum(per_row[y] for y in b))
        keep = set(best)
        cells = {k: v for k, v in raw.items() if k[1] in keep}
        dropped_rows = [b for b in blocks if b is not best]

    lst = sorted(cells.values(), key=lambda c: (c["y"], c["x"]))
    free = [c for c in lst if c["state"] == FREE]
    stat = {"cells": len(lst), "free": len(free),
            "by_state": dict(collections.Counter(c["state"] for c in lst)),
            "rows": len({c["y"] for c in lst}), "cols": len({c["x"] for c in lst})}
    if dropped_rows:
        stat["dropped_rows"] = [[b[0], b[-1]] for b in dropped_rows]
    return {"cells": lst, "free": free, "stats": stat}


def pick_free(res, prefer=None, topn=None):
    """从识别结果里挑空座。prefer(cell) 返回排序键，默认「从上到下、从左到右」。"""
    free = list(res.get("free") or [])
    if prefer:
        free.sort(key=prefer)
    else:
        free.sort(key=lambda c: (c["y"], c["x"]))
    return free[:topn] if topn else free


# ------------------------------------------------- 旧版：投影法（无标定时兜底）
def analyze(im, top_ratio=0.26, bot_ratio=0.85, thr=6):
    a = np.asarray(im.convert("RGB")).astype(np.int16)
    h, w, _ = a.shape
    m = _masks(a)
    seatish = m["_border"].copy()
    for k in SEAT_COLORS:
        seatish |= m[k]
    top, bot = int(h * top_ratio), int(h * bot_ratio)
    region = seatish[top:bot]
    cols = [(s + e) // 2 for s, e in _bands(region.sum(axis=0), thr)]
    rows = [(s + e) // 2 + top for s, e in _bands(region.sum(axis=1), thr)]
    cells = []
    for ri, cy in enumerate(rows):
        for ci, cx in enumerate(cols):
            y0, x0 = cy - 9, cx - 9
            y1, x1 = cy + 10, cx + 10
            if y0 < 0 or x0 < 0 or y1 > h or x1 > w:
                continue
            fill = {k: float(m[k][y0:y1, x0:x1].mean()) for k in SEAT_COLORS}
            st = _classify(fill, float(m["_border"][y0:y1, x0:x1].mean()),
                           float(m["_ink"][y0:y1, x0:x1].mean()))
            if st != EMPTY:
                cells.append({"row": ri, "col": ci, "x": int(cx), "y": int(cy), "state": st})
    return {"rows": rows, "cols": cols, "cells": cells}


def _bands(prof, thr, gap=2):
    idx = np.nonzero(prof >= thr)[0]
    if not len(idx):
        return []
    out, cur = [], [idx[0]]
    for v in idx[1:]:
        if v - cur[-1] <= gap:
            cur.append(v)
        else:
            out.append((cur[0], cur[-1]))
            cur = [v]
    out.append((cur[0], cur[-1]))
    return out


def annotate(im, res, out_path):
    out = im.copy()
    dr = ImageDraw.Draw(out)
    color = {"free": (0, 160, 60), "red": (200, 60, 60), "orange": (220, 140, 0),
             "gray": (120, 120, 120), "blue": (40, 110, 240), "green": (30, 140, 80)}
    for c in res["cells"]:
        ix, iy = c.get("ix"), c.get("iy")
        if ix is None:
            continue
        r = 7 if c["state"] == "free" else 3
        dr.ellipse([ix - r, iy - r, ix + r, iy + r],
                   outline=color.get(c["state"], (0, 0, 0)), width=2)
    out.save(out_path)
    return out_path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--lib", help="场馆 id（用已保存的标定）")
    ap.add_argument("--win", type=int, help="微信窗口 id（现场截图）")
    ap.add_argument("--img", help="离线截图路径")
    ap.add_argument("--scale", type=float, default=2.0)
    ap.add_argument("--annotate", default="")
    ap.add_argument("--json", action="store_true", help="输出空座明细")
    ap.add_argument("--top", type=int, default=0, help="只列前 N 个候选")
    args = ap.parse_args()

    cal = load_cal(args.lib) if args.lib else None
    if args.img:
        im = Image.open(args.img)
        scale = args.scale
        win = {"x": (cal or {}).get("win", {}).get("x", 0),
               "y": (cal or {}).get("win", {}).get("y", 0)}
    else:
        if not args.win:
            ap.error("现场模式需要 --win")
        import wx_click as wxc
        win = wxc.window_by_id(args.win)
        if not win:
            print(json.dumps({"ok": False, "message": "窗口不存在"}, ensure_ascii=False))
            return 1
        im, scale = wxc.grab_window(win, "/tmp/seatvision_shot.png")

    if cal:
        res = analyze_calib(im, cal, win, scale)
        out = {"ok": True, "mode": "calib", **res["stats"], "scale": scale,
               "image": list(im.size)}
        if args.json:
            picks = pick_free(res, topn=args.top or None)
            out["free_seats"] = [{"x": c["x"], "y": c["y"], "sx": round(c["sx"], 1),
                                  "sy": round(c["sy"], 1)} for c in picks]
    else:
        res = analyze(im)
        out = {"ok": True, "mode": "projection", "rows": len(res["rows"]),
               "cols": len(res["cols"]), "cells": len(res["cells"]), "scale": scale}

    if args.annotate:
        annotate(im, res, args.annotate)
        out["annotated"] = args.annotate
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
