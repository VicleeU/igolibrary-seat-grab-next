#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""纯界面识别 vs 接口真值 —— 精度校验（一次性离线用，运行时不需要接口）。

用途：在"校准期"里用接口返回的座位表当标准答案，量化视觉识别准不准；
      精度达标后再把接口彻底摘掉，运行时零请求。

用法：
  python3 seatvision_check.py --lib 123456 --img /tmp/shot.png --scale 2
  python3 seatvision_check.py --lib 123456 --img /tmp/shot.png --api http://127.0.0.1:8800
"""

import argparse
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import seatvision as sv
from PIL import Image


def fetch_seatmap(api, lib):
    url = "%s/api/seatmap?lib=%s" % (api.rstrip("/"), lib)
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.load(r)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--lib", required=True)
    ap.add_argument("--img", required=True)
    ap.add_argument("--scale", type=float, default=2.0)
    ap.add_argument("--api", default="http://127.0.0.1:8800")
    ap.add_argument("--dump", default="", help="把逐格偏差写成 json")
    args = ap.parse_args()

    d = fetch_seatmap(args.api, args.lib)
    seats = [s for s in (d.get("seats") or []) if s.get("type") == 1]
    if not seats:
        print(json.dumps({"ok": False, "message": "接口没有返回座位"}, ensure_ascii=False))
        return 1
    xs = sorted({s["x"] for s in seats})
    ys = sorted({s["y"] for s in seats})

    im = Image.open(args.img)
    res = sv.analyze(im)
    rows, cols, cells = res["rows"], res["cols"], res["cells"]
    seen = {(c["row"], c["col"]): c["state"] for c in cells}

    # 页面从左往右、从上往下铺座位：取前 len(cols) 个 x 作为"屏上可见"的列
    vis_x = set(xs[:len(cols)])
    expect = {}
    for s in seats:
        if s["x"] in vis_x:
            expect[(ys.index(s["y"]), xs.index(s["x"]))] = s

    tp = tn = fp = fn = 0
    detail = []
    for key, s in expect.items():
        got = seen.get(key)
        exp_free = (s.get("st") == 1)
        got_free = (got == "free")
        if exp_free and got_free:
            tp += 1
        elif (not exp_free) and (not got_free):
            tn += 1
        elif exp_free:
            fn += 1
            detail.append({"type": "漏判空座", "row": key[0], "col": key[1],
                           "name": s.get("name"), "seen": got})
        else:
            fp += 1
            detail.append({"type": "误判空座", "row": key[0], "col": key[1],
                           "name": s.get("name"), "seen": got})

    tot = tp + tn + fn + fp
    out = {
        "ok": True,
        "vision": {"rows": len(rows), "cols": len(cols), "cells": len(cells)},
        "expect": {"rows": len(ys), "cols": len(xs), "visible_seats": len(expect),
                   "visible_free": sum(1 for s in expect.values() if s.get("st") == 1)},
        "confusion": {"free_ok": tp, "free_miss": fn, "used_ok": tn, "free_false": fp},
        "accuracy": round(100.0 * (tp + tn) / tot, 1) if tot else 0,
        "free_recall": round(100.0 * tp / max(1, tp + fn), 1),
        "free_precision": round(100.0 * tp / max(1, tp + fp), 1),
        "vision_free": sum(1 for v in seen.values() if v == "free"),
    }
    if args.dump:
        json.dump({"summary": out, "detail": detail}, open(args.dump, "w"),
                  ensure_ascii=False, indent=1)
        out["dump"] = args.dump
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
