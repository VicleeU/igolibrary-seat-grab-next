#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""我去图书馆 抢座助手 —— 网页版 UI

启动: python3 webui.py    (自动打开浏览器 http://127.0.0.1:8791)

功能: 扫码登录 / 查看场馆空座 / 多场馆监控抢座 / 定时抢明天座位 / 实时日志
依赖: flask, qrcode, requests, websocket-client
"""

import base64
import io
import atexit
import json
import os
import re
import signal
import smtplib
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from flask import Flask, Response, jsonify, request

import tigrab as ti

app = Flask(__name__)

PORT = int(os.environ.get("TIGRAB_PORT", "8802"))

# ---------------------------------------------------------------- 微信窗口点击（NEXT 新增）
# 读仍然走 HTTP；写（点座位 / 点确认）改由微信窗口里的真实鼠标事件完成。
# 通过 tigrab.CLICK_WRITER 注入，抢座 / 明日预约 / 换座 / 常用座位直抢全部自动生效。
TOOLS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools")
WX_STATE_FILE = os.path.join(os.path.expanduser("~"), ".ti_wxclick.json")
WX_JOB = {"stage": "idle", "msg": "", "ts": 0}
_WX_XY = {}
_WX_LOCK = threading.Lock()


def _wx():
    if TOOLS_DIR not in sys.path:
        sys.path.insert(0, TOOLS_DIR)
    import wx_click
    return wx_click


def _mem_info():
    """进程内存（峰值），macOS 上 ru_maxrss 单位是字节。"""
    try:
        import resource
        return {"peak_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1048576.0, 1)}
    except Exception:
        return {}


def _app_info():
    """当前程序所在 .app 的路径与 bundle id（打包运行时才有值）。"""
    here = os.path.abspath(__file__)
    i = here.find(".app/")
    out = {"path": "", "bundle": ""}
    if i > 0:
        app = here[:i + 4]
        out["path"] = app
        try:
            import plistlib
            with open(os.path.join(app, "Contents", "Info.plist"), "rb") as f:
                out["bundle"] = plistlib.load(f).get("CFBundleIdentifier", "")
        except Exception:
            pass
    return out


def _wxlog(msg):
    try:
        TASK.add(msg)
    except Exception:
        print(msg, flush=True)


WX_DETECT = ("api", "ui")                     # 检测方式：接口读取 / 界面识别
WX_ACT = ("click_auto", "click_manual", "http")  # 点击方式：微信点击(自动) / 微信点击(手动) / 接口提交
WX_COMBO_LABEL = {
    ("api", "click_auto"): "接口读取 + 微信点击（自动确认）",
    ("api", "click_manual"): "接口读取 + 微信点击（手动确认）",
    ("api", "http"): "接口读取 + 接口提交（HTTP 直连）",
    ("ui", "click_auto"): "界面识别 + 微信点击（自动确认）",
    ("ui", "click_manual"): "界面识别 + 微信点击（手动确认）",
}
WX_LEGACY = {"click": ("api", "click_auto"), "click_manual": ("api", "click_manual"),
             "api": ("api", "http"), "ui": ("ui", "click_auto")}
WX_CFG_DEFAULT = ("api", "click_manual")      # 默认：接口读取 + 微信点击（手动确认）
WX_MODE_DEFAULT = "click_manual"


def wx_state_load():
    try:
        d = json.load(open(WX_STATE_FILE, encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def wx_state_patch(**kw):
    d = wx_state_load()
    d.update({k: v for k, v in kw.items() if v is not None})
    try:
        json.dump(d, open(WX_STATE_FILE, "w", encoding="utf-8"), ensure_ascii=False)
    except Exception:
        pass
    return d


def wx_cfg():
    """返回 (检测方式, 点击方式)；兼容旧版只有 mode 字段的状态文件。"""
    st = wx_state_load()
    det, act = st.get("detect"), st.get("act")
    if (det, act) in WX_COMBO_LABEL:
        return det, act
    return WX_LEGACY.get(st.get("mode") or "", WX_CFG_DEFAULT)


def wx_cfg_set(detect=None, act=None):
    det, cur = wx_cfg()
    if detect in WX_DETECT:
        det = detect
    if act in WX_ACT:
        cur = act
    if (det, cur) not in WX_COMBO_LABEL:      # 界面识别 + 接口提交：不成立，回落自动确认
        cur = "click_auto"
    wx_state_patch(detect=det, act=cur, mode=None)
    ti.click_writer_set(_wx_writer if cur in ("click_auto", "click_manual") else None)
    return det, cur


def wx_mode():
    """兼容旧调用：把 (检测, 点击) 折回单值。"""
    for k, v in WX_LEGACY.items():
        if v == wx_cfg():
            return k
    return WX_MODE_DEFAULT


def wx_mode_set(mode):
    d, a = WX_LEGACY.get(str(mode), WX_CFG_DEFAULT)
    return wx_cfg_set(d, a)


def _wx_seat_xy(cookie, lib_id, seat_key):
    """座位 key → (x, y, name)。首次未命中就拉一次座位表并缓存整馆。"""
    key = str(seat_key).strip().rstrip(".")
    k = (int(lib_id), key)
    with _WX_LOCK:
        if k in _WX_XY:
            return _WX_XY[k]
    _lib, _lay, seats = ti.fetch_layout(cookie, lib_id)
    with _WX_LOCK:
        for it in seats:
            sk = str(it.get("key") or "").strip()
            if sk:
                _WX_XY[(int(lib_id), sk)] = (it.get("x"), it.get("y"), it.get("name"))
        return _WX_XY.get(k)


# 界面识别模式下座位坐标来自截图，不需要（也不允许）再去接口查座位表
_WX_COORD_HINT = {}


class ManualConfirmNeeded(Exception):
    """座位已经点选成功，但按「手动确认」设置没有点「确认选座」，交由用户点。"""

    def __init__(self, seat_name, seat_key, lib_id):
        self.seat_name = seat_name
        self.seat_key = seat_key
        self.lib_id = lib_id
        super().__init__("已选中座位 %s，等待手动确认" % seat_name)


# 只有「立即抢座」在手动确认模式下才置位；明日预约/换座仍按原样自动确认
_MANUAL_ARM = threading.Event()

# 点击模式（界面识别 / 接口读取 + 微信点击）：点完「确认选座」就结束，不再做任何核对。
# 提交那一刻再补几次查询，是「不像人在用页面」的最明显特征，最容易被风控抓住。
_CONFIRM_STOP_ARM = threading.Event()

# 当前任务的停止事件，供点击链路中途检查（用户在点击过程中点「停止」要立刻停手）
_STOP_REF = {"ev": None}


class StoppedByUser(Exception):
    """用户点了「停止」：点击链路快速退出，不再继续动作。"""


def _wx_writer(lib_id, seat_key, kind):
    """注入给 tigrab 的写入回调：把一次提交变成微信窗口里的两次点击。"""
    wxc = _wx()
    cookie = resolve_cookie()
    ui_coord = bool(_WX_COORD_HINT.get("key"))
    if not cookie and not ui_coord:
        raise ti.ApiError("未登录, 无法点击抢座", 40001)
    cal = wxc.load_calib(lib_id)
    if not cal:
        raise ti.ApiError("这个场馆还没标定（设置 → 窗口标定）", None)
    old_wid = (cal.get("win") or {}).get("id")
    good, why = wxc.verify(cal)
    if not good:
        raise ti.ApiError("标定失效: %s" % why, None)
    if (cal.get("win") or {}).get("id") and old_wid != (cal.get("win") or {}).get("id"):
        try:
            wxc.save_calib(cal)      # 窗口 id 变了（重开过页面），把新的记下来
            _wxlog("标定已自动跟随到新窗口 id=%s" % cal["win"]["id"])
        except Exception:
            pass
    hint = _WX_COORD_HINT.get("key")
    if hint and str(hint) == str(seat_key):
        xy = (_WX_COORD_HINT.get("x"), _WX_COORD_HINT.get("y"), _WX_COORD_HINT.get("name"))
    else:
        xy = _wx_seat_xy(cookie, int(lib_id), seat_key)
    if not xy or xy[0] is None:
        raise ti.ApiError("座位表里找不到 key=%s" % seat_key, None)

    def _stopped():
        ev = _STOP_REF.get("ev")
        return bool(ev and ev.is_set())

    if _stopped():
        raise StoppedByUser()

    seat = {"x": xy[0], "y": xy[1], "key": seat_key, "name": xy[2]}
    win = wxc.resolve_win(cal)
    _wxlog("微信点击 %s (%s) @窗口「%s」" % (xy[2] or seat_key, seat_key,
                                       (win.get("name") or "").strip() or win["id"]))
    ev = _STOP_REF.get("ev")
    ok, msg, seat_xy = wxc.click_seat(cal, seat, win=win, log=_wxlog, stop=ev)
    if not ok:
        if msg == "已停止":
            raise StoppedByUser()
        raise ti.ApiError("点座位失败: %s" % msg, None)

    # 手动确认模式：座位已选中，但不替用户点「确认选座」
    if _MANUAL_ARM.is_set():
        try:
            wxc.focus(win)          # 把座位图窗口抬到最前，省得用户再去找
        except Exception:
            pass
        _wxlog("已选中 %s，按「手动确认」设置未点确认选座，等你在微信里点"
               % (xy[2] or seat_key))
        raise ManualConfirmNeeded(xy[2] or str(seat_key), seat_key, int(lib_id))

    if _stopped():          # 点中座位后用户喊停：不再点确认，直接退出
        raise StoppedByUser()

    # 选好座位必须点「确认选座」，否则什么都没提交
    ok, msg, _pos = wxc.click_confirm(win=win, from_xy=seat_xy, log=_wxlog, stop=ev)
    if not ok:
        if msg == "已停止":
            raise StoppedByUser()
        raise ti.ApiError("点确认选座失败: %s" % msg, None)

    # 点击模式：点完确认就结束。不做拦截检测、不查 my_seats、不再截图 ——
    # 这些额外动作本身就是「非页面」的请求，提交的那一刻追加最容易被抓。
    if _CONFIRM_STOP_ARM.is_set():
        _wxlog("已点「确认选座」—— 按设置到此结束（不核对预约结果，避免额外请求）")
        return {"msg": "已提交（已点确认选座）",
                "seat_name": str(xy[2] or seat_key), "seat_key": seat_key,
                "kind": kind, "no_verify": True}

    _wxlog("已点确认选座，开始核对预约结果 …")
    # 拦截提示只显示一两秒，必须马上看一眼，否则等查完 9 秒早就没了
    time.sleep(0.9)
    blocked = False
    try:
        blocked = wxc.page_toast(win)
    except Exception:
        pass
    if blocked:
        _wxlog("⚠️ 页面弹出拦截提示（「检测到访问行为异常，请求已拦截」），本次提交被风控")

    if not cookie:
        # 未登录：没有接口可查预约记录，用页面状态判定（格子变绿 = 已预约成功）
        time.sleep(1.0)
        try:
            im2, sc2 = wxc.grab_window(win)
            st = wxc.seat_state(im2, sc2, win, seat_xy[0], seat_xy[1])
        except Exception:
            st = "unknown"
        if st == "green":
            _wxlog("预约成功（界面判定：格子已变绿）")
            return {"msg": "预约成功", "seat_name": str(xy[2] or seat_key),
                    "seat_key": seat_key, "kind": kind}
        raise ti.ApiError("已点确认选座，格子未变绿（可能被抢先或被拦截）", None)

    # 以「当前选座情况」为准：查到了才算成功
    deadline = time.time() + 9.0
    while time.time() < deadline:
        time.sleep(0.6)
        try:
            ms = ti.my_seats(cookie)
        except Exception:
            continue
        got = ms.get("today") if kind == "today" else ms.get("tomorrow")
        if got:
            got_name = str((got or {}).get("seat_name") or (got or {}).get("name") or "")
            _wxlog("预约成功：%s" % (got_name or seat_key))
            return {"msg": "预约成功", "seat_name": got_name or str(xy[2] or seat_key),
                    "seat_key": seat_key, "kind": kind}
    # 没查到 —— 看看页面是不是弹了拦截提示
    why = "已点确认选座，但查不到预约记录"
    if blocked:
        why += "（页面提示「检测到访问行为异常，请求已拦截」= 被风控）"
    elif True:
        try:
            if wxc.page_toast(win):
                why += "（页面仍有拦截提示）"
        except Exception:
            pass
    raise ti.ApiError(why, None)


def _wx_cal_preview(wxc, win, cal, seats):
    """把映射结果画到窗口截图上：每个座位一个蓝点，肉眼就能看出点没点对。"""
    from PIL import ImageDraw
    im, scale = wxc.grab_window(win, "/tmp/tigrab_cal_base.png")
    im = im.convert("RGB")
    dr = ImageDraw.Draw(im)
    hit = 0
    for s in seats:
        if not s.get("name"):
            continue                      # 只画真正的座位，桌/柱不画，免得看不出对没对上
        x, y = s.get("x"), s.get("y")
        if x is None or y is None:
            continue
        sx = cal["ax"] * float(x) + cal["bx"]
        sy = cal["ay"] * float(y) + cal["by"]
        px, py = (sx - win["x"]) * scale, (sy - win["y"]) * scale
        if 0 <= px < im.size[0] and 0 <= py < im.size[1]:
            dr.ellipse([px - 4, py - 4, px + 4, py + 4], fill=(30, 110, 255))
            hit += 1
    buf = io.BytesIO()
    im.save(buf, format="PNG", optimize=True)
    _wxlog("标定预览: %d/%d 个座位落在窗口内" % (hit, len(seats)))
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def _wx_cal_worker(lib_id, na, nb, win_id=None):
    global WX_JOB
    try:
        wxc = _wx()
        p = wxc.perms()
        if not p.get("screen"):
            raise RuntimeError("缺「屏幕录制」权限")
        if not p.get("accessibility"):
            raise RuntimeError("缺「辅助功能」权限（否则点击会被系统静默丢弃）")
        cookie = resolve_cookie()
        if not cookie:
            raise RuntimeError("未登录")
        _lib, _lay, seats = ti.fetch_layout(cookie, int(lib_id))
        pick = {}
        for it in seats:
            nm = str(it.get("name") or "").strip()
            if nm in (na, nb) and nm not in pick:
                pick[nm] = it
        miss = [x for x in (na, nb) if x not in pick]
        if miss:
            raise RuntimeError("座位表里找不到 %s" % "、".join(miss))
        a, b = pick[na], pick[nb]
        if abs(float(a["x"]) - float(b["x"])) < 0.5 or abs(float(a["y"]) - float(b["y"])) < 0.5:
            raise RuntimeError("两个座位的 x 或 y 相同, 请选对角线上的两个")

        # 座位图在微信「内嵌浏览器」弹出的网页窗口里，不是微信主窗口。
        # 先按选中的窗口试一次；最终以「两个点击点落在哪个窗口」为准。
        win = None
        try:
            win = wxc.find_page_window(win_id)
        except Exception as e:
            _wxlog("按窗口标题识别失败：%s（改为用点击位置自动识别）" % e)
            win = None
        if win:
            wxc.focus(win)
        else:
            # 认不出是哪个窗口时至少把微信叫到前面，方便用户去点座位图
            try:
                ws = wxc.wechat_windows()
                if ws:
                    wxc.focus(ws[0])
            except Exception:
                pass
        WX_JOB = {"stage": "wait1", "msg": "请在微信弹出的网页窗口里点击「%s」" % na, "ts": time.time()}
        p1 = wxc.pick_point()
        time.sleep(0.25)
        WX_JOB = {"stage": "wait2", "msg": "再点击「%s」（点完别双击）" % nb, "ts": time.time()}
        p2 = wxc.pick_point()
        w2 = wxc.window_containing_points(p1, p2)
        if w2:
            if not win or int(w2["id"]) != int(win["id"]):
                _wxlog("目标窗口已按点击位置校正为「%s」%dx%d"
                       % ((w2.get("name") or "").strip() or w2["id"], w2["w"], w2["h"]))
            win = w2
        if not win:
            raise RuntimeError("两次点击不在同一个窗口里 —— 请把两个座位点在同一张座位图上再试")
        cal = wxc.save_calib_from_points(int(lib_id), a, b,
                                         (p1["x"], p1["y"]), (p2["x"], p2["y"]), win)
        WX_JOB = {"stage": "done",
                  "msg": "标定完成：x→%.2f·x%+.0f  y→%.2f·y%+.0f" % (cal["ax"], cal["bx"], cal["ay"], cal["by"]),
                  "ts": time.time()}
    except Exception as e:
        WX_JOB = {"stage": "error", "msg": str(e), "ts": time.time()}


# 进程退出时清掉本次产生的临时截图（atexit 兜底 + 信号处理）
def _cleanup_on_exit(*_a):
    try:
        _wx().purge_temp(max_age=0)
    except Exception:
        pass


atexit.register(_cleanup_on_exit)


APP_HB = "/tmp/.tigrab_next_alive"      # 外壳每 10 秒 touch 一次
APP_HB_TTL = 25                          # 超过这个时间没更新 = 外壳没了


def _app_process_alive():
    """外壳（SeatWindow）还在不在：看心跳文件是否新鲜。

    原来用 pgrep 判断，但应用进程里枚举别的进程会被系统拦掉（返回码不是 0/1），
    只能当成「判断不了」；心跳文件不依赖任何权限，最稳。
    """
    try:
        return (time.time() - os.stat(APP_HB).st_mtime) < APP_HB_TTL
    except OSError:
        return False


_WATCH = {"checks": 0, "alive": None, "cleaned": 0, "seen": None}
# 打包后代码在 xxx.app/Contents/Resources/app 里 —— 这种情况一定有外壳可盯；
# 开发时直接跑 python webui.py 就没有外壳，不能用这套逻辑乱删。
_PACKAGED = ".app/Contents/Resources/app" in os.path.abspath(__file__)


def _watch_app_exit():
    """外壳退出（含强退/直接关机）时清掉临时截图。

    外壳正常退出会自己调 /api/cleanup，但强退不会走委托；python 又是 nohup 起的，
    收不到父进程信号，所以这里盯一下外壳进程：从「在」变成「不在」就清一次。
    """
    # 打包运行时直接认定「有外壳」：程序就是它拉起来的，不依赖开机那一瞬间的 pgrep 结果
    seen = _PACKAGED or _app_process_alive()
    _WATCH.update(seen=seen, alive=seen)
    while True:
        time.sleep(3)
        alive = _app_process_alive()
        if alive:
            seen = True
        _WATCH.update(checks=_WATCH["checks"] + 1, alive=alive, seen=seen)
        if alive:
            continue
        if seen:
            seen = False
            try:
                _WATCH["cleaned"] += _wx().purge_temp(max_age=0) or 0
                os.path.exists(APP_HB) and os.remove(APP_HB)   # 顺手把过期心跳也删了
            except Exception:
                pass
for _sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    try:
        signal.signal(_sig, lambda s, f: (_cleanup_on_exit(), os._exit(0)))
    except Exception:
        pass

# 启动时清掉上次运行留下的临时截图（默认只删 6 小时前的，眼前的可能还在用）
try:
    _wx().purge_temp()
except Exception:
    pass

# 启动时恢复上次的写入方式：否则重启后 UI 显示「微信点击」但实际仍走 HTTP
try:
    if wx_cfg()[1] in ("click_auto", "click_manual"):
        ti.click_writer_set(_wx_writer)
except Exception:
    pass




# ---------------------------------------------------------------- 邮件通知
NOTIFY_FILE = os.path.join(os.path.expanduser("~"), ".ti_notify-plus31.json")
NOTIFY_KEYS = ("enabled", "host", "port", "ssl", "sender", "auth_code", "to", "events", "expire_min", "expire_on", "login_on")
EXPIRE_CHOICES = (1, 2, 3, 4, 5, 10, 15, 20, 25)
EXPIRE_SENT = set()
EXPIRE_LOCK = threading.Lock()
LOGIN_STATE = {"sent": False}
LOGIN_LOCK = threading.Lock()

# ---------------------------------------------------------------- 风控计数
QUOTA_WARN = 15


def quota_state():
    """当日风控计数 {date, n, polls} (统一由 ti.quota_read 读取, 两版共用同一文件)。"""
    return ti.quota_read()


def bump_quota(task=None):
    """成功预约一次: 计数+1 (跨进程安全); 首次到达警戒线写日志提醒。返回当前次数。"""
    d = ti.quota_add(n=1)
    if d["n"] == QUOTA_WARN and task is not None:
        task.add(f"⚠ 今日成功预约已达 {QUOTA_WARN} 次：当日预约即将达到限额触发风控，请谨慎使用避免封号")
    return d["n"]


_QUOTA_WARN_STATE = {"date": "", "n": False, "tries": False}


def check_quota_warn(task=None):
    """只读检查风控计数并提醒(计数已由 ti.reserve 统一累加)。"""
    d = quota_state()
    st = _QUOTA_WARN_STATE
    if st["date"] != d.get("date"):
        st["date"] = d.get("date")
        st["n"] = False
        st["tries"] = False
    if task is None:
        return
    if not st["n"] and d["n"] >= QUOTA_WARN:
        st["n"] = True
        task.add(f"⚠ 今日成功预约已达 {QUOTA_WARN} 次：当日预约即将达到限额触发风控，请谨慎使用避免封号")
    if not st["tries"] and int(d.get("tries") or 0) >= ti.TRY_WARN:
        st["tries"] = True
        task.add(f"⚠ 今日预约尝试已达 {ti.TRY_WARN} 次：请求过于频繁可能触发风控，请谨慎使用避免封号")




def notify_load():
    cfg = {"enabled": False, "host": "smtp.qq.com", "port": 465, "ssl": True,
           "sender": "", "auth_code": "", "to": "", "expire_min": 5, "expire_on": True, "login_on": True}
    d = None
    try:
        with open(NOTIFY_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            for k in NOTIFY_KEYS:
                if k in d:
                    cfg[k] = d[k]
    except Exception:
        pass
    cfg["enabled"] = bool(cfg.get("enabled"))
    cfg["ssl"] = bool(cfg.get("ssl", True))
    try:
        cfg["port"] = int(cfg.get("port") or 465)
    except Exception:
        cfg["port"] = 465
    try:
        raw_xm = int(d.get("expire_min") or 0) if isinstance(d, dict) else 0
    except Exception:
        raw_xm = 0
    if raw_xm in EXPIRE_CHOICES:
        cfg["expire_min"] = raw_xm
    elif raw_xm > max(EXPIRE_CHOICES):
        cfg["expire_min"] = max(EXPIRE_CHOICES)
    else:
        cfg["expire_min"] = 5
    if isinstance(d, dict) and "expire_on" in d:
        cfg["expire_on"] = bool(cfg.get("expire_on"))
    else:
        cfg["expire_on"] = True
    cfg["login_on"] = bool(cfg.get("login_on"))
    return cfg


def notify_save(d):
    cfg = notify_load()
    for k in NOTIFY_KEYS:
        if k in (d or {}):
            cfg[k] = d[k]
    cfg["enabled"] = bool(cfg.get("enabled"))
    cfg["ssl"] = bool(cfg.get("ssl", True))
    try:
        cfg["port"] = int(cfg.get("port") or 465)
    except Exception:
        cfg["port"] = 465
    try:
        xm = int(cfg.get("expire_min") or 0)
    except Exception:
        xm = 0
    if xm in EXPIRE_CHOICES:
        cfg["expire_min"] = xm
    elif xm > max(EXPIRE_CHOICES):
        cfg["expire_min"] = max(EXPIRE_CHOICES)
    else:
        cfg["expire_min"] = 5
    cfg["expire_on"] = bool(cfg.get("expire_on"))
    cfg["login_on"] = bool(cfg.get("login_on"))
    tmp = NOTIFY_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, NOTIFY_FILE)
    try:
        os.chmod(NOTIFY_FILE, 0o600)
    except Exception:
        pass
    return cfg


def send_mail(cfg, subject, body):
    """同步发送邮件, 返回 (ok, err)。"""
    host = str(cfg.get("host") or "").strip()
    sender = str(cfg.get("sender") or "").strip()
    code = str(cfg.get("auth_code") or "").strip()
    tos = [x for x in re.split(r"[,，;；\s]+", str(cfg.get("to") or "")) if x]
    if not (host and sender and code and tos):
        return False, "未配置完整(需填: SMTP服务器/发件邮箱/授权码/收件邮箱)"
    try:
        port = int(cfg.get("port") or 465)
    except Exception:
        port = 465
    from email.header import Header
    from email.mime.text import MIMEText
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = sender
    msg["To"] = ", ".join(tos)
    try:
        if cfg.get("ssl", True):
            s = smtplib.SMTP_SSL(host, port, timeout=12)
        else:
            s = smtplib.SMTP(host, port, timeout=12)
            s.ehlo()
            s.starttls()
            s.ehlo()
        try:
            s.login(sender, code)
            s.sendmail(sender, tos, msg.as_string())
        finally:
            try:
                s.quit()
            except Exception:
                pass
        return True, ""
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


_AUTH_MAIL_SKIP_LOGGED = False


def notify_auto_cfg(task=None):
    global _AUTH_MAIL_SKIP_LOGGED
    cfg = notify_load()
    if not cfg.get("enabled"):
        _AUTH_MAIL_SKIP_LOGGED = False
        return None
    if not str(cfg.get("auth_code") or "").strip():
        if not _AUTH_MAIL_SKIP_LOGGED:
            _AUTH_MAIL_SKIP_LOGGED = True
            if task is not None:
                try:
                    task.add("邮件通知已终止：SMTP 授权码未填写")
                except Exception:
                    pass
        return None
    _AUTH_MAIL_SKIP_LOGGED = False
    return cfg


def _fmt_day(v):
    s = str(v or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return s


def notify_seat_success(task, title, record=None, when="today", exp_epoch=None,
                        fallback=None, extra_lines=None, ev=None):
    """选座/换座/续约成功后的邮件通知(署名: 图书馆预约小助手)。

    - record: 预约数据(today/tomorrow); 缺省自动抓取 my_seats
    - fallback: record 缺失时的兜底字段(场馆/座位等)
    - 未配置/发送失败/异常均只记日志, 不影响任务
    """
    try:
        cfg = notify_auto_cfg(task)
        if not cfg:
            return
        if ev:
            events = cfg.get("events") if isinstance(cfg.get("events"), dict) else {}
            if events.get(ev) is False:
                task.add(f"邮件通知已跳过: {title}（未勾选该事件）")
                return
        if record is None:
            cookie = resolve_cookie()
            if cookie:
                try:
                    ms = ti.my_seats(cookie)
                    record = ms.get(when) or ms.get("today") or ms.get("tomorrow")
                except Exception:
                    record = None
        merged = {}
        if isinstance(fallback, dict):
            merged.update(fallback)
        if isinstance(record, dict):
            merged.update({k: v for k, v in record.items() if v not in (None, "")})
        libtxt = (f"{merged.get('lib_name') or ''}"
                  f"{'-' + str(merged.get('lib_floor')) if merged.get('lib_floor') else ''}").strip()
        if not libtxt and merged.get("lib_id"):
            try:
                cookie = resolve_cookie()
                lib, _layout, _seats = ti.fetch_layout(cookie, int(merged.get("lib_id")))
                libtxt = (f"{lib.get('lib_name') or ''}"
                          f"{'-' + str(lib.get('lib_floor')) if lib.get('lib_floor') else ''}").strip()
            except Exception:
                pass
        seat = str(merged.get("seat_name") or merged.get("seat_key") or "").strip()
        key = str(merged.get("seat_key") or "").strip()
        day = _fmt_day(merged.get("day") or merged.get("date"))
        if not day and when == "today":
            day = datetime.now().strftime("%Y-%m-%d")
        exp_txt = ""
        try:
            ep = exp_epoch if exp_epoch is not None else ti.reserve_exp_epoch(merged)
            if ep:
                exp_txt = datetime.fromtimestamp(ep).strftime("%Y-%m-%d %H:%M")
        except Exception:
            exp_txt = ""
        if not exp_txt:
            exp_txt = str(merged.get("exp_date_str") or "").strip()
        if not exp_txt and when == "tomorrow":
            # 服务器未提供到期时间 → 按馆规默认「次日 08:30 最晚签到」
            try:
                base = datetime.strptime(day, "%Y-%m-%d") if day else None
            except ValueError:
                base = None
            if base is None:
                base = datetime.fromtimestamp(time.time() + 86400)
            exp_txt = base.strftime("%Y-%m-%d") + " 08:30"
        nowtxt = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        subject = f"【图书馆抢座】{title}"
        if libtxt or seat:
            subject += f"：{libtxt} {seat}".rstrip()
        lines = ["你好，你的图书馆座位状态有更新：", "",
                 f"事件：{title}"]
        if libtxt:
            lines.append(f"场馆：{libtxt}")
        if seat:
            lines.append(f"座位：{seat}" + (f"（编号 {key}）" if key and key != seat else ""))
        for label, val in (extra_lines or []):
            if val:
                lines.append(f"{label}：{val}")
        if exp_txt:
            lines.append(f"到期：{exp_txt}（最晚签到）")
        if day:
            lines.append(f"日期：{day}" + ("（明天）" if when == "tomorrow" else "（今天）"))
        lines += [f"时间：{nowtxt}", "", "请按时签到，祝你学习愉快！", "", "——图书馆预约小助手"]
        body = "\n".join(lines)
        ok, err = send_mail(cfg, subject, body)
        if ok:
            task.add(f"邮件通知已发送: {title} → {cfg.get('to')}")
        else:
            task.add(f"邮件通知发送失败: {err}")
    except Exception as e:
        try:
            task.add(f"邮件通知异常: {e}")
        except Exception:
            pass


def _expire_deadline(rec, kind, now):
    try:
        ep = ti.reserve_exp_epoch(rec, now=now)
    except Exception:
        ep = None
    if ep:
        return ep
    if kind == "tomorrow":
        day = str(rec.get("day") or rec.get("date") or "").strip()
        if len(day) == 8 and day.isdigit():
            try:
                return time.mktime(datetime.strptime(day + " 08:30", "%Y%m%d %H:%M").timetuple())
            except Exception:
                return None
    return None


def notify_swap_renew(task, cur, ok, stage="", err="", exp=None):
    """换座期间自动续预约的结果邮件(署名: 图书馆预约小助手)。

    ok=True: 续预约成功, 换座继续; ok=False: 续预约失败(stage=cancel 取消失败/未改动,
    stage=reserve 重约失败/原座位已取消), 换座结束。
    """
    try:
        cfg = notify_auto_cfg(task)
        if not cfg:
            return
        events = cfg.get("events") if isinstance(cfg.get("events"), dict) else {}
        if events.get("swap") is False:
            task.add("邮件通知已跳过: 自动换座提醒（未勾选该事件）")
            return
        cur = cur if isinstance(cur, dict) else {}
        libtxt = (f"{cur.get('lib_name') or ''}"
                  f"{'-' + str(cur.get('lib_floor')) if cur.get('lib_floor') else ''}").strip()
        seat = str(cur.get("seat_name") or cur.get("seat_key") or "").strip()
        key = str(cur.get("seat_key") or "").strip()
        exp_txt = ""
        try:
            ep = exp if exp else ti.reserve_exp_epoch(cur)
            if ep:
                exp_txt = datetime.fromtimestamp(ep).strftime("%Y-%m-%d %H:%M")
        except Exception:
            exp_txt = ""
        day = datetime.now().strftime("%Y-%m-%d")
        title = "自动换座暂未成功" if ok else "自动换座失败"
        subject = f"【图书馆抢座】{title}"
        if libtxt or seat:
            subject += f"：{libtxt} {seat}".rstrip()
        lines = [("你好，你的自动换座暂未成功，已为你自动续预约：" if ok
                  else "你好，你的自动换座未能成功："), "", f"事件：{title}"]
        if libtxt:
            lines.append(f"场馆：{libtxt}")
        if seat:
            lines.append(f"座位：{seat}" + (f"（编号 {key}）" if key and key != seat else ""))
        if exp_txt:
            lines.append(f"到期：{exp_txt}（最晚签到）")
        lines.append(f"日期：{day}（今天）")
        if ok:
            tail = ("距最晚签到不足 2 分钟仍未换到更合适的座位，程序已自动「取消预约 → 立即重约同一座位」"
                    "（自动续预约）成功，将继续为你自动换座。")
        elif stage == "cancel":
            tail = (f"距最晚签到不足 2 分钟仍未换座成功，自动续预约未能执行（取消预约失败：{err or '未知原因'}），"
                    "原座位未受影响，换座程序已停止，请检查后手动处理。")
        else:
            tail = (f"距最晚签到不足 2 分钟仍未换座成功，自动续预约失败（{err or '未知原因'}），"
                    "原座位已取消，换座程序已停止；请尽快重新预约，避免无法继续使用。")
        lines += ["", tail, "", "——图书馆预约小助手"]
        ok_send, err_send = send_mail(cfg, subject, "\n".join(lines))
        if ok_send:
            task.add(f"邮件通知已发送: {title} → {cfg.get('to')}")
        else:
            task.add(f"邮件通知发送失败: {err_send}")
    except Exception as e:
        try:
            task.add(f"邮件通知异常: {e}")
        except Exception:
            pass


def notify_expire_check(ms):
    """已选座位刷新时: 距到期小于设定分钟数发提醒; 到达到期时刻补发已到期。"""
    try:
        cfg = notify_auto_cfg(TASK)
        if not cfg:
            return ""
        if not cfg.get("expire_on"):
            return ""
        xm = cfg.get("expire_min") or 5
        now = time.time()
        for kind, daylabel in (("today", "今天"), ("tomorrow", "明天")):
            rec = (ms or {}).get(kind)
            if not isinstance(rec, dict) or not rec:
                continue
            st = rec.get("state_kind")
            if kind == "today" and st != "wait":
                continue
            if kind == "tomorrow" and st == "used":
                continue
            exp = _expire_deadline(rec, kind, now)
            if not exp:
                continue
            delta = exp - now
            if delta > xm * 60:
                continue
            tok = (ms or {}).get("s_token") if kind == "today" else ""
            base = "%s|%s|%s|%s|%s" % (kind, rec.get("day"), rec.get("lib_id"),
                                       rec.get("seat_key") or rec.get("seat_name"), tok or "")
            if delta <= 0:
                etype, title = "exp", "预约已到期"
                tail = "你预约的座位已到期！"
            else:
                etype, title = "soon", "预约即将到期"
                tail = f"你预约的座位将在 {xm} 分钟内到期，请按时签到或及时取消！"
            key = etype + "|" + base
            with EXPIRE_LOCK:
                if key in EXPIRE_SENT:
                    continue
                EXPIRE_SENT.add(key)
            libtxt = (f"{rec.get('lib_name') or ''}"
                      f"{'-' + str(rec.get('lib_floor')) if rec.get('lib_floor') else ''}").strip()
            seat = str(rec.get("seat_name") or rec.get("seat_key") or "").strip()
            skey = str(rec.get("seat_key") or "").strip()
            exp_txt = datetime.fromtimestamp(exp).strftime("%Y-%m-%d %H:%M")
            day_txt = datetime.fromtimestamp(exp).strftime("%Y-%m-%d")
            subject = f"【图书馆抢座】{title}"
            if libtxt or seat:
                subject += f"：{libtxt} {seat}".rstrip()
            lines = [f"你好，你的图书馆座位{title}：", "", f"事件：{title}"]
            if libtxt:
                lines.append(f"场馆：{libtxt}")
            if seat:
                lines.append(f"座位：{seat}" + (f"（编号 {skey}）" if skey and skey != seat else ""))
            lines.append(f"到期：{exp_txt}（最晚签到）")
            lines.append(f"日期：{day_txt}（{daylabel}）")
            lines += ["", tail, "", "——图书馆预约小助手"]
            body = "\n".join(lines)
            ok, err = send_mail(cfg, subject, body)
            if ok:
                TASK.add(f"到期提醒已发送: {title} → {cfg.get('to')}")
            else:
                TASK.add(f"到期提醒发送失败: {err}")
            return title
        return ""
    except Exception as e:
        try:
            TASK.add(f"到期提醒异常: {e}")
        except Exception:
            pass
        return ""


LOGIN_STATE = {"sent": False}
LOGIN_LOCK = threading.Lock()


COOKIE_NOTIFY = {"sig": "", "pre": False, "at": False}
COOKIE_NOTIFY_LOCK = threading.Lock()
COOKIE_PRE_SEC = 300          # 失效前 5 分钟提醒一次


def _notify_cfg(task=None):
    """兼容两套通知配置读取(plus/标准 用 notify_auto_cfg, 手机版直接用 notify_load)。"""
    fn = globals().get("notify_auto_cfg")
    if fn is not None:
        return fn(task)
    cfg = notify_load()
    return cfg if cfg.get("enabled") else None


def _fmt_ts(ts):
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return "-"


def _cookie_status():
    """给界面用的 Cookie 到期信息。只读登录时缓存, 不解析 Cookie。"""
    meta = ti.cookie_meta()
    if not meta:
        return {"status": "unknown", "expire_at": None, "expire_text": "",
                "expire_full": "", "remaining": None, "user_id": None}
    rem = int(meta.get("remaining") or 0)
    if rem <= 0:
        st = "expired"
    elif rem <= COOKIE_PRE_SEC:
        st = "soon"
    else:
        st = "ok"
    exp = int(meta.get("expire_at"))
    return {"status": st,
            "expire_at": exp,
            "expire_text": datetime.fromtimestamp(exp).strftime("%H:%M"),
            "expire_full": _fmt_ts(exp),
            "remaining": rem,
            "user_id": meta.get("user_id")}


def notify_cookie_expiry(kind, meta=None):
    """Cookie 到期提醒: kind='pre'(失效前5分钟) / 'at'(失效时)。每份 Cookie 各只发一次。"""
    try:
        cfg = _notify_cfg(TASK)
        if not cfg or not cfg.get("login_on"):
            return ""
        meta = meta if isinstance(meta, dict) else ti.cookie_meta()
        if not meta:
            return ""
        sig = str(meta.get("sig") or "")
        with COOKIE_NOTIFY_LOCK:
            if COOKIE_NOTIFY.get("sig") != sig:
                COOKIE_NOTIFY.update({"sig": sig, "pre": False, "at": False})
            if COOKIE_NOTIFY.get(kind):
                return ""
            COOKIE_NOTIFY[kind] = True
        exp_text = _fmt_ts(meta.get("expire_at"))
        if kind == "pre":
            subject = "【图书馆抢座】登录将在 5 分钟后失效"
            body = "\n".join([
                "你好，你的图书馆账号登录即将失效：",
                "",
                "事件：登录即将失效提醒",
                f"到期时间：{exp_text}",
                "剩余：约 5 分钟",
                f"时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}",
                "",
                "请在到期前打开程序重新登录，否则抢座、预约与签到都会失败。",
                "",
                "——图书馆预约小助手",
            ])
        else:
            subject = "【图书馆抢座】登录已失效：请重新登录"
            body = "\n".join([
                "你好，你的图书馆账号登录已失效：",
                "",
                "事件：登录失效提醒",
                f"到期时间：{exp_text}",
                "状态：未登录",
                f"时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}",
                "",
                "请打开程序重新登录，以免影响抢座、预约与签到。",
                "",
                "——图书馆预约小助手",
            ])
        ok, err = send_mail(cfg, subject, body)
        if ok:
            to = str(cfg.get("to") or "").strip()
            TASK.add(("登录即将失效提醒" if kind == "pre" else "登录失效提醒")
                     + "已发送" + (f" → {to}" if to else ""))
        else:
            with COOKIE_NOTIFY_LOCK:
                COOKIE_NOTIFY[kind] = False
            TASK.add(f"登录到期提醒发送失败: {err}")
    except Exception as e:
        try:
            TASK.add(f"登录到期提醒异常: {e}")
        except Exception:
            pass
    return ""


def cookie_watch_loop():
    """后台: 按登录时缓存的到期时刻, 失效前 5 分钟与失效时各提醒一次。不解析 Cookie。"""
    while True:
        try:
            meta = ti.cookie_meta()
            if meta:
                rem = int(meta.get("remaining") or 0)
                if rem <= 0:
                    notify_cookie_expiry("at", meta)
                elif rem <= COOKIE_PRE_SEC:
                    notify_cookie_expiry("pre", meta)
        except Exception:
            pass
        time.sleep(20)


def notify_login_check(ms=None, cookie=None):
    """已选座位刷新时: 未读取到任何座位信息且登录状态未登录 → 邮件提醒(每个失效周期一封)。"""
    try:
        cfg = notify_auto_cfg(TASK)
        if not cfg or not cfg.get("login_on"):
            return ""
        ms = ms if isinstance(ms, dict) else {}
        if ms.get("today") or ms.get("tomorrow"):
            LOGIN_STATE["sent"] = False
            return ""
        if ms.get("user"):
            LOGIN_STATE["sent"] = False
            return ""
        if not cookie:
            return ""
        try:
            d = ti.gql(cookie, "index", ti.QUERY_CURRENT, {})
            logged = bool(((d.get("userAuth") or {}).get("currentUser")))
        except ti.ApiError as e:
            if e.code == 40001 or "Access Denied" in str(e):
                logged = False
            else:
                return ""
        except Exception:
            return ""
        if logged:
            LOGIN_STATE["sent"] = False
            return ""
        if COOKIE_NOTIFY.get("at"):      # 到期提醒已发过, 不再重复
            return ""
        with LOGIN_LOCK:
            if LOGIN_STATE.get("sent"):
                return ""
            LOGIN_STATE["sent"] = True
        subject = "【图书馆抢座】登录已失效：请重新登录"
        body = "\n".join([
            "你好，你的图书馆账号登录已失效：",
            "",
            "事件：登录失效提醒",
            "状态：未登录",
            f"时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}",
            "",
            "请打开程序重新登录，以免影响抢座、预约与签到。",
            "",
            "——图书馆预约小助手",
        ])
        ok, err = send_mail(cfg, subject, body)
        if ok:
            TASK.add(f"登录失效提醒已发送 → {cfg.get('to')}")
        else:
            LOGIN_STATE["sent"] = False
            TASK.add(f"登录失效提醒发送失败: {err}")
    except Exception as e:
        try:
            TASK.add(f"登录失效提醒异常: {e}")
        except Exception:
            pass
        return ""
    return ""


# ---------------------------------------------------------------- 任务管理
class Task:
    def __init__(self):
        self.lock = threading.Lock()
        self.thread = None
        self.stop = threading.Event()
        self.running = False
        self.name = ""
        self.status = "idle"
        self.summary = ""
        self.logs = []
        self.gen = 0              # 日志代次: 每次 reset 递增, 供前端识别日志已重置
        self.seq = 0              # 当前代次内累计写入的日志条数(绝对序号)
        self.auto_renew = False   # 抢座/换座成功后的「自动续预约」触发标记
        self.renew_min = 5        # 续预约提前量(分钟)
        self.renew_gap = ti.RENEW_GAP  # 退座后到重约的基准延迟(秒), 0 = 立即重约
        self.renew_exp = None     # 当前预约到期时刻(epoch), 供 UI 显示
        self.renew_next = None    # 下一次自动续约时刻(epoch), 供 UI 显示

    def add(self, msg):
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
        with self.lock:
            self.logs.append(line)
            self.seq += 1
            if len(self.logs) > 800:
                self.logs = self.logs[-800:]
        print(line, flush=True)

    def reset(self):
        with self.lock:
            self.logs = []
            self.seq = 0
            self.gen += 1
        self.status = "running"
        self.summary = ""

    def snapshot(self, since=0, gen=None):
        with self.lock:
            reset = gen is not None and gen != self.gen
            if reset:
                since = 0
            if since >= self.seq:
                logs = []
            else:
                new = self.seq - since
                skip = max(0, len(self.logs) - new)
                logs = self.logs[skip:]
            n = self.seq
            cur_gen = self.gen
        return {"logs": logs, "next": n, "reset": reset, "gen": cur_gen,
                "running": self.running, "name": self.name, "status": self.status,
                "summary": self.summary, "renew_min": self.renew_min,
                "renew_exp": self.renew_exp, "renew_next": self.renew_next}


TASK = Task()


def start_task(name, target):
    stop_current()
    TASK.reset()
    TASK.name = name
    TASK.stop = threading.Event()
    _STOP_REF["ev"] = TASK.stop      # 点击链路（抢座/明日/换座）都看这一个
    TASK.running = True

    def runner():
        try:
            target(TASK.stop, TASK)
        except Exception as e:  # noqa
            TASK.add(f"任务异常: {e}")
            TASK.status = "error"
        finally:
            TASK.running = False
            _STOP_REF["ev"] = None       # 任务结束就别再影响后续点击
            if TASK.status == "running":
                TASK.status = "done"
            pending = TASK.auto_renew
            TASK.auto_renew = False
        # 抢座/换座成功后自动启动「自动续预约」(日志重置后在新任务里说明)
        if pending and TASK.status == "success" and not TASK.running:
            auto_start_renew()

    TASK.thread = threading.Thread(target=runner, daemon=True)
    TASK.thread.start()


def stop_current():
    """停止当前任务。无论 running 标记是否同步，都先把停止信号置位。

    以前是「running 且线程还活着」才 set；一旦标记被别的路径改成 False 而线程仍在跑，
    再点停止就成了空操作（界面上表现就是「停止按钮不管用」）。
    """
    try:
        TASK.stop.set()               # 无条件置位
    except Exception:
        pass
    th = TASK.thread
    if th and th.is_alive():
        th.join(timeout=3)
    TASK.running = False


def auto_start_renew():
    """抢座/换座成功后: 仅当存在「待签到」的今日预约时才自动启动续预约。"""
    cookie = resolve_cookie()
    if not cookie:
        TASK.add("自动续预约未启动: 未登录")
        return
    try:
        ms = ti.my_seats(cookie)
    except ti.ApiError as e:
        TASK.add(f"自动续预约未启动: 读取当前预约失败({e})")
        return
    cur = ms.get("today")
    if not cur or ti._swap_state(cur) != "wait":
        TASK.add("自动续预约未启动: 当前没有「待签到」的今日预约")
        return
    if TASK.running:
        return
    start_task("自动续预约", run_renew)
    TASK.add(f"已由任务成功自动触发自动续预约(提前 {TASK.renew_min} 分钟, 到期前自动取消并重约同一座位)")


def _startup_renew_check():
    """软件打开时: 检测是否存在「已预约·待签到」的今日座位, 有则立即启动自动续预约。"""
    time.sleep(5)
    try:
        if TASK.running:
            return
        cookie = resolve_cookie()
        if not cookie:
            TASK.add("打开时检测: 未登录, 未启动自动续预约")
            return
        try:
            ms = ti.my_seats(cookie)
        except ti.ApiError as e:
            if e.code == 40001:
                TASK.add("打开时检测: 登录态已失效, 请重新登录, 未启动自动续预约")
            else:
                TASK.add(f"打开时检测: 读取当前预约失败({e}), 未启动自动续预约")
            return
        cur = ms.get("today")
        if not cur or ti._swap_state(cur) != "wait":
            TASK.add("打开时检测: 当前无「待签到」的今日预约, 未启动自动续预约")
            return
        start_task("自动续预约", run_renew)
        TASK.add(f"打开时检测到「待签到」座位, 已自动启动自动续预约(提前 {TASK.renew_min} 分钟)")
    except Exception as e:
        try:
            TASK.add(f"打开时自动续预约检测异常: {e}")
        except Exception:
            pass


# ---------------------------------------------------------------- 业务
def qr_svg(url):
    import qrcode
    import qrcode.image.svg
    img = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue().decode("utf-8")


def qr_png_dataurl(url):
    """二维码 PNG 的 data URL, <img> 可被右键复制/写入剪贴板。"""
    import qrcode
    import qrcode.image.pil
    qr = qrcode.QRCode(border=2, box_size=8,
                       error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(image_factory=qrcode.image.pil.PilImage,
                        back_color="white", fill_color="black").convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def resolve_cookie():
    return ti.load_cookie()


# ---------------------------------------------------------------- 常用座位(写入官方账号)
# 官方系统里的「常用座位」最多两个槽位, 存在账号里(不是本地)。
# 这里直接读写它: 读 prereserveList; 写 mutation set(整表提交, 两个槽位一起带)。
OFTEN_MAX = 2


def often_slots():
    """读取官方账号里的常用座位(两个槽位)。未登录/网络异常直接抛出。"""
    cookie = resolve_cookie()
    if not cookie:
        raise RuntimeError("未登录, 请先登录")
    return ti.often_seats(cookie)


def often_write(slot, lib_id, seat_text):
    """把第 slot 个槽位写成 lib_id + seat_text(座位名或 key), 另一个槽位保持原样。"""
    cookie = resolve_cookie()
    if not cookie:
        raise RuntimeError("未登录, 请先登录")
    cur = ti.often_seats(cookie)
    key = ti.resolve_seat_key(cookie, lib_id, seat_text)     # 名字 -> key, 座位不存在会抛错
    arr = ti.often_seats_arrange(cur, int(slot), lib_id, key)
    return ti.often_seats_set(cookie, arr)



LISTS_FILE = os.path.expanduser("~/.ti_seat_lists-plus45.json")
LIST_KEYS = ("want", "ban", "tmSeat", "tmBan", "swapWant", "swapBan")
LIST_MAX = 200


def load_lists():
    try:
        with open(LISTS_FILE) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_lists(d):
    """规范化并写盘: 去空、去重(不分大小写)、每类最多 LIST_MAX 个。"""
    out = {}
    for k in LIST_KEYS:
        vals, seen = [], set()
        for x in (d.get(k) or []):
            v = str(x or "").strip()
            if not v or v.upper() in seen:
                continue
            vals.append(v)
            seen.add(v.upper())
            if len(vals) >= LIST_MAX:
                break
        out[k] = vals
    try:
        with open(LISTS_FILE, "w") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
        os.chmod(LISTS_FILE, 0o600)
    except Exception:
        pass
    return out


# ---------------------------------------------------------------- 座位权重(用户自定义, 按场馆整馆覆盖)
WEIGHTS_FILE = os.path.expanduser("~/.ti_seat_weights-26.json")
WEIGHTS_MAX = 2000


def load_weights_all():
    try:
        with open(WEIGHTS_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_weights_all(d):
    try:
        tmp = WEIGHTS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        os.replace(tmp, WEIGHTS_FILE)
        os.chmod(WEIGHTS_FILE, 0o600)
    except Exception:
        pass


def load_seat_weights(lib_id):
    """某场馆的用户座位权重 {seat_key: 1..10}；未设置返回空 dict。"""
    raw = (load_weights_all().get("libs") or {}).get(str(lib_id)) or {}
    w = raw.get("w") if isinstance(raw, dict) else None
    out = {}
    for k, v in (w or {}).items():
        try:
            iv = int(v)
        except (TypeError, ValueError):
            continue
        if 1 <= iv <= 10 and str(k or "").strip():
            out[str(k).strip()] = iv
    return out


def save_seat_weights(lib_id, weights):
    """整馆覆盖式保存；传空表则删除该场馆记录。"""
    clean = {}
    for k, v in (weights or {}).items():
        try:
            iv = int(v)
        except (TypeError, ValueError):
            continue
        ks = str(k or "").strip()
        if 1 <= iv <= 10 and ks:
            clean[ks] = iv
        if len(clean) >= WEIGHTS_MAX:
            break
    allw = load_weights_all()
    libs = allw.get("libs") if isinstance(allw.get("libs"), dict) else {}
    if clean:
        libs[str(lib_id)] = {"w": clean}
    else:
        libs.pop(str(lib_id), None)
    _write_weights_all({"v": 1, "libs": libs})
    return clean


# ---------------------------------------------------------------- 场馆偏好
VENUE_PREFS_FILE = os.path.expanduser("~/.ti_venue_prefs-26.json")
VENUE_CACHE_FILE = os.path.expanduser("~/.ti_venue_cache-26.json")


def _write_json_atomic(path, data):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _venue_rows(raw):
    rows = []
    for lb in raw or []:
        if not isinstance(lb, dict):
            continue
        try:
            lid = str(int(lb.get("id") or lb.get("lib_id")))
        except Exception:
            continue
        name = str(lb.get("name") or lb.get("lib_name") or "").strip()
        floor = str(lb.get("floor") or lb.get("lib_floor") or "").strip()
        opened = bool(lb.get("open", lb.get("is_open")))
        rows.append({"id": lid, "name": name, "floor": floor,
                     "label": f"{name}-{floor}" if floor else name,
                     "open": opened, "closed": not opened})
    return rows


def load_venue_cache():
    try:
        with open(VENUE_CACHE_FILE, encoding="utf-8") as f:
            d = json.load(f)
        raw = d.get("libs") if isinstance(d, dict) else d
        return _venue_rows(raw if isinstance(raw, list) else [])
    except Exception:
        return []


def save_venue_cache(raw):
    rows = _venue_rows(raw)
    _write_json_atomic(VENUE_CACHE_FILE,
                       {"version": 1, "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "libs": rows})
    return rows


def refresh_venue_cache(cookie):
    rows = _venue_rows(ti.list_libs(cookie))
    if not rows:
        raise RuntimeError("未获取到场馆列表")
    save_venue_cache(rows)
    return rows


def load_venue_prefs():
    """读取场馆档位覆盖（只存用户改过的场馆，默认档位实时推导）。"""
    try:
        with open(VENUE_PREFS_FILE, encoding="utf-8") as f:
            d = json.load(f)
        raw = d.get("venues") if isinstance(d, dict) and isinstance(d.get("venues"), dict) else d
        out = {}
        if isinstance(raw, dict):
            for k, v in raw.items():
                t = str(v or "").strip().upper()
                if t in ti.VENUE_TIERS:
                    out[str(k)] = t
        return out
    except Exception:
        return {}


def save_venue_prefs(prefs):
    data = {"version": 1, "venues": {str(k): str(v) for k, v in (prefs or {}).items()
                                      if str(v) in ti.VENUE_TIERS}}
    _write_json_atomic(VENUE_PREFS_FILE, data)
    return data["venues"]


def save_venue_pref_rows(rows):
    """保存界面中的场馆档位；归入默认档的项会删除原覆盖，保留未显示场馆的设置。"""
    prefs = load_venue_prefs()
    cache = {x["id"]: x for x in load_venue_cache()}
    for lib, tier in (rows or {}).items():
        lib = str(lib or "").strip()
        tier = str(tier or "").strip().upper()
        if not lib or tier not in ti.VENUE_TIERS:
            raise ValueError("场馆或档位参数错误")
        lb = cache.get(lib)
        dflt = ti.default_venue_tier(lb.get("name", ""), lb.get("floor", "")) if lb else None
        if dflt and tier == dflt:
            prefs.pop(lib, None)
        else:
            prefs[lib] = tier
    save_venue_prefs(prefs)
    return prefs


def set_venue_tier(lib_id, tier):
    tier = str(tier or "").strip().upper()
    if tier not in ti.VENUE_TIERS:
        raise ValueError("档位应为 A / B / C")
    prefs = load_venue_prefs()
    prefs[str(lib_id)] = tier
    save_venue_prefs(prefs)
    return tier


def reset_venue_prefs():
    save_venue_prefs({})
    return {}


def venue_tier_snapshot(cookie, lib_ids=None):
    """任务启动时快照档位；返回 ({lib_id: A/B/C}, {lib_id: 场馆名})。"""
    prefs = load_venue_prefs()
    labels, floors, libs = {}, {}, []
    try:
        libs = ti.list_libs(cookie)
    except Exception:
        libs = []
    for lb in libs:
        try:
            lid = str(int(lb.get("lib_id")))
        except Exception:
            continue
        name = str(lb.get("lib_name") or "").strip()
        floor = str(lb.get("lib_floor") or "").strip()
        labels[lid] = f"{name}-{floor}" if floor else name
        floors[lid] = floor
    if lib_ids is None:
        ids = []
        for lb in libs:
            if lb.get("is_open"):
                try:
                    ids.append(int(lb.get("lib_id")))
                except Exception:
                    pass
    else:
        ids = [int(x) for x in (lib_ids or [])]
    tiers = {}
    for key in set(labels) | {str(lid) for lid in ids}:
        tiers[key] = prefs.get(key) or ti.default_venue_tier(labels.get(key, ""), floors.get(key, ""))
    return tiers, labels


def _tier_group_text(tier, lib_ids, tiers, labels):
    items = []
    for lid in lib_ids:
        if tiers.get(str(lid), "C") == tier:
            items.append(labels.get(str(lid)) or str(lid))
    return (tier + "=" + ("、".join(items) if items else "—"))


def rank_free_seats(free, lib_name="", lib_floor="", wmap=None, want_up=None, topn=10):
    """按「抢座用的同一套权重」给空座排序，取前 topn 个。

    优先级与 pick_best_seat 一致：目标座位 > 目标座位相邻 > 权重高 > 接口原顺序。
    返回 [(座位名, 权重), ...]
    """
    want_up = [str(w).strip().upper() for w in (want_up or []) if str(w).strip()]
    nb_keys, nb_names = set(), set()
    for w in want_up:
        m = re.match(r"^(\d+)\s*,\s*(\d+)$", w)
        if m:
            x, y = int(m.group(1)), int(m.group(2))
            nb_keys |= {f"{x - 1},{y}", f"{x + 1},{y}", f"{x},{y - 1}", f"{x},{y + 1}"}
        try:
            nb_names |= {n.upper() for n in ti.seat_neighbors(w)}
        except Exception:
            pass
    base = ti.floor_base(lib_name or "", lib_floor or "")   # 楼层基数对排名无影响，展示时减掉
    rows = []
    for i, s in enumerate(free):
        nm = str(s.get("name") or "").strip()
        key = str(s.get("key") or "").strip()
        if not nm:
            continue
        up_nm, up_key = nm.upper(), key.upper()
        if up_nm in want_up or up_key in want_up:
            prio = 3
        elif up_key in nb_keys or up_nm in nb_names:
            prio = 2
        else:
            prio = 0
        rows.append((prio, ti.eff_weight(s, lib_name, lib_floor, wmap), i, nm))
    rows.sort(key=lambda r: (-r[0], -r[1], r[2]))
    return [(nm, round(float(w) - base, 2)) for _p, w, _i, nm in rows[:max(1, int(topn))]]


def _venue_meta(lib_id):
    """(名称, 楼层, 档位)：优先用本地场馆缓存，取不到就退回 id 与默认档。"""
    lid = str(lib_id)
    name = floor = ""
    for row in load_venue_cache() or []:
        if str(row.get("id")) == lid:
            name, floor = row.get("name") or "", row.get("floor") or ""
            break
    tier = (load_venue_prefs() or {}).get(lid) or "C"
    label = (name + (("-" + floor) if floor else "")) or ("场馆 " + lid)
    return label, name, floor, tier


def grab_round_ui(stop, task, lib_id, want_up, cond, cond_val, include_nb,
                  wmap=None, ban=None, rows="", cols="", cells_lock="", with_rank=False):
    """界面识别抓取一轮：截图 → 识别 → 套用与接口模式完全相同的筛选/权重规则。

    返回结构与 grab_round 对齐，run_grab 后续逻辑（通知 / 手动确认 / 点击）不需要改。
    """
    wxc = _wx()
    sv = _sight()
    label, lib_name, lib_floor, tier = _venue_meta(lib_id)
    out = {"target": None, "lib": lib_id, "libname": label, "tier": tier,
           "pool_n": 0, "ranked": [], "statuses": [], "stopped": False,
           "expired": False, "failed": False}
    if stop.is_set():
        out["stopped"] = True
        return out
    cal = wxc.load_calib(lib_id)
    if not cal:
        out["error"] = f"{label} 还没标定（设置 → 窗口标定）"
        return out
    try:
        win = wxc.resolve_win(cal, strict=True)
    except Exception as e:
        out["error"] = f"找不到标定时的微信窗口：{e}"
        return out
    # 每轮先点右上角「刷新」：界面识别读的是屏幕像素，不刷新就永远是旧快照。
    # 刷新节奏由外层轮询控制（同一套 interval±随机、冷却），这里不再另加定时器。
    try:
        rok, rmsg = wxc.reload_page(win, log=task.add, stop=stop)
    except Exception as e:
        rok, rmsg = False, str(e)
    if stop.is_set():
        out["stopped"] = True
        return out
    if not rok:
        task.add(f"刷新失败：{rmsg}（改用当前画面识别）")
    good, why = wxc.verify(cal)
    if not good:
        out["error"] = f"标定失效：{why}"
        return out
    try:
        im, scale = wxc.grab_window(win)
    except Exception as e:
        out["error"] = f"截图失败：{e}（检查屏幕录制权限）"
        return out
    if stop.is_set():
        out["stopped"] = True
        return out
    res = sv.analyze_calib(im, cal, win, scale)
    table = ui_seat_table(lib_id)

    bans = ti.ban_set(ban)
    rspan = _ui_parse_span(rows)
    cspan = _ui_parse_span(cols)
    locked = _ui_parse_cells(cells_lock)
    seats = []
    n_state = {}
    for c in res.get("cells") or []:
        x, y = c["x"], c["y"]
        # 图例（有人/暂离/监督/可选/已选/入口）的小色块也落在网格上，会被识别成格子。
        # 有本地座位表时以它为准，只保留真实存在的坐标，避免点到图例上。
        if table and (x, y) not in table:
            continue
        if rspan and not (rspan[0] <= y <= rspan[1]):
            continue
        if cspan and not (cspan[0] <= x <= cspan[1]):
            continue
        meta = table.get((x, y)) or {}
        n_state[c["state"]] = n_state.get(c["state"], 0) + 1
        seats.append({"x": x, "y": y,
                      "name": meta.get("name") or f"{x},{y}",
                      "key": meta.get("key") or "",
                      "type": 1, "status": (c["state"] != "free")})
    free = [x for x in seats if not x["status"] and not ti.is_banned(x, bans)]
    # 判定明细：空0 时能一眼看出是"全被判成有人"还是"空座被当成不是座位丢了"
    _cn = {"red": "有人", "gray": "暂离", "blue": "蓝", "green": "绿", "orange": "橙"}
    detail = " ".join(f"{_cn[k]}{n_state[k]}" for k in ("red", "gray", "blue", "green", "orange")
                      if n_state.get(k))
    # 座位表里有、且落在这次截图范围内，但被判成"不是座位"直接丢掉的格子数
    # （空座是细描边 + 小字，特征比"有人"的大色块弱，被漏掉的空座就丢在这里）
    lost = 0
    if table:
        iw, ih = im.size
        ox, oy = float(win.get("x", 0)), float(win.get("y", 0))
        inside = 0
        for (tx, ty) in table:
            if rspan and not (rspan[0] <= ty <= rspan[1]):
                continue
            if cspan and not (cspan[0] <= tx <= cspan[1]):
                continue
            px = (cal["ax"] * tx + cal["bx"] - ox) * scale
            py = (cal["ay"] * ty + cal["by"] - oy) * scale
            if 0 <= px < iw and 0 <= py < ih:
                inside += 1
        lost = max(0, inside - len(seats))
    out["statuses"].append(f"{label}({lib_id}) 屏上{len(seats)} 空{len(free)}"
                           + (f" [{detail}]" if detail else "")
                           + (f" 丢{lost}" if lost else ""))
    pool = free
    if cond == 3:
        pool = ti.cond_filter_seats(free, 3, " ".join(want_up), include_nb)
    elif cond == 2:
        row_pool = ti.cond_filter_seats(free, 2, cond_val)
        tgt_pool = ti._wants_in(free, want_up)
        pool = ti._merge_seats(tgt_pool, row_pool)
    if locked:
        hit = [x for x in pool if (x["x"], x["y"]) in locked]
        if hit:
            pool = hit
    cand = ti.pick_best_seat(pool, lib_name, lib_floor, want_up, wmap=wmap)
    if cand:
        out["target"] = cand
        out["pool_n"] = len(pool)
        if with_rank:
            out["ranked"] = rank_free_seats(pool, lib_name, lib_floor, wmap, want_up, BOTH_N)
    return out


def grab_round(stop, task, cookie, lib_ids, want_up, cond, cond_val, include_nb, venue_tiers,
               ban=None, wmaps=None, with_rank=False):
    """立即抢座的一轮档位扫描（严格 A→B→C 回扫，不改变座位挑选规则）。

    with_rank=True 时才顺带算「空座权重榜」（仅通知模式要用来列出前 N 个），
    抢座模式不走这段，保证两条路互不影响。
    """
    bans = ti.ban_set(ban)
    groups = {t: [lid for lid in lib_ids if venue_tiers.get(str(lid), "C") == t]
              for t in ti.VENUE_TIERS}
    names, statuses = {}, []
    state = {"first": True, "expired": False, "stopped": False,
             "failed": bool(lib_ids)}

    def scan(tier):
        for lid in groups[tier]:
            if stop.is_set():
                state["stopped"] = True
                return None
            if not state["first"]:
                if stop.wait(ti.request_gap()):
                    state["stopped"] = True
                    return None
            state["first"] = False
            try:
                lib, layout, seats = ti.fetch_layout(cookie, lid)
            except ti.ApiError as e:
                if e.code == 40001:
                    state["expired"] = True
                    return None
                statuses.append(f"{lid}:ERR({e})")
                continue
            except Exception:
                statuses.append(f"{lid}:NET")
                continue
            state["failed"] = False
            try:
                ui_seats_save(lid, seats)     # 缓存座位名，界面识别靠它把坐标翻成座位名
            except Exception:
                pass
            name = f"{lib.get('lib_name')}{('-' + lib.get('lib_floor')) if lib.get('lib_floor') else ''}"
            names[lid] = name
            free = [s for s in seats if ti.is_free(s) and not ti.is_banned(s, bans)]
            statuses.append(f"{name}({lid}) 余{len(free)}")
            pool = free
            if cond == 3:
                pool = ti.cond_filter_seats(free, 3, " ".join(want_up), include_nb)
            elif cond == 2:
                row_pool = ti.cond_filter_seats(free, 2, cond_val)
                tgt_pool = ti._wants_in(free, want_up)
                pool = ti._merge_seats(tgt_pool, row_pool)
            cand = ti.pick_best_seat(pool, lib.get("lib_name", ""), lib.get("lib_floor", ""),
                                     want_up, wmap=(wmaps or {}).get(str(lid)))
            if cand:
                hit = {"target": cand, "lib": lid, "libname": name, "tier": tier}
                if with_rank:
                    hit["pool_n"] = len(pool)
                    hit["ranked"] = rank_free_seats(pool, lib.get("lib_name", ""),
                                                    lib.get("lib_floor", ""),
                                                    (wmaps or {}).get(str(lid)),
                                                    want_up, BOTH_N)
                return hit
        return None

    def snap(label):
        task.add(label + " ...")

    selected = scan("A")
    if state["expired"] or state["stopped"]:
        return {"target": None, "statuses": statuses, "names": names, **state}
    if selected is None:
        b = scan("B")
        if state["expired"] or state["stopped"]:
            return {"target": None, "statuses": statuses, "names": names, **state}
        if b is not None:
            snap("B 档有候选，回扫 A 档确认")
            a2 = scan("A")
            if state["expired"] or state["stopped"]:
                return {"target": None, "statuses": statuses, "names": names, **state}
            if a2 is not None:
                snap("A 档复扫发现候选，优先选 A")
                selected = a2
            else:
                snap("A 档复扫仍无座，选择 B 档")
                selected = b
        else:
            c = scan("C")
            if state["expired"] or state["stopped"]:
                return {"target": None, "statuses": statuses, "names": names, **state}
            if c is not None:
                snap("C 档有候选，回扫 A、B 档确认")
                a2 = scan("A")
                if state["expired"] or state["stopped"]:
                    return {"target": None, "statuses": statuses, "names": names, **state}
                if a2 is not None:
                    snap("A 档复扫发现候选，优先选 A")
                    selected = a2
                else:
                    b2 = scan("B")
                    if state["expired"] or state["stopped"]:
                        return {"target": None, "statuses": statuses, "names": names, **state}
                    if b2 is not None:
                        snap("B 档复扫发现候选，优先选 B")
                        selected = b2
                    else:
                        snap("A、B 档复扫仍无座，选择 C 档")
                        selected = c
    return {"target": (selected or {}).get("target"),
            "lib": (selected or {}).get("lib"),
            "libname": (selected or {}).get("libname"),
            "tier": (selected or {}).get("tier"),
            "pool_n": (selected or {}).get("pool_n") or 0,
            "ranked": (selected or {}).get("ranked") or [],
            "statuses": statuses, "names": names, **state}


# ---------------------------------------------------------------- 空座通知（仅监控模式）
WATCH_EVENTS = []            # 最近的通知事件，前端轮询取用
WATCH_LOCK = threading.Lock()
WATCH_GAP = 60               # 同一份名单 60 秒内只提醒一次，免得刷屏
BOTH_N = 10                  # 通知里列出权重最高的前几个空座
WATCH_MAX_FREE = 30          # 仅通知模式：单个场馆空座超过这个数就停止监控


def push_watch_event(title, msg, short=None, payload=None):
    """塞一条通知进队列（前端轮询后弹窗），同时发一条 macOS 通知（short 用于系统横幅）。"""
    ev = {"id": round(time.time(), 3), "title": title, "msg": msg}
    if payload:
        ev["payload"] = payload
    with WATCH_LOCK:
        WATCH_EVENTS.append(ev)
        del WATCH_EVENTS[:-100]
    try:
        body = str(short or msg)
        script = ('display notification "%s" with title "%s" sound name "Glass"'
                  % (body.replace('"', '\\"'), str(title).replace('"', '\\"')))
        subprocess.Popen(["/usr/bin/osascript", "-e", script],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass
    return ev


# ---------------------------------------------------------------- 选座成功闹铃
# 抢到座位（点完「确认选座」/ 明日预约成功 / 手动确认完成 / 换座成功）后，
# 隔 X 分钟响铃提醒。X 由用户在 设置 → 选座成功闹铃 里自己填。
ALARM_FILE = os.path.join(os.path.expanduser("~"), ".ti_alarm-plus31.json")
ALARM_DEFAULT = {"enabled": False, "minutes": 10, "ring_sec": 20,
                 "sound": "Submarine", "dialog": True}
ALARM_MIN_MIN, ALARM_MAX_MIN = 1, 180     # 延迟分钟数的上下限
ALARM_MAX_SEC = 120                       # 响铃时长上限
SOUND_DIR = "/System/Library/Sounds"
ALARM_SOUNDS = {"Submarine": "潜水艇 · 低沉", "Sosumi": "警报 · 尖锐",
                "Glass": "玻璃 · 清脆", "Hero": "英雄", "Ping": "乒乓",
                "Funk": "放克", "Blow": "吹气", "Bottle": "瓶子",
                "Frog": "青蛙", "Morse": "摩斯", "Purr": "呼噜", "Tink": "叮"}

_ALARM_LOCK = threading.Lock()
_ALARM = {"gen": 0, "deadline": 0.0, "info": {}, "ringing": False, "ev": None}


def _alarm_int(v, lo, hi, dft):
    try:
        return max(lo, min(hi, int(round(float(v)))))
    except Exception:
        return dft


def alarm_norm(cfg):
    """把任意输入收敛成合法配置（分钟 / 秒 / 铃声名都夹在可用范围内）。"""
    c = dict(ALARM_DEFAULT)
    if isinstance(cfg, dict):
        c.update({k: cfg[k] for k in ALARM_DEFAULT if k in cfg})
    c["enabled"] = bool(c.get("enabled"))
    c["dialog"] = bool(c.get("dialog"))
    c["minutes"] = _alarm_int(c.get("minutes"), ALARM_MIN_MIN, ALARM_MAX_MIN,
                              ALARM_DEFAULT["minutes"])
    c["ring_sec"] = _alarm_int(c.get("ring_sec"), 3, ALARM_MAX_SEC,
                               ALARM_DEFAULT["ring_sec"])
    snd = str(c.get("sound") or "")
    c["sound"] = snd if snd in ALARM_SOUNDS else ALARM_DEFAULT["sound"]
    return c


def alarm_load():
    try:
        with open(ALARM_FILE, encoding="utf-8") as f:
            return alarm_norm(json.load(f))
    except Exception:
        return dict(ALARM_DEFAULT)


def alarm_save(cfg):
    c = alarm_norm(cfg)
    try:
        with open(ALARM_FILE, "w", encoding="utf-8") as f:
            json.dump(c, f, ensure_ascii=False)
    except Exception:
        pass
    return c


def alarm_sound_path(name):
    p = os.path.join(SOUND_DIR, "%s.aiff" % (name or ""))
    if not os.path.exists(p):
        p = os.path.join(SOUND_DIR, "%s.aiff" % ALARM_DEFAULT["sound"])
    return p if os.path.exists(p) else ""


def _alarm_dialog(info, ring_sec):
    """再弹一个系统级对话框：窗口被盖住 / 人不在电脑前也能看见。"""
    try:
        mins = int(info.get("minutes") or 0)
        head = "⏰ 选座后 %d 分钟" % mins if mins else "⏰ 闹铃"
        body = str(info.get("msg") or "").replace('"', '\\"').replace("\n", " ")
        script = ('display alert "%s" message "%s" as critical giving up after %d'
                  % (head.replace('"', '\\"'), body, max(10, min(90, int(ring_sec)))))
        subprocess.Popen(["/usr/bin/osascript", "-e", script],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def _alarm_play(path, ring_sec, ev):
    """循环播放铃声，直到响够时长或用户点了「停止闹铃」。"""
    t0 = time.time()
    while time.time() - t0 < ring_sec and not ev.is_set():
        p = None
        try:
            p = subprocess.Popen(["/usr/bin/afplay", path],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            return
        while p.poll() is None and not ev.is_set() and time.time() - t0 < ring_sec:
            time.sleep(0.08)
        if p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass
        if ev.wait(0.45):
            return


def _alarm_worker(gen, deadline, cfg, info, ev):
    while True:                       # 倒计时；期间可被取消
        left = deadline - time.time()
        if left <= 0:
            break
        if ev.wait(min(left, 1.0)):
            return
    with _ALARM_LOCK:
        if _ALARM["gen"] != gen:
            return
        _ALARM["ringing"] = True
    try:
        mins = int(info.get("minutes") or 0)
        _wxlog("⏰ 闹铃响铃（%s）" % ("选座后 %d 分钟" % mins if mins else "试鸣"))
        push_watch_event("图书馆抢座 · 闹铃", info.get("msg") or "该看座位了",
                         short=str(info.get("msg") or "")[:120],
                         payload={"kind": "alarm", "minutes": mins,
                                  "seat": info.get("seat") or "",
                                  "libname": info.get("libname") or "",
                                  "reason": info.get("kind") or "grab"})
        if cfg.get("dialog"):
            _alarm_dialog(info, cfg.get("ring_sec") or 20)
        path = alarm_sound_path(cfg.get("sound"))
        if path:
            _alarm_play(path, int(cfg.get("ring_sec") or 20), ev)
    except Exception as e:
        try:
            _wxlog("闹铃异常: %s" % e)
        except Exception:
            pass
    finally:
        with _ALARM_LOCK:
            if _ALARM["gen"] == gen:
                _ALARM["ringing"] = False
                _ALARM["deadline"] = 0.0


def alarm_schedule(seat="", libname="", kind="grab", minutes=None, cfg=None, seconds=None):
    """排一个闹铃：默认 minutes 分钟后响；seconds 给定时按秒（试鸣用）。"""
    cfg = alarm_norm(cfg or alarm_load())
    if not cfg.get("enabled"):
        return None
    if seconds is not None:
        delay = max(1.0, float(seconds))
        mins = max(0, int(round(delay / 60.0)))
    else:
        mins = _alarm_int(minutes if minutes is not None else cfg.get("minutes"),
                          ALARM_MIN_MIN, ALARM_MAX_MIN, ALARM_DEFAULT["minutes"])
        delay = mins * 60.0
    deadline = time.time() + delay
    who = " ".join([x for x in (libname, seat) if x])
    if mins >= 1:
        msg = ("%s 已选座，%d 分钟到了 —— 该看一眼座位了" % (who, mins)) if who \
            else ("选座已完成，%d 分钟到了 —— 该看一眼座位了" % mins)
    else:
        msg = "闹铃试鸣：这就是响铃时的样子（%s 已选座）" % (who or "座位")
    info = {"seat": seat or "", "libname": libname or "", "kind": kind or "grab",
            "minutes": mins, "msg": msg}
    ev = threading.Event()
    with _ALARM_LOCK:
        old = _ALARM.get("ev")
        _ALARM["gen"] += 1
        _ALARM["ev"] = ev
        _ALARM["deadline"] = deadline
        _ALARM["info"] = info
        _ALARM["ringing"] = False
        gen = _ALARM["gen"]
    if old is not None:               # 上一个闹铃作废（同时按住正在响的）
        old.set()
    threading.Thread(target=_alarm_worker,
                     args=(gen, deadline, cfg, info, ev), daemon=True).start()
    return {"deadline": deadline, "minutes": mins, "info": info}


def alarm_cancel(reason="user"):
    """取消当前闹铃；正在响的立刻停。"""
    with _ALARM_LOCK:
        ev = _ALARM.get("ev")
        _ALARM["gen"] += 1
        _ALARM["ev"] = None
        _ALARM["deadline"] = 0.0
        _ALARM["ringing"] = False
        _ALARM["info"] = {}
    if ev is not None:
        ev.set()
    return {"ok": True, "reason": reason}


def alarm_state():
    with _ALARM_LOCK:
        deadline = float(_ALARM["deadline"] or 0)
        st = {"scheduled": deadline > 0, "deadline": deadline,
              "ringing": bool(_ALARM["ringing"]),
              "minutes": int((_ALARM["info"] or {}).get("minutes") or 0),
              "info": dict(_ALARM["info"] or {})}
    st["left"] = max(0, int(round(deadline - time.time()))) if deadline else 0
    return st


def alarm_after_seat(task=None, libname="", seat="", kind="grab"):
    """选座成功后的统一入口：按设置排闹铃，并在日志里写清楚几点响。"""
    try:
        cfg = alarm_load()
        if not cfg.get("enabled"):
            return None
        r = alarm_schedule(seat=seat, libname=libname, kind=kind, cfg=cfg)
        if r and task is not None:
            task.add("⏰ 已设置闹铃：%d 分钟后（%s）响铃 —— 可在 设置 → 选座成功闹铃 里取消"
                     % (r["minutes"],
                        time.strftime("%H:%M:%S", time.localtime(r["deadline"]))))
        return r
    except Exception as e:
        try:
            if task is not None:
                task.add("闹铃设置失败: %s" % e)
        except Exception:
            pass
        return None


@app.route("/api/alarm")
def api_alarm_get():
    cfg = alarm_load()
    return jsonify({"ok": True, "cfg": cfg, "state": alarm_state(),
                    "sounds": ALARM_SOUNDS,
                    "limits": {"min": ALARM_MIN_MIN, "max": ALARM_MAX_MIN,
                               "sec_max": ALARM_MAX_SEC}})


@app.route("/api/alarm", methods=["POST"])
def api_alarm_set():
    d = request.get_json(force=True, silent=True) or {}
    cfg = alarm_save(d.get("cfg") if isinstance(d.get("cfg"), dict) else d)
    if not cfg.get("enabled"):
        alarm_cancel("disabled")
    return jsonify({"ok": True, "cfg": cfg, "state": alarm_state()})


@app.route("/api/alarm/cancel", methods=["POST"])
def api_alarm_cancel():
    return jsonify(alarm_cancel("user"))


@app.route("/api/alarm/test", methods=["POST"])
def api_alarm_test():
    """mode=sound 只试听 3 秒；mode=full 让整套闹铃（通知 + 弹窗 + 铃声）8 秒后真响一次。"""
    d = request.get_json(force=True, silent=True) or {}
    cfg = alarm_norm(d.get("cfg") if isinstance(d.get("cfg"), dict) else d)
    mode = str(d.get("mode") or "sound")
    if mode == "full":
        c2 = dict(cfg, enabled=True)
        r = alarm_schedule(kind="test", cfg=c2, seconds=8)
        if not r:
            return jsonify({"ok": False, "message": "闹铃未能启动"})
        return jsonify({"ok": True, "mode": "full", "deadline": r["deadline"]})
    path = alarm_sound_path(cfg.get("sound"))
    if not path:
        return jsonify({"ok": False, "message": "系统铃声文件不存在"})
    ev = threading.Event()
    threading.Thread(target=_alarm_play, args=(path, 3, ev), daemon=True).start()
    return jsonify({"ok": True, "mode": "sound"})


@app.route("/api/cleanup", methods=["POST", "GET"])
def api_cleanup():
    """清掉程序产生的临时文件（截图等）。退出应用时外壳会调它。"""
    try:
        wxc = _wx()
        removed = wxc.purge_temp(max_age=0)
        return jsonify({"ok": True, "removed": removed,
                        "left": wxc.shot_stats().get("temp_files")})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)})


@app.route("/api/watch/events")
def api_watch_events():
    """仅通知模式的通知队列：前端轮询 since 之后的新事件，弹窗提醒。"""
    try:
        since = float(request.args.get("since", "0") or 0)
    except (TypeError, ValueError):
        since = 0.0
    with WATCH_LOCK:
        out = [e for e in WATCH_EVENTS if float(e["id"]) > since]
    return jsonify({"ok": True, "events": out})


def _sight():
    """座位识别模块（纯界面模式用）。"""
    if TOOLS_DIR not in sys.path:
        sys.path.insert(0, TOOLS_DIR)
    import seatvision
    return seatvision


UI_SEATS_FILE = os.path.join(os.path.expanduser("~"), ".ti_ui_seats.json")


def _ui_seats_load():
    try:
        d = json.load(open(UI_SEATS_FILE, encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def ui_seats_save(lib_id, seats):
    """把接口读到的座位表（x/y/name/key）缓存下来，供界面识别反查座位名。"""
    try:
        d = _ui_seats_load()
        d[str(lib_id)] = {"ts": int(time.time()),
                          "seats": [{"x": int(s["x"]), "y": int(s["y"]),
                                     "name": str(s.get("name") or ""),
                                     "key": str(s.get("key") or "")}
                                    for s in seats
                                    if s.get("x") is not None and str(s.get("name") or "").strip()]}
        json.dump(d, open(UI_SEATS_FILE, "w", encoding="utf-8"), ensure_ascii=False)
    except Exception:
        pass


def ui_seat_table(lib_id):
    """返回 {(x,y): {"name","key"}}；没有缓存则空表。"""
    row = _ui_seats_load().get(str(lib_id)) or {}
    out = {}
    for s in row.get("seats") or []:
        out[(int(s["x"]), int(s["y"]))] = {"name": s.get("name") or "",
                                           "key": s.get("key") or ""}
    return out


def _ui_parse_cells(text):
    """'3,22 5,22' → {(3,22),(5,22)}；也接受中文逗号与空格混排。"""
    out = set()
    for tok in re.split(r"[\s,;，；]+", str(text or "").strip()):
        if not tok:
            continue
        m = re.match(r"^\(?(\d+)[,:\-](\d+)\)?$", tok)
        if m:
            out.add((int(m.group(1)), int(m.group(2))))
    return out


def _ui_parse_span(text):
    """'3-8' / '5' → (lo, hi)；空 → None。"""
    t = str(text or "").strip()
    if not t:
        return None
    m = re.match(r"^(\d+)\s*[-~到]\s*(\d+)$", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        return (min(a, b), max(a, b))
    if t.isdigit():
        return (int(t), int(t))
    return None


def ui_pick_lib(lib_ids):
    """在勾选的已标定场馆里，认出微信当前打开的是哪个（页面指纹优先，窗口尺寸兜底）。

    界面识别一次只能看一个页面，但主页可能勾了多个场馆 —— 用标定时存的页面指纹
    比对一次截图，就能知道该按哪份标定去识别，不需要用户再去设置里单独指定。
    """
    wxc = _wx()
    try:
        win = wxc.find_page_window(need_click=False)
        im, _sc = wxc.grab_window(win)
    except Exception:
        return []
    hit, geo = [], []
    for lid in lib_ids:
        try:
            cal = wxc.load_calib(lid)
        except Exception:
            cal = None
        if not cal:
            continue
        sig = cal.get("sig")
        if sig:
            try:
                same, _why = wxc.page_sig_score(sig, im)
            except Exception:
                same = False
            if same:
                hit.append(lid)
        w0 = cal.get("win") or {}
        if (abs(win["w"] - w0.get("w", 0)) <= 4
                and abs(win["h"] - w0.get("h", 0)) <= 4):
            geo.append(lid)
    return hit or geo


def run_grab(stop, task, lib_ids, want, interval=1, cond=1, cond_val="", include_nb=False, ban=None, cooldown=None, notify_only=False, detect="api", ui_rows="", ui_cols="", ui_cells=""):
    is_ui = (detect == "ui")
    cookie = resolve_cookie()
    if not cookie and not is_ui:
        task.add("未登录, 请先登录"); task.status = "error"; return
    cond = int(cond or 1)
    if cond == 2:
        cond_val = str(cond_val or "").strip().upper()
        if not re.match(r"^[A-Z]\d$", cond_val):
            task.add(f"排号格式错误「{cond_val}」(应为 区+排, 如 C5)"); task.status = "error"; return
    cond_txt = ti.SEAT_CONDS.get(cond, "?")
    _STOP_REF["ev"] = stop          # 点击链路中途也能感知「用户点了停止」
    try:
        _wx().purge_temp()                  # 顺手清掉上次运行遗留的临时截图
    except Exception:
        pass

    # 复刻 H5「从微信进公众号 → 加载选座页」: 补一次页面与静态资源请求。
    # 每个任务启动走一次; 失败不阻断, 只记一行日志。
    if is_ui:
        task.add("空座来源：界面识别（截图判断），不请求接口"
                 + ("；未登录也可用" if not cookie else ""))
    else:
        task.add("打开选座页 ...")
        try:
            n = ti._ti_bootstrap(cookie, deadline=time.time() + 8)
            task.add(f"页面已就绪(静态资源 {n} 个), 进入场馆列表")
        except Exception as e:
            task.add(f"页面预热失败({e}), 直接进入监控")

    task.add(f"开始监控 {len(lib_ids)} 个场馆: {lib_ids} | 选座条件: {cond_txt}"
             + (f" (排={cond_val})" if cond == 2 else ""))
    if notify_only:
        task.add("仅通知模式：命中只弹窗提醒，不点击座位、不提交预约"
                 f"（空座超过 {WATCH_MAX_FREE} 个自动停止）")
    want_up = [w.strip().upper() for w in (want or [])]
    if want_up:
        task.add(f"目标座位 {' '.join(want_up)} (视同条件内最高权重, 出现即优先预约)")
    if is_ui:
        tiers, labels = {}, {}
        prefs = load_venue_prefs() or {}
        for lid in lib_ids:
            label, _n, _f, tier = _venue_meta(lid)
            tiers[str(lid)], labels[str(lid)] = prefs.get(str(lid), tier), label
    else:
        tiers, labels = venue_tier_snapshot(cookie, lib_ids)
    wmaps = {str(l): load_seat_weights(l) for l in lib_ids}
    ui_lib = lib_ids[0]
    if is_ui and len(lib_ids) > 1:
        _hits = ui_pick_lib(lib_ids)
        if _hits:
            ui_lib = _hits[0]
            task.add(f"微信当前打开的是 {_venue_meta(ui_lib)[0]}，界面识别只处理它")
        else:
            task.add(f"微信当前页面与勾选的场馆都对不上，先按 {_venue_meta(ui_lib)[0]} 尝试"
                     "（若报标定失效，请打开对应场馆的座位图）")
    task.add("场馆档位: " + " | ".join(
        _tier_group_text(t, lib_ids, tiers, labels) for t in ti.VENUE_TIERS)
        + " (同档维持勾选顺序；立即抢座按 A→B→C 回扫)")
    task.add(f"轮询间隔基准 {interval:g}s，随机浮动 ±{int(ti.POLL_JITTER_RATIO * 100)}%"
             + " (多场馆之间另加随机小间隔)")
    cd = cooldown if isinstance(cooldown, ti.Cooldown) else ti.Cooldown()
    if is_ui and cd.enabled:
        # 界面识别不请求接口，冷却的意义只是「让页面歇一下」，没必要跟接口模式一样勤：
        # 轮次 ×2（打断更少），单次时长 ×½（歇得更短）。
        base = cd.describe()
        cd = ti.Cooldown(every=max(1, cd.every * 2),
                         lo=cd.lo / 2.0, hi=cd.hi / 2.0)
        task.add(f"轮询冷却: {cd.describe()}（界面识别：轮次×2、时长×½，接口模式为 {base}）")
    else:
        task.add(f"轮询冷却: {cd.describe()}")
    failures = 0
    notified = {}
    while not stop.is_set():
        cd.tick(task.add, stop)
        if is_ui:
            r = grab_round_ui(stop, task, ui_lib, want_up, cond, cond_val,
                              include_nb, wmap=wmaps.get(str(ui_lib)), ban=ban,
                              rows=ui_rows, cols=ui_cols, cells_lock=ui_cells,
                              with_rank=notify_only)
            if r.get("error"):
                msg = r["error"]
                # 页面被切到别的场馆了：重新认一次，认出来就换过去，不直接判失败
                if len(lib_ids) > 1 and any(k in msg for k in ("标定失效", "找不到标定", "还没标定")):
                    _hits = ui_pick_lib(lib_ids)
                    if _hits and _hits[0] != ui_lib:
                        task.add(f"{msg}；改为识别 {_venue_meta(_hits[0])[0]}")
                        ui_lib = _hits[0]
                        continue
                task.add(msg); task.status = "error"; return
        else:
            r = grab_round(stop, task, cookie, lib_ids, want_up, cond, cond_val,
                           include_nb, tiers, ban=ban, wmaps=wmaps, with_rank=notify_only)
        if r["stopped"]:
            task.add("已停止"); return
        if r["expired"]:
            task.add("登录态失效(Cookie 过期), 请重新登录")
            task.status = "error"; return
        round_failed = r["failed"]
        if not r["target"]:
            detail = " | ".join(r["statuses"]) if r["statuses"] else "无能扫描的场馆"
            task.add(detail + "  (无目标)")
        else:
            target, target_lib = r["target"], r["lib"]
            target_libname = r["libname"] or str(target_lib)
            seat_name = target.get("name")
            task.add(f"发现空座 [{target_libname} · {r['tier']}档] {seat_name}")
            if notify_only:
                # 仅通知模式：命中就弹窗提醒，但绝不点座位、不提交，扫描继续
                ranked = r.get("ranked") or []
                pool_n = int(r.get("pool_n") or len(ranked) or 1)
                shown = len(ranked)
                extra = max(0, pool_n - shown)
                listed = " ".join(f"{nm}({w:g})" for nm, w in ranked) or str(seat_name)

                # 空座太多 → 说明座位已大量释放，没有蹲守价值，按设定停止
                if pool_n > WATCH_MAX_FREE:
                    why = (f"{target_libname}（{r['tier']}档）当前空座 {pool_n} 个，"
                           f"超过上限 {WATCH_MAX_FREE} 个，已停止监控")
                    task.add(f"🛑 {why}")
                    task.add(f"权重最高 {shown} 个：{listed}"
                             + (f"（另有 {extra} 个未列出）" if extra else ""))
                    push_watch_event(
                        "图书馆抢座 · 监控已停止", f"{why}；权重最高 {shown} 个：{listed}",
                        short=(f"{target_libname} 余{pool_n} 个，已停止；权重最高{shown}："
                               + listed[:60]),
                        payload={"kind": "stop", "libname": target_libname,
                                 "tier": r["tier"], "pool_n": pool_n,
                                 "limit": WATCH_MAX_FREE, "shown": shown, "extra": extra,
                                 "seats": [{"name": nm, "w": w} for nm, w in ranked]})
                    task.status = "done"
                    task.summary = (f"{target_libname} 空座 {pool_n} 个，超过 {WATCH_MAX_FREE} 个上限，"
                                    f"已停止；权重最高：{listed}")
                    return

                now = time.time()
                # 名单变了就重新提醒；名单没变则 WATCH_GAP 内不重复
                sig = (str(target_lib), tuple(nm for nm, _w in ranked))
                last = notified.get(sig, 0.0)
                head = f"{target_libname}（{r['tier']}档）共 {pool_n} 个符合条件的空座"
                if extra:
                    head += f"，只列出权重最高的 {shown} 个（另有 {extra} 个未列出）"
                if now - last >= WATCH_GAP:
                    notified[sig] = now
                    task.add(f"🔔 {head}：{listed} —— 仅通知，不选座，继续扫描")
                    push_watch_event(
                        "图书馆抢座 · 发现空座", f"{head}：{listed}",
                        short=(f"{target_libname} 余{pool_n} 个"
                               + (f"（仅列前{shown}）" if extra else "") + "，"
                               + listed[:70]),
                        payload={"libname": target_libname, "tier": r["tier"],
                                 "pool_n": pool_n, "shown": shown, "extra": extra,
                                 "seats": [{"name": nm, "w": w} for nm, w in ranked]})
                else:
                    task.add(f"空座名单未变（{int(now - last)}s 前已通知过）：{listed}，继续扫描")
                failures = 0
                if stop.wait(ti.poll_delay(interval, failures)):
                    task.add("已停止"); return
                continue
            # HTTP 直连模式：用两段停顿复刻 H5 的动作节奏；
            # 点击模式下停顿发生在真实点击前后，这里不能再空等一遍
            task.add(f"点选座位 {seat_name} ...")
            if not ti.CLICK_WRITER:
                lead, confirm = ti.human_click_gap()
                if not ti._sleep_interruptible(lead, stop):
                    task.add("已停止"); return
                if not ti._sleep_interruptible(confirm, stop):
                    task.add("已停止"); return
            task.add(f"确认预约 {seat_name} ...")
            manual_confirm = (wx_cfg()[1] == "click_manual")
            if manual_confirm:
                _MANUAL_ARM.set()      # 只影响本次提交：点完座位就交还给用户确认
            # 只要提交是「在微信里点确认选座」完成的（界面识别 / 接口读取 + 微信点击），
            # 点完就收工：不再查预约记录、不再截图核对。
            if is_ui or ti.click_writer_on():
                _CONFIRM_STOP_ARM.set()
            try:
                if is_ui:
                    _WX_COORD_HINT.update(key=target.get("key"), x=target.get("x"),
                                          y=target.get("y"), name=target.get("name"))
                val = ti.reserve(cookie, target_lib, target.get("key"))
                if not ti.reserve_result_ok(val):
                    task.add(f"预约未成功(返回 {val!r}), 继续监控 ...")
                    round_failed = True
                else:
                    nv = bool(isinstance(val, dict) and val.get("no_verify"))
                    if nv:
                        task.add(f"已点「确认选座」：场馆={target_libname}({target_lib}) "
                                 f"座位={target.get('name')}（按设置不再核对预约结果）")
                    else:
                        task.add(f"预约成功! 场馆={target_libname}({target_lib}) 座位={target.get('name')}")
                    if is_ui:
                        # 界面识别：到此为止。配额检查 / 自动续约 / 成功通知都会再发请求，一律不做
                        task.add("界面识别模式：已点确认选座，任务结束（不查询预约记录，避免额外请求）")
                        task.status = "success"
                        task.summary = f"{target_libname} {target.get('name')}"
                        alarm_after_seat(task, target_libname, target.get("name") or "", "grab")
                        return
                    check_quota_warn(task)
                    task.status = "success"; task.summary = f"{target_libname} {target.get('name')}"
                    task.auto_renew = True
                    alarm_after_seat(task, target_libname, target.get("name") or "", "grab")
                    # nv 时传 record={} 顶住「自动抓一次 my_seats」：提交刚完成，别再补请求
                    notify_seat_success(task, "已点确认选座" if nv else "候补抢座成功", when="today",
                                        record={} if nv else None,
                                        fallback={"lib_name": target_libname,
                                                  "seat_name": target.get("name"),
                                                  "seat_key": target.get("key")}, ev="grab")
                    return
            except StoppedByUser:
                task.add("已停止（用户在点击过程中点了停止）")
                task.status = "done"
                return
            except ManualConfirmNeeded as e:
                # 座位已选中，剩下「确认选座」留给用户点；本轮结束，不再自动抢下一个
                task.add(f"✅ 已自动选中座位 {e.seat_name}（{target_libname}），未点「确认选座」")
                task.add("👉 请切到微信窗口，点一下底部的「确认选座」完成预约 —— 软件不会替你点")
                push_watch_event(
                    "图书馆抢座 · 等你手动确认",
                    f"{target_libname} 已选好 {e.seat_name}，请到微信里点「确认选座」",
                    short=f"{target_libname} {e.seat_name} 已选好，去微信点「确认选座」",
                    payload={"kind": "manual", "libname": target_libname,
                             "seat": e.seat_name, "tier": r.get("tier")})
                task.status = "manual"
                task.summary = f"{target_libname} {e.seat_name} 已选好，等待手动确认"
                if is_ui:
                    task.add("界面识别模式：不轮询预约记录，你点完确认即可，程序不会再查询")
                    return
                threading.Thread(target=_watch_manual_confirm,
                                 args=(cookie, e.seat_name, target_libname, "today"),
                                 daemon=True).start()
                return
            except ti.RiskStopError as e:
                task.add(f"检测到预约失败原因「{e.reason}」, 已立即停止运行(降低风控风险)")
                task.status = "error"
                return
            except ti.ApiError as e:
                kind = ti.classify_error(e)
                if kind == ti.ERR_RISK:
                    task.add(f"预约被风控拦截({e}) code={e.code}, 已立即停止运行")
                    task.status = "error"; return
                if kind in (ti.ERR_AUTH, ti.ERR_CAPTCHA):
                    task.add(f"{ti.ERR_LABELS.get(kind, kind)}：{e}, 已停止")
                    task.status = "error"; return
                if kind == ti.ERR_UNKNOWN:
                    task.add(f"未知错误 code={getattr(e, 'code', None)} msg={e}, "
                             f"继续监控(请反馈此条以便补表)")
                else:
                    task.add(f"预约失败[{ti.ERR_LABELS.get(kind, kind)}] {e}, 继续")
                round_failed = True
            except Exception as e:
                task.add(f"预约网络错误: {e}")
                round_failed = True
            finally:
                _MANUAL_ARM.clear()
                _CONFIRM_STOP_ARM.clear()
                _WX_COORD_HINT.clear()
        failures = failures + 1 if round_failed else 0
        if stop.wait(ti.poll_delay(interval, failures)):
            task.add("已停止"); return

_MANUAL_WATCH = 150.0    # 手动确认后最多等多久（秒）
_MANUAL_POLL = 5.0       # 每多久查一次预约记录


def _watch_manual_confirm(cookie, seat_name, libname, kind="today"):
    """手动确认模式：等用户在微信里点「确认选座」，查到预约就更新状态并提醒。"""
    gen = TASK.gen
    deadline = time.time() + _MANUAL_WATCH
    while time.time() < deadline:
        time.sleep(_MANUAL_POLL)
        if TASK.gen != gen:          # 已经开了新任务，别去改别人的状态
            return
        try:
            ms = ti.my_seats(cookie)
        except Exception:
            continue
        got = ms.get("today") if kind == "today" else ms.get("tomorrow")
        if not got:
            continue
        name = str((got or {}).get("seat_name") or (got or {}).get("name") or seat_name)
        try:
            TASK.add(f"手动确认完成：已预约 {name}")
            TASK.status = "success"
            TASK.summary = f"{libname} {name}"
        except Exception:
            pass
        alarm_after_seat(TASK, libname, name, "manual_ok")
        push_watch_event("图书馆抢座 · 手动确认成功", f"{libname} 已预约 {name}",
                         short=f"{libname} 已预约 {name}",
                         payload={"kind": "manual_ok", "libname": libname, "seat": name})
        return
    if TASK.gen != gen:
        return
    try:
        TASK.add(f"手动确认等待超时（{int(_MANUAL_WATCH)}s）：没查到预约记录；"
                 "若页面还停在选座状态，可再点一次「确认选座」")
    except Exception:
        pass


def run_tomorrow(stop, task, lib_id, seat, at, now, fallback=True, cond=1, cond_val="", include_nb=True, ban=None):
    cookie = resolve_cookie()
    if not cookie:
        task.add("未登录, 请先登录"); task.status = "error"; return
    cond = int(cond or 1)
    task.add("排队成功后先用官方常用座位直抢, 抢不到再按选座条件进馆")
    if cond == 2:
        cond_val = str(cond_val or "").strip().upper()
    try:
        ok = ti.reserve_tomorrow(cookie, lib_id, seat, at=at, now=now,
                                 fallback=fallback, log=task.add, stop=stop,
                                 cond=cond, cond_val=cond_val, include_nb=include_nb,
                                 fav_seats=favs, ban=ban,
                                 wmap=load_seat_weights(lib_id))
    except ti.RiskStopError as e:
        task.add(f"检测到预约失败原因「{e.reason}」, 已立即停止运行(降低风控风险)")
        task.status = "error"; return
    except Exception as e:
        task.add(f"明日预约异常: {e}"); task.status = "error"; return
    if stop.is_set() and not ok:
        task.add("已停止"); return
    if ok:
        task.status = "success"
        bump_quota(task)
        disp = " ".join([seat] if seat else [])
        task.summary = f"座位 {disp}" + ("" if fallback else " (不换座)")
        alarm_after_seat(task, "", seat or "", "tomorrow")
        notify_seat_success(task, "明日座位预约成功", when="tomorrow",
                            fallback={"lib_id": lib_id,
                                      "seat_name": seat or ""}, ev="tomorrow")
    else:
        task.status = "error"


# ---------------------------------------------------------------- 自动续预约
def fmt_ts(ts):
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S")


_RENEW_POLL = 30.0    # 等待期间复检基准间隔(秒), 实际按 ±30% 随机浮动
_RENEW_TRY = 3        # 续约时立即重约的尝试次数


def run_renew(stop, task):
    """自动续预约: 到期前 X 分钟「取消预约 → 立即重约同一座位」, 成功则循环。

    仅针对「已预约·待签到」的今日预约; 检测到已签到/退选/预约消失即停止。
    """
    cookie = resolve_cookie()
    if not cookie:
        task.add("未登录, 请先登录"); task.status = "error"; return
    task.add(f"自动续预约启动: 到期前 {TASK.renew_min} 分钟自动「取消预约 → 延迟后重约同一座位」"
             f" | 退座后延迟 {TASK.renew_gap:g}s(随机浮动 ±{int(ti.POLL_JITTER_RATIO * 100)}%)"
             f" | 复检间隔 {_RENEW_POLL:g}s")
    TASK.renew_exp = TASK.renew_next = None
    prev_exp = None       # 最近一次续约前的到期时刻
    just_renewed = False  # 刚续约成功, 待下一次检测对比到期是否延长
    renew_ok_pending = False  # 刚续约成功, 待下一次检测拿到新到期后发邮件
    streak = 0
    renew_failures = 0
    while not stop.is_set():
        mm = min(60, max(1, int(TASK.renew_min or 5)))
        try:
            ms = ti.my_seats(cookie)
        except ti.ApiError as e:
            if e.code == 40001:
                task.add("登录态失效(Cookie 过期), 请重新登录"); task.status = "error"; return
            task.add(f"读取当前预约失败: {e}"); task.status = "error"; return
        renew_failures = 0
        cur = ms.get("today")
        if not cur:
            task.add("未检测到今日预约(可能已退选或已过期), 自动续预约结束")
            task.status = "done"; return
        kind = ti._swap_state(cur)
        if kind != "wait":
            task.add(f"当前座位状态为「{cur.get('state_text') or kind}」, 非待签到, 自动续预约结束")
            task.status = "done"; return
        exp = ti.reserve_exp_epoch(cur)
        seat_desc = (f"{cur.get('lib_name') or ''}"
                     f"{'-' + str(cur.get('lib_floor')) if cur.get('lib_floor') else ''} "
                     f"{cur.get('seat_name') or cur.get('seat_key')}").strip()
        if exp is None:
            task.add(f"无法解析到期时间(exp_date={cur.get('exp_date')!r} "
                     f"validate_date={cur.get('validate_date')!r} diff={cur.get('diff')!r} "
                     f"exp_date_str={cur.get('exp_date_str')!r}), 自动续预约停止")
            task.status = "error"; return
        if just_renewed:
            just_renewed = False
            if renew_ok_pending:
                renew_ok_pending = False
                notify_seat_success(task, "自动续预约成功", record=cur, exp_epoch=exp,
                                    when="today", ev="renew")
            if prev_exp is not None and abs(exp - prev_exp) < 1:
                streak += 1
                task.add(f"提示: 续约后到期时间未延长(仍为 {fmt_ts(exp)}), 连续第 {streak} 次")
                if streak >= 3:
                    task.add("连续 3 次续约后到期时间均未延长, 停止(避免无效循环, 请检查服务端规则)")
                    task.status = "error"; return
            else:
                streak = 0
        fire = exp - mm * 60
        TASK.renew_exp, TASK.renew_next = exp, fire
        if fire > time.time() + 0.5:
            task.add(f"检测到预约: {seat_desc} | 到期 {fmt_ts(exp)} | "
                     f"将于 {fmt_ts(fire)} 执行续约(提前 {mm} 分钟)")
        else:
            task.add(f"检测到预约: {seat_desc} | 到期 {fmt_ts(exp)} | 距到期不足 {mm} 分钟, 立即执行续约")
        # ---- 等待段: 按随机复检间隔检查状态; 有变化则重新检测
        changed = False
        while not stop.is_set() and time.time() < fire:
            wait_end = min(fire, time.time() + ti.poll_delay(_RENEW_POLL, renew_failures))
            while not stop.is_set() and time.time() < wait_end:
                mm_now = min(60, max(1, int(TASK.renew_min or 5)))
                if mm_now != mm:
                    mm = mm_now
                    fire = exp - mm * 60
                    TASK.renew_next = fire
                    wait_end = min(wait_end, fire)
                    task.add(f"提前量已改为 {mm} 分钟, 下次续约时间更新为 {fmt_ts(fire)}")
                time.sleep(0.1)
            if stop.is_set() or time.time() >= fire:
                break
            try:
                ms2 = ti.my_seats(cookie)
            except ti.ApiError as e:
                renew_failures += 1
                delay = ti.poll_delay(_RENEW_POLL, renew_failures)
                task.add(f"等待中读取预约失败: {e} (退避 {int(delay)}s 后重试)")
                stop.wait(delay)
                continue
            renew_failures = 0
            cur2 = ms2.get("today")
            if not cur2:
                task.add("等待中检测到今日预约已消失, 自动续预约结束")
                task.status = "done"; return
            if ti._swap_state(cur2) != "wait":
                task.add(f"等待中检测到状态变更为「{cur2.get('state_text')}」, 自动续预约结束")
                task.status = "done"; return
            if (str(cur2.get("seat_key") or "") != str(cur.get("seat_key") or "")
                    or str(cur2.get("lib_id") or "") != str(cur.get("lib_id") or "")
                    or ti.reserve_exp_epoch(cur2) != exp):
                task.add("等待中检测到预约信息已变化(座位/到期时间), 重新检测")
                changed = True
                break
        if stop.is_set():
            break
        if changed or time.time() < fire:
            continue
        # ---- 执行续约
        TASK.renew_exp = TASK.renew_next = None
        task.add(f"到达执行时刻, 开始续约: 取消预约并重约 {seat_desc} ...")
        try:
            ti.cancel_reservation(cookie, ms.get("s_token"))
        except ti.ApiError as e:
            task.add(f"取消预约失败: {e} — 未做任何改动, 自动续预约停止")
            task.status = "error"; return
        gap = ti.renew_gap_seconds(TASK.renew_gap)
        task.add(f"已取消原预约, {gap:.2f}s 后重约同一座位 ..." if gap > 0
                 else "已取消原预约, 立即重约同一座位 ...")
        if gap > 0 and not ti._sleep_interruptible(gap, stop):
            task.add("已停止")
            return
        ok, err = False, ""
        for i in range(_RENEW_TRY):
            fatal = ""
            try:
                val = ti.reserve(cookie, cur.get("lib_id"),
                                 str(cur.get("seat_key") or "").replace(" ", ""))
                ok = ti.reserve_result_ok(val)
                if ok:
                    break
                err = f"返回 {val!r}"
                if ti._is_taken_error(str(val)):
                    fatal = "座位已被他人占用"
            except ti.RiskStopError as e:
                task.add(f"重约被风控拦截「{e.reason}」, 立即停止 — 原座位已取消, 请尽快手动处理")
                task.status = "error"
                return
            except ti.ApiError as e:
                err = str(e)
                ok = "成功" in err
                if ok:
                    break
                kind = ti.classify_error(e)
                if kind == ti.ERR_RISK:
                    fatal = f"风控拦截({e})"
                elif kind == ti.ERR_TAKEN:
                    fatal = "座位已被他人占用"
                elif kind in (ti.ERR_AUTH, ti.ERR_CAPTCHA):
                    fatal = f"{ti.ERR_LABELS.get(kind, kind)}({e})"
            except Exception as e:
                err = str(e)
            if fatal:
                task.add(f"重约失败: {fatal} — 立即停止, 原座位已取消, 请尽快手动处理")
                task.status = "error"
                return
            task.add(f"重约失败(第 {i + 1}/{_RENEW_TRY} 次): {err} — 已计入风控计数")
            check_quota_warn(task)
            if i < _RENEW_TRY - 1:
                for _ in range(12):
                    time.sleep(0.1)
        if ok:
            prev_exp, just_renewed = exp, True
            renew_ok_pending = True
            task.add(f"续约成功! {seat_desc} 已重新预约 ✔ (继续循环, 等待下次续约)")
            check_quota_warn(task)
            continue
        task.add(f"续约失败(尝试 {_RENEW_TRY} 次): {err}")
        task.add("!!! 原座位未能重新预约成功, 可能已被他人抢占 — 请尽快手动处理")
        task.status = "error"; return
    task.add("已停止")


# ---------------------------------------------------------------- 路由
@app.route("/")
def index():
    # 版本号只在 tigrab.py 的 VERSION 一处维护; 页面里的 __APP_VER__ 在渲染时替换。
    return Response(PAGE.replace("__APP_VER__", f"V{ti.VERSION}"), mimetype="text/html")


try:
    BUILD_STAMP = int(os.path.getmtime(__file__))
except Exception:
    BUILD_STAMP = 0


@app.route("/api/build")
def api_build():
    """轻量构建戳: 启动器/窗口用它判断在跑的服务与磁盘代码是否同一份。"""
    return jsonify({"build": BUILD_STAMP, "version": ti.VERSION})


@app.route("/api/status")
def api_status():
    cookie = resolve_cookie()
    ok, msg = False, ""
    if cookie:
        try:
            libs = ti.list_libs(cookie)
            ok = True
            msg = "已登录"
        except Exception as e:
            msg = f"Cookie 无效: {e}"
    return jsonify({"logged_in": ok, "message": msg, "running": TASK.running, "name": TASK.name, "renew_gap": TASK.renew_gap,
                    "cookie": _cookie_status(), "version": ti.VERSION, "build": BUILD_STAMP,
                    "app": "图书馆抢座NEXT"})


@app.route("/api/login/start", methods=["POST"])
def api_login_start():
    try:
        url = ti.build_authorize_url()
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)})
    png = ""
    try:
        png = qr_png_dataurl(url)
    except Exception:
        png = ""
    try:
        svg = qr_svg(url) if not png else ""
    except Exception:
        svg = ""
    return jsonify({"url": url, "png": png, "svg": svg})


@app.route("/api/login/finish", methods=["POST"])
def api_login_finish():
    link = (request.json or {}).get("link", "")
    code = ti.extract_code(link)
    if not code:
        return jsonify({"ok": False, "message": "未找到 code, 请粘贴含 code=... 的链接"})
    cookies = ti.exchange_code(code)
    if "Authorization" not in cookies:
        return jsonify({"ok": False, "message": f"换取失败(code 可能已过期/已用): {list(cookies)}"})
    ti.save_cookie(cookies)
    try:
        libs = refresh_venue_cache(ti.load_cookie())
        return jsonify({"ok": True, "message": f"登录成功, {len(libs)} 个场馆"})
    except Exception:
        return jsonify({"ok": True, "message": "登录成功"})


def libs_from_calib():
    """未登录时：只列用户已标定的场馆，供「界面识别」选座使用。"""
    try:
        cals = _wx().load_cals() or {}
    except Exception:
        cals = {}
    rows = {str(r.get("id")): r for r in (load_venue_cache() or [])}
    libs = []
    for lid in cals:
        r = rows.get(str(lid)) or {}
        libs.append({"id": int(lid) if str(lid).isdigit() else lid,
                     "name": r.get("name") or ("场馆 " + str(lid)),
                     "floor": r.get("floor") or "",
                     "open": True, "total": None, "used": None,
                     "booking": None, "has": None, "calibrated": True})
    libs.sort(key=lambda x: str(x.get("name") or ""))
    return libs


@app.route("/api/libs")
def api_libs():
    cookie = resolve_cookie()
    if not cookie:
        libs = libs_from_calib()
        return jsonify({"ok": True, "libs": libs, "offline": True,
                        "message": ("未登录：只显示已标定场馆，可用「界面识别」选座"
                                    if libs else "未登录，且还没有标定任何场馆")})
    try:
        raw = ti.list_libs(cookie)
        if not load_venue_cache():
            try:
                save_venue_cache(raw)
            except Exception:
                pass
        try:
            cal_ids = set((_wx().load_cals() or {}).keys())
        except Exception:
            cal_ids = set()
        libs = []
        for l in raw:
            rt = l.get("lib_rt") or {}
            libs.append({"id": l.get("lib_id"), "name": l.get("lib_name"),
                         "floor": l.get("lib_floor"), "open": l.get("is_open"),
                         "total": rt.get("seats_total"), "used": rt.get("seats_used"),
                         "booking": rt.get("seats_booking"), "has": rt.get("seats_has"),
                         "calibrated": str(l.get("lib_id")) in cal_ids})
        return jsonify({"ok": True, "libs": libs})
    except Exception as e:
        libs = libs_from_calib()
        if libs:
            return jsonify({"ok": True, "libs": libs, "offline": True,
                            "message": "接口读取失败（%s），已显示已标定场馆" % e})
        return jsonify({"ok": False, "message": str(e)})


@app.route("/api/seats")
def api_seats():
    cookie = resolve_cookie()
    lib_id = request.args.get("lib", "")
    if not cookie or not lib_id:
        return jsonify({"ok": False, "message": "参数缺失"})
    try:
        lib, layout, seats = ti.fetch_layout(cookie, lib_id)
        lib_name = f"{lib.get('lib_name')}{('-' + lib.get('lib_floor')) if lib.get('lib_floor') else ''}"
        free = [{"name": s.get("name"), "key": s.get("key")} for s in seats if ti.is_free(s)]
        return jsonify({"ok": True, "name": lib_name, "free": free,
                        "total": layout.get("seats_total"), "used": layout.get("seats_used")})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)})


@app.route("/api/reset", methods=["POST"])
def api_reset():
    """恢复默认: scope=seats 只清座位清单; scope=all 再清偏好/通知/缓存。"""
    d = request.get_json(force=True, silent=True) or {}
    scope = str(d.get("scope") or "seats")
    targets = [LISTS_FILE, VENUE_PREFS_FILE, VENUE_CACHE_FILE, WEIGHTS_FILE]
    if scope == "all":
        targets += [NOTIFY_FILE, ALARM_FILE]
        try:
            alarm_cancel("reset")
        except Exception:
            pass
    removed = []
    for pth in targets:
        try:
            if os.path.exists(pth):
                os.remove(pth)
                removed.append(os.path.basename(pth))
        except Exception:
            pass
    if scope == "all":
        try:
            TASK.renew_min = 5
        except Exception:
            pass
    return jsonify({"ok": True, "scope": scope, "removed": removed})


@app.route("/api/lists")
def api_lists():
    """读取长期保存的座位清单(目标/黑名单)。"""
    cur = load_lists()
    return jsonify({"ok": True, "lists": {k: [str(x) for x in (cur.get(k) or [])] for k in LIST_KEYS}})


@app.route("/api/lists/save", methods=["POST"])
def api_lists_save():
    d = request.get_json(force=True, silent=True) or {}
    return jsonify({"ok": True, "lists": save_lists(d.get("lists") or {})})


@app.route("/api/seatmap")
def api_seatmap():
    """座位图: 实时拉取整张布局(不缓存)。只读, 不计入轮询计数。

    返回每个元素(座位/桌子/立柱)的网格坐标, 前端按 x/y 绝对定位绘制。
    注意: 定位必须用 x/y 字段; key 的格式是 "y,x", 不能拆开当坐标用。
    """
    cookie = resolve_cookie()
    lib_id = str(request.args.get("lib", "")).strip()
    if not cookie or not lib_id:
        return jsonify({"ok": False, "message": "未登录或参数缺失"})
    try:
        lib, layout, seats = ti.fetch_layout(cookie, lib_id)
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)})
    if str(lib.get("lib_id")) != lib_id:
        return jsonify({"ok": False, "message": "场馆数据不匹配, 请重试"})
    if not seats:
        return jsonify({"ok": False, "message": "该场馆暂无座位布局数据"})
    try:
        ui_seats_save(lib_id, seats)      # 看过座位图 = 缓存座位名，界面识别可用
    except Exception:
        pass
    lname, lfloor = lib.get("lib_name", ""), lib.get("lib_floor", "")
    lib_name = f"{lname}{('-' + lfloor) if lfloor else ''}"
    items, cnt = [], {"total": 0, "free": 0, "booking": 0, "used": 0}
    x0 = x1 = y0 = y1 = None
    for s in seats:
        x, y, t = s.get("x"), s.get("y"), s.get("type")
        if x is None or y is None:
            continue
        x0 = x if x0 is None else min(x0, x)
        x1 = x if x1 is None else max(x1, x)
        y0 = y if y0 is None else min(y0, y)
        y1 = y if y1 is None else max(y1, y)
        rec = {"x": x, "y": y, "key": s.get("key"), "type": t}
        if t == 1:
            nm = str(s.get("name") or "").strip()
            rec["name"] = nm
            rec["w"] = ti.seat_weight(lname, lfloor, nm)
            rec["sw"] = ti.seat_weight_intra(lname, lfloor, nm)
            rec["st"] = s.get("seat_status")
            cnt["total"] += 1
            if ti.is_free(s):
                cnt["free"] += 1
            elif s.get("seat_status") == 2:
                cnt["booking"] += 1
            else:
                cnt["used"] += 1
        items.append(rec)
    if x0 is None:
        return jsonify({"ok": False, "message": "该场馆暂无有效坐标"})
    return jsonify({"ok": True, "id": lib_id, "name": lib_name,
                    "open": bool(lib.get("is_open")),
                    "bounds": {"x0": x0, "x1": x1, "y0": y0, "y1": y1},
                    "seats": items, "counts": cnt})


@app.route("/appicon.png")
def appicon():
    """app 图标(header logo + favicon)。打包后在 app 同目录，源码目录则用 assets 里的原图。"""
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, "icon.png"),
              os.path.join(here, "assets", "icon1024.png"),
              os.path.join(here, "icon1024.png")):
        if os.path.exists(p):
            with open(p, "rb") as f:
                data = f.read()
            resp = Response(data, mimetype="image/png")
            resp.headers["Cache-Control"] = "public, max-age=86400"
            return resp
    return Response("", status=404, mimetype="image/png")


@app.route("/api/exit")
def api_exit():
    """结束本程序(整个服务进程)。用于 .app 启动器方式退出。"""
    def _die():
        time.sleep(0.6)
        os._exit(0)
    threading.Thread(target=_die, daemon=True).start()
    return jsonify({"ok": True, "message": "程序即将退出"})


@app.route("/api/myseat")
def api_myseat():
    cookie = resolve_cookie()
    if not cookie:
        try:
            notify_login_check(None, None)
        except Exception:
            pass
        return jsonify({"ok": False, "message": "未登录"})
    try:
        ms = ti.my_seats(cookie)
        try:
            notify_expire_check(ms)
        except Exception:
            pass
        try:
            notify_login_check(ms, cookie)
        except Exception:
            pass
        return jsonify(ms)
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)})


@app.route("/api/oftenseat")
def api_oftenseat():
    """读取官方账号里的两个常用座位槽位。"""
    try:
        return jsonify({"ok": True, "slots": often_slots()})
    except Exception as e:
        return jsonify({"ok": False, "message": "读取失败: %s" % e})


@app.route("/api/oftenseat/set", methods=["POST"])
def api_oftenseat_set():
    """把某个槽位写进官方账号(会真的改动微信 H5 里的常用座位)。"""
    d = request.get_json(force=True, silent=True) or {}
    try:
        slot = int(d.get("slot"))
    except Exception:
        return jsonify({"ok": False, "message": "参数错误"})
    lib = str(d.get("lib") or "").strip()
    seat = str(d.get("seat") or "").strip()
    if slot not in (0, 1) or not lib or not seat:
        return jsonify({"ok": False, "message": "参数错误"})
    try:
        slots = often_write(slot, lib, seat)
    except Exception as e:
        return jsonify({"ok": False, "message": "写入失败: %s" % e})
    return jsonify({"ok": True, "slots": slots,
                    "message": "已写入官方常用座位" + ("(1)" if slot == 0 else "(2)")})


@app.route("/api/seatweights/save", methods=["POST"])
def api_seatweights_save():
    """整馆覆盖式保存该场馆的座位权重。"""
    d = request.get_json(force=True, silent=True) or {}
    lib = str(d.get("lib") or "").strip()
    if not lib:
        return jsonify({"ok": False, "message": "缺少场馆参数"})
    w = save_seat_weights(lib, d.get("weights") or {})
    msg = (f"已保存 {len(w)} 个座位的权重" if w else "已清空该场馆的自定义权重")
    return jsonify({"ok": True, "count": len(w), "message": msg})


@app.route("/api/seatweights/reset", methods=["POST"])
def api_seatweights_reset():
    """清空座位权重: 传 lib 只清该场馆, 不传则全部清空。"""
    d = request.get_json(force=True, silent=True) or {}
    lib = str(d.get("lib") or "").strip()
    if lib:
        save_seat_weights(lib, {})
        return jsonify({"ok": True, "message": "已清空该场馆的座位权重"})
    try:
        if os.path.exists(WEIGHTS_FILE):
            os.remove(WEIGHTS_FILE)
    except Exception:
        pass
    return jsonify({"ok": True, "message": "已清空全部座位权重"})


@app.route("/api/prefs/venues")
def api_venue_prefs():
    prefs = load_venue_prefs()
    cached = load_venue_cache()
    if not cached:
        cookie = resolve_cookie()
        if not cookie:
            return jsonify({"ok": False, "message": "未登录"})
        try:
            cached = refresh_venue_cache(cookie)
        except Exception as e:
            return jsonify({"ok": False, "message": str(e)})
    try:
        rows, opened = [], []
        for lb in cached:
            lid = lb["id"]
            name = lb.get("name") or ""
            floor = lb.get("floor") or ""
            dflt = ti.default_venue_tier(name, floor)
            is_open = bool(lb.get("open"))
            row = {"id": lid, "name": name, "floor": floor,
                   "label": lb.get("label") or (f"{name}-{floor}" if floor else name),
                   "tier": prefs.get(lid, dflt), "default": dflt,
                   "overridden": lid in prefs, "open": is_open, "closed": not is_open}
            rows.append(row)
            if is_open:
                opened.append(row)
        # 正常只显示开放场馆；全部闭馆时回退显示全部，避免夜间无法配置。
        libs = opened or rows
        order = {"A": 0, "B": 1, "C": 2}
        libs.sort(key=lambda x: (order.get(x["tier"], 2), x["name"]))
        return jsonify({"ok": True, "libs": libs, "fallback_all": not opened})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)})


@app.route("/api/prefs/venues/save", methods=["POST"])
def api_venue_prefs_save():
    d = request.get_json(force=True, silent=True) or {}
    rows = d.get("venues")
    try:
        if isinstance(rows, dict):
            prefs = save_venue_pref_rows(rows)
            return jsonify({"ok": True, "venues": prefs})
        lib = str(d.get("lib") or "").strip()
        tier = str(d.get("tier") or "").strip().upper()
        if not lib:
            return jsonify({"ok": False, "message": "缺少场馆参数"})
        if tier not in ti.VENUE_TIERS:
            return jsonify({"ok": False, "message": "档位应为 A / B / C"})
        set_venue_tier(lib, tier)
        return jsonify({"ok": True, "lib": lib, "tier": tier})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)})


@app.route("/api/prefs/venues/reset", methods=["POST"])
def api_venue_prefs_reset():
    try:
        reset_venue_prefs()
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)})


@app.route("/api/cancel", methods=["POST"])
def api_cancel():
    cookie = resolve_cookie()
    if not cookie:
        return jsonify({"ok": False, "message": "未登录"})
    d = request.json or {}
    try:
        ti.cancel_reservation(cookie, d.get("s_token"))
        return jsonify({"ok": True, "message": "已退选"})
    except ti.ApiError as e:
        return jsonify({"ok": False, "message": f"退选失败({e.code}): {e}"})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)})


@app.route("/api/pre_cancel", methods=["POST"])
def api_pre_cancel():
    cookie = resolve_cookie()
    if not cookie:
        return jsonify({"ok": False, "message": "未登录"})
    try:
        ti.pre_cancel(cookie)
        return jsonify({"ok": True, "message": "已退选明日预约"})
    except ti.ApiError as e:
        return jsonify({"ok": False, "message": f"退选失败({e.code}): {e}"})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)})


@app.route("/api/grab/start", methods=["POST"])
def api_grab_start():
    d = request.json or {}
    libs = d.get("libs") or []
    want = d.get("want") or []
    libs = [int(x) for x in libs if str(x).strip()]
    ban = [str(x).strip() for x in (d.get("ban") or []) if str(x).strip()]

    detect, act = wx_cfg()
    is_ui = (detect == "ui")

    if is_ui:
        # 界面识别：用的就是主页勾选的场馆，但只保留已标定的那些
        try:
            cal_ids = set((_wx().load_cals() or {}).keys())
        except Exception:
            cal_ids = set()
        keep = [l for l in libs if str(l) in cal_ids]
        dropped = [l for l in libs if str(l) not in cal_ids]
        if not keep:
            if dropped:
                return jsonify({"ok": False,
                                "message": "勾选的场馆还没标定：%s —— 去「设置 → 窗口标定」标一次"
                                           % "、".join(str(x) for x in dropped)})
            return jsonify({"ok": False, "message": "界面识别：请先勾选至少一个已标定场馆"})
        libs = keep
    elif not libs:
        return jsonify({"ok": False, "message": "请至少选择一个场馆"})

    try:
        interval = float(d.get("interval", 1))
    except (TypeError, ValueError):
        interval = 1
    interval = min(10.0, max(0.5, interval))
    cd = ti.Cooldown(every=d.get("cd_every", ti.COOLDOWN_EVERY),
                     lo=d.get("cd_min", ti.COOLDOWN_MIN),
                     hi=d.get("cd_max", ti.COOLDOWN_MAX))
    try:
        cond = int(d.get("cond", 1))
        include_nb = bool(d.get("include_nb", False))
        cond_val = str(d.get("cond_val") or "").strip()
    except Exception:
        return jsonify({"ok": False, "message": "参数错误"})
    if cond not in ti.SEAT_CONDS:
        return jsonify({"ok": False, "message": "参数错误"})
    if cond == 2 and not re.match(r"^[A-Z]\d$", cond_val.upper()):
        return jsonify({"ok": False, "message": "排号格式应为 区+排, 如 C5"})
    if cond == 3 and not want:
        return jsonify({"ok": False, "message": "请填写指定座位"})

    notify_only = bool(d.get("notify"))
    if is_ui:
        start_task("界面抢座" if not notify_only else "界面监听",
                   lambda stop, task: run_grab(
                       stop, task, libs, want, interval, cond=cond, cond_val=cond_val,
                       include_nb=include_nb, ban=ban, cooldown=cd,
                       notify_only=notify_only, detect="ui"))
        return jsonify({"ok": True, "detect": "ui", "act": act, "notify": notify_only,
                        "libs": libs})

    start_task("监控通知" if notify_only else "监控抢座",
               lambda stop, task: run_grab(stop, task, libs, want, interval,
                                           cond=cond, cond_val=cond_val,
                                           include_nb=include_nb, ban=ban,
                                           cooldown=cd, notify_only=notify_only))
    return jsonify({"ok": True, "notify": notify_only})


@app.route("/api/tomorrow/start", methods=["POST"])
def api_tomorrow_start():
    d = request.json or {}
    lib_id = str(d.get("lib_id") or "").strip()
    if not lib_id:
        return jsonify({"ok": False, "message": "请先选择场馆"})
    seat = (d.get("seat") or "").strip()
    at = (d.get("at") or "20:10:00").strip()
    now = bool(d.get("now"))
    fallback = d.get("fallback", True)
    fallback = bool(fallback)
    ban = [str(x).strip() for x in (d.get("ban") or []) if str(x).strip()]
    try:
        cond = int(d.get("cond", 1))
        include_nb = bool(d.get("include_nb", True))
        cond_val = str(d.get("cond_val") or "").strip()
    except Exception:
        return jsonify({"ok": False, "message": "参数错误"})
    if cond not in ti.SEAT_CONDS:
        return jsonify({"ok": False, "message": "参数错误"})
    if cond == 2:
        if not re.match(r"^[A-Z]\d$", cond_val.upper()):
            return jsonify({"ok": False, "message": "排号格式应为 区+排, 如 C5"})
    elif cond == 3 and not seat:
        return jsonify({"ok": False, "message": "请填写目标座位(name 或 key)"})
    start_task("明日预约", lambda stop, task: run_tomorrow(stop, task, lib_id, seat, at, now,
                                                           fallback, cond=cond,
                                                           cond_val=cond_val,
                                                           ban=ban,
                                                           include_nb=include_nb))
    return jsonify({"ok": True})


@app.route("/api/tomorrow/stop", methods=["POST"])
def api_tomorrow_stop():
    if TASK.running and TASK.name != "明日预约":
        return jsonify({"ok": False, "message": "当前运行中的不是明日预约任务"})
    stop_current()
    TASK.add("已请求停止明日预约")
    return jsonify({"ok": True, "message": "已请求停止"})


@app.route("/api/stop", methods=["POST"])
def api_stop():
    stop_current()
    TASK.add("已请求停止")
    return jsonify({"ok": True})

@app.route("/api/stop_all", methods=["POST"])
def api_stop_all():
    stop_current()
    TASK.add("已停止所有正在运行的功能")
    return jsonify({"ok": True, "message": "已停止所有正在运行的功能"})


@app.route("/api/swap/start", methods=["POST"])
def api_swap_start():
    cookie = resolve_cookie()
    if not cookie:
        return jsonify({"ok": False, "message": "未登录"})
    d = request.get_json(force=True, silent=True) or {}
    try:
        mode = int(d.get("mode", 1))
        cond = int(d.get("cond", 4))
        include_nb = bool(d.get("include_nb", True))
        libs = sorted({int(x) for x in (d.get("libs") or [])})
        cond_val = str(d.get("cond_val") or "").strip()
        want = [str(x).strip() for x in (d.get("want") or []) if str(x).strip()]
        ban = [str(x).strip() for x in (d.get("ban") or []) if str(x).strip()]
        interval = float(d.get("interval") or 2)
    except Exception:
        return jsonify({"ok": False, "message": "参数错误"})
    interval = min(30.0, max(0.5, interval))
    cd = ti.Cooldown(every=d.get("cd_every", ti.COOLDOWN_EVERY),
                     lo=d.get("cd_min", ti.COOLDOWN_MIN),
                     hi=d.get("cd_max", ti.COOLDOWN_MAX))
    if mode not in (1, 2) or cond not in ti.SWAP_CONDS:
        return jsonify({"ok": False, "message": "参数错误"})
    if cond == 1 and not libs:
        return jsonify({"ok": False, "message": "请选择目标场馆"})
    if cond == 2 and not re.match(r"^[A-Z]\d$", cond_val.upper()):
        return jsonify({"ok": False, "message": "排号格式应为 区+排, 如 C5"})
    venue_tiers, _ = venue_tier_snapshot(cookie, libs if libs else None)

    def target(stop, task):
        def _on_swap_ev(ev):
            try:
                if isinstance(ev, dict) and ev.get("type") == "renew_ok":
                    check_quota_warn(task)
                    notify_swap_renew(task, ev.get("cur") or {}, True,
                                      exp=ev.get("new_exp") or ev.get("exp"))
                elif isinstance(ev, dict) and ev.get("type") == "renew_fail":
                    notify_swap_renew(task, ev.get("cur") or {}, False,
                                      stage=ev.get("stage") or "", err=ev.get("err") or "",
                                      exp=ev.get("exp"))
            except Exception as e:
                task.add(f"邮件通知异常: {e}")
        try:
            ti.run_auto_swap(cookie, mode, libs, cond, cond_val, include_nb,
                             interval=interval, log=task.add, stop=stop.is_set, want=want,
                             on_event=_on_swap_ev, venue_tiers=venue_tiers, ban=ban,
                             wmaps={str(l): load_seat_weights(l) for l in libs},
                             cooldown=cd, renew_gap=TASK.renew_gap)
        except ti.RiskStopError as e:
            task.add(f"检测到预约失败原因「{e.reason}」, 已立即停止运行(降低风控风险)。原座位已取消, 请尽快手动处理")
            task.status = "error"
            return
        # 换座成功后触发「自动续预约」(由任务管理器在任务结束后衔接启动)
        if any("换座成功" in l for l in task.logs):
            task.status = "success"
            task.auto_renew = True
            check_quota_warn(task)
            extra = []
            for l in reversed(task.logs):
                m = re.search(r"换座成功: (.+) → (.+) ✔", l)
                if m:
                    extra.append(("换座", f"{m.group(1)} → {m.group(2)}"))
                    break
            notify_seat_success(task, "自动换座成功", when="today", extra_lines=extra, ev="swap")
            alarm_after_seat(task, "", "", "swap")

    if TASK.running:
        return jsonify({"ok": False, "message": "已有任务在运行, 请先停止"})
    start_task("自动换座", target)
    return jsonify({"ok": True, "message": "自动换座已启动"})


@app.route("/api/swap/stop", methods=["POST"])
def api_swap_stop():
    if TASK.running and TASK.name != "自动换座":
        return jsonify({"ok": False, "message": "当前运行中的不是自动换座任务"})
    stop_current()
    TASK.add("已请求停止自动换座")
    return jsonify({"ok": True, "message": "已请求停止"})


@app.route("/api/renew/start", methods=["POST"])
def api_renew_start():
    if not resolve_cookie():
        return jsonify({"ok": False, "message": "未登录"})
    d = request.get_json(force=True, silent=True) or {}
    try:
        mm = int(float(d.get("min", TASK.renew_min)))
    except Exception:
        mm = TASK.renew_min
    TASK.renew_min = min(60, max(1, mm))
    try:
        gp = float(d.get("gap", TASK.renew_gap))
    except Exception:
        gp = TASK.renew_gap
    TASK.renew_gap = max(0.0, min(5.0, gp))
    if TASK.running:
        return jsonify({"ok": False, "message": "已有任务在运行, 请先停止"})
    start_task("自动续预约", run_renew)
    return jsonify({"ok": True, "message": f"自动续预约已启动(提前 {TASK.renew_min} 分钟)"})


@app.route("/api/renew/setmin", methods=["POST"])
def api_renew_setmin():
    d = request.get_json(force=True, silent=True) or {}
    try:
        mm = int(float(d.get("min", 5)))
    except Exception:
        return jsonify({"ok": False, "message": "参数错误"})
    TASK.renew_min = min(60, max(1, mm))
    return jsonify({"ok": True, "min": TASK.renew_min})


@app.route("/api/renew/setgap", methods=["POST"])
def api_renew_setgap():
    d = request.get_json(force=True, silent=True) or {}
    try:
        gp = float(d.get("gap", 0.8))
    except Exception:
        return jsonify({"ok": False, "message": "参数错误"})
    TASK.renew_gap = max(0.0, min(5.0, gp))
    return jsonify({"ok": True, "gap": TASK.renew_gap})


@app.route("/api/renew/stop", methods=["POST"])
def api_renew_stop():
    if TASK.running and TASK.name != "自动续预约":
        return jsonify({"ok": False, "message": "当前运行中的不是自动续预约任务"})
    stop_current()
    TASK.add("已请求停止自动续预约")
    return jsonify({"ok": True, "message": "已请求停止"})


# ---------------------------------------------------------------- 邮件通知接口
@app.route("/api/notify")
def api_notify_get():
    return jsonify({"ok": True, "cfg": notify_load()})


@app.route("/api/notify", methods=["POST"])
def api_notify_save():
    d = request.get_json(force=True, silent=True) or {}
    cfg = notify_save(d)
    return jsonify({"ok": True, "message": "已保存", "cfg": cfg})


@app.route("/api/notify/test", methods=["POST"])
def api_notify_test():
    d = request.get_json(force=True, silent=True) or {}
    cfg = notify_save(d)
    body = ("你好，这是一封测试邮件。\n\n"
            "如果你收到此邮件，说明「图书馆抢座」的邮件通知功能配置正确。\n"
            "抢座/明日预约/换座/自动续预约成功时都会发送类似通知。\n\n"
            f"发送时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
            "——图书馆预约小助手")
    ok, err = send_mail(cfg, "【图书馆抢座】测试邮件", body)
    if ok:
        return jsonify({"ok": True, "message": str(cfg.get("to") or "")})
    return jsonify({"ok": False, "message": err})


@app.route("/api/wx/status")
def api_wx_status():
    det, act = wx_cfg()
    out = {"ok": True, "mode": wx_mode(), "detect": det, "act": act, "mem": _mem_info(),
           "watch": dict(_WATCH),
           "label": WX_COMBO_LABEL.get((det, act), ""),
           "job": WX_JOB, "app": _app_info(),
           "helper": os.path.join(TOOLS_DIR, "ScreenTool")}
    try:
        wxc = _wx()
        out["shot"] = wxc.shot_stats()      # 截图次数 / 写入量 / /tmp 里现有临时图
        out["perm"] = wxc.perms()
        try:
            win = wxc.find_wechat()
            out["win"] = {"owner": win["owner"], "x": win["x"], "y": win["y"],
                          "w": win["w"], "h": win["h"]}
        except Exception as e:
            out["win"] = None
            out["win_err"] = str(e)
        cals = wxc.load_cals() or {}
        out["cals"] = {}
        for k, cal in cals.items():
            item = {"lib_id": cal.get("lib_id"), "ts": cal.get("ts"),
                    "anchors": [a.get("name") for a in (cal.get("anchors") or [])]}
            if request.args.get("verify") == "1":
                good, why = wxc.verify(cal)
                item["ok"], item["why"] = good, why
            out["cals"][str(k)] = item
    except Exception as e:
        out["ok"] = False
        out["error"] = str(e)
    return jsonify(out)


@app.route("/api/wx/mode", methods=["POST"])
def api_wx_mode():
    d = request.get_json(force=True, silent=True) or {}
    if d.get("mode") and not (d.get("detect") or d.get("act")):
        det, act = wx_mode_set(d.get("mode"))
    else:
        det, act = wx_cfg_set(d.get("detect"), d.get("act"))
    label = WX_COMBO_LABEL.get((det, act), "%s / %s" % (det, act))
    return jsonify({"ok": True, "detect": det, "act": act, "mode": wx_mode(),
                    "label": label, "message": "已切换为 " + label})


@app.route("/api/wx/cal/start", methods=["POST"])
def api_wx_cal_start():
    global WX_JOB
    if WX_JOB.get("stage") in ("wait1", "wait2"):
        return jsonify({"ok": False, "message": "上一次标定还没结束"})
    d = request.get_json(force=True, silent=True) or {}
    lib = str(d.get("lib") or "").strip()
    na = str(d.get("a") or "").strip()
    nb = str(d.get("b") or "").strip()
    if not lib or not na or not nb:
        return jsonify({"ok": False, "message": "场馆和两个座位都要填"})
    if na == nb:
        return jsonify({"ok": False, "message": "两个座位不能相同"})
    try:
        wxc = _wx()
        wxc.perms()
    except Exception as e:
        return jsonify({"ok": False, "message": "tools 不可用: %s" % e})
    WX_JOB = {"stage": "prep", "msg": "准备中…", "ts": time.time()}
    win_id = d.get("win")
    threading.Thread(target=_wx_cal_worker, args=(lib, na, nb, win_id), daemon=True).start()
    return jsonify({"ok": True, "message": "已开始，按提示在微信网页窗口里点两下"})


@app.route("/api/wx/shotimg")
def api_wx_shotimg():
    """把目标窗口截成图交给前端，让用户在图上点座位（不依赖实时取鼠标位置）。"""
    wid = request.args.get("win")
    try:
        wxc = _wx()
        win = wxc.window_by_id(wid) if wid else wxc.find_page_window(need_click=False)
        if not win:
            return jsonify({"ok": False, "message": "窗口不在了，请先在微信里打开座位图"})
        im, scale = wxc.grab_window(win, "/tmp/tigrab_cal.png")
        buf = io.BytesIO()
        im.convert("RGB").save(buf, format="PNG", optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode()
        return jsonify({"ok": True, "img": "data:image/png;base64," + b64,
                        "w": im.size[0], "h": im.size[1], "scale": scale,
                        "win": {"id": win["id"], "owner": win["owner"],
                                "title": (win.get("name") or "").strip(),
                                "x": win["x"], "y": win["y"],
                                "w": win["w"], "h": win["h"]}})
    except Exception as e:
        return jsonify({"ok": False, "message": "截图失败: %s" % e})


@app.route("/api/wx/cal/points", methods=["POST"])
def api_wx_cal_points():
    """用「图上点选」的两个像素点算映射并存盘。

    p1/p2 是截图里的像素坐标，按 scale 换算回窗口逻辑坐标再加窗口原点。
    """
    d = request.get_json(force=True, silent=True) or {}
    lib = str(d.get("lib") or "").strip()
    na = str(d.get("a") or "").strip()
    nb = str(d.get("b") or "").strip()
    wid = d.get("win")
    p1, p2 = d.get("p1") or [], d.get("p2") or []
    if not lib or not na or not nb or len(p1) != 2 or len(p2) != 2:
        return jsonify({"ok": False, "message": "参数不全"})
    try:
        wxc = _wx()
        win = wxc.window_by_id(wid) if wid else wxc.find_page_window(need_click=False)
        if not win:
            return jsonify({"ok": False, "message": "窗口不在了，请重新截图"})
        scale = float(d.get("scale") or 2) or 2.0
        s1 = [win["x"] + float(p1[0]) / scale, win["y"] + float(p1[1]) / scale]
        s2 = [win["x"] + float(p2[0]) / scale, win["y"] + float(p2[1]) / scale]
        cookie = resolve_cookie()
        if not cookie:
            return jsonify({"ok": False, "message": "未登录"})
        _lib, _lay, seats = ti.fetch_layout(cookie, int(lib))
        pick = {}
        for it in seats:
            nm = str(it.get("name") or "").strip()
            if nm in (na, nb) and nm not in pick:
                pick[nm] = it
        miss = [x for x in (na, nb) if x not in pick]
        if miss:
            return jsonify({"ok": False, "message": "座位表里找不到 %s" % "、".join(miss)})
        a, b = pick[na], pick[nb]
        if abs(float(a["x"]) - float(b["x"])) < 0.5 or abs(float(a["y"]) - float(b["y"])) < 0.5:
            return jsonify({"ok": False, "message": "两个座位要选对角线上的（x、y 都不同），"
                                                   "如第一排最左 + 最后一排最右"})
        # 锚点必须够远：两点挨得近时，一点几像素的误差会被放大成整排偏移
        xs = [float(s["x"]) for s in seats if s.get("name") and s.get("x") is not None]
        ys = [float(s["y"]) for s in seats if s.get("name") and s.get("y") is not None]
        rx = (max(xs) - min(xs)) or 1.0
        ry = (max(ys) - min(ys)) or 1.0
        span = max(abs(float(a["x"]) - float(b["x"])) / rx,
                   abs(float(a["y"]) - float(b["y"])) / ry)
        if span < 0.25:
            # 帮用户挑两个离得最远的座位
            named = [s for s in seats if s.get("name") and s.get("x") is not None]
            s1_ = min(named, key=lambda s: float(s["x"]) + float(s["y"]))
            s2_ = max(named, key=lambda s: float(s["x"]) + float(s["y"]))
            return jsonify({"ok": False, "message":
                            "两个座位挨得太近（只占满屏的 %.0f%%），点偏一两像素就会整排偏掉。"
                            "请改点相距最远的两个，比如「%s」和「%s」"
                            % (span * 100, s1_.get("name"), s2_.get("name"))})
        # 点必须落在座位上（空白处说明没对准）
        _im, _sc = wxc.grab_window(win, "/tmp/tigrab_cal_chk.png")
        for tag, sp in (("①", s1), ("②", s2)):
            if not wxc.cell_present(_im, _sc, win, sp[0], sp[1]):
                return jsonify({"ok": False, "message":
                                "点%s的位置是空白，没落在座位上 —— 请对着座位格子正中间再点一次" % tag})
        cal = wxc.save_calib_from_points(int(lib), a, b, s1, s2, win)
        # 合理性检查：单元格尺寸应该像「网格」，不像就说明点错了地方
        if not (1.2 <= abs(cal["ax"]) <= 90 and 1.2 <= abs(cal["ay"]) <= 90):
            wxc.remove_calib(int(lib))
            return jsonify({"ok": False, "message": "标定结果不合理（每格 %.1f×%.1f 像素），"
                                                   "多半是点错了位置，请重新点" % (cal["ax"], cal["ay"])})
        if d.get("preview"):
            # 只预览不落盘：把所有座位按映射画到截图上，让用户肉眼确认对不对
            img = _wx_cal_preview(wxc, win, cal, seats)
            wxc.remove_calib(int(lib))
            return jsonify({"ok": True, "preview": True, "img": img,
                            "message": "标定完成：x→%.2f·x%+.0f  y→%.2f·y%+.0f"
                                       % (cal["ax"], cal["bx"], cal["ay"], cal["by"])})
        return jsonify({"ok": True, "cal": {"ax": cal["ax"], "bx": cal["bx"],
                                            "ay": cal["ay"], "by": cal["by"],
                                            "win": cal["win"]},
                        "message": "标定完成：x→%.2f·x%+.0f  y→%.2f·y%+.0f"
                                   % (cal["ax"], cal["bx"], cal["ay"], cal["by"])})
    except Exception as e:
        return jsonify({"ok": False, "message": "保存失败: %s" % e})


@app.route("/api/wx/clicktest", methods=["POST"])
def api_wx_clicktest():
    """诊断：按标定真点一下某个座位，回来报告有没有出现「确认选座」按钮。

    只点座位、不点确认，所以不会真的预约出去。
    """
    d = request.get_json(force=True, silent=True) or {}
    if d.get("x") is not None and d.get("y") is not None:
        # 直接点某个屏幕坐标（诊断用）
        try:
            wxc = _wx()
            win = wxc.window_by_id(d.get("win")) or wxc.resolve_win()
            info = {}
            if d.get("focus"):
                wxc.focus(win)
                info["activate"] = wxc._run("activate", win["pid"])
            x, y = float(d["x"]), float(d["y"])
            try:
                info["topmost"] = wxc._run("topmost", x, y)
            except Exception as e:
                info["topmost"] = str(e)
            wxc.click_at(x, y, pid=None if d.get("global") else win.get("pid"))
            time.sleep(0.4)
            return jsonify({"ok": True, "message": "已点击 (%.0f, %.0f)" % (x, y), "info": info})
        except Exception as e:
            return jsonify({"ok": False, "message": "点击失败: %s" % e})
    lib = str(d.get("lib") or "").strip()
    seat = str(d.get("seat") or "").strip()
    cookie = resolve_cookie()
    if not cookie or not lib or not seat:
        return jsonify({"ok": False, "message": "参数不全或未登录"})
    try:
        wxc = _wx()
        cal = wxc.load_calib(lib)
        if not cal:
            return jsonify({"ok": False, "message": "这个场馆还没标定"})
        good, why = wxc.verify(cal)
        if not good:
            return jsonify({"ok": False, "message": "标定失效: %s" % why})
        _lib, _lay, seats = ti.fetch_layout(cookie, int(lib))
        s = next((x for x in seats if str(x.get("name")) == seat), None)
        if not s:
            return jsonify({"ok": False, "message": "座位表里找不到 %s" % seat})
        win = wxc.resolve_win(cal, strict=True)
        xy = wxc.seat_screen(cal, s)
        ok, msg, sxy = wxc.click_seat(cal, {"x": s["x"], "y": s["y"], "name": seat,
                                            "key": s.get("key")}, win=win, log=_wxlog)
        out = {"ok": ok, "message": msg,
               "xy": [round(xy[0], 1), round(xy[1], 1)],
               "win": (win.get("name") or "").strip() or win["id"]}
        if ok and d.get("confirm"):
            ok2, msg2, pos = wxc.click_confirm(win=win, from_xy=sxy, log=_wxlog)
            time.sleep(1.2)
            out["confirm"] = {"ok": ok2, "message": msg2,
                              "pos": [round(pos[0], 1), round(pos[1], 1)] if pos else None}
            out["toast"] = wxc.page_toast(win)
            if d.get("cancel"):
                wxc.click_at(xy[0], xy[1])      # 再点一次取消选中，避免留下状态
        return jsonify(out)
    except Exception as e:
        return jsonify({"ok": False, "message": "点击失败: %s" % e})


@app.route("/api/wx/shot")
def api_wx_shot():
    """诊断：截某个微信窗口的图（按窗口 id，不受遮挡影响），返回文件路径。"""
    wid = request.args.get("win")
    out = "/tmp/tigrab_shot_%s.png" % (wid or "auto")
    try:
        wxc = _wx()
        win = wxc.window_by_id(wid) if wid else wxc.find_page_window(need_click=False)
        if not win:
            return jsonify({"ok": False, "message": "窗口不在了"})
        if os.path.exists(out):
            os.remove(out)
        wxc._run("shotwin", win["id"], out, timeout=30)
        return jsonify({"ok": True, "path": out, "win": {
            "id": win["id"], "owner": win["owner"],
            "title": (win.get("name") or "").strip(),
            "x": win["x"], "y": win["y"], "w": win["w"], "h": win["h"]}})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)})


@app.route("/api/wx/axtree")
def api_wx_axtree():
    """诊断：导出微信进程的 AX 树，看网页里的座位号能不能被读出来。"""
    wxc = _wx()
    try:
        pid = wxc.wechat_windows()[0]["pid"]
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)})
    depth = request.args.get("depth", "8")
    try:
        d = wxc._run("axtree", pid, depth, "2500", timeout=40)
        return jsonify({"ok": True, "pid": pid, "count": d.get("count"), "nodes": d.get("nodes")})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)})


@app.route("/api/wx/windows")
def api_wx_windows():
    """列出微信进程下的窗口，标出哪个是「网页窗口」（座位图在那个里面）。"""
    try:
        wxc = _wx()
        out = []
        for w in wxc.wechat_windows():
            page = wxc.is_page_window(w)
            out.append({"id": w["id"], "owner": w["owner"],
                        "title": (w.get("name") or "").strip(),
                        "w": w["w"], "h": w["h"], "page": page})
        target = None
        try:
            target = wxc.find_page_window()["id"]
        except Exception:
            pass
        return jsonify({"ok": True, "windows": out, "target": target})
    except Exception as e:
        return jsonify({"ok": False, "message": "列窗口失败: %s" % e, "windows": []})


@app.route("/api/wx/cal/status")
def api_wx_cal_status():
    return jsonify({"ok": True, "job": WX_JOB})


def _perm_mark_path():
    return os.path.expanduser("~/.ti_wxperm.json")


def _perm_mark_load():
    try:
        with open(_perm_mark_path(), "r") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _perm_mark_save(d):
    try:
        with open(_perm_mark_path(), "w") as f:
            json.dump(d, f)
    except Exception:
        pass


@app.route("/api/wx/perm")
def api_wx_perm():
    """只看权限状态，给前端轮询用（不列窗口、不截图，几十毫秒）。"""
    try:
        p = _wx().perms()
        m = _perm_mark_load()
        return jsonify({"ok": True, "screen": bool(p.get("screen")),
                        "accessibility": bool(p.get("accessibility")),
                        "post_access": p.get("post_access"),
                        "ax_api": p.get("ax_api"),
                        "ax_capable": p.get("ax_capable"),
                        "ax_err": p.get("ax_err"),
                        "requested": bool(m.get("requested"))})
    except Exception as e:
        return jsonify({"ok": False, "message": "检测失败: %s" % e})


@app.route("/api/wx/perm_reset", methods=["POST"])
def api_wx_perm_reset():
    """清掉本程序的 TCC 记录，再重新登记一次。

    设置里那条「辅助功能」勾着却不起作用，几乎都是这条原因：记录是旧签名/旧
    副本留下的，系统按签名校验时对不上当前二进制，于是显示已勾、实际仍拒绝
    （AX 调用返回 -25211）。tccutil reset 把记录删掉，下一次 request 就会按
    当前代码重新建一条干净的。
    """
    bid = ((_app_info() or {}).get("bundle")) or "com.vic.tigrabnext"
    lines = []
    ok = True
    for svc in ("Accessibility",):
        try:
            p = subprocess.run(["/usr/bin/tccutil", "reset", svc, bid],
                               capture_output=True, text=True, timeout=15)
            msg = ((p.stdout or "") + (p.stderr or "")).strip() or "ok"
            if p.returncode != 0:
                ok = False
            lines.append("%s → %s" % (svc, msg))
        except Exception as e:
            ok = False
            lines.append("%s → %s" % (svc, e))
    # 删掉「已登记」标记，这样下次请求权限会真的弹窗
    try:
        os.remove(_perm_mark_path())
    except Exception:
        pass
    return jsonify({"ok": ok, "message": "；".join(lines)})


@app.route("/api/wx/request_perm", methods=["POST"])
def api_wx_request_perm():
    """把本程序登记进「屏幕录制 / 辅助功能」列表。

    只做 CGPreflight / AXIsProcessTrusted 查询的话，系统列表里根本不会有这一条
    —— 必须主动 request 一次才会弹窗、才会登记。

    但**登记只做一次**：重复调 request 会让 macOS 按当前二进制重写 TCC 记录，
    表现就是「再点一次请求权限，原来勾好的又被自动关掉」。所以第二次之后
    一律只打开系统设置面板，force=true 才重新弹窗。
    """
    d = request.get_json(force=True, silent=True) or {}
    kind = str(d.get("kind") or "all").strip()
    if kind not in ("all", "screen", "ax"):
        kind = "all"
    force = bool(d.get("force"))
    try:
        wxc = _wx()
        cur = wxc.perms()
        mark = _perm_mark_load()
        done = bool(cur.get("screen")) and bool(cur.get("accessibility"))
        if done:
            return jsonify({"ok": True, "screen": True, "accessibility": True,
                            "requested": True, "message": "两项权限都已开启"})
        again = bool(mark.get("requested")) and not force
        if again:
            out = cur
            msg = "本程序已在系统列表里，直接去勾选即可（重复请求会把已勾的冲掉，所以不再弹窗）"
        else:
            out = wxc.request_perms(kind)
            mark["requested"] = time.time()
            mark["n"] = int(mark.get("n") or 0) + 1
            _perm_mark_save(mark)
            msg = "已向系统请求权限：把「辅助功能」「屏幕录制」都勾上，勾完这里会自动变绿"
        return jsonify({"ok": True, "screen": bool(out.get("screen")),
                        "accessibility": bool(out.get("accessibility")),
                        "post_access": out.get("post_access"),
                        "ax_api": out.get("ax_api"),
                        "requested": True, "reprompt": (not again), "message": msg})
    except Exception as e:
        return jsonify({"ok": False, "message": "请求失败: %s" % e})


@app.route("/api/wx/open_privacy", methods=["POST"])
def api_wx_open_privacy():
    """点权限气泡时跳到 macOS 设置的对应面板。"""
    d = request.get_json(force=True, silent=True) or {}
    kind = str(d.get("kind") or "").strip()
    url = {
        "screen": "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
        "ax": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
    }.get(kind)
    if not url:
        return jsonify({"ok": False, "message": "参数错误"})
    try:
        subprocess.run(["open", url], check=False, timeout=6)
        return jsonify({"ok": True,
                        "message": "已打开系统设置，勾选「图书馆抢座NEXT」后回到这里点「刷新」"})
    except Exception as e:
        return jsonify({"ok": False, "message": "打开系统设置失败: %s" % e})


@app.route("/api/wx/verify", methods=["POST"])
def api_wx_verify():
    d = request.get_json(force=True, silent=True) or {}
    lib = str(d.get("lib") or "").strip()
    try:
        wxc = _wx()
        if lib:
            cal = wxc.load_calib(lib)
            if not cal:
                return jsonify({"ok": False, "message": "这个场馆还没标定"})
            good, why = wxc.verify(cal)
            return jsonify({"ok": good, "message": "标定有效" if good else why})
        cals = wxc.load_cals()
        if not cals:
            return jsonify({"ok": False, "message": "还没有任何标定"})
        bad = []
        for k, cal in cals.items():
            good, why = wxc.verify(cal)
            if not good:
                bad.append("%s: %s" % (k, why))
        return jsonify({"ok": not bad,
                        "message": "全部有效（%d 个场馆）" % len(cals) if not bad else "；".join(bad)})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)})


@app.route("/api/wx/clear", methods=["POST"])
def api_wx_clear():
    d = request.get_json(force=True, silent=True) or {}
    lib = str(d.get("lib") or "").strip()
    try:
        wxc = _wx()
        wxc.remove_calib(lib or None)
        return jsonify({"ok": True, "message": "已清除该场馆标定" if lib else "已清除全部标定"})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)})


@app.route("/api/logs")
def api_logs():
    since = int(request.args.get("since", "0"))
    gen_raw = request.args.get("gen")
    gen = int(gen_raw) if gen_raw not in (None, "") else None
    snap = TASK.snapshot(since, gen)
    q = quota_state()
    snap["quota"] = {"n": q["n"], "warn": QUOTA_WARN, "tries": q["tries"], "try_warn": ti.TRY_WARN,
                     "polls": q["polls"], "poll_warn": ti.POLL_WARN}
    return jsonify(snap)


PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#3B8043">
<title>图书馆抢座NEXT __APP_VER__</title>
<link rel="icon" type="image/png" href="/appicon.png?v=__APP_VER__">
<style>
  :root{
    --bg:#f5f5f7; --panel:#ffffff; --panel2:#fbfbfd; --line:rgba(60,60,67,.12);
    --line-strong:#d2d2d7; --txt:#1d1d1f; --muted:#6e6e73; --muted2:#8e8e93;
    --accent:#3b8043; --accent-strong:#2e6b36; --accent-soft:#eaf3ec; --accent-softer:#f3f8f4;
    --accent2:#3b8043; --warn:#b25000; --warn-bg:#fff4e5; --warn-line:#ffd59e;
    --bad:#d70015; --bad-bg:#ffebe9; --bad-line:#ffc7c2; --ok:#1e7a34; --ok-bg:#e8f7ec; --ok-line:#bfe8c7;
    --radius:18px; --radius-sm:10px;
    --shadow:0 1px 2px rgba(0,0,0,.03),0 10px 30px rgba(0,0,0,.055);
    --font:-apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang SC","Hiragino Sans GB","Microsoft YaHei","Noto Sans CJK SC",Segoe UI,Roboto,sans-serif;
  }
  *{box-sizing:border-box}
  html{background:var(--bg)}
  body{margin:0;font-family:var(--font);line-height:1.5;
    background:var(--bg);color:var(--txt);min-height:100vh;-webkit-font-smoothing:antialiased}
  ::selection{background:rgba(59,128,67,.18)}
  ::-webkit-scrollbar{width:10px;height:10px}
  ::-webkit-scrollbar-thumb{background:rgba(60,60,67,.22);border-radius:10px;border:2px solid transparent;background-clip:padding-box}
  ::-webkit-scrollbar-track{background:transparent}
  .wrap{max-width:1180px;margin:0 auto;padding:24px 20px 60px}
  header{display:flex;align-items:center;gap:14px;margin:-24px -20px 24px;padding:21px 24px;
    background:#3b8043;color:#fff;
    border-radius:0 0 24px 24px;box-shadow:0 12px 30px rgba(37,84,45,.16);flex-wrap:wrap}
  .logo{width:48px;height:48px;border-radius:14px;padding:3px;background:#fff;
    box-shadow:0 2px 8px rgba(0,0,0,.12);display:block;object-fit:cover}
  h1{font-size:21px;line-height:1.2;margin:0;letter-spacing:-.02em;font-weight:650;color:#fff;display:flex;align-items:center;gap:8px;flex-wrap:wrap}
  .ver{font-size:11.5px;line-height:1;font-weight:650;letter-spacing:.02em;color:var(--accent-strong);
    background:#fff;border-radius:999px;padding:4px 9px;vertical-align:middle;box-shadow:0 1px 2px rgba(0,0,0,.08)}
  .sub{color:rgba(255,255,255,.9);font-size:12.5px;line-height:1.5;margin-top:3px}
  .spacer{flex:1}
  header button.ghost{background:rgba(255,255,255,.94);border:1px solid rgba(255,255,255,.3);color:var(--accent-strong);
    box-shadow:0 1px 2px rgba(0,0,0,.08)}
  header button.ghost:hover{background:#fff;border-color:#fff;color:var(--accent-strong)}
  header button.ghost.danger{background:rgba(255,255,255,.12);border:1px solid rgba(255,255,255,.28);color:#fff;box-shadow:none}
  header button.ghost.danger:hover{background:rgba(255,255,255,.2);border-color:rgba(255,255,255,.42);color:#fff}
  .libwrap{display:flex;align-items:center;gap:6px}
  .libwrap .libchip{flex:1}
  .libmapbtn{padding:5px 10px;min-height:0;font-size:12px;font-weight:600;background:var(--accent-soft);
    color:var(--accent-strong);border:1px solid rgba(59,128,67,.22);border-radius:8px;box-shadow:none;white-space:nowrap}
  .libmapbtn:hover{background:var(--accent);color:#fff;border-color:var(--accent);transform:none}
  .libchip .libnm{flex:1}
  .libchip .libmapbtn{margin-left:auto}
  .libchip{display:flex;gap:8px;align-items:center;padding:9px 11px;border:1px solid var(--line);border-radius:10px;
    background:var(--panel2);font-size:13px;cursor:pointer;transition:background .15s,border-color .15s}
  .libchip:hover{border-color:rgba(59,128,67,.36);background:var(--accent-softer)}
  .libchip input{width:auto;accent-color:var(--accent)}
  #swapLibs{display:grid;grid-template-columns:1fr 1fr;gap:8px}
  .pill{padding:7px 13px;border-radius:999px;font-size:13px;border:1px solid rgba(255,255,255,.18);
    background:rgba(0,0,0,.10);color:#fff;white-space:nowrap}
  .pill .dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:7px;background:#ffb3b3}
  .pill.ok .dot{background:#9be7b2;box-shadow:0 0 0 3px rgba(155,231,178,.15)}
  .favchip{display:inline-flex;align-items:center;gap:3px;padding:3px 4px 3px 10px;border:1px solid rgba(59,128,67,.18);
    border-radius:999px;background:var(--accent-soft);color:var(--accent-strong);font-size:12.5px;font-weight:550;line-height:1.2}
  .favchip button{background:transparent;border:0;color:var(--muted);min-height:0;height:20px;min-width:20px;padding:0 3px;
    font-size:12px;line-height:1;border-radius:6px;font-weight:600;box-shadow:none;display:inline-flex;align-items:center;justify-content:center}
  .favchip button:hover{background:rgba(215,0,21,.08);color:var(--bad);transform:none}
  .favchip.badchip{background:#fbeceb;border-color:rgba(215,0,21,.22);color:#a11f1f}
  .favchip.badchip button{color:#a11f1f}
  .favchip.badchip button:hover{background:rgba(215,0,21,.12);color:var(--bad)}
  .favchip.favblue{background:#dceaf7;border-color:rgba(74,144,217,.45);color:#1c4f80}
  .favchip.favblue button{color:#3d6f9e}
  .favchip.favblue button:hover{background:rgba(215,0,21,.08);color:var(--bad)}
  .lib .mapbtn{margin-left:10px;padding:5px 10px;min-height:0;font-size:12px;font-weight:600;
    background:var(--accent-soft);color:var(--accent-strong);border:1px solid rgba(59,128,67,.22);
    border-radius:8px;box-shadow:none;white-space:nowrap}
  .lib .mapbtn:hover{background:var(--accent);color:#fff;border-color:var(--accent);transform:none}
  .modal .box.smbox{width:min(1120px,96vw);max-height:92vh;display:flex;flex-direction:column}
  .smhead{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:8px}
  .smhead h2{margin:0}
  .smzoom{display:flex;align-items:center;gap:4px}
  .smzoom button{padding:5px 9px;min-height:0;font-size:12px;font-weight:600;background:var(--panel2);
    color:var(--txt);border:1px solid var(--line-strong);border-radius:8px;box-shadow:none}
  .smzoom button:hover{background:var(--accent-soft);color:var(--accent-strong);transform:none}
  .smzoom span{font-size:12px;color:var(--muted);min-width:40px;text-align:center;font-variant-numeric:tabular-nums}
  .smlegend{display:flex;gap:12px;flex-wrap:wrap;font-size:12px;color:var(--muted);margin:2px 0 10px}
  .smlegend i{display:inline-block;width:11px;height:11px;border-radius:3px;margin-right:4px;vertical-align:-1px}
  .smwrap{flex:1;overflow:auto;border:1px solid var(--line);border-radius:12px;background:var(--panel2);
    padding:12px;min-height:240px}
  .smcanvas{position:relative}
  .smc{position:absolute;display:flex;align-items:center;justify-content:center;border-radius:5px;
    line-height:1;letter-spacing:-.02em;overflow:hidden;box-sizing:border-box;border:1px solid transparent;
    color:var(--muted2);font-variant-numeric:tabular-nums;cursor:default;user-select:none}
  .smc.s-free{background:#2a7f43;border-color:#1d5c30;color:#fff;font-weight:600}
  .smc.s-book{background:#f2a33c;border-color:#b9760a;color:#3d2200;font-weight:600}
  .smc.s-used{background:#eceae4;border-color:#d5d2c9;color:#a8a69e}
  .smc.s-plain{background:#f1efe8;border-color:#d5d2c9;color:#8f8d86}
  .smc.s-wt{font-weight:500}
  .smc.s-wset{box-shadow:inset 0 0 0 2px rgba(39,80,10,.55)}
  .swbtn{width:28px;height:28px;min-height:0;padding:0;border-radius:8px;font-size:12.5px;font-weight:500;
    background:var(--panel2);border:1px solid var(--line);color:var(--muted);box-shadow:none}
  .swbtn:hover{background:var(--accent-soft);color:var(--accent-strong);transform:none}
  .swbtn.on{outline:2px solid #1F3D0B;outline-offset:1px;font-weight:700}
  .swbtn.on:hover{transform:none}
  .swbtn.erase{width:auto;padding:0 10px;color:var(--bad)}
  .swscroll{overflow-x:auto;overflow-y:hidden;padding:4px 4px 0 0}
  .swgrid{display:grid;grid-template-columns:24px repeat(10,28px);gap:5px;align-items:center;min-width:354px}
  .swlab{font-size:12px;line-height:1;color:var(--muted)}
  .smfoot{display:flex;justify-content:flex-end;margin-top:10px}
  #smMarq{position:absolute;border:1.5px dashed var(--accent);background:rgba(59,128,67,.10);
    border-radius:6px;pointer-events:none;z-index:6}
  .smc.s-table{background:#f7f6f2;border-color:#e8e6df}
  .smc.s-pillar{background:#cfccc4;border-color:#b4b2a9}
  .smc.s-want{background:#d9efdc;border-color:#6fb37a;color:#2f6b3a;font-weight:600}
  .smc.s-fav{background:#dceaf7;border-color:#4a90d9;color:#1c4f80;font-weight:600}
  .smc.s-ban{background:#fadadd;border-color:#d94a4a;color:#8a1f24;font-weight:600}
  .smc.s-seat{cursor:pointer}
  .smc.s-seat:hover{filter:brightness(.94)}
  .smc.pick{outline:2px solid var(--accent);outline-offset:1px;z-index:2}
  .smtip{margin-top:10px;font-size:12.5px;color:var(--muted);display:flex;gap:10px;align-items:center;flex-wrap:wrap}
  .smtip button.ghost:disabled{opacity:.45;cursor:default;background:var(--panel2);color:var(--muted)}
  .smtip button.ghost:disabled:hover{background:var(--panel2);color:var(--muted);transform:none}
  .grid{display:grid;grid-template-columns:1.25fr 1fr;gap:18px}
  @media(max-width:900px){.grid{grid-template-columns:1fr}}
  .card{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);padding:18px;
    box-shadow:var(--shadow)}
  .card h2{font-size:15px;line-height:1.35;margin:0 0 12px;letter-spacing:-.01em;color:var(--txt);
    font-weight:650;display:flex;align-items:center;gap:8px}
  .card h2:before{content:none}
  button{cursor:pointer;border:0;border-radius:10px;min-height:38px;padding:8px 14px;font-size:13.5px;font-weight:600;
    color:#fff;background:var(--accent);transition:background .16s,transform .16s,box-shadow .16s,color .16s;
    font-family:inherit;box-shadow:0 1px 1px rgba(0,0,0,.04)}
  button:hover{background:var(--accent-strong);transform:translateY(-1px);filter:none}
  button:active{transform:translateY(0);box-shadow:none}
  button:focus-visible{outline:none;box-shadow:0 0 0 4px rgba(59,128,67,.18)}
  button.ghost{background:#fff;border:1px solid var(--line-strong);color:var(--txt);box-shadow:none}
  button.ghost:hover{background:#f5f5f7;border-color:#c7c7cc;color:var(--txt)}
  button.ghost.danger{border-color:rgba(215,0,21,.24);color:var(--bad);background:#fff}
  button.ghost.danger:hover{background:var(--bad-bg);border-color:rgba(215,0,21,.34);color:var(--bad)}
  button.green{background:var(--accent);color:#fff}
  button.green:hover{background:var(--accent-strong)}
  button.red{background:var(--bad-bg);color:var(--bad);border:1px solid rgba(215,0,21,.18);box-shadow:none}
  button.red:hover{background:#ffdedb;border-color:rgba(215,0,21,.3)}
  button:disabled{opacity:.42;cursor:not-allowed;transform:none;box-shadow:none}
  .row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
  label.f{font-size:12.5px;color:var(--muted);display:block;margin:12px 0 6px;font-weight:500}
  input[type=text],input[type=time],input[type=password],input[type=number],select{width:100%;height:42px;padding:0 12px;
    border-radius:10px;border:1px solid var(--line-strong);background-color:#fff;color:var(--txt);font-size:14px;
    font-family:inherit;outline:none;box-shadow:inset 0 1px 1px rgba(0,0,0,.025);transition:border-color .16s,box-shadow .16s}
  select{-webkit-appearance:none;appearance:none;padding-right:34px;background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='8' viewBox='0 0 12 8'%3E%3Cpath d='M1 1.5 6 6.5 11 1.5' fill='none' stroke='%236e6e73' stroke-width='1.6' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E");
    background-repeat:no-repeat;background-position:right 12px center;background-size:12px 8px}
  input[type=number]{-moz-appearance:textfield;appearance:textfield;padding-right:10px}
  input[type=number]::-webkit-inner-spin-button,input[type=number]::-webkit-outer-spin-button{-webkit-appearance:none;margin:0}
  input:focus,select:focus{border-color:var(--accent);box-shadow:0 0 0 4px rgba(59,128,67,.14)}
  input[type=checkbox],input[type=radio]{accent-color:var(--accent);width:16px;height:16px;flex:0 0 auto}
  .libs{display:flex;flex-direction:column;gap:8px;max-height:320px;overflow:auto;padding-right:4px}
  .lib{display:flex;align-items:center;gap:12px;padding:11px 12px;border:1px solid var(--line);border-radius:12px;
    background:var(--panel2);cursor:pointer;transition:background .15s,border-color .15s,box-shadow .15s}
  .lib:hover{border-color:rgba(59,128,67,.34);background:var(--accent-softer)}
  .lib.sel{border-color:var(--accent);background:var(--accent-soft);background-clip:padding-box}
.lib.na{opacity:.5;cursor:not-allowed}
.lib.na:hover{border-color:var(--line);background:var(--panel2)}
  .lib .nm{font-weight:600;font-size:14px;letter-spacing:-.005em}
  .lib .fl{color:var(--muted);font-size:12px}
  .lib .st{margin-left:auto;text-align:right;font-variant-numeric:tabular-nums}
  .lib .free{font-weight:700;color:var(--accent-strong)}
  .lib .free.zero{color:var(--muted2)}
  .lib .cnt{font-size:11.5px;color:var(--muted);font-variant-numeric:tabular-nums}
  #myseat{display:grid;gap:8px}
  @media(min-width:640px){#myseat{grid-template-columns:1fr 1fr}}
  .seatrow{display:grid;grid-template-columns:88px auto 1fr auto;grid-template-rows:auto auto;
    gap:3px 12px;align-items:center;padding:12px 14px;border:1px solid var(--line);border-radius:12px;
    background:var(--panel2)}
  .seatrow .t{grid-column:1;grid-row:1/span 2;color:var(--muted);font-size:12.5px}
  .seatrow .n{grid-column:2;grid-row:1/span 2;justify-self:center;text-align:center;
    font-size:clamp(21px,4.5vw,30px);font-weight:700;letter-spacing:1px;line-height:1;
    color:var(--accent-strong);font-variant-numeric:tabular-nums;min-width:72px}
  .seatrow .s{grid-column:3;grid-row:1;justify-self:center}
  .seatrow .m{grid-column:3;grid-row:2;justify-self:center;font-size:12px;color:var(--muted)}
  .seatrow .cancelBtn{grid-column:4;grid-row:1/span 2;align-self:center;padding:7px 12px;font-size:13px;min-height:34px}
  .seatrow.empty .n{color:var(--muted2);font-weight:600}
  .seatrow.empty .m{color:var(--muted2)}
  .st{font-size:10.5px;font-weight:650;padding:3px 8px;border-radius:999px;
    white-space:nowrap;display:inline-block;line-height:1.2}
  .st-wait{background:var(--warn-bg);color:var(--warn);border:1px solid var(--warn-line)}
  .st-used{background:var(--ok-bg);color:var(--ok);border:1px solid var(--ok-line)}
  .st-pending{background:#eaf1ff;color:#0b57d0;border:1px solid #c7d8ff}
  .st-other{background:#f2f2f7;color:var(--muted);border:1px solid var(--line)}
  .console{margin-top:18px;background:#fff;border:1px solid var(--line);border-radius:var(--radius);
    padding:0;overflow:hidden;box-shadow:var(--shadow)}
  .console .bar{display:flex;align-items:center;gap:8px;padding:10px 14px;border-bottom:1px solid rgba(255,255,255,.16);
    background:var(--accent);color:#fff}
  .console .bar b{font-size:13px;font-weight:600}
  .console .bar .stopall{margin-left:2px;font-size:12.5px;min-height:28px;padding:3px 10px;line-height:1.35;border-radius:8px;
    font-weight:600;background:rgba(255,255,255,.14);color:#fff;border:1px solid rgba(255,255,255,.34);box-shadow:none}
  .console .bar .stopall:hover{background:rgba(255,255,255,.24);color:#fff}
  .console .badge{background:rgba(255,255,255,.14);border-color:rgba(255,255,255,.28);color:#fff}
  .console .bar .badge.run{background:#fff;border-color:#fff;color:var(--accent-strong)}
  .dots{display:flex;gap:6px;margin-right:6px}
  .dots i{width:11px;height:11px;border-radius:50%;display:block}
  .dots i:nth-child(1){background:#ff5f57}.dots i:nth-child(2){background:#febc2e}.dots i:nth-child(3){background:#28c840}
  #log{height:260px;overflow:auto;padding:12px 14px;font:12.5px/1.7 "SF Mono",ui-monospace,SFMono-Regular,Menlo,monospace;color:#1d1d1f;background:#fff}
  #log div{white-space:pre-wrap;word-break:break-all}
  #log .ok,#log .bad,#log .warn{color:#1d1d1f}
  .badge{font-size:11.5px;font-weight:600;padding:3px 9px;border-radius:999px;background:#f2f2f7;
    border:1px solid var(--line);color:var(--muted);white-space:nowrap}
  .badge.run{color:var(--ok);background:var(--ok-bg);border-color:var(--ok-line)}
  .badge.err{color:var(--bad);background:var(--bad-bg);border-color:var(--bad-line)}
  .badge.suc{color:var(--ok);background:var(--ok-bg);border-color:var(--ok-line)}
  .badge.wait{color:var(--warn);background:var(--warn-bg);border-color:var(--warn-line)}
  .hint{font-size:12px;color:var(--muted);margin-top:8px;line-height:1.65}
  .modal{position:fixed;inset:0;background:rgba(0,0,0,.26);backdrop-filter:blur(14px) saturate(130%);
    -webkit-backdrop-filter:blur(14px) saturate(130%);display:none;place-items:center;z-index:20;padding:16px}
  .modal.show{display:grid}
  .modal .box{width:min(460px,94vw);background:#fff;border:1px solid rgba(0,0,0,.08);
    border-radius:20px;padding:24px;box-shadow:0 24px 80px rgba(0,0,0,.18);color:var(--txt)}
  .modal .box h2{color:var(--txt);font-size:18px;letter-spacing:-.015em}
  .qr{background:#fff;border-radius:14px;padding:14px;width:240px;height:240px;margin:8px auto 14px;display:grid;place-items:center;
    border:1px solid var(--line)}
  .qr img,.qr svg{width:100%;height:100%}
  .qr img{cursor:copy}
  a{color:var(--accent-strong);text-underline-offset:2px}
  .kv{display:flex;gap:8px;flex-wrap:wrap;margin-top:6px}
  .toast{position:fixed;bottom:24px;left:50%;transform:translateX(-50%) translateY(16px);opacity:0;
    background:var(--accent);color:#fff;border:1px solid rgba(255,255,255,.2);padding:11px 20px;border-radius:999px;
    font-family:var(--font);font-size:13.5px;font-weight:600;line-height:1.45;
    transition:opacity .2s,transform .2s;box-shadow:0 12px 34px rgba(37,84,45,.24);z-index:30;
    backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px)}
  .toast.show{opacity:1;transform:translateX(-50%) translateY(0)}
  .settings-entry{cursor:pointer;user-select:none}
  .settings-entry:hover{border-color:rgba(59,128,67,.34)}
  .settings-caret{color:var(--muted2);font-size:18px;line-height:1;margin-left:auto}
  .wxA,.wxB{height:34px;padding:0 12px;border:1px solid var(--line-strong);border-radius:10px;
    background:#fff;color:var(--txt);font-size:12.5px;outline:none;-webkit-appearance:none;
    transition:border-color .16s ease,box-shadow .16s ease}
  .wxA:focus,.wxB:focus{border-color:var(--accent);box-shadow:0 0 0 3px rgba(59,128,67,.14);outline:none}
  .wxpill{cursor:pointer}
  .wxpill:hover{filter:brightness(.985)}
  .wxpill.wxp-on{cursor:default}
  .wxpill{display:inline-flex;align-items:center;gap:7px;height:30px;padding:0 13px;border-radius:15px;
    font-size:12.5px;border:1px solid transparent;white-space:nowrap}
  .wxpill i{width:7px;height:7px;border-radius:50%;display:block;flex:none}
  .wxp-on{background:#EAF3DE;border-color:#C0DD97;color:#3B6D11}
  .wxp-on i{background:#639922}
  .wxp-off{background:#FCEBEB;border-color:#F7C1C1;color:#A32D2D}
  .wxp-off i{background:#E24B4A}
  .wxguide{background:var(--panel2);border:1px solid var(--line);border-radius:12px;padding:12px 15px}
  .wxguide-t{font-size:12.5px;font-weight:500;color:var(--txt);margin-bottom:7px}
  .wxsteps{margin:0;padding-left:17px;font-size:12.5px;line-height:1.95;color:var(--muted)}
  .wxsteps b{color:var(--txt);font-weight:500}
  .wxrow{display:flex;align-items:center;gap:10px;padding:10px 0;border-bottom:1px solid var(--line)}
  .wxrow:last-child{border-bottom:0}
  .wxname{font-size:13.5px;color:var(--txt)}
  .wxtag{font-size:12px;margin-left:6px}
  .set-item{display:flex;align-items:center;gap:10px;padding:13px 14px;border:1px solid var(--line);border-radius:12px;
    background:var(--panel2);cursor:pointer;margin-top:10px;transition:background .15s,border-color .15s}
  .set-item:hover{border-color:rgba(59,128,67,.34);background:var(--accent-softer)}
  .set-title{font-size:14px;font-weight:600}
  .set-desc{font-size:12px;color:var(--muted);margin-top:2px}
  .modecard{border:1px solid var(--line);border-radius:14px;background:var(--panel2);padding:13px 15px;
    margin-top:10px;cursor:pointer;transition:border-color .15s,background .15s,box-shadow .15s}
  .modecard:hover{border-color:rgba(59,128,67,.34)}
  .modecard.on{border-color:rgba(59,128,67,.6);background:var(--accent-softer);
    box-shadow:0 0 0 3px rgba(59,128,67,.10)}
  .modecard .mc-hd{display:flex;align-items:center;gap:8px}
  .modecard .mc-radio{width:16px;height:16px;border-radius:999px;border:1.5px solid var(--line-strong);
    background:#fff;flex:0 0 auto;position:relative}
  .modecard.on .mc-radio{border-color:var(--accent);background:var(--accent)}
  .modecard.on .mc-radio::after{content:'';position:absolute;left:4px;top:4px;width:6px;height:6px;
    border-radius:999px;background:#fff}
  .modecard .mc-name{font-size:14px;font-weight:650}
  .modecard .mc-tag{font-size:11px;padding:2px 8px;border-radius:999px;background:var(--accent-soft);
    color:var(--accent-strong);font-weight:600}
  .modecard .mc-tag.gray{background:#f0f1f3;color:var(--muted)}
  .modecard .mc-body{margin-top:8px;font-size:12.5px;line-height:1.75;color:var(--muted)}
  .modecard .mc-body b{color:var(--txt);font-weight:600}
  .modecard .mc-body ul{margin:6px 0 0;padding-left:17px}
  .modecard .mc-body li{margin:2px 0}
  .modecard .mc-note{margin-top:8px;padding-top:7px;border-top:1px solid var(--line);
    font-size:11.5px;line-height:1.6;color:var(--muted2)}
  .modetip{margin-top:10px;padding:11px 14px;border:1px solid var(--warn-line);background:var(--warn-bg);
    border-radius:12px;font-size:12.5px;line-height:1.7;color:var(--warn)}
  .modetip .mt-hd{display:flex;align-items:flex-start;gap:7px;font-size:13px;font-weight:650}
  .modetip .mt-hd i{font-style:normal;line-height:1.4}
  .modetip .mt-steps{margin:6px 0 0;padding-left:19px}
  .modetip .mt-steps li{margin:2px 0}
  .modetip b{font-weight:700}
  .modetip .mt-note{margin-top:7px;padding-top:7px;border-top:1px solid rgba(178,80,0,.18);
    font-size:11.5px;opacity:.9}
  .seg{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px}
  .seg button{flex:1 1 0;min-width:120px;padding:11px 12px;border:1px solid var(--line);border-radius:11px;
    background:#fff;font-size:13px;font-weight:600;color:var(--txt);cursor:pointer;
    transition:border-color .15s,background .15s,box-shadow .15s}
  .seg button:hover{border-color:rgba(59,128,67,.34)}
  .seg button.on{border-color:rgba(59,128,67,.62);background:var(--accent-softer);color:var(--accent-strong);
    box-shadow:0 0 0 3px rgba(59,128,67,.10)}
  .seg button:disabled{opacity:.42;cursor:not-allowed;box-shadow:none}
  .modedesc{margin-top:14px;padding:13px 15px;border:1px solid var(--line);border-radius:12px;
    background:var(--panel2)}
  .modedesc .md-hd{display:flex;align-items:center;gap:8px;font-size:14px;font-weight:700}
  .modedesc .md-tag{font-size:11px;padding:2px 8px;border-radius:999px;background:var(--accent-soft);
    color:var(--accent-strong);font-weight:600}
  .modedesc .md-body{margin-top:7px;font-size:12.5px;line-height:1.75;color:var(--muted)}
  .modedesc .md-body b{color:var(--txt);font-weight:600}
  .modedesc ul{margin:6px 0 0;padding-left:17px}
  .modedesc li{margin:3px 0}
  .modedesc .md-warn{margin-top:8px;padding-top:7px;border-top:1px solid var(--line);
    font-size:11.5px;color:var(--warn)}
  .set-about-name{font-size:16px;font-weight:650;letter-spacing:-.01em}
  .set-about-ver{font-size:13px;color:var(--muted);margin-top:5px}
  .clog{flex:1;min-height:100px;overflow-y:auto;-webkit-overflow-scrolling:touch;margin:10px 0 4px;padding-right:6px}
  #settingsModal .box{max-height:92vh;display:flex;flex-direction:column;overflow-y:auto;overscroll-behavior:contain}
  #setCalView{flex:none}
  #setLogView{display:flex;flex-direction:column;min-height:0;flex:1}
  #setPrefsView{display:flex;flex-direction:column;min-height:0;flex:1}
  .venue-pref-board{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;
    margin-top:10px;overflow-y:auto;min-height:120px;flex:1;padding:1px 2px 4px}
  .venue-col{border:1px solid var(--line);border-radius:14px;background:var(--panel2);
    padding:10px;min-width:0;transition:background .15s,border-color .15s,box-shadow .15s}
  .venue-col.over{border-color:rgba(59,128,67,.55);background:var(--accent-soft);
    box-shadow:inset 0 0 0 1px rgba(59,128,67,.16)}
  .venue-col h3{font-size:12.5px;font-weight:650;margin:0 0 8px;display:flex;align-items:center;gap:6px}
  .venue-col h3 .hint{font-size:11px;font-weight:400;margin:0}
  .venue-list{display:flex;flex-direction:column;gap:7px;min-height:70px}
  .venue-chip{border:1px solid var(--line);border-radius:11px;background:#fff;padding:8px 9px;
    cursor:grab;user-select:none;transition:border-color .15s,box-shadow .15s,opacity .15s}
  .venue-chip:active{cursor:grabbing}
  .venue-chip.dragging{opacity:.4}
  .venue-chip.active{border-color:rgba(59,128,67,.5);box-shadow:0 0 0 3px rgba(59,128,67,.10)}
  .venue-chip .nm{font-size:12.5px;font-weight:600;line-height:1.35;word-break:break-all}
  .venue-chip .fl{font-size:11px;color:var(--muted);margin-top:2px}
  .venue-move{display:none;gap:5px;margin-top:7px}
  .venue-chip.active .venue-move{display:flex}
  .venue-move button{flex:1;height:27px;border-radius:8px;border:1px solid var(--line);
    background:var(--panel2);color:var(--muted);font-size:11px;padding:0;box-shadow:none}
  .venue-move button:hover{border-color:rgba(59,128,67,.4);color:var(--accent-strong)}
  .venue-empty{font-size:11px;color:var(--muted2);text-align:center;padding:9px 2px}
  .clog-item{display:flex;gap:10px;padding:9px 2px;border-bottom:1px solid var(--line)}
  .clog-item:last-child{border-bottom:0}
  .clog-v{flex:0 0 88px;color:var(--accent-strong);font-weight:650;font-size:12.5px;padding-top:1px}
  .clog-t{font-size:12.5px;color:#3a3a3c;line-height:1.65}

  .ntExpGroup{display:inline-flex;align-items:center;gap:6px}
  @media (max-width:560px){
    .wrap{padding:14px 12px 48px}
    header{gap:8px 10px;margin:-14px -12px 16px;padding:18px 14px 20px;border-radius:0 0 20px 20px}
    h1{font-size:18px;line-height:1.3;gap:6px}
    .ver{font-size:10.5px;padding:3px 7px}
    .sub{font-size:11.5px;line-height:1.5;margin-top:4px}
    .logo{width:42px;height:42px;border-radius:12px}
    .grid{gap:12px}
    .card{padding:14px;border-radius:16px}
    .card h2{font-size:13.5px;margin-bottom:10px;flex-wrap:nowrap;white-space:nowrap;min-width:0}
    .card h2 .spacer{flex:1 1 auto}
    button{min-height:36px;padding:8px 12px;font-size:12.5px;border-radius:9px}
    .row{gap:8px}
    label.f{font-size:11.5px;line-height:1.35;margin:10px 0 5px}
    input[type=text],input[type=time],input[type=password],input[type=number],select{height:40px;font-size:13.5px;padding:0 10px}
    .hint{font-size:11.5px;line-height:1.55}
    .pill{padding:6px 10px;font-size:12px}
    .badge{font-size:11px;padding:2px 8px}
    .libs{max-height:230px}
    .lib{padding:9px 10px;gap:9px}
    .lib .nm{font-size:13px}
    .lib .fl,.lib .cnt{font-size:10.5px}
    #myseat{grid-template-columns:1fr;gap:6px}
    .seatrow{grid-template-columns:62px auto 1fr auto;gap:2px 8px;padding:10px}
    .seatrow .t{font-size:11px}
    .seatrow .n{font-size:21px;min-width:54px;letter-spacing:0}
    .seatrow .m{font-size:10.5px}
    .seatrow .cancelBtn{padding:6px 9px;font-size:11.5px;min-height:30px}
    #log{height:190px;font-size:11.5px;padding:10px 12px}
    .console .bar{padding:9px 12px}
    .modal{padding:12px}
    .modal .box{padding:18px;border-radius:18px}
    .qr{width:200px;height:200px;padding:10px}
    .toast{max-width:96vw;font-size:12.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
    .intervalRow{flex-wrap:nowrap;gap:10px!important;align-items:flex-end!important}
    .intervalRow > div{flex:0 0 104px!important}
    .intervalRow .hint{display:none}
    .myseatHint{display:none}
    #mySeatInterval{width:76px!important;height:36px!important;padding:0 6px!important;font-size:12px}
    #btnMySeat{padding:6px 9px!important;font-size:11.5px;margin-left:4px!important}
    .swapModeRow{flex-wrap:nowrap!important;gap:10px!important}
    .swapModeRow label{font-size:11.5px!important;gap:4px!important;white-space:nowrap}
    .swapModeRow input{flex:0 0 auto}
    .ntHint{display:none}
    .ntEvents{display:grid!important;grid-template-columns:1fr 1fr;gap:7px 8px!important;align-items:center;margin-top:10px!important}
    .ntEvents > .hint{grid-column:1/-1;font-size:11.5px;margin:0}
    .ntEvents label.f{font-size:11.5px!important;margin:0!important;gap:5px!important;white-space:nowrap}
    .ntExpGroup{display:flex;gap:4px;align-items:center;min-width:0}
    #ntExpMin{width:60px!important;height:24px!important;padding:0 2px!important;font-size:11.5px!important;border-radius:8px!important}
    .ntActions{flex-wrap:nowrap!important;gap:8px!important}
    .ntActions .f{margin-left:auto!important;font-size:11.5px!important;gap:5px!important;white-space:nowrap}
    .ntActions button{padding:7px 9px;font-size:11.5px;white-space:nowrap}
  }
  :root{
    --bg:#f2f2f7; --panel2:#f7f7fa; --line:rgba(60,60,67,.10);
    --line-strong:#d1d1d6; --radius:20px; --radius-sm:12px;
    --shadow:0 1px 2px rgba(0,0,0,.02),0 12px 32px rgba(0,0,0,.045);
    --ease-spring:cubic-bezier(.22,1,.36,1);
  }
  body{background:var(--bg);text-rendering:optimizeLegibility;font-synthesis:none}
  body::before{content:"";position:fixed;inset:0;z-index:-1;pointer-events:none;
    background:radial-gradient(900px 520px at 8% -8%,rgba(59,128,67,.14),transparent 62%),
      radial-gradient(760px 520px at 100% 0%,rgba(90,130,200,.10),transparent 58%),
      linear-gradient(180deg,#f7f7fa 0%,var(--bg) 42%)}
  .wrap{max-width:1160px;padding:28px 22px 68px}
  header{gap:16px;margin:-28px -22px 28px;padding:24px 26px;
    background:#3b8043;color:#fff;
    border-radius:0 0 24px 24px;box-shadow:0 12px 30px rgba(37,84,45,.16);flex-wrap:wrap}
  .logo{width:50px;height:50px;border-radius:16px;padding:3px;background:#fff;
    box-shadow:0 2px 8px rgba(0,0,0,.12);display:block;object-fit:cover}
  h1{font-size:22px;line-height:1.18;letter-spacing:-.028em;font-weight:650}
  .sub{font-size:13px;color:rgba(255,255,255,.9)}
  .card{padding:20px;border-radius:20px;box-shadow:var(--shadow)}
  .card h2{font-size:15px;letter-spacing:-.015em;margin-bottom:14px}
  button{min-height:42px;padding:9px 16px;border-radius:999px;
    transition:background .2s var(--ease-spring),transform .2s var(--ease-spring),box-shadow .2s var(--ease-spring),color .2s var(--ease-spring)}
  button:hover{transform:translateY(-1px)}
  button:active{transform:scale(.97)}
  input[type=text],input[type=time],input[type=password],input[type=number],select{height:44px;border-radius:12px;background:#fff;
    transition:border-color .2s var(--ease-spring),box-shadow .2s var(--ease-spring),background .2s var(--ease-spring)}
  input:focus,select:focus{box-shadow:0 0 0 4px rgba(59,128,67,.14)}
  input[type=checkbox],input[type=radio]{width:18px;height:18px}
  label.f{font-size:12.5px;font-weight:550}
  .hint{font-size:12.5px;line-height:1.7}
  .seatrow{border-radius:14px;border-color:var(--line);min-height:58px}
  .set-item{border-radius:14px;background:var(--panel2);margin-top:8px}
  .swapModeRow{gap:8px!important;align-items:center!important;flex-wrap:wrap!important}
  .swapModeRow label{padding:8px 12px!important;border:1px solid var(--line)!important;border-radius:12px!important;
    background:#fff!important;font-size:12.5px!important;color:var(--muted)!important;
    box-shadow:none!important;transition:background .2s var(--ease-spring),border-color .2s var(--ease-spring),color .2s var(--ease-spring),box-shadow .2s var(--ease-spring)}
  .swapModeRow label:has(input:checked){border-color:rgba(59,128,67,.38)!important;background:var(--accent-soft)!important;
    color:var(--accent-strong)!important;box-shadow:inset 0 0 0 1px rgba(59,128,67,.10)!important}
  .swapModeRow label:has(input:focus-visible){box-shadow:0 0 0 4px rgba(59,128,67,.16)!important}
  .modal{background:rgba(16,24,18,.28);backdrop-filter:blur(18px) saturate(140%);-webkit-backdrop-filter:blur(18px) saturate(140%)}
  .modal .box{background:rgba(255,255,255,.84);border:1px solid rgba(255,255,255,.76);border-radius:24px;
    box-shadow:0 32px 100px rgba(0,0,0,.18),inset 0 1px 0 rgba(255,255,255,.8);
    backdrop-filter:blur(32px) saturate(180%);-webkit-backdrop-filter:blur(32px) saturate(180%)}
  .modal.show{animation:fadeIn .2s ease both}
  .modal.show .box{animation:sheetIn .34s var(--ease-spring) both}
  .toast{background:rgba(46,107,54,.94);border:1px solid rgba(255,255,255,.26);
    box-shadow:0 16px 44px rgba(24,58,32,.28),inset 0 1px 0 rgba(255,255,255,.18);
    backdrop-filter:blur(24px) saturate(180%);-webkit-backdrop-filter:blur(24px) saturate(180%);
    transition:opacity .22s var(--ease-spring),transform .32s var(--ease-spring)}
  @keyframes fadeIn{from{opacity:0}to{opacity:1}}
  @keyframes sheetIn{from{opacity:0;transform:translateY(14px) scale(.985)}to{opacity:1;transform:translateY(0) scale(1)}}
  @media (max-width:560px){
    .wrap{padding:14px 12px 48px}
    header{gap:10px;margin:-14px -12px 18px;padding:20px 14px 22px;border-radius:0 0 22px 22px}
    .logo{width:42px;height:42px;border-radius:13px}
    h1{font-size:19px}
    .sub{font-size:11.5px}
    .card{padding:15px;border-radius:17px}
    .card h2{font-size:13.5px;margin-bottom:10px;flex-wrap:nowrap;white-space:nowrap;min-width:0}
    .card h2 .spacer{flex:1 1 auto}
    label.f{font-size:11.5px;line-height:1.35}
    .hint{font-size:11.5px;line-height:1.55}
    button{min-height:36px;padding:8px 12px;font-size:12.5px}
    input[type=text],input[type=time],input[type=password],input[type=number],select{height:40px;font-size:13.5px}
    .seatrow{border-radius:13px}
    .modal .box{padding:18px;border-radius:20px}
    .toast{font-size:12.5px}
    .venue-pref-board{grid-template-columns:1fr;gap:8px}
    .venue-list{flex-direction:row;flex-wrap:wrap;min-height:0}
    .venue-chip{flex:1 1 130px}
    .venue-move button{height:32px;font-size:12px}
    .swapModeRow{gap:7px!important;flex-wrap:wrap!important}
    .swapModeRow label{font-size:11.5px!important;padding:7px 10px!important;white-space:nowrap!important}
  }
  @media (prefers-reduced-motion:reduce){
    *,*::before,*::after{animation-duration:.01ms!important;animation-iteration-count:1!important;transition-duration:.01ms!important;scroll-behavior:auto!important}
  }
  @media (prefers-reduced-transparency:reduce){
    .modal .box,.toast{backdrop-filter:none!important;-webkit-backdrop-filter:none!important}
    .modal .box{background:#fff}
    .toast{background:var(--accent-strong)}
  }
  @supports not (backdrop-filter:blur(1px)){
    .modal .box,.toast{backdrop-filter:none!important;-webkit-backdrop-filter:none!important}
    .modal .box{background:#fff}
    .toast{background:var(--accent-strong)}
  }
  @font-face{font-family:'TigrabPLUS';src:url(data:font/woff2;base64,d09GMgABAAAAABpEAA8AAAAAP+AAABnlAAEAAAAAAAAAAAAAAAAAAAAAAAAAAAAAGnwbkUIcKAZgP1NUQVQqAIRYEQgK0jS/PQuCeAABNgIkA4VsBCAFhRgHg2Mb7TOzETZsHAAE7mYk+68PtCOs9gcjEiIiAoaKcqyH1oxN27Z1F/hfmki+eESIvPgT6+NEsLr6hJPhRevSEo/XJQZbrOIISWZ56H9/8L9n5p77xG9EUAlCkuNfvzqBjfGxfiRFOBnz8zSn7/5hVnEKISH3jyANkYMEuyClQlVZKFQsRcpWZHSFBs1dAowiojU6qEtG6xNRaJ3RbYin+ueApUQ2qzyyjqcbogHgW/tZpa+s8WQNOVUHgEecXU75HWX+5JwVKB1mDwyRzSXjKrw6usbQXf2m3r0ws/902ozkNfzZ1SqA0B3g64Esby4KQtGlclpfAfz//VKT/qd/O5avyykNXWmwcu8kwxtAmWOZDN/9q+/V7tc/aWV7zn+/5dI3e23lc+laO0XWpVWj9IqqdaV0lFbRARQYQjLBASgcJgAGQJKnaXpkrJukJdY8TAi6V9VlLWtD79PeahEjUpIiHu3Mz+fOP6gAlgKQJiJYI9ixR3A0AWGKGQhuxAg0GkFCguBDiqAQgsDSIESIRoixFGGVjQhaWoR42xF20yF060UaMIBEAItRWOiEk2JWgtPNV6TsBScWgB6XQEA3XZO0Fya/UjU43UkCgJ9Ry0pyULBBRE7M3ns3BwuMreDvsl/Lvocvb9oTGLn1266WnS8bguOVe69p14irg2WI2JCRFpaSM0TglbF1GR5ZVmvXHRFYF6tKMy7GtZGSansAc+wTgEaJuDgQA7bGttgJT8KzsCuejYXYB/thOQ7ELNawuXxPXr2RBDD8YBa69eg1ALFBwPGmsAAOnEfmy/PZuX2unfPmtJmNXZJ5+uyE/wGM/8e348m4OrpH5cgYq8e8QQ3X6dvp+lQ2ZUxzJ9f6sR6UvlJqZ9H5Lj/PzizP4oxJt/g5GiMvFkdkTPXGmL99i6BEsGXHgaOJJplipllczeZGAPMi4c2HPxk5BUYvgQQwgppbWApFYolUJlcoVWoNhhMkpfXn34YpATUg7pLuCaDjNDP0i1bLSFKT2p8dqMI1reOc/MmqvCqiynWIMNBfLPehhBP9urhb5lAVAMYa6WDsz5t/Co2qM8N7DwGBdWLFP49ZKOhIQjdl4LxZRAwD05TR5U4UlULYhicmeXJsa2tzQ73jcigAEK+WRkK61EJl1QCNx1kULmiNrEZ24I72uri2f1/MvvG3Isna0LEJQiC+OERxwRy08JaAMEJiZXZBzlIz5hCiC4GTLutZHRsthCVkiEwbrOtCdeAkYm/5rwW6qsGIyCiL+4FiTf70hPzTgYyMh3xBkWqNldZ3FQvcBc/wHHyIz1JgGZ+D52JrCGHVMu0Ch9iDDzUhSojLHK5DwPAK/6pAu+TmyUNY4ljNrYgAtLBLWWvLjvzHHARkDXzQFkAxAIeHP1foKd2rHKpd+rTwCNwkdbTYoPvJnO5i1uNN4JZAdkgscsoGN/xJxzriXtHQMt9ETlyHIwUuABqHPX3rlR7DWJOKRBzGEz+R1Z9qUpqfiHeyV7nliLnRzqEZQ3Tt3AARVycw0ArqfcU/xRisqXDxygoOg78wpgXQ028AfQ9IvZnFYv8ROqUas1fQFPDIbkwjeL7he+I3Az2P/9CPLNgOS45W4b16n1GeCTSxwDY3Liv06vwOxlC1SAOPVlcaHKnRFcBhwd9j4dtqD8vsyOILGCDg0HAvHplGI4Jn9djGoZbTn59fjQURNHx8+4S9WXS6wxPS5Gk0PIvnL7HEmRXNx9gAiGDxkPaL3wv+PdSmt95uQebJfbLvsNl+GvBU9U3/sArbWILNi8fdEOhLkKnd/34kyOdzOPNA98SnymownPTnAWyPPz4qhtLvrzA8XIBFSMq/StFPHGshVjyj0FT9elEoZSIA/QUTPx8ys0rAEuSjuRY4/fDucSlZbLRc+yFwHXAc8hfXp4XzBLtOJP/rALCdpv+AAOQJaQZ2hhBfWQnWwrbbQ3detz3lGWZyWjFIAUACBaxFSkuLjNR3ubIsIXOobPKhJu36HXfSKfc89oW/PPfWOOEfK/JqPsvPiyBJ0kawVjBDMFsgFFCCbuHE8XHsTEotVr12feo7O+dTT33lHy//Kcsx3H6NYLrAteYYS38JEA1bPhxX63oW+O9HeZLPpUd6pfk1o/8LnPq19uu1X/35pYEQDlyq2bfANwB8EYhwIqYGE+GAOAn8uT0lS5nDqrVqd0SefDlqpeOk0cuQqVmjJh9p+61RfPJge/Tgs18kl4HJ8V8e/+sLdCnUosJBVWp8otMhlhCSNQtWbNibwIkzFzNMNc107jx5EBITqSfly88cSnGCBFIJoRYslEa0SFHmWmqRxZZYbYO11tlovQbbJdhqmz0omxCIbiuAMAyIO4D1YMn+YNmWoJYDxJ8ACfXSMJURhxRxz2IVujYHIcVZcp0kAvFoQs9VBVVGgEKai+fM7NDwiXXRc4Q0Ecm1ghgSxsqMnRjCEAOuQWZensqVUg4RWIkhi8nVMY0xpDGNluW4L71t+8Z4bKJ208a6omzuCdfv831nol0MmUZa0y2L5cS0z0kbni3HnHOFK4u5kbEiPSQiEaP74WBY7hjmNdZqtfff+8b2QiiWhoaWp0zbrbGzFrumUM65EzkTE/Pznc49ay+R29XGlL0xrQQ35MKaRlpjQ+vww7AdRsyNldMvtyxjwwVeuXBC5xtyr/+v8P99MRk9rA58jc0PQhAjSo2gQIBHRNGcl9Nd4qLKaeino1kH/eexIoX/CUEvHy2qhzkafB/zNFEMDFpkHwWKYmdy+6qr5Ch12szcPPMMo8psJF/a0CeNAauknLKQq2G5zyJrKGUpyOhV1XQnqoWbW9ixjUhWrv7VSpmbu559i1D0LtuJc0zjw8wVfQE6IaqPegGSPtrIBKHQ86HHnioUKYXsNUPJ7UTkYVU4QwKdZ4SnzCAqDAN94JMen/WA+v9ERrt+sOMjkfd3VJXIzOl1A/O7iMxN1ido4iagr11YlBK8DeEz8irQm1qwhUaGmGF9wEtkwXUBbGNLSDh1f2LEEBQ9d9ZdR29JkP/oTVJNnxRCGad8ySBdEiUFqyTdYFlF8sq9Gv7fH6b+9Ngddn6OU/bIFqH+GSkE0KUkoynZCmtuKZMv71YZQx6pO4RgioKYHrJQoNtxdYVfkFI3EQv8s2RShKnKxKcKrpsEzRW20B4Nda/gkh+0F2/yQolLIYfjey25NU0OCyqMTOPvR6/m43kqA9Ej9HBimEE8IZ+INNxIyTTs5mpMSGBgxos5Ke7K2YyTWalXgW4V8oUwgjELlwG2VW/YMScuYOxVXPB++BLmX61WQ4SFKzY3GuDVv2qOHzOCt+1TDXHSgAMykv9ugfS8VyYY7iiivLrII4q6giqNW9WQkFl5nwZ9agx05Z5y/zH52szENfnWHjXxuzLuDUn+aPOxiCR/3Tj186EhscermAsNu76YdHRHq2F4uz6VywKU1WQytUD8mi9r2yz+LM0LlWHyTxJF6xX7/N6pB2196C/oW1azl17LVxRS1e3eE5NRg1nqzoJFLdl1aI7I5zfNcDv1iHJrNlBVHp0lJRqNosWQbOF7fqCLSj/Xt+8YPYs/f3Dke4e3UHPo+GRGT11u7FByAvYZMVKx2hHZN1l14DXF+eSHwww2bL81AhbIk0Zt8r1LfxBBOUSXKfM/S5q4UTFDz6x9Cuxj2CjaZ9CQzfsU1hvkRHja8SS6it0SYQxrxdyYtT1NlmcUSwbHjeAghS80E2gW5iBFceEKx1tUV0Q82I2idFE/LW3ExRbz9FsKFhC7giOIW0sKz3nBPVu4rv1V7x8MKRf5lln/1dqtySV6xil49f6EXkqUgKfCnz70kYeWFrxzlHPeuqV4zdsDsOSHVqszOF10A3YA8fTd13Aln7QM59fQ9hWVS1r96ne67ZVpcVP1cUeXGfJ9nS3sCDvYSjZyfHTCzjr4MLm6a2p+1SrR2t7Ka9Kbo5lYtVesWbIyuGpx+D6bC85KF2yyty/cUGx94m4PPx4bLN4Kd+ZMXuitK67ZlznmWL92y733PDtB/8gjTw9qlqZYlqL76D2K2dLFf/T+YeQzek+TQrIRgqeBAZbG7ZI42mTNNRQ3cNamI+OGTOj6EGT2xEmHFDgy6v+lM8qfbqHDPjZGiXwkOlMnQvmxFBLrkQxlkjKk/7jLTCSE6zRLUSzdb8DWoSZXF5cJO99BF1cTqM1hjQiO4GyHsSkz0YRkaMlYWW6yMudhVqaLlHuK4dfKhhYHJK3abEytM/k74Q4Bldnofs7dONsWPM28GUpTyK4xLn22VlVMgr71N7lX/eVW6WeteqX9KsMxVLmD6lMjy5og0Fzx2ueVTyWb85JkLJQvbpqaR8eKf17b+vwFXM3Vw/vxqyEcH5ubR8IVyTzqp4r42zSXEHiPpxs0+Cz2euEfy0NdLRp4IjqAPnP7Dn481WqlqTQHn/LeB2/7PrPv3dQTV7ggJWbpECPzkbyhRDZkUMeDJg020aR2ZPBAVnobFYMMhK4QdT0gEKd2tALCBCazyT2MqylZo4r//v1wGervtQW4vhJt2A+8wPJeRfNF6+S1zImKZLp9Az/0/wB+4GutdkHfiruj/JLGi7ZR+VXc+5+dhQXgGHOx6xfxz+KemEsOIIfy560vTObdpcMFiqViqS/OzkVydIo7h8diqcFBg2STdA2Sw0V6LDwqIlGWsxkn80kZqgs4yPFojisavinlIE/IBQYQd9Y/eUkJFTuGJQZPUoRcL+qMjgE5nKfGdFuObow6yw3exzPMQgstvzXtf5ZD56wu0YgJwJalbeb1YbBWs1DC/mYz/oJ/nJXy+oL74iTovwd+g6lf6o9Va1iqN9KJXsKKsXeSWAc9UONJRtlBrj/Xx98PCojkIg1JwHM8eEIkHwlDD4AfpVfP4YpwLCvG84hiv/IN15+W+Hw5+krDktCy4RlcQBKpvE4okrg03om8/Ecp9vxrpMjh+61zHQUSQ+gPaw7bTWndjoye1ouYpWLehaXw3/SPs+fLtDSAjU8fugmcdf4AknOoz+v/o2XyO9sy8gP86P9+nvecZDB5KBUwSKzUcEHmRs5kZ3KToj0NkiHvsgYveQUSoeYVfHJYBioIp3WjuFN4Nye2gxLMoSrSjW3m1uYUkDK09nAQLUJWLbhBcAlrxa1c3xfcF8LE40cGLnq0weAsOarmBik7F1gJoRHNT03PTM1hEWAN30UcyQkrCONKI9LCMT6N2NOyp2YP+IH3ndf8AMpK+0r6ysbEP2MT+Lj05Kseckd8CYdmT3C9dLb0cnl4co7AQFmyewoXU5bknszBNfyKiqQ6MKV5jjvx89863EEViVdxx9FlsBHJSGFHO2hxcLzwK7w5eeYru3IzqGAq1o3iZiRHJQC1LsOF3A7qpFixDjdgJkgUpNXIuFf3Zbw3Ej1J2Cn1CV9DClEOEpGHCFfBByXdMY9HY7HJgVYhl5nlReREqS44D8eHDl2pOGSI4+OObwmHRwNwLa2sgvPVaxVZT9Z5lZPF6EdoSDPFiikWV7kj2Slpn0xbXOcurtZBYM0mJqtjM5YGBNvw6BRKkBxuQQgSkhf5G3g0lo5IOrpqYuO+rKZJHHZ4U5un0O/rVaoc8kAcnSaLrCRcwUYd6OGk4LKopW+bnBShbCQim+gfdbi8TKY78S5j8cnqEOi06oJGI2dVSy6ugBQCAxzHgTIH7Lg04UJWAsoTwHO84UQYlkdFC5poOfBP8qzLc/7biHQ4qK6DNWdtuI6wERw5RwPaiWRfhPk4dhT/SopQNSkkP+e/zUMF3Ymtnwmp4S4mtxsst7sKuvWLpGQ0v5jeO0b/guSoBvwvuO/+ZMbn3jM7JGhScMiU0OBJQaFTYNABkldEa5NE3vmJVJoxLYk6ziVZNE+btGL+exAGc+qWcGlUWg5/VHqkRH6kekLFX2c0n4zTsrgevzqjtK7Wp26DL1TitCqwgtIR9d8lI0HwBEZCiqUjwSVfg12eoGNHcQjPIBlqL35NEAhcCiIkzPAhb3gWfcKBu+f766gi/Yf6TFpHVVPBKq1NM2YMjK4MBnlrv8SraYSDN2bkpecXKjcxYL4pcY8Hc6NTUR9XczfNoP4K+BoelF8Cv3oPF46DB+4qBz7n4IDnQg2dahsOYf5GFk8PyiGw5Q8IN7CSDquAOLRwK/A4C2miTnil2nEkhFycJzwh4bzhfBic586DGsEF7gI40j/qKMVGfqMvHDAA636gn3IjpAhJU/gU380OkYgc4Z6CRzwkJDvtFOVYN4aTU42pw8Zh6TA3nPDm3z3SPY3NuUHIFogvkrCUJ0urOQbJUa6x0IsVizVeJq9aO5aXFCVwCYUSLeFekVbZzaUWi385aNjlVRg/xblM5nq3O202BHU5pOzMXYCB27hi5TxvbY9HdbS/0fUXkW9yEapUcu40yjn4eA3kHeYP63l9Pp+fBzzuU7EC7LO7cjp9jsxLWJBwxD4cPKfL/siC+PnxYPMP+J94+T/+f8wjYOSMoF4EnCPncAN4Rx56oHXU4IPNbf9lQJd90pze+n9z9QfjwPuR57mzIurbVAsvSuOmcZ8hYJP0YtBDWXmAubQ8kEjCA954AfYewCuC6WyTIdRh3H87/O0RoM6Z/JqBWTCLCiITS4Kw6K+9ht3/FuMwjk7Du56uD6en9+bgzMdYjR9l4oiw6SpeGPDmw8Da68dpAuvC9m1GInInacQ6JFx/8FEdPju1N/0BtZOm2P+pncKzObqVvBwJyY1IhhKzL27lGvdHmQqXhPwvajKE2smKV3b9YCF1PYzk0AJ/fjVJD1PXSo/h+Ze5Pxf9uS3j6amnW6luJN8Ji04tgqHYdgYvqM/cFXg0cCi2L2WfvosUIS0pJHdBjhaJQBlPtguCrBrGfm+7NbBZMOd88ZCGxQeSIulxlGeLG9jxutbuT1cfmv6I25CbPwi5WyeizpVZBQFwcADxaxAHAxc8pjqwThy9Z6Vyprfvmp2xEPOUf5tJ2gar74flJywHqz0RwAK90ajoSt2n7lb3qPuVAbDzZkdB5I7YmFMcQ0LdrfTgKTfvtUfdp+5WeribEbiECzQX1gp1n7pb3aMMTPZBUPuofdQ+XCFwMQ+ARh3oqPvU3eoedb8ykGRZjrylRDxsHVD3qbuVHhaj/rDem86V+yp34x6+Sjtetn6Nxg397krdp+5W9ygDPB6hcUOPg7pP3a308N0qjUsBRLrt6YAnx3o0tMzQextc0edtrP92Xw64Gf/1HP3/TAqOXnNpzrDO+XfJgkN/WusBsNOzoAa1mLwjlAvFqsKUkZWfCextZYXMEvL9OCKUC6kqgdzSPrdb9QMQC320z0RjhxX6DbCxKRCUE88w7qqZvKNcKFIF91CmvN8m9nZrUYB8qDSKspizUOb2X0ze2zIrI20UzCmNolScl9dwBT6N9sgKMZPKHu6/XTmP/w2stwEMyEe+FZflYaDIizl2YjGUiYctPSjKlJPYImnffB9WdIb4PBiXkdTxn7U8LPpOt19oTpSX0sT8y5M6akIaIrsWs+vr3OW8+dvg0OwX6dX/Z+aCF3f38qc+usc/OwYIIIVvatJ/Fesc/JtHkj8D3ilHf8DHO60oGY/qmcORfAbMEECAlinpcRkT/e/vKYAgPql18b/JFUk90lQ7wRQrqBiBsK5w6nyH7jsVygVXUHnE0yK38n4AZ0q9KQewqNlUZQ9L6gUWe5vBmMDYTFnTHKRYKkRBL5zPTZbt+o1oqvKrlQ+/ovrtnaUkz5MU0alytazC5CD5Ha0yLY+THzaOUWYXr6zG+JbCLnCFERg+lVf+6qjUYyKGokYweQpCGCFYaaqgyHKMmJwO8bfpJS0NVZyhzEEYUFNNmQREfotf9pCAN4SpcM3KuYgKpSq1fMbqnKugylJkXIkKpvAjxu8e/vXGYf8Mdd7n1EbkP20r92wyKZIlJsA2NZsgbcEqbcAyRBRBCQwP08KDPCZhYjJ5WkJQXsYUw39zXOLrg4wfCH2X7ygP9lxQBAE4qdqJKDN41GTC/BKOyyaoCyElCtv8UGZ95v8+PWUZpabXVdKSYaqTsjQCY5CvRxjQS0Hz0APQ20DXQEeDODNp8TGV1EMe8Ua8X0yMEhPif2s8ZIcA1lnBUjCLanB6iQCWKkMiJlsAv4fDeQnB089LECfPlpDU6gst4pdYmkm/xIqnuCVOFPyWuHDhtniCiRwcAgIHwSzDzneNBDtss12KKB9IkUQrnM5u8ZbcZJwdU6mzVyKYYh+1OS+RbAsldtjnRTI/EDvsRkvnxDZzlFPPFaO+PV8dYrWEEZLJNCgg40f6KvQPVg6y2BKLRd1jPFguttkfp9ZKkr4xQTCCzj4HHGWDGGHo9QIJrKwgYQIUtjTwd0qwRV5o7Ee5nc6eRgGaM548kNvsiBX7xTlvC509BLkTCXYD0xptJVCwtZhu1tOLD4H31ZnASpbMnpcqQfzA5soQM7zFtPYQoC4uNLubkB9kuc6ulvl21gG7u+GaOD226GUkRomH0RJcd9OtFm49b7vjrnttywhvl99WMmaf2ua+Pv3kFJQYAQI98NB2j6ioBQn2mxCRdthlt5322qNelLl0os2zT5Jkia3kdhfjsRSp3re/ldrpLLXMB5Y7IF2GNJkG2tFd2mr51ljrQwd9JMs6622w0e+GbGqzR9vI8Rlt9+QEzu33/iW6WGgi1CiXIysThbHnYLP3hGK5OOqYcMedcNIgS3bIQAQJOawd5uQvfztFwIM7LRsitvJkiw0LwpKwIqwJG8KWsANOBIMnvvDUM18u2H/rDqlUI7WIuj1Jd/FcuTTQ9s9VT074X599W+1V+1MCGs5lh3fV2KbcsDt+mpEFAAAAAA==) format('woff2');font-weight:800;font-style:normal;font-display:swap}
  .plusmark{font-family:'TigrabPLUS','Avenir Next Condensed','Futura','SF Pro Display',sans-serif;font-weight:800;letter-spacing:.04em;font-size:.9em;margin:0 .05em;display:inline-block;transform:translateY(-.02em)}
  @font-face{font-family:'TigrabCN';src:url(data:font/woff2;base64,d09GMgABAAAAAAL0AA8AAAAABUwAAAKhAAQAxAAAAAAAAAAAAAAAAAAAAAAAAAAAGyAcKgZgADQREAqCBIIDATYCJAMICwYABCAFgwQHIBckGAYbQAQgjsN0OysPJEmYRyr/+by3c/PylbRO4dRApsRqCC3B1awArIXw8O18vwuDICyj4iQf0JTm1Pn8vlv8ade2A3iehxzRdViU4GiHUIJDedpyLw7DMosCs9ymPbEnmOBS6tipIIDAkTNaWQUV0OMBUFUAAEAAgRcfnEVm8raODcDWCGzz8ZWbgIY+LeVqAORTGT0ICyfA6HHk7Npcktv25gPYjLqWsniJ7AEQANzkVICMATgAA0gYAkh4MoDHI2j7VJUEdjSDAOCMngkzOsECUwDAAQC+UI8pIOfprYassfvjU1mx/co9QVj6gJhU9fBhtXj/fmXF0biKzbNt2yorMPv4HUGoEpdtIrrjUVVNAokkQiQ4FP2wwvhBVeOyY1R92fYTDm1zmGMzZ5e1wM3eckCMCPlcOGCrm0imdCnxblFmSmlpWHFffvSOS751bZ51W46WhoQt/N4gtSRo3nUapVc7/QgcbI/ItJ4fa/PUevPeccsVXY4nqmdXL5i9oGh20cJP4veVhYX6xkrvggbFZ58r0npOp81kiV3GamZqMJDunInDxGJHAAAIwLtx9cue2GbThG96xj4BwKuy1yIAvBbMZv91+P9BZ8xLIDocACDgm9ABumPQasQMCF7ApRqAXQQhABcO8AMABDadOgxlA4D9wJOIkf3E0TtNTIDLxLP2jjTs/T6iZR0S0g0aMm2EoluPMbIj1w8TkgXWteFkaTopZlEM6CaroWg1qJ9CVmhQG0WfTrJyg7qMmdRqpIn0vUECFBjTIYgsVZ8+srL1yWhjrdOoTiMmdJq/W0hRrtWAUWkG9ekQIUiIEOHi5ShSK1d85IGnLyg5qVqzNEoxaIA8dMqghkGouh1hOFXQ/9+IfUrx/+Mq+PuZEcntDJwB) format('woff2');font-weight:700;font-style:normal;font-display:swap;unicode-range:U+62A2}
  @font-face{font-family:'TigrabCN';src:url(data:font/woff2;base64,d09GMgABAAAAAANoAA8AAAAABcwAAAMUAAQAxAAAAAAAAAAAAAAAAAAAAAAAAAAAGyAcKgZgADwREAqCeIJYATYCJAMKCwgABCAFgwQHIBckGAgboQQgLgacMo91pNtrlKNmuxLmdpudWXwZ4Y2H/9/f/8+1z77aD/52BpSIxpC+kxDZlBiaUwBHl4b2994bxC9oFBo62NSgKKAtQTwQ9+rL2sC5UCwXCvBYQ2iXYIu2BOVexf93g4NgGSyU8cEHbRznk0aS9egmHz22gI8pkXQNkEkPlC6kozwaE7OFWWiRcbpNKXoiaZA65tGtAsUIXqDlK/3DgYkM/0NAoJgER49Cszqyv7wQuBDBeI4v0WGomS5EtwHWPWmxByMyEoSm91jdjfGBxuwZ6TlTHf1fZGXuj2GAgLQs/ccY+kio0E9foJ+BKYC6LCSR7H/IyL6WmfXegVBp6tTNmJSVIDZKHQ2cANwHJbM91Je0D66157wXePlb2dzvcbog2jyNDun2iJCHL0keLA4F5ooOndERJdpi0yPFgizw5GQceY7uSNWxZeuEq6VjE3Ml2pGiLQeiIup8pC+q667Ff5+WcA9zm5qEKLPbtQILHalEUWodm6LYHim+31/nkmmp2/lOY3fmabzfTp26Tz/f5HkVbCmDp4L9Wptqez7qq77mxJqtGkzwp770KnXau8fznXqXyuNTUxrViADvYvOrL3MTnZXDVjMvzm0CxP898JTDseWJG9exq6EbmPP7dRbXvs+tSPXsHF67C1siaB/tQx/uzyq3AXatnqYGXNfyG+SuwNXM2+Mttsy3Fv8349JxcXRM8rzwx6rVfwFAIHv181OEO+v5X5uoPsPr4aM5vMl2n/7D4GOqI/eDNCQQ5P5/H2ls/MOQdQgAQErbgOqzKiwIVQxHABAw1bCDvsgt3GVjaHcXk6YnWJlhHrNBXrBmmP89dYMi/ZSKFKtRKkeWbOVgxq7CQLPJ51kmGIUMOXLlKJQFJlqOFEUK5IAJUCRVjnwZYMIUyVSuSorSJCi7KEj8lUtHASOnQ74T2j5UlmjLUCZDqUoZ5O8GyBEmRaEyCkXypWOhoKFhEtIJFMOH0BzyLBYYzIxs01QmR5FCMNE6QqE+qP5/VZePbtCXwPF5kYND8c+fqUeZHwXnAQA=) format('woff2');font-weight:700;font-style:normal;font-display:swap;unicode-range:U+9986,U+5EA7}
  @font-face{font-family:'TigrabCN';src:url(data:font/woff2;base64,d09GMgABAAAAAAJ8AA8AAAAABMgAAAIpAAQAxAAAAAAAAAAAAAAAAAAAAAAAAAAAGyAcKgZgADQREAqBAIEQATYCJAMICwYABCAFgwQHIBckGAYbzQMAnge2rWK9YYuhpOT0w5ARD/zPvd6XpPR/B8TstqpuDgBcz/RYowS0xLnYJmKJyBE/FPBGo4luHhGxNsIidNQbX4afLHcchUHAxxThrySL6LUtpKc8oLa2FodpKAFC7kRP83Q0aGwVkFFTbWHg4JETMRJIU0BARmNNRR4Zu3LextV45xgk4Wt0IOVHByMhRtSyMJsaahGTjxs6etqwUHf0YlwQb0+LA0nFUB0BogFRirpiRIhRUSygokRdJBKB0YvTtPr620cFEMTylVZWXpoqAyKQIEILdAEkgKhJsiO790ndJ08ymcnZQ1frHD1bozDKxIWhVMiEbMjK3mk+5emkieMnZmTbrbtQVKvc42m5wyb29kj1fcVNn/dreOUuG4s2VqvaiRcHXhwuOvz14jHLNs1YOW7i8s91e3CiBAhI3G1d0veTZXp+y8fjj/By/KssvMqU3fuX/+/zSiUVBXkiEEgq/n9P3oS/pDpdSgAARNFUSPxRFwFRqKE5CAAAyDMdLiQFOEePoNA5RPLdQqylEiQqe4sc1f1eyVU5VDTAaHJb1EqVDbhM215b34pnO6irv1ytURuUwFS12KhXA6OMErVODkwwKmxOsWWqBsyKWhppkxHV1U+nA8b/p3XSyq1yi0PufneU2lNssDKNOhlda2211UEPQ/n+LEYEIfONBvr8qa1qowFcLbkUceJMj2mPh7LC1/+F+Ed0/7+WSj4iAICwT9tx) format('woff2');font-weight:700;font-style:normal;font-display:swap;unicode-range:U+4E66}
  @font-face{font-family:'TigrabCN';src:url(data:font/woff2;base64,d09GMgABAAAAAALQAA8AAAAABQgAAAJ9AAQAxAAAAAAAAAAAAAAAAAAAAAAAAAAAGyAcKgZgADQREAqBQIFBATYCJAMICwYABCAFgwQHIBckGAYb/gMgvgTYZIiOWn92QrHDoYNcQ4zFjuy7sVeM/eannK6DL3i+9vudu2+/KaKWzLRRSZ7JRKIniEwnFM8m2WxgXb6AiQnwKT14VNpc8uKHOIa0PKeVsrQGoJJJzcMv7/3uSkGsk40iZLaMhn34lwN2ek3zM6UpBUD88/+eM81VEHqDR5KV/3WLH212Ar/xkCO6DototUMowU9pk7bcLIdpZlFAltvUJ/YICVtJHbsUAexEiiY1dbunGgsa4B8ACGAnWSplkbnmJgVKEzGCYy0vwohVrXnR0HyVyRgTkUSulWfRsCNb2ti+v+fyf7HqQIkBAqCq1T/EMgAFGEAgAwECaWKBRiPQlw0jLwRAN7DixsvSMJgBUABoohADBQT22uqMNQEWn9kmbqYHk1u7Lj4IeAO+gdN38L4ByC0QKpz2fUCP6b0+/CjQC3Rqzi7wpfDVmm7Kb84GFzKeT16Qj/HgQIG7Nuv9+/ZPOUhXyux6PJjGd8Pu/RzIcuwx6VrsO4r0z0744ejExs9uzdMbE11XsT+pr25xcfCRaN0u3AFAAM3RsXMxX3GXvMZ4BC7PXzvgql9W/0ndpAMRLCgABHTgHyzdBqexgKAXKDWAxngULaAkgnQAAkwWhugRbQM2eVJwskmFlQMaZDqkJtgtTYT7sjETHAGq0RgqDqqjS5Cxl2G+3CKL9xaIVaUFhUFROjIGoGpoJFRGK1oditCS0Y3WJpDVcEVUnx2RqYWgaUSsSgRCRtf6jC/stfBaOJKW+butUCdqKLxlNELTlGy5chUo1mAfYssMyuEzbKhMBq5Z46FolMzQOYM6PYr9z+jiRV4ePYY4pz5+ZiLt/mcR) format('woff2');font-weight:700;font-style:normal;font-display:swap;unicode-range:U+56FE}
  .brandcn{font-family:'TigrabCN','PingFang SC','HarmonyOS Sans SC','MiSans','Noto Sans SC',sans-serif;font-size:1.02em;letter-spacing:.02em;display:inline-block;line-height:1.15}
  #tmSeatmap{background:var(--accent-soft);color:var(--accent-strong);border:1px solid rgba(59,128,67,.22);border-radius:8px;min-height:38px;font-weight:600;box-shadow:none}
  #tmSeatmap:hover{background:var(--accent);color:#fff;border-color:var(--accent);transform:none;box-shadow:none}
  .logfab{position:fixed;right:14px;top:52%;height:42px;padding:0 16px;border-radius:999px;
    background:var(--accent);color:#fff;display:flex;align-items:center;justify-content:center;
    font-size:13.5px;font-weight:600;white-space:nowrap;line-height:1;
    box-shadow:0 1px 1px rgba(0,0,0,.04),0 6px 18px rgba(37,84,45,.22);z-index:15;
    cursor:grab;touch-action:none;-webkit-user-select:none;user-select:none;
    transition:background .16s,box-shadow .16s,transform .16s}
  .logfab:hover{background:var(--accent-strong);box-shadow:0 8px 22px rgba(37,84,45,.28)}
  .logfab.dragging{transition:none;cursor:grabbing;transform:scale(.97)}
  .logfab .logdot{width:8px;height:8px;border-radius:50%;flex:0 0 auto;margin-right:7px;
    background:rgba(255,255,255,.34);transition:background .2s ease,opacity .2s ease}
  .logfab .logdot.run{background:#a9f59f;animation:logdotpulse 1.6s ease-in-out infinite}
  .logfab .logdot.suc{background:#ffffff}
  .logfab .logdot.err{background:#ff6b60}
  .logfab .logdot.wait{background:#ffc24b}
  @keyframes logdotpulse{0%,100%{opacity:1;transform:scale(1)}50%{opacity:.4;transform:scale(.78)}}
  @media (max-width:560px){.logfab{height:36px;padding:0 12px;font-size:12.5px}}
  </style>
</head>
<body>
<div class="wrap">
  <header>
    <img class="logo" src="/appicon.png?v=__APP_VER__" alt="图书馆抢座" onerror="this.replaceWith(Object.assign(document.createElement('div'),{className:'logo',textContent:'座'}))">
    <div>
      <h1><span class="brandcn">图书馆抢座</span><span class="plusmark">NEXT</span> <span class="ver">__APP_VER__</span></h1>
      <div class="sub">空座监控 / 自动抢座 / 定时明日预约 · 退选座位</div>
    </div>
    <div class="spacer"></div>
    <span class="pill" id="loginPill"><span class="dot"></span><span id="loginTxt">未登录</span></span>
    <button class="ghost" id="btnLogin">登录 / 更新</button>
    <button class="ghost danger" id="btnExit" title="结束本程序(服务端进程)">退出程序</button>
  </header>

  <div class="grid">
    <div class="card">
      <h2>场馆与空座 <span class="spacer"></span></h2>
      <div class="row" style="justify-content:space-between">
        <span class="badge" id="libsHint">点击场馆进行勾选（可多选）</span>
        <button class="ghost" id="btnReload">刷新</button>
      </div>
      <div class="libs" id="libs" style="margin-top:12px"></div>

      <label class="f">选座条件</label>
      <select id="grabCond">
        <option value="1">指定场馆（出现空座即选，目标座位可选）</option>
        <option value="2">指定排（抢该排任意空座，或目标座）</option>
        <option value="3">指定座位（用下方目标座位，可含相邻 4 座）</option>
        <option value="4">更好座位（权重最高；目标座位出现即优先）</option>
      </select>
      <div id="grabRowBox" style="display:none">
        <label class="f">排号（区+排，如 C5 / A3）</label>
        <input type="text" id="grabRow" placeholder="如 C5">
      </div>
      <div id="grabNBBox" style="display:none">
        <label class="f" style="display:flex;gap:8px;align-items:center;cursor:pointer">
          <input type="checkbox" id="grabNB" style="width:auto"> 同时尝试其相邻 4 座
        </label>
      </div>

      <label class="f" id="grabWantLabel">目标座位（可选，name 或 key；回车或点「添加」加入气泡）</label>
      <div class="row" style="gap:8px">
        <input type="text" id="wantInput" placeholder="如 A101 或 3,4" style="flex:1">
        <button class="ghost" id="wantAdd" style="padding:0 14px;min-height:38px;font-size:13px">添加</button>
      </div>
      <div id="wantChips" class="row" style="gap:6px;margin-top:8px"></div>
      <label class="f" style="margin-top:12px">黑名单座位（可多个；抢座 / 换座时不考虑这些座位）</label>
      <div class="row" style="gap:8px">
        <input type="text" id="banInput" placeholder="如 A604；也可在座位图中点选" style="flex:1">
        <button class="ghost" id="banAdd" style="padding:0 14px;min-height:38px;font-size:13px">添加</button>
      </div>
      <div id="banChips" class="row" style="gap:6px;margin-top:8px"></div>
      <div class="row" style="margin-top:12px;align-items:flex-end;gap:12px">
        <div style="flex:0 0 150px">
          <label class="f" style="margin-top:0">轮询间隔</label>
          <input type="number" id="interval" value="1" min="0.5" max="10" step="0.1">
        </div>
        <span class="hint" style="flex:1;margin-bottom:8px">默认 1s（实际 ±30% 随机波动）；越短越灵敏，但请求越频繁。</span>
      </div>
      <div class="row" style="margin-top:10px;align-items:flex-end;gap:10px">
        <div style="flex:0 0 118px">
          <label class="f" style="margin-top:0">冷却每 N 轮</label>
          <input type="number" id="cdEvery" value="20" min="0" max="500" step="1">
        </div>
        <div style="flex:0 0 106px">
          <label class="f" style="margin-top:0">冷却最短(秒)</label>
          <input type="number" id="cdMin" value="6" min="0" max="300" step="1">
        </div>
        <div style="flex:0 0 106px">
          <label class="f" style="margin-top:0">冷却最长(秒)</label>
          <input type="number" id="cdMax" value="10" min="0" max="300" step="1">
        </div>
        <span class="hint" style="flex:1;margin-bottom:8px">每 N 轮插入一次随机冷却，打散机器节奏；填 0 关闭。<br>界面识别模式下自动放宽：轮次 ×2、单次时长 ×½（如 20 轮 6~10 秒 → 40 轮 3~5 秒）。</span>
      </div>
      <div class="row" style="margin-top:14px">
        <button class="ghost" id="btnWatch" title="只提醒，不选座、不提交，扫描不会停">开始监控（仅通知）</button>
        <button class="green" id="btnStart">开始监控抢座</button>
        <button class="red" id="btnStop">停止</button>
        <span class="badge" id="taskBadge">空闲</span>
      </div>
      <div class="hint">勾选多个场馆会同时监控，谁先出现符合条件的空座就先抢谁。「仅通知」只弹窗提醒，不做任何点击。</div>
      <div class="hint" id="grabUiHint" style="display:none">
        界面识别：只勾选<b>已标定</b>的场馆即可，目标座位 / 排号 / 权重 / 黑名单与接口模式完全一样；
        微信里打开其中一个场馆的座位图，程序会自动认出是哪个（勾选多个时也只识别当前打开的那个）。
      </div>
    </div>

    <div class="card">
      <h2>定时抢明天座位</h2>
      <label class="f">选座条件</label>
      <select id="tmCond">
        <option value="1">指定场馆（抓取全馆空座；目标优先，未填则随机）</option>
        <option value="3">指定座位（可含相邻，等同下方改抢勾选）</option>
        <option value="4">更好座位（权重最高；目标座位出现即优先）</option>
      </select>
      <label class="f">场馆</label>
      <select id="tmLib"></select>
      <button id="tmSeatmap" style="width:100%;margin-top:8px">查看座位图（点选目标 / 常用 / 黑名单座位）</button>
      <label class="f">常用座位 <span class="hint" style="font-weight:400;margin-left:4px">写入官方系统，最多 2 个；明天排队成功后先用它抢座</span></label>
      <div class="row" style="gap:8px;margin-top:8px">
        <select id="ofSlot" style="width:96px"><option value="0">槽位①</option><option value="1">槽位②</option></select>
        <input type="text" id="ofSeatInput" placeholder="如 A506 或 25,6" style="flex:1">
        <button class="ghost" id="ofSave" style="padding:0 14px;min-height:38px;font-size:13px">写入</button>
      </div>
      <div id="ofSlots" class="row" style="gap:6px;margin-top:8px"></div>
      <div class="hint" id="ofHint" style="margin-top:6px">读取中…</div>
      <label class="f" id="tmSeatLabel" style="margin-top:12px">目标座位（name 或 key；回车或点「添加」加入气泡）</label>
      <div class="row" style="gap:8px">
        <input type="text" id="tmSeatInput" placeholder="如 A101 或 3,4" style="flex:1">
        <button class="ghost" id="tmSeatAdd" style="padding:0 14px;min-height:38px;font-size:13px">添加</button>
      </div>
      <div id="tmSeatChips" class="row" style="gap:6px;margin-top:8px"></div>
      <label class="f" style="margin-top:12px">黑名单座位（明日预约时不考虑这些座位）</label>
      <div class="row" style="gap:8px">
        <input type="text" id="tmBanInput" placeholder="如 A604；也可在座位图中点选" style="flex:1">
        <button class="ghost" id="tmBanAdd" style="padding:0 14px;min-height:38px;font-size:13px">添加</button>
      </div>
      <div id="tmBanChips" class="row" style="gap:6px;margin-top:8px"></div>
      <label class="f">触发时间</label>
      <input type="time" id="tmAt" value="20:10" step="1">
      <label class="f" style="display:flex;align-items:center;gap:8px;margin-top:12px;font-weight:500">
        <input type="checkbox" id="tmFallback" checked style="width:auto">
        首选座位被抢时，自动改抢同场馆其他座位
      </label>
      <div class="row" style="margin-top:14px">
        <button class="green" id="btnTomorrow">开始明日预约</button>
        <button class="red" id="btnTomorrowStop" disabled>停止</button>
        <button class="ghost" id="btnTomorrowNow">立即执行(测试)</button>
        <span class="badge" id="tmBadge">空闲</span>
      </div>
      <div class="hint">点击开始后：未到 20:10 将等待到点自动执行；已过 20:10 则立即执行（抢明天的座位）。排队成功后先用官方常用座位直抢，抢不到再按选座条件进馆（只认目标座位）。已有明日预约时无法直接更换，请先退选再重新预约。</div>
    </div>

    <div class="card" style="grid-column:1 / -1">
      <h2>已选座位
        <span class="spacer"></span>
        <span class="hint" style="margin-right:6px">刷新间隔（随机 ±30%）</span>
        <select id="mySeatInterval" style="width:104px;height:42px;padding:0 8px">
          <option value="10">10 秒</option>
          <option value="20">20 秒</option>
          <option value="30">30 秒</option>
          <option value="60" selected>60 秒</option>
          <option value="120">120 秒</option>
          <option value="180">180 秒</option>
          <option value="300">300 秒</option>
        </select>
        <button class="ghost" id="btnMySeat" style="margin-left:8px">刷新</button>
      </h2>
      <div id="myseat" style="margin-top:6px"><div class="hint">载入中…</div></div>
    </div>

    <div class="card">
      <h2>自动换座
        <span class="spacer"></span>
        <span class="badge" id="swapBadge">空闲</span>
      </h2>
      <label class="f" style="margin-top:0">换座模式</label>
      <div class="row swapModeRow" style="gap:16px">
        <label style="display:flex;gap:6px;align-items:center;font-size:13px;cursor:pointer">
          <input type="radio" name="swapMode" value="1" checked style="width:auto"> 已预约未签到 · 退座抢新座
        </label>
        <label style="display:flex;gap:6px;align-items:center;font-size:13px;cursor:pointer">
          <input type="radio" name="swapMode" value="2" style="width:auto"> 已签到使用中 · 退座抢新座
        </label>
      </div>
      <label class="f">换座条件</label>
      <select id="swapCond">
        <option value="4">换到更好座位（权重更高的空座；可填目标座）</option>
        <option value="1">换到指定场馆（有空座就换）</option>
        <option value="3">换到指定座位（可含相邻 4 座）</option>
      </select>
      <div id="swapLibsBox" style="display:none">
        <label class="f" id="swapLibsLabel">目标场馆（可多选）</label>
        <div id="swapLibs" class="libs" style="max-height:170px"></div>
      </div>
      <div id="swapWantBox" style="display:none">
        <label class="f">目标座位（可选，可多个；视同该馆权重最高，空出即优先换）</label>
        <div class="row" style="gap:8px">
          <input type="text" id="swapWantInput" placeholder="如 A604 或 12,34" style="flex:1">
          <button class="ghost" id="swapWantAdd" style="padding:0 14px;min-height:38px;font-size:13px">添加</button>
        </div>
        <div id="swapWantChips" class="row" style="gap:6px;margin-top:8px"></div>
      </div>
      <div id="swapSeatBox" style="display:none">
        <label class="f">指定座位（name 或 x,y）</label>
        <input type="text" id="swapSeat" placeholder="如 A504 或 25,5">
        <label class="f" style="display:flex;gap:8px;align-items:center;cursor:pointer">
          <input type="checkbox" id="swapNB" checked style="width:auto"> 同时尝试其相邻 4 座
        </label>
      </div>
      <label class="f" style="margin-top:12px">黑名单座位（换座时不考虑这些座位）</label>
      <div class="row" style="gap:8px">
        <input type="text" id="swapBanInput" placeholder="如 A604；也可在座位图中点选" style="flex:1">
        <button class="ghost" id="swapBanAdd" style="padding:0 14px;min-height:38px;font-size:13px">添加</button>
      </div>
      <div id="swapBanChips" class="row" style="gap:6px;margin-top:8px"></div>
      <div class="row" style="margin-top:12px;align-items:flex-end;gap:12px">
        <div style="flex:0 0 150px">
          <label class="f" style="margin-top:0">轮询间隔（秒/轮，随机 ±30%）</label>
          <input type="number" id="swapInterval" value="2" min="0.5" max="30" step="0.1">
        </div>
        <span class="hint" style="flex:1;margin-bottom:8px">默认 2s（实际 ±30% 随机波动）；越短越灵敏，但请求越频繁。</span>
      </div>
      <div class="row" style="margin-top:10px;align-items:flex-end;gap:10px">
        <div style="flex:0 0 118px">
          <label class="f" style="margin-top:0">冷却每 N 轮</label>
          <input type="number" id="swapCdEvery" value="20" min="0" max="500" step="1">
        </div>
        <div style="flex:0 0 106px">
          <label class="f" style="margin-top:0">冷却最短(秒)</label>
          <input type="number" id="swapCdMin" value="6" min="0" max="300" step="1">
        </div>
        <div style="flex:0 0 106px">
          <label class="f" style="margin-top:0">冷却最长(秒)</label>
          <input type="number" id="swapCdMax" value="10" min="0" max="300" step="1">
        </div>
        <span class="hint" style="flex:1;margin-bottom:8px">每 N 轮插入一次随机冷却，打散机器节奏；填 0 关闭。</span>
      </div>
      <div class="row" style="margin-top:14px">
        <button class="green" id="btnSwap">开始自动换座</button>
        <button class="red" id="btnSwapStop" disabled>停止</button>
      </div>
      <div class="hint">⚠ 换座会先退选当前预约再抢新座；若新座被抢走会立即回抢原座位，仍存在极小概率失去座位，请知悉。当前预约到期前退选有风险，请谨慎使用。</div>
    </div>

    <div class="card">
      <h2>自动续预约
        <span class="spacer"></span>
        <span class="hint" id="renewNextInfo" style="margin:0 8px 0 0">下次自动续约：—</span>
        <span class="badge" id="renewBadge">空闲</span>
      </h2>
      <label class="f" style="margin-top:0">提前量（到期前 X 分钟执行续约）</label>
      <select id="renewMin">
        <option value="1">1 分钟</option>
        <option value="2">2 分钟</option>
        <option value="3">3 分钟</option>
        <option value="5" selected>5 分钟</option>
        <option value="10">10 分钟</option>
        <option value="15">15 分钟</option>
        <option value="30">30 分钟</option>
      </select>
      <label class="f">退座后延迟（秒，实际 ×0.7~1.3 随机）</label>
      <input type="number" id="renewGap" value="0.8" min="0" max="5" step="0.1">
      <div class="row" style="margin-top:14px">
        <button class="green" id="btnRenew">启动自动续预约</button>
        <button class="red" id="btnRenewStop" disabled>停止</button>
      </div>
      <div class="hint">软件打开时自动检测：若当前存在「已预约·待签到」的今日座位则立即启动自动续预约，无则不启动。原理：在当前预约到期前 X 分钟，自动「取消预约 → 等待片刻 → 重约同一座位」以刷新到期时间，成功则循环等待下一次。检测到已签到、退选或预约消失时自动停止；重约时若座位已被抢或被风控拦截则立即停止（此时原座位已释放，请知悉）。</div>
    </div>
  </div>

  <div class="console" id="consoleBox">
    <div class="bar">
      <span class="dots"><i></i><i></i><i></i></span>
      <b>运行日志</b>
      <button class="red stopall" id="btnStopAll">停止</button>
      <span class="spacer" style="flex:1"></span>
      <span class="badge" id="logStatus">空闲</span>
    </div>
    <div id="log"></div>
  </div>

  <div class="card" style="grid-column:1 / -1;margin-top:22px">
    <h2>邮件通知 <span class="spacer"></span><span class="hint">抢座 / 明日预约 / 换座 / 自动续预约 成功、预约到期提醒 自动发送邮件（署名：图书馆预约小助手）</span></h2>
    <div class="row" style="margin-top:6px;gap:12px;align-items:flex-end;flex-wrap:wrap">
      <div style="flex:0 0 165px">
        <label class="f" style="margin-top:0">邮箱预设</label>
        <select id="ntPreset" style="height:42px">
          <option value="qq">QQ 邮箱</option>
          <option value="wechat">微信邮箱</option>
          <option value="163">163 邮箱</option>
          <option value="126">126 邮箱</option>
          <option value="yeah">Yeah 邮箱</option>
          <option value="sina">新浪邮箱</option>
          <option value="139">139 邮箱</option>
          <option value="189">189 邮箱</option>
          <option value="aliyun">阿里云邮箱</option>
          <option value="exmail">腾讯企业邮</option>
          <option value="gmail">Gmail</option>
          <option value="outlook">Outlook</option>
          <option value="icloud">iCloud</option>
          <option value="yahoo">Yahoo</option>
          <option value="zoho">Zoho</option>
          <option value="yandex">Yandex</option>
          <option value="gmx">GMX</option>
          <option value="custom">自定义</option>
        </select>
      </div>
      <div style="flex:1 1 240px">
        <label class="f" style="margin-top:0">收发邮箱（收发同一邮箱）</label>
        <input type="text" id="ntSender" placeholder="your@qq.com" style="height:42px">
      </div>
      <div style="flex:1 1 240px">
        <label class="f" style="margin-top:0">SMTP 授权码</label>
        <input type="password" id="ntCode" placeholder="邮箱设置里生成的授权码（非登录密码）" style="height:42px">
      </div>
    </div>
        <div class="row" style="margin-top:12px;gap:12px;align-items:center;flex-wrap:wrap">
      <span class="hint" style="font-size:13px;margin:0;line-height:1.2">通知项目：</span>
      <label class="f" style="display:flex;gap:6px;align-items:center;cursor:pointer;margin:0;font-size:13px"><input type="checkbox" id="ntEvGrab" style="width:auto" checked> 候补抢座成功</label>
      <label class="f" style="display:flex;gap:6px;align-items:center;cursor:pointer;margin:0;font-size:13px"><input type="checkbox" id="ntEvTomorrow" style="width:auto" checked> 明日预约成功</label>
      <label class="f" style="display:flex;gap:6px;align-items:center;cursor:pointer;margin:0;font-size:13px"><input type="checkbox" id="ntEvSwap" style="width:auto" checked> 自动换座成功</label>
      <label class="f" style="display:flex;gap:6px;align-items:center;cursor:pointer;margin:0;font-size:13px"><input type="checkbox" id="ntEvRenew" style="width:auto" checked> 自动续预约成功</label>
      <label class="f" style="display:flex;gap:6px;align-items:center;cursor:pointer;margin:0;font-size:13px"><input type="checkbox" id="ntLoginOn" style="width:auto"> 登录失效提醒</label>
      <label class="f" style="display:flex;gap:6px;align-items:center;cursor:pointer;margin:0;font-size:13px"><input type="checkbox" id="ntExpOn" style="width:auto"> 到期提醒</label>
      <select id="ntExpMin" style="height:30px;padding:2px 4px;width:74px;font-size:13px">
        <option value="1">1 分钟</option>
        <option value="2">2 分钟</option>
        <option value="3">3 分钟</option>
        <option value="4">4 分钟</option>
        <option value="5">5 分钟</option>
        <option value="10">10 分钟</option>
        <option value="15">15 分钟</option>
        <option value="20">20 分钟</option>
        <option value="25">25 分钟</option>
      </select>
    </div>
    <div class="row" style="margin-top:14px;align-items:center">
      <button class="green" id="btnNotifySave">保存配置</button>
      <button class="ghost" id="btnNotifyTest">发送测试邮件</button>
      <label class="f" style="display:flex;gap:8px;align-items:center;cursor:pointer;margin:0 0 0 auto;flex:0 0 auto">
        <input type="checkbox" id="ntEnabled" style="width:auto"> 启用邮件通知
      </label>
    </div>
    <div class="hint">SMTP 服务器与端口随「邮箱预设」自动设置。QQ邮箱获取授权码：设置 → 账户 → 开启「POP3/SMTP服务」→ 生成授权码；163 / Gmail / iCloud / Outlook 同理用授权码或应用专用密码。配置仅保存本机；发送失败只记日志，不影响抢座任务。</div>
  </div>
  <div class="card settings-entry" id="settingsEntry" style="grid-column:1 / -1;margin-top:22px">
    <h2 style="margin:0">设置 <span class="spacer"></span><span class="settings-caret">›</span></h2>
  </div>
</div>

  <div class="modal" id="quotaModal">
    <div class="box">
      <h2 style="margin-bottom:6px">⚠ 风控警告</h2>
      <div class="hint" id="quotaBody" style="font-size:14px;line-height:1.7">今日成功预约已达 15 次：当日预约即将达到限额触发风控，请谨慎使用避免封号。</div>
      <div class="row" style="margin-top:14px">
        <div class="spacer"></div>
        <button class="green" id="btnQuotaOk">我知道了</button>
      </div>
    </div>
  </div>
  <div class="modal" id="modal">
    <div class="box">
      <h2 style="margin-bottom:6px">扫码登录</h2>
      <div class="hint">
        方法1（推荐）：将二维码粘贴到【微信电脑版】任意对话内 → 选择识别二维码 → 页面显示 Access Denied（正常）→ 右上角「⋯」→ 复制链接 → 粘贴到下方。<br>
        方法2：用【手机微信】扫码 → 允许 → 页面显示 Access Denied（正常）→ 右上角「⋯」→ 复制链接 → 粘贴到下方。
      </div>
      <div class="qr" id="qr">载入中…</div>
      <input type="text" id="codeLink" placeholder="在此粘贴含 code= 的链接">
      <div class="row" style="margin-top:14px;gap:10px;align-items:center">
        <button class="ghost" id="btnCopyQr" title="把二维码图片复制到剪贴板">复制二维码</button>
        <div class="spacer"></div>
        <button class="ghost" id="btnModalClose">取消</button>
        <button id="btnLoginFinish">完成并获取 Cookie</button>
      </div>
      <div class="hint" style="margin-top:8px" id="qrHint">图片支持右键「拷贝图像」，或点「复制二维码」。</div>
      <div class="hint" id="loginMsg"></div>
    </div>
  </div>

  <div class="modal" id="seatmapModal">
    <div class="box smbox">
      <div class="smhead">
        <h2 id="smTitle">座位图</h2>
        <span class="badge" id="smSub"></span>
        <div class="spacer"></div>
        <div class="smzoom">
          <button id="smOut" title="缩小">−</button>
          <span id="smZoom">34px</span>
          <button id="smIn" title="放大">+</button>
          <button id="smFit" title="按窗口宽度自适应">适应</button>
        </div>
        <button class="ghost" id="smReload">刷新</button>
      </div>
      <div id="smWeightBar" style="display:none;margin-top:10px">
        <div class="swscroll">
          <div class="swgrid">
            <span class="swlab">权重</span>
            <button class="swbtn" data-w="1">1</button><button class="swbtn" data-w="2">2</button>
            <button class="swbtn" data-w="3">3</button><button class="swbtn" data-w="4">4</button>
            <button class="swbtn" data-w="5">5</button><button class="swbtn" data-w="6">6</button>
            <button class="swbtn" data-w="7">7</button><button class="swbtn" data-w="8">8</button>
            <button class="swbtn" data-w="9">9</button><button class="swbtn" data-w="10">10</button>
          </div>
          <div class="swgrid" id="smWLegend" style="margin-top:5px">
            <span class="swlab">色阶</span>
          </div>
        </div>
        <div class="row" style="gap:6px;align-items:center;flex-wrap:wrap;margin-top:9px">
          <button class="swbtn erase" data-w="0" title="还原为默认权重">默认</button>
          <span class="spacer"></span>
          <button class="ghost" id="smWSel" style="padding:5px 10px;min-height:0;font-size:12px">框选：开</button>
          <button class="ghost" id="smWClear" style="padding:5px 10px;min-height:0;font-size:12px">全部还原</button>
          <button class="ghost" id="smWCancel" style="padding:5px 10px;min-height:0;font-size:12px">取消</button>
          <button class="green" id="smWSave" style="padding:5px 12px;min-height:0;font-size:12px">保存</button>
        </div>
        <div class="hint" id="smWMsg" style="margin-top:6px">点选座位或拖框批量设置；选「默认」刷子可还原单座。</div>
      </div>
      <div class="smlegend">
        <span class="smstat"><i style="background:#2a7f43;border:1px solid #1d5c30"></i>空闲</span>
        <span class="smstat"><i style="background:#f2a33c;border:1px solid #b9760a"></i>预约中</span>
        <span class="smstat"><i style="background:#eceae4;border:1px solid #d5d2c9"></i>已占用</span>
        <span><i style="background:#d9efdc;border:1px solid #6fb37a"></i>目标</span>
        <span id="smLgFav"><i style="background:#dceaf7;border:1px solid #4a90d9"></i>常用</span>
        <span><i style="background:#fadadd;border:1px solid #d94a4a"></i>黑名单</span>
        <span><i style="background:#f7f6f2;border:1px solid #e8e6df"></i>桌子</span>
        <span><i style="background:#cfccc4;border:1px solid #b4b2a9"></i>立柱</span>
        <span style="color:var(--muted2)">默认 34px 显示完整座位号，可用 − / + 自行缩放</span>
      </div>
      <div class="smwrap" id="smWrap"><div class="smcanvas" id="smCanvas"></div></div>
      <div class="smtip">
        <span id="smPick">点击座位查看信息；选中后点右侧按钮设为目标座位</span>
        <span class="spacer"></span>
        <button class="ghost" id="smSetWant" style="padding:5px 12px;min-height:0;font-size:12.5px" disabled>设为目标座位</button>
        <span id="smFavChip" style="display:none;align-items:center;gap:2px;height:30px;padding:0 3px 0 10px;border:1px solid var(--line-strong);border-radius:15px;background:#fff;color:var(--txt);box-shadow:0 1px 2px rgba(0,0,0,.06)">
          <button id="smAddFav" style="border:0;background:transparent;color:var(--txt);font-size:12.5px;min-height:0;height:24px;padding:0 4px" disabled>加入常用座位</button>
          <span style="width:1px;height:14px;background:var(--line-strong)"></span>
          <button id="smFavS0" title="写入槽位①" style="border:0;background:transparent;color:var(--txt);font-size:13.5px;min-height:0;height:24px;min-width:24px;padding:0 4px;border-radius:11px">①</button>
          <button id="smFavS1" title="写入槽位②" style="border:0;background:transparent;color:var(--txt);font-size:13.5px;min-height:0;height:24px;min-width:24px;padding:0 4px;border-radius:11px">②</button>
        </span>
        <button class="ghost" id="smAddBan" style="padding:5px 12px;min-height:0;font-size:12.5px" disabled>加入黑名单</button>
      </div>
      <div class="smfoot"><button class="ghost" id="smBack">返回</button></div>
    </div>
  </div>

  <div class="modal" id="settingsModal">
    <div class="box" style="width:min(560px,94vw)">
      <div id="setMenuView">
        <h2 style="margin-bottom:4px">设置 <span class="spacer"></span><span class="hint" style="font-weight:400;margin:0">图书馆抢座<span class="plusmark">NEXT</span></span></h2>
        <div class="set-item" id="setModeItem">
          <div><div class="set-title">选座模式</div><div class="set-desc">默认「微信窗口点击 · 手动确认」；另有全自动点击与 HTTP 直连</div></div>
          <span class="settings-caret">›</span>
        </div>
        <div class="set-item" id="setAlarmItem">
          <div><div class="set-title">选座成功闹铃</div><div class="set-desc">抢到座位后 X 分钟自动响铃，X 可自行设置</div></div>
          <span class="settings-caret">›</span>
        </div>
        <div class="set-item" id="setCalItem">
          <div><div class="set-title">窗口标定</div><div class="set-desc">微信窗口点击的坐标映射，每个场馆各标一次</div></div>
          <span class="settings-caret">›</span>
        </div>
        <div class="set-item" id="setPrefsItem">
          <div><div class="set-title">选座偏好</div><div class="set-desc">按你的喜好设置座位优先级</div></div>
          <span class="settings-caret">›</span>
        </div>
        <div class="set-item" id="setResetItem">
          <div><div class="set-title">恢复默认设置</div><div class="set-desc">清除座位清单 / 全部设置恢复默认</div></div>
          <span class="settings-caret">›</span>
        </div>
        <div class="set-item" id="setAboutItem">
          <div><div class="set-title">关于</div><div class="set-desc">版本信息与说明</div></div>
          <span class="settings-caret">›</span>
        </div>
        <div class="set-item" id="setLogItem">
          <div><div class="set-title">更新日志</div><div class="set-desc">历代版本更新内容</div></div>
          <span class="settings-caret">›</span>
        </div>
        <div class="row" style="margin-top:16px"><div class="spacer"></div><button class="ghost" id="btnSettingsClose">关闭</button></div>
      </div>
      <div id="setCalView" style="display:none">
        <div class="row" style="align-items:center;gap:8px">
          <h2 style="margin:0">窗口标定</h2>
          <div class="spacer"></div>
          <button class="ghost" id="wxVerifyAll" style="width:auto;height:32px;padding:0 12px;font-size:12px">全部校验</button>
          <button class="ghost" id="wxReload" style="width:auto;height:32px;padding:0 12px;font-size:12px">刷新</button>
          <button class="ghost" id="wxClearAll" style="width:auto;height:32px;padding:0 12px;font-size:12px;color:#A32D2D;border-color:rgba(163,45,45,.32)">清除所有标定</button>
          <button class="ghost" id="wxCalBack" style="width:auto;height:32px;padding:0 12px;font-size:12px">返回</button>
        </div>

        <div class="row" style="gap:8px;margin-top:12px;flex-wrap:wrap">
          <span class="wxpill wxp-off" id="wxPermScreen" title="点击：打开系统设置对应面板"><i></i>屏幕录制 检测中</span>
          <span class="wxpill wxp-off" id="wxPermAx" title="点击：打开系统设置对应面板"><i></i>辅助功能 检测中</span>
          <button class="ghost" id="wxReqPerm" style="height:30px;min-height:0;padding:0 12px;font-size:12px">请求权限</button>
          <button class="ghost" id="wxReReg" style="height:30px;min-height:0;padding:0 12px;font-size:12px;display:none">重置授权</button>
        </div>
        <div class="hint" id="wxPermTip" style="margin-top:6px;display:none;color:#A32D2D"></div>
        <div class="hint" id="wxAppPath" style="margin-top:4px"></div>
        <div class="row" style="gap:8px;margin-top:6px;flex-wrap:wrap;align-items:center">
          <span class="hint" id="wxHelperPath" style="margin:0;flex:1;min-width:200px;word-break:break-all"></span>
          <button class="ghost" id="wxCopyHelper" style="height:26px;min-height:0;padding:0 10px;font-size:11.5px">复制完整路径</button>
        </div>

        <div class="row" style="gap:8px;margin-top:10px;align-items:center">
          <label class="f" style="margin:0;min-width:62px">目标窗口</label>
          <select id="wxWinSel" style="flex:1;min-width:180px;max-width:330px;height:34px">
            <option value="">（读取中…）</option>
          </select>
          <button class="ghost" id="wxWinReload" style="height:30px;min-height:0;padding:0 10px;font-size:12px">刷新</button>
        </div>
        <div class="hint" id="wxWinTip" style="margin-top:4px">座位图开在微信「点开链接后弹出的网页窗口」里。选「自动识别」即可，程序会按你点的两个座位位置认出这个窗口。</div>

        <div class="wxguide" style="margin-top:12px">
          <div class="wxguide-t">标定怎么做（按顺序）</div>
          <ol class="wxsteps">
            <li><b>先把座位图在微信里打开</b>：微信 → 点开图书馆链接 → 等它<b>弹出网页窗口</b> → 切到<b>你要抢的那个场馆</b>（座位图开在这个窗口里，不是微信主窗口）</li>
            <li>回到这里确认<b>「目标窗口」是「自动识别」</b>；如果下面截图里不是这个场馆的座位图，说明页面没切对，先去微信里换好</li>
            <li>填两个<b>相距最远</b>的座位（例如第一排最左 + 最后一排最右）。<b>不要选挨着的两个</b> —— 差一两像素会被放大成整排偏移</li>
            <li>点「标定」→ 在弹出的<b>窗口截图</b>上依次点这两个座位，会标上 ①②</li>
            <li>程序会把全部座位画成蓝点回显：<b>蓝点正压在每个座位上</b>才算对，再点「确认无误」保存</li>
          </ol>
          <div class="hint" style="margin-top:6px">⚠️ 标定后<b>不要缩放、不要拖动、不要改窗口大小</b>；<b>换场馆必须各标一次</b>。抢座时若窗口被别的应用挡住，程序会直接报出是哪个窗口。</div>
        </div>

        <div class="row" style="gap:8px;margin-top:14px;align-items:center;flex-wrap:wrap">
          <span class="hint" style="margin:0">当前写入方式：<b id="wxModeNow">微信窗口点击 · 手动确认</b></span>
          <button class="ghost" id="wxModeGo" style="height:30px;min-height:0;padding:0 12px;font-size:12px">去「选座模式」切换</button>
        </div>

        <div class="set-title" style="margin-top:14px">场馆列表</div>
        <div class="hint" style="margin-top:2px">未标定的场馆在使用「微信窗口点击」时会跳过并报错，切换到 HTTP 直连不受影响。<b>点击模式还要求先在微信窗口里打开该场馆的座位图</b>（见「标定怎么做」第 1 步）。</div>
        <div id="wxLibList" style="margin-top:4px"></div>
        <div class="hint" id="wxCalMsg" style="margin-top:8px;min-height:18px"></div>
      </div>

      <div id="setModeView" style="display:none">
        <div class="row" style="align-items:center;gap:8px">
          <h2 style="margin:0">选座模式</h2>
          <div class="spacer"></div>
          <button class="ghost" id="wxModeToCal" style="width:auto;height:32px;padding:0 12px;font-size:12px">窗口标定</button>
          <button class="ghost" id="wxModeBack" style="width:auto;height:32px;padding:0 12px;font-size:12px">返回</button>
        </div>
        <div class="hint" style="margin-top:6px">两步选完就生效，下面会自动说明这套组合的行为与前提。</div>

        <div class="set-title" style="margin-top:14px">① 怎么发现空座</div>
        <div class="seg" id="segDetect">
          <button type="button" data-v="api">接口读取</button>
          <button type="button" data-v="ui">界面识别（零请求）</button>
        </div>
        <div class="hint" id="segDetectTip" style="margin-top:6px"></div>

        <div class="set-title" style="margin-top:14px">② 怎么选座与确认</div>
        <div class="seg" id="segAct">
          <button type="button" data-v="click_auto">微信点击 · 自动确认</button>
          <button type="button" data-v="click_manual">微信点击 · 手动确认</button>
          <button type="button" data-v="http">接口直接提交</button>
        </div>
        <div class="hint" id="segActTip" style="margin-top:6px"></div>

        <div class="modetip" id="wxModeTip">
          <div class="mt-hd"><i>⚠</i><b>用微信窗口点击前，请先在微信里打开选座界面</b></div>
          <ol class="mt-steps">
            <li>微信 → 点开图书馆链接 → 等它<b>弹出网页窗口</b>（看公众号文章那个窗口）</li>
            <li>在这个窗口里切到<b>你要抢的那个场馆</b>，把座位图打开</li>
            <li>保持<b>不缩放、不拖动、不关窗口</b>；抢座时别让别的应用窗口整块盖住它</li>
          </ol>
          <div class="mt-note">程序不会替你打开页面、也不会自己找场馆 —— 页面没开好，点座位就会失败（会报「标定失效 / 找不到座位图」）。</div>
        </div>

        <div id="uiHint" style="display:none;margin-top:12px;padding:11px 13px;border:1px dashed var(--line);
             border-radius:10px;background:var(--panel2);font-size:12.5px;line-height:1.75;color:var(--muted)">
          <b style="color:var(--text)">界面识别不需要在这里配场馆。</b>回主页「立即抢座」勾选<b>已标定</b>的场馆、
          按需填目标座位 / 排号 / 黑名单即可 —— 用起来和接口读取完全一样。
          微信里打开其中任意一个场馆的座位图，程序会自动认出当前打开的是哪一个。
        </div>

                <div class="modedesc" id="modeDesc"></div>
        <div class="hint" id="wxModeMsg" style="margin-top:8px"></div>
      </div>

        <div id="setAlarmView" style="display:none">
        <div class="row" style="align-items:center;gap:8px">
          <h2 style="margin:0">选座成功闹铃</h2>
          <div class="spacer"></div>
          <button class="ghost" id="alarmBack" style="width:auto;height:32px;padding:0 12px;font-size:12px">返回</button>
        </div>
        <div class="hint" style="margin-top:6px">
          抢到座位之后，隔 <b>X 分钟</b>响一次铃提醒你 —— 适合「先抢着，X 分钟后回来核对 / 换座 / 去签到」的用法。X 自己填，1~180 分钟。
        </div>
        <div class="hint" style="margin-top:2px;color:var(--muted2)">
          触发时机：立即抢座点完「确认选座」、手动确认完成、明日预约成功、自动换座成功。
        </div>

        <div class="row" style="margin-top:14px;gap:12px;align-items:flex-end;flex-wrap:wrap">
          <div style="flex:0 0 168px">
            <label class="f" style="margin-top:0">响铃延迟（分钟）</label>
            <input type="number" id="alarmMin" min="1" max="180" step="1" value="10" style="height:42px">
          </div>
          <div style="flex:0 0 150px">
            <label class="f" style="margin-top:0">响铃时长</label>
            <select id="alarmSec" style="height:42px">
              <option value="5">5 秒</option>
              <option value="10">10 秒</option>
              <option value="20" selected>20 秒</option>
              <option value="30">30 秒</option>
              <option value="60">60 秒</option>
            </select>
          </div>
          <div style="flex:1 1 210px">
            <label class="f" style="margin-top:0">铃声</label>
            <select id="alarmSound" style="height:42px"></select>
          </div>
        </div>

        <div class="row" style="margin-top:12px;gap:16px;align-items:center;flex-wrap:wrap">
          <label class="f" style="display:flex;gap:6px;align-items:center;cursor:pointer;margin:0;font-size:13px">
            <input type="checkbox" id="alarmEnabled" style="width:auto"> 启用选座成功闹铃
          </label>
          <label class="f" style="display:flex;gap:6px;align-items:center;cursor:pointer;margin:0;font-size:13px">
            <input type="checkbox" id="alarmDialog" style="width:auto" checked> 同时弹系统对话框（窗口被盖住也看得到）
          </label>
        </div>

        <div class="row" style="margin-top:14px;align-items:center;gap:10px;flex-wrap:wrap">
          <button class="green" id="alarmSave">保存设置</button>
          <button class="ghost" id="alarmTrySound">试听铃声</button>
          <button class="ghost" id="alarmTryFull">8 秒后试响一次</button>
          <button class="ghost" id="alarmCancelBtn" style="color:#A32D2D;border-color:rgba(163,45,45,.32)">取消当前闹铃</button>
        </div>
        <div class="hint" id="alarmState" style="margin-top:10px">当前没有待响的闹铃</div>
        <div class="hint" style="margin-top:6px;color:var(--muted2)">
          响铃时：循环播放铃声 + 系统对话框 + 应用内白底提醒卡（在提醒卡上点「知道了」立刻停铃）。
          闹铃只在本次运行期间有效，退出应用即失效；要关掉软件也提醒，请用手机闹钟。
        </div>
      </div>

        <div id="setPrefsView" style="display:none">
        <div class="row" style="align-items:center;gap:8px">
          <h2 style="margin:0">选座偏好</h2>
          <div class="spacer"></div>
          <button id="btnVenueSave" style="width:auto;height:32px;padding:0 14px;font-size:12px" disabled>保存设置</button>
          <button class="ghost" id="btnVenueReset" style="width:auto;height:32px;padding:0 12px;font-size:12px">恢复默认</button>
        </div>
        <div class="set-title" style="margin-top:14px">座位权重</div>
        <div class="hint" style="margin-top:4px">在座位图上给单个座位或框选区域设置 1–10 的权重；未设置的座位沿用默认权重，仅影响之后启动的任务。</div>
        <div class="row" style="margin-top:8px;gap:8px;align-items:flex-end">
          <div style="flex:1 1 200px">
            <label class="f" style="margin-top:0">场馆</label>
            <select id="swLib"></select>
          </div>
          <button class="ghost" id="btnSwEdit" style="height:42px;padding:0 14px">编辑权重</button>
        </div>
        <div class="hint" id="swSummary" style="margin-top:6px"></div>
        <div class="set-title" style="margin-top:16px">场馆偏好</div>
        <div class="hint" style="margin-top:4px">拖动场馆卡片到 A / B / C 档；手机可先点场馆，再点档位按钮。调整后点击「保存设置」长期生效，仅影响之后启动的任务。</div>
        <div class="venue-pref-board" id="venuePrefBoard"></div>
        <div class="hint" id="venuePrefMsg" style="margin-top:2px"></div>
        <div class="row" style="margin-top:12px"><div class="spacer"></div><button class="ghost" id="btnPrefsBack">返回</button></div>
      </div>
      <div id="setResetView" style="display:none">
        <div class="row" style="align-items:center;gap:8px;margin-bottom:12px">
          <h2 style="margin:0">恢复默认设置</h2>
          <div class="spacer"></div>
          <button class="ghost" id="btnResetBack">返回</button>
        </div>
        <div class="set-item" id="setResetSeats">
          <div><div class="set-title">清除座位清单</div><div class="set-desc">清空目标/黑名单座位，并把场馆偏好与座位权重恢复默认（常用座位在官方系统里，不受影响）</div></div>
          <span class="settings-caret">›</span>
        </div>
        <div class="set-item" id="setResetAll">
          <div><div class="set-title">所有设置恢复默认</div><div class="set-desc">清空座位清单，选座偏好、轮询间隔、触发时间、续预约提前量、通知等全部恢复默认</div></div>
          <span class="settings-caret">›</span>
        </div>
        <div class="hint" style="margin-top:10px">以上操作不可撤销，请谨慎选择。</div>
      </div>
      <div id="setResetConfirmView" style="display:none">
        <h2 style="margin-bottom:6px" id="resetConfirmTitle">确认操作</h2>
        <div class="hint" id="resetConfirmBody" style="font-size:14px;line-height:1.7"></div>
        <div class="row" style="margin-top:16px">
          <div class="spacer"></div>
          <button class="ghost" id="btnResetCancel">取消并返回</button>
          <button class="red" id="btnResetConfirm">确认</button>
        </div>
      </div>
      <div id="setAboutView" style="display:none">
        <h2 style="margin-bottom:10px">关于</h2>
        <div class="set-about">
          <div class="set-about-name">图书馆抢座<span class="plusmark">NEXT</span></div>
          <div class="set-about-ver">版本：__APP_VER__</div>
          <div class="hint" style="margin-top:12px">本程序适用于“我去图书馆”选座系统。</div>
          <div class="hint" style="margin-top:12px">频繁使用此软件抢退座可能会导致封号，请谨慎使用。</div>
          <div class="hint" style="margin-top:12px">本程序来源于开源项目。</div>
        </div>
        <div class="row" style="margin-top:16px"><div class="spacer"></div><button class="ghost" id="btnAboutBack">返回</button></div>
      </div>
      <div id="setLogView" style="display:none">
        <h2 style="margin-bottom:4px">更新日志</h2>
        <div class="clog" id="changelogList"></div>
        <div class="row" style="margin-top:12px"><div class="spacer"></div><button class="ghost" id="btnLogBack">返回</button></div>
      </div>
    </div>
  </div>

<div id="logFab" class="logfab" role="button" tabindex="0" aria-label="跳到运行日志" title="跳到运行日志"><i class="logdot" id="logDot"></i>运行日志</div>

<div class="toast" id="toast"></div>

<style>
  #watchMask{position:fixed;inset:0;z-index:10000;display:none;align-items:center;justify-content:center;
    background:rgba(16,24,20,.42);-webkit-backdrop-filter:blur(3px);backdrop-filter:blur(3px)}
  #watchMask .wm-card{width:min(520px,90vw);max-height:84vh;overflow:auto;background:#fff;border:1px solid rgba(60,60,67,.10);
    border-radius:20px;padding:22px 24px 16px;box-shadow:0 24px 70px rgba(0,0,0,.28);animation:wmIn .18s ease-out}
  @keyframes wmIn{from{opacity:0;transform:translateY(10px) scale(.98)}to{opacity:1;transform:none}}
  #watchMask .wm-hd{display:flex;align-items:flex-start;gap:12px}
  #watchMask .wm-ico{width:40px;height:40px;border-radius:12px;background:var(--accent-soft);display:flex;
    align-items:center;justify-content:center;font-size:19px;flex:0 0 auto}
  #watchMask .wm-title{font-size:17px;font-weight:700;color:var(--txt);line-height:1.35}
  #watchMask .wm-sub{margin-top:3px;font-size:12.5px;color:var(--muted);line-height:1.5}
  #watchMask .wm-x{border:0;background:transparent;font-size:20px;line-height:1;color:var(--muted2);
    cursor:pointer;padding:2px 8px;border-radius:8px}
  #watchMask .wm-x:hover{background:#f2f3f5}
  #watchMask .wm-body{margin:14px 0 6px;display:flex;flex-wrap:wrap;gap:9px}
  #watchMask .seatbub{display:inline-flex;align-items:center;gap:7px;padding:7px 11px 7px 13px;border-radius:999px;
    background:#f6f7f8;border:1px solid #e5e8ea;font-size:13.5px;font-weight:600;color:#2b2f33;
    font-variant-numeric:tabular-nums}
  #watchMask .seatbub .w{min-width:19px;height:19px;border-radius:999px;background:#fff;border:1px solid #e0e4e7;
    color:var(--muted);font-size:11px;font-weight:600;font-style:normal;display:flex;align-items:center;
    justify-content:center;padding:0 4px}
  #watchMask .seatbub.top{background:var(--accent);border-color:var(--accent);color:#fff;
    box-shadow:0 4px 12px rgba(59,128,67,.28)}
  #watchMask .seatbub.top .w{background:rgba(255,255,255,.22);border-color:rgba(255,255,255,.36);color:#fff}
  #watchMask .wm-empty{font-size:13px;color:#4b5157;line-height:1.6;word-break:break-all}
  #watchMask .wm-alert{display:flex;align-items:flex-start;gap:8px;margin:14px 0 0;padding:10px 13px;
    background:var(--warn-bg);border:1px solid var(--warn-line);border-radius:11px;font-size:13px;
    color:var(--warn);line-height:1.5}
  #watchMask .wm-alert i{font-style:normal;font-size:14px;line-height:1.3;flex:0 0 auto}
  #watchMask .wm-alert b{font-weight:700}
  #watchMask .wm-alert .wm-sub2{margin-top:2px;font-size:12.5px;opacity:.85}
  #watchMask .wm-alert.stop{background:var(--bad-bg);border-color:var(--bad-line);color:var(--bad)}
  #watchMask .wm-alert.ok{background:var(--ok-bg);border-color:var(--ok-line);color:var(--ok)}
  #watchMask .wm-ft{margin-top:14px;padding-top:12px;border-top:1px solid #f0f1f3;display:flex;align-items:center;gap:10px}
  #watchMask .wm-note{font-size:11.5px;color:var(--muted2);line-height:1.5}
  #watchMask .wm-ok{border:0;background:var(--accent);color:#fff;font-size:13px;font-weight:600;padding:8px 18px;
    border-radius:10px;cursor:pointer}
  #watchMask .wm-ok:hover{background:var(--accent-strong)}
</style>
<div id="watchMask" role="dialog" aria-modal="true">
  <div class="wm-card">
    <div class="wm-hd">
      <div class="wm-ico" id="wmIco">🔔</div>
      <div style="flex:1;min-width:0">
        <div class="wm-title" id="wmTitle">发现符合条件的空座</div>
        <div class="wm-sub" id="wmSub"></div>
      </div>
      <button class="wm-x" id="wmClose" aria-label="关闭">×</button>
    </div>
    <div id="wmAlert"></div>
    <div class="wm-body" id="wmSeats"></div>
    <div class="wm-ft">
      <span class="wm-note" id="wmNote">仅提醒，未选座 · 扫描仍在继续 · 气泡内数字为馆内权重</span>
      <div style="flex:1"></div>
      <button class="wm-ok" id="wmOk">知道了</button>
    </div>
  </div>
</div>

<div id="wxCalPane" style="display:none;position:fixed;inset:0;z-index:9999;background:rgba(18,22,18,.46);align-items:center;justify-content:center">
  <div style="background:#fff;border-radius:16px;padding:14px 16px 12px;width:min(780px,94vw);max-height:92vh;display:flex;flex-direction:column;gap:10px;box-shadow:0 18px 50px rgba(0,0,0,.22)">
    <div class="row" style="align-items:center;gap:10px">
      <div class="set-title" style="margin:0">标定 · <span id="wxCalLib"></span></div>
      <div class="spacer"></div>
      <span class="hint" id="wxCalStep" style="margin:0;color:#3B8043;font-weight:600"></span>
    </div>
    <div style="position:relative;flex:1;min-height:0;overflow:auto;border:1px solid var(--line);border-radius:10px;background:#f6f6f4">
      <div id="wxCalWrap" style="position:relative;line-height:0">
        <img id="wxCalImg" style="display:block;width:100%;cursor:crosshair" alt="座位图截图">
        <div id="wxCalDots" style="position:absolute;inset:0;pointer-events:none"></div>
      </div>
    </div>
    <div class="hint" style="margin:0" id="wxCalHint">直接在图上点你要标定的两个座位（先①后②）；点错了就按「重新截图」再来一次。</div>
    <div class="row" style="gap:8px;align-items:center">
      <button class="ghost" id="wxCalRedo" style="height:32px;min-height:0;padding:0 12px;font-size:12px">重新截图</button>
      <div class="spacer"></div>
      <button class="ghost" id="wxCalCancel" style="height:32px;min-height:0;padding:0 12px;font-size:12px">取消</button>
      <button id="wxCalOk" style="display:none;height:32px;min-height:0;padding:0 14px;font-size:12.5px;background:#3B8043;color:#fff;border:0;border-radius:9px">确认无误</button>
    </div>
  </div>
</div>

<script>
const $ = s => document.querySelector(s);
let selected = new Set();
let libNames = {};
let swapSel = new Set();
let logSince = 0;
let logGen = 0;
let polling = null;

function toast(m, ms=2600){ const t=$('#toast'); t.textContent=m; t.classList.add('show'); clearTimeout(t._t); t._t=setTimeout(()=>t.classList.remove('show'), ms); }
async function api(url, opts){ const r = await fetch(url, opts); return r.json(); }

async function refreshStatus(){
  const s = await api('/api/status');
  const pill=$('#loginPill');
  const ck = s.cookie || {};
  pill.classList.toggle('ok', !!s.logged_in);
  let txt = '未登录';
  if (ck.status === 'expired') txt = '已过期 · 请重新登录';
  else if (s.logged_in) txt = ck.expire_text ? ('已登录 · ' + ck.expire_text + ' 到期') : '已登录';
  $('#loginTxt').textContent = txt;
  pill.title = ck.expire_full ? ('Cookie 到期：' + ck.expire_full) : '';
  if(!s.logged_in){ $('#libs').innerHTML = '<div class="hint">请先登录以加载场馆。</div>'; }
}
async function loadLibs(){
  const d = await api('/api/libs');
  const box=$('#libs');
  if(!d.ok){ box.innerHTML = '<div class="hint">'+(d.message||'加载失败')+'</div>'; return; }
  libNames = {};
  d.libs.forEach(l=>{ libNames[String(l.id)] = l.name + (l.floor?'-'+l.floor:''); });
  // 场馆顺序沿用接口返回的顺序（各校自定），这里不再写死任何偏好
  const libs = d.libs.slice();
  box.innerHTML='';
  if(d.offline){
    const tip=document.createElement('div');
    tip.className='hint';
    tip.style.cssText='width:100%;margin:2px 0 6px';
    tip.textContent = d.message || '未登录：只显示已标定场馆';
    box.appendChild(tip);
  }
  if(!libs.length){
    const empty=document.createElement('div');
    empty.className='hint';
    empty.textContent = d.offline ? '还没有标定任何场馆 —— 去「设置 → 窗口标定」标一个' : '暂无场馆';
    box.appendChild(empty);
    return;
  }
  uiCal = new Set(libs.filter(l=>l.calibrated).map(l=>String(l.id)));
  if(wxDetect === 'ui'){
    [...selected].forEach(id=>{ if(!uiCal.has(String(id))) selected.delete(String(id)); });
  }
  libs.forEach(l=>{
    const el=document.createElement('div');
    const na = (wxDetect === 'ui' && !l.calibrated);
    el.className='lib'+(na?' na':'')+((!na && selected.has(String(l.id)))?' sel':'');
    const free = (l.has!=null)? l.has : null;
    el.innerHTML = `<div><div class="nm">${l.name}${l.floor?'-'+l.floor:''}</div><div class="fl">${l.open?'开放':'关闭'}</div></div>
      <div class="st"><div class="free ${free===0?'zero':''}">${free==null?'—':('空 '+free)}</div>
      <div class="cnt">${l.calibrated ? '已标定' : ('总'+(l.total??'-')+' / 占'+(l.used??'-')+' / 约'+(l.booking??'-'))}</div></div>`;
    const mb = document.createElement('button');
    mb.className = 'mapbtn';
    mb.textContent = '座位图';
    mb.onclick = (e)=>{ e.stopPropagation(); openSeatMap(String(l.id), l.name + (l.floor ? '-' + l.floor : '')); };
    el.appendChild(mb);
    el.onclick=()=>{
      const id=String(l.id);
      if(wxDetect === 'ui' && !uiCal.has(id)){ toast('这个场馆还没标定 —— 去「设置 → 窗口标定」标一次才能用界面识别', 3600); return; }
      if(selected.has(id))selected.delete(id); else selected.add(id);
      el.classList.toggle('sel');
    };
    box.appendChild(el);
  });
  const sel=$('#tmLib'); const prev=sel.value;
  sel.innerHTML = libs.map(l=>`<option value="${l.id}">${l.name}${l.floor?'-'+l.floor:''}(${l.id})</option>`).join('');
  let want = null;
  if(libs.some(l=>String(l.id)===prev)) want = prev;
  else if(libs.length) want = String(libs[0].id);
  if(want) sel.value = want;
  // 换座场馆 chips (与上方共用同一数据)
  const sbox = $('#swapLibs');
  if(sbox){
    swapSel.clear();
    sbox.innerHTML = libs.map(l=>`<label class="libchip"><input type="checkbox" data-lid="${l.id}"> <span class="libnm">${l.name}${l.floor?'-'+l.floor:''}</span><button class="libmapbtn" data-lid="${l.id}" data-nm="${l.name}${l.floor?'-'+l.floor:''}" title="查看该场馆座位图">座位图</button></label>`).join('');
    sbox.querySelectorAll('input').forEach(cb=>cb.onchange=()=>{
      const id=cb.dataset.lid;
      if(cb.checked) swapSel.add(id); else swapSel.delete(id);
    });
    sbox.querySelectorAll('.libmapbtn').forEach(b=>{
      b.onclick = (e)=>{
        e.preventDefault(); e.stopPropagation();
        openSeatMap(b.dataset.lid, b.dataset.nm || '', {wantKey:'swapWant', banKey:'swapBan', fav:false});
      };
    });
  }
  loadOfSlots(true);
}
function seatRow(title, seat, meta, withCancel, stateKind, stateText){
  const empty = !seat;
  const badge = stateText&&!empty ? `<span class="st st-${stateKind||'other'}">${stateText}</span>` : '';
  return `<div class="seatrow${empty?' empty':''}">
    <div class="t">${title}</div>
    <div class="n">${empty?'—':seat}</div>
    <div class="s">${badge}</div>
    <div class="m">${empty?'未预约':(meta||'')}</div>
    ${withCancel?'<button class="ghost cancelBtn">退选</button>':''}
  </div>`;
}
function fmtDate(v){
  if(v==null || v==='' ) return '';
  const n = Number(v);
  if(Number.isFinite(n) && n > 1e9){ const d=new Date(n*1000);
    return d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0'); }
  return String(v);
}
let mySeatBusy=false;
async function refreshMySeat(){
  if(mySeatBusy) return;
  mySeatBusy=true;
  const box=$('#myseat');
  try{
    const d=await api('/api/myseat');
    if(!d || !d.ok){ box.innerHTML='<div class="hint">'+((d&&d.message)||'无法获取')+'</div>'; return; }
    const t=d.today, m=d.tomorrow;
    const tName = t ? (t.seat_name||t.seat_key||'') : '';
    const tMeta = t ? [(t.lib_name||'')+(t.lib_floor?'-'+t.lib_floor:''), t.exp_date_str?('到期 '+t.exp_date_str):''].filter(Boolean).join(' · ') : '';
    const mName = m ? (m.seat_name||m.seat_key||'') : '';
    const mMeta = m ? [libNames[String(m.lib_id)]||('libId '+m.lib_id), m.day?('日期 '+fmtDate(m.day)):''].filter(Boolean).join(' · ') : '';
    box.innerHTML = seatRow('今日已预约', tName, tMeta, !!t, t&&t.state_kind, t&&t.state_text)
                  + seatRow('明日预约', mName, mMeta, !!m, m&&m.state_kind, m&&m.state_text);
    const rows = box.querySelectorAll('.seatrow');
    const tBtn = rows[0] && rows[0].querySelector('.cancelBtn');
    const mBtn = rows[1] && rows[1].querySelector('.cancelBtn');
    if(tBtn) tBtn.onclick = ()=> cancelSeat(d);
    if(mBtn) mBtn.onclick = ()=> cancelPre(m);
  }catch(e){ box.innerHTML='<div class="hint">获取失败: '+e+'</div>'; }
  finally{ mySeatBusy=false; }
}
async function cancelPre(m){
  if(!m) return;
  const meta=[libNames[String(m.lib_id)]||('libId '+m.lib_id), (m.seat_name||m.seat_key||''),
              m.day?('日期 '+fmtDate(m.day)):''].filter(Boolean).join(' ');
  if(!confirm(`确定退选明日预约该座位？\n${meta}`)) return;
  const r=await api('/api/pre_cancel',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
  toast(r.ok?'已退选':(r.message||'退选失败'));
  refreshMySeat();
}
async function cancelSeat(d){
  const t=d.today;
  if(!t) return;
  if(!confirm(`确定退选该座位？\n${t.lib_name||''}${t.lib_floor?'-'+t.lib_floor:''} ${t.seat_name}（到期 ${t.exp_date_str||''}）`)) return;
  const r=await api('/api/cancel',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({s_token:d.s_token})});
  toast(r.ok?'已退选':(r.message||'退选失败'));
  refreshMySeat();
}
let mySeatTimer=null;
function mySeatBaseMs(){
  let s=parseInt($('#mySeatInterval').value, 10);
  if([10,20,30,60,120,180,300].indexOf(s)<0) s=60;
  return s*1000;
}
function scheduleMySeatRefresh(){
  if(mySeatTimer) clearTimeout(mySeatTimer);
  const base=mySeatBaseMs();
  const delay=Math.max(800, base*(0.7+Math.random()*0.6));
  mySeatTimer=setTimeout(async ()=>{
    await refreshMySeat();
    scheduleMySeatRefresh();
  }, delay);
}
function restartMySeatTimer(){
  if(mySeatTimer) clearTimeout(mySeatTimer);
  scheduleMySeatRefresh();
}
function setBadge(el, running, status){
  el.classList.remove('run','err','suc','wait');
  if(running){ el.textContent='运行中'; el.classList.add('run'); return; }
  if(status==='success'){ el.textContent='成功'; el.classList.add('suc'); return; }
  if(status==='error'){ el.textContent='失败'; el.classList.add('err'); return; }
  if(status==='manual'){ el.textContent='待确认'; el.classList.add('wait'); return; }
  el.textContent='空闲';
}

// 悬浮窗状态圆点：与日志栏徽标同一份状态，颜色区分运行中/成功/失败/空闲
function setFabDot(running, status){
  const d = document.getElementById('logDot');
  if(!d) return;
  d.classList.remove('run','suc','err','wait');
  if(running){ d.classList.add('run'); return; }
  if(status==='success'){ d.classList.add('suc'); return; }
  if(status==='error'){ d.classList.add('err'); return; }
  if(status==='manual'){ d.classList.add('wait'); return; }
}
function fmtTs(ts){
  const d = new Date(ts*1000); const p = n => String(n).padStart(2,'0');
  const hms = p(d.getHours())+':'+p(d.getMinutes())+':'+p(d.getSeconds());
  const t = new Date();
  const sameDay = d.getFullYear()===t.getFullYear() && d.getMonth()===t.getMonth() && d.getDate()===t.getDate();
  return sameDay ? hms : (p(d.getMonth()+1)+'-'+p(d.getDate())+' '+hms);
}
let quotaWarned = false;
let tryWarned = false;
let pollWarned = false;
function showQuotaWarn(html){
  $('#quotaBody').innerHTML = html;
  $('#quotaModal').classList.add('show');
}
async function poll(){
  const d = await api('/api/logs?since='+logSince+'&gen='+logGen);
  if(d.reset){ $('#log').innerHTML = ''; }
  logGen = d.gen;
  logSince = d.next;
  if(d.quota){
    const msgs = [];
    if(d.quota.n >= d.quota.warn && !quotaWarned){ quotaWarned = true; msgs.push('今日成功预约已达 <b>'+d.quota.n+'</b> 次：当日预约即将达到限额触发风控，请谨慎使用避免封号。'); }
    if(d.quota.tries >= d.quota.try_warn && !tryWarned){ tryWarned = true; msgs.push('今日预约尝试已达 <b>'+d.quota.tries+'</b> 次：请求过于频繁可能触发风控，请谨慎使用避免封号。'); }
    if(d.quota.polls >= d.quota.poll_warn && !pollWarned){ pollWarned = true; msgs.push('今日监测空座轮询已达 <b>'+d.quota.polls+'</b> 次：请求过于频繁可能触发风控，请谨慎使用避免封号。'); }
    if(msgs.length) showQuotaWarn(msgs.join('<br>'));
  }
  const log=$('#log');
  if(d.logs.length){
    d.logs.forEach(l=>{ const div=document.createElement('div');
      if(/成功/.test(l)) div.className='ok'; else if(/失败|错误|失效|拒绝|拦截/.test(l)) div.className='bad';
      else if(/需要|验证码|警告/.test(l)) div.className='warn';
      div.textContent=l; log.appendChild(div);
    });
    log.scrollTop = log.scrollHeight;
    // 选座/换座/退选/续约成功后, 立即刷新「已选座位」栏
    if(d.logs.some(l=>/预约成功|换座成功|回抢恢复|回抢原座位也失败|并立即抢占|续约/.test(l))) refreshMySeat();
  }
  // 各模块状态栏只反映各自任务 (日志栏为全局)
  const nm = d.name || '';
  setBadge($('#taskBadge'), nm === '监控抢座' && d.running, nm === '监控抢座' ? d.status : 'idle');
  setBadge($('#tmBadge'), nm === '明日预约' && d.running, nm === '明日预约' ? d.status : 'idle');
  setBadge($('#swapBadge'), nm === '自动换座' && d.running, nm === '自动换座' ? d.status : 'idle');
  setBadge($('#renewBadge'), nm === '自动续预约' && d.running, nm === '自动续预约' ? d.status : 'idle');
  setBadge($('#logStatus'), d.running, d.status);
  setFabDot(d.running, d.status);
  // 按钮可用性
  $('#btnStart').disabled = d.running;
  if($('#btnWatch')) $('#btnWatch').disabled = d.running;
  $('#btnTomorrow').disabled = d.running;
  $('#btnTomorrowNow').disabled = d.running;
  $('#btnTomorrowStop').disabled = !(d.running && nm === '明日预约');
  $('#btnStop').disabled = !d.running;
  $('#btnSwap').disabled = d.running;
  $('#btnSwapStop').disabled = !d.running || d.name !== '自动换座';
  $('#btnRenew').disabled = d.running;
  $('#btnRenewStop').disabled = !d.running || d.name !== '自动续预约';
  // 提前量选择框与服务端保持一致
  if(d.renew_min && String(d.renew_min) !== $('#renewMin').value){ $('#renewMin').value = String(d.renew_min); }
  if(d.renew_gap !== undefined && d.renew_gap !== null && String(d.renew_gap) !== $('#renewGap').value){ $('#renewGap').value = String(d.renew_gap); }
  // 自动续预约: 根据检测到的预约信息显示下一次自动续约时间
  const rn = $('#renewNextInfo');
  if(nm === '自动续预约' && d.running && d.renew_next){
    rn.textContent = '下次自动续约：' + fmtTs(d.renew_next) + (d.renew_exp ? '（预约到期 ' + fmtTs(d.renew_exp) + '）' : '');
  } else {
    rn.textContent = '下次自动续约：—';
  }
}

function dataUrlToBlob(u){
  const b=u.slice(u.indexOf(',')+1);
  const bin=atob(b); const arr=new Uint8Array(bin.length);
  for(let i=0;i<bin.length;i++) arr[i]=bin.charCodeAt(i);
  return new Blob([arr],{type:'image/png'});
}
let lastQrBlob=null;
async function copyQrImage(blob){
  try{
    if(!navigator.clipboard || !window.ClipboardItem) throw 0;
    await navigator.clipboard.write([new ClipboardItem({'image/png': blob})]);
    return true;
  }catch(e){ return false; }
}
$('#btnLogin').onclick = async ()=>{
  $('#modal').classList.add('show'); $('#loginMsg').textContent=''; $('#codeLink').value='';
  $('#qrHint').textContent='';
  $('#qr').innerHTML='生成中…';
  lastQrBlob=null;
  // 在点击手势内挂起剪贴板写入(等待生成完成的 Promise), 支持自动复制
  const p = api('/api/login/start',{method:'POST'});
  const blobP = p.then(d=> d.png ? dataUrlToBlob(d.png) : null);
  const autoCopied = await copyQrImage(blobP);
  try{
    const d = await p;
    if(d && d.ok === false){
      $('#qr').innerHTML = '<div style="padding:14px;font-size:13px;line-height:1.8;text-align:left">'
        + (d.message || '二维码生成失败') + '</div>';
      $('#qrHint').textContent = '配置好 appid 后重新打开这个窗口即可。';
      return;
    }
    if(d.png){
      lastQrBlob = dataUrlToBlob(d.png);
      $('#qr').innerHTML = `<img src="${d.png}" alt="登录二维码" title="右键可「拷贝图像」">`;
      $('#qrHint').textContent = autoCopied ? '已自动复制到剪贴板, 可直接 Cmd+V 粘贴。' : '图片支持右键「拷贝图像」, 或点「复制二维码」。';
      if(autoCopied) toast('二维码已复制到剪贴板');
    } else {
      $('#qr').innerHTML = d.svg || '生成失败';
      $('#qrHint').textContent = d.svg ? '' : '二维码生成失败';
    }
  }catch(e){ $('#qr').innerHTML='生成失败'; $('#qrHint').textContent='网络错误: '+e; }
};
$('#btnCopyQr').onclick = async ()=>{
  if(!lastQrBlob){
    // 还没生成/旧数据源: 现场生成一份 PNG 再复制
    try{
      const d=await api('/api/login/start',{method:'POST'});
      lastQrBlob = d.png ? dataUrlToBlob(d.png) : null;
      if(d.png && !$('#qr').querySelector('img')) $('#qr').innerHTML=`<img src="${d.png}" alt="登录二维码" title="右键可「拷贝图像」">`;
    }catch(e){}
  }
  if(!lastQrBlob){ toast('二维码尚未生成'); return; }
  const ok=await copyQrImage(lastQrBlob);
  toast(ok?'二维码已复制到剪贴板':'复制失败(浏览器限制), 请右键图片「拷贝图像」');
};
$('#btnModalClose').onclick = ()=> $('#modal').classList.remove('show');
$('#btnQuotaOk').onclick = ()=> $('#quotaModal').classList.remove('show');
$('#btnLoginFinish').onclick = async ()=>{
  const link=$('#codeLink').value.trim();
  if(!link){ $('#loginMsg').textContent='请先粘贴链接'; return; }
  $('#loginMsg').textContent='正在换取 Cookie...';
  const d = await api('/api/login/finish',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({link})});
  $('#loginMsg').textContent = d.message;
  if(d.ok){ toast(d.message); $('#modal').classList.remove('show'); venuePrefsLoaded = false; venuePrefsDirty = false; await refreshStatus(); await loadLibs(); await refreshMySeat(); }
};
$('#btnReload').onclick = loadLibs;
$('#btnMySeat').onclick = refreshMySeat;
// ---------------- 自动换座 ----------------
const swapCondBoxes = {1:['#swapLibsBox'], 3:['#swapSeatBox'], 4:['#swapLibsBox','#swapWantBox']};
const swapLibsLabelText = {
  1:'目标场馆（可多选，任一馆出现空座即换）',
  4:'限定场馆（可多选，跨这些馆找权重最高；不选=全部场馆）'};
function swapSyncCond(){
  const c = $('#swapCond').value;
  Object.values(swapCondBoxes).flat().forEach(sel=>{ const el=$(sel); if(el) el.style.display='none'; });
  (swapCondBoxes[c]||[]).forEach(sel=>{ const el=$(sel); if(el) el.style.display=''; });
  const lbs=$('#swapLibsLabel'); if(lbs) lbs.textContent = swapLibsLabelText[c] ||lbs.textContent;
}
$('#swapCond').onchange = swapSyncCond;
swapSyncCond();
$('#btnSwap').onclick = async ()=>{
  const mode = parseInt(document.querySelector('input[name=swapMode]:checked').value, 10);
  const cond = parseInt($('#swapCond').value, 10);
  let cond_val = '';
  if(cond===1){
    if(!swapSel.size){ toast('请先勾选至少 1 个目标场馆'); return; }
  }else if(cond===3){
    cond_val = $('#swapSeat').value.trim();
    if(!cond_val){ toast('请填写指定座位'); return; }
  }
  const want = cond===4 ? listItems('swapWant') : [];
  const payloads = {mode, libs:[...swapSel].map(Number), cond, cond_val, want, include_nb:$('#swapNB').checked, ban:listItems('swapBan'), interval:Math.min(30, Math.max(0.5, parseFloat($('#swapInterval').value) || 1.5))};
  Object.assign(payloads, readCooldown('swapCdEvery','swapCdMin','swapCdMax'));
  const r = await api('/api/swap/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payloads)});
  if(r.ok){ toast(r.message||'自动换座已启动'); } else { toast(r.message||'启动失败'); }
};
$('#btnSwapStop').onclick = async ()=>{ const r=await api('/api/swap/stop',{method:'POST'}); if(r.ok) toast(r.message||'已请求停止'); };
// ---------------- 自动续预约 ----------------
async function saveRenewMin(){
  const mm = parseInt($('#renewMin').value,10) || 5;
  const d = await api('/api/renew/setmin',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({min:mm})});
  if(d.ok) toast('续预约提前量已设为 '+d.min+' 分钟');
}
$('#renewMin').addEventListener('change', saveRenewMin);
async function saveRenewGap(){
  const gp = parseFloat($('#renewGap').value);
  const d = await api('/api/renew/setgap',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({gap:isFinite(gp)?gp:0.8})});
  if(d.ok) toast('退座后延迟已设为 '+d.gap+' 秒');
}
$('#renewGap').addEventListener('change', saveRenewGap);
$('#btnRenew').onclick = async ()=>{
  const mm = parseInt($('#renewMin').value,10) || 5;
  const gp = parseFloat($('#renewGap').value);
  const d = await api('/api/renew/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({min:mm, gap:isFinite(gp)?gp:0.8})});
  toast(d.ok?(d.message||'自动续预约已启动'):(d.message||'启动失败'));
};
$('#btnRenewStop').onclick = async ()=>{ const r=await api('/api/renew/stop',{method:'POST'}); if(r.ok) toast(r.message||'已请求停止'); };
$('#btnExit').onclick = async ()=>{
  if(!confirm('确定退出程序？\n服务进程将被结束，抢座/明日预约任务也会停止。')) return;
  try{ await api('/api/exit'); }catch(e){}
  document.body.innerHTML = '<div style="height:100vh;display:flex;align-items:center;justify-content:center;color:#cdd9ec;font-size:16px">程序已退出 (程序日志: ~/Library/Logs/图书馆抢座NEXT __APP_VER__.log)。重新打开「图书馆抢座」app 可再次启动。</div>';
};
$('#mySeatInterval').addEventListener('change', restartMySeatTimer);
// ---------------- 选座条件 (抢座 / 明日预约) ----------------
const grabCondBodies = {2:'#grabRowBox', 3:'#grabNBBox'};
function grabSyncCond(){
  const c = $('#grabCond').value;
  Object.values(grabCondBodies).forEach(sel=>$(sel).style.display='none');
  if(grabCondBodies[c]) $(grabCondBodies[c]).style.display='';
  $('#grabWantLabel').textContent = c==='3' ? '指定座位（必填，可多个空格分隔，如 A101 A102）'
    : c==='2' ? '目标座位（可选，可多个；不受排限制，出现即优先）'
    : c==='4' ? '目标座位（可选，可多个；出现即优先，留空=纯权重最高）'
    : '目标座位（可选，name 或 key，空格分隔，如 A101 3,4）';
}
$('#grabCond').onchange = grabSyncCond;
grabSyncCond();

function readCooldown(idEvery, idMin, idMax){
  const num = (id, dv)=>{ const el=document.getElementById(id); const v=el?parseFloat(el.value):NaN; return isFinite(v)?v:dv; };
  return {
    cd_every: Math.max(0, Math.min(500, Math.round(num(idEvery, 20)))),
    cd_min:   Math.max(0, Math.min(300, num(idMin, 6))),
    cd_max:   Math.max(0, Math.min(300, num(idMax, 10)))
  };
}
function curWxMode(){
  return wxDetect;   // 'api' | 'ui'
}
function grabBody(notify){
  const isUi = (wxDetect === 'ui');
  let libs=[...selected];
  if(isUi){
    // 界面识别：只用已标定的场馆，其余忽略（与接口模式共用同一份勾选）
    libs = libs.filter(id=> uiCal.has(String(id)));
    if(!libs.length){
      toast('界面识别：请勾选至少一个已标定场馆（卡片上写「已标定」，或先去「设置 → 窗口标定」）', 4600);
      return null;
    }
  }else if(!libs.length){ toast('请先勾选至少一个场馆'); return null; }
  const want=listItems('want');
  const interval=parseFloat($('#interval').value)||1;
  const cond = parseInt($('#grabCond').value,10);
  const body={libs,want,interval,cond, cond_val:$('#grabRow').value.trim(),
              include_nb:$('#grabNB').checked, ban:listItems('ban')};
  if(notify) body.notify = true;
  Object.assign(body, readCooldown('cdEvery','cdMin','cdMax'));
  if(cond===2 && !/^[A-Za-z]\d$/.test(body.cond_val)){ toast('排号格式: 区+排, 如 C5'); return null; }
  if(cond===3 && !want.length){ toast('请填写指定座位'); return null; }
  return body;
}

$('#btnWatch').onclick = async ()=>{
  const body = grabBody(true);
  if(!body) return;
  const d=await api('/api/grab/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  if(d.ok) toast('已开始监控（只通知，不选座）'); else toast(d.message||'启动失败');
};

// 中央大弹窗：白底卡片 + 座位气泡
let wmTimer = null;
let wmKind = '';
const WM_TITLE0 = document.title;
function wmEsc(t){
  return String(t == null ? '' : t).replace(/[&<>"']/g, function(c){
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];
  });
}
function showWatchModal(ev){
  const p = ev.payload || {};
  const kind = p.kind || '';
  const isStop = kind === 'stop';
  const isManual = kind === 'manual';
  const isManualOk = kind === 'manual_ok';
  const isAlarm = kind === 'alarm';
  const seats = Array.isArray(p.seats) ? p.seats : [];
  const poolN = parseInt(p.pool_n, 10) || 0;
  const extra = (p.extra != null) ? parseInt(p.extra, 10) || 0
                                  : Math.max(0, poolN - seats.length);

  const titleEl = document.getElementById('wmTitle');
  const icoEl   = document.getElementById('wmIco');
  const noteEl  = document.getElementById('wmNote');
  const alertEl = document.getElementById('wmAlert');

  if(titleEl) titleEl.textContent = isAlarm ? '闹铃响了'
    : isStop ? '监控已停止'
    : isManual ? '请手动确认选座'
    : isManualOk ? '手动确认成功'
    : '发现符合条件的空座';
  if(icoEl)   icoEl.textContent   = isAlarm ? '⏰'
    : isStop ? '🛑' : isManual ? '👆' : isManualOk ? '✅' : '🔔';
  if(noteEl)  noteEl.textContent  = isAlarm
    ? ((parseInt(p.minutes, 10) || 0) > 0
        ? ('选座后 ' + (parseInt(p.minutes, 10) || 0) + ' 分钟提醒 · 点「知道了」停止响铃')
        : '试响演示 · 点「知道了」停止响铃')
    : isStop
    ? (seats.length ? '空座过多，已按设定停止扫描 · 气泡内数字为馆内权重'
                    : '空座过多，已按设定停止扫描')
    : isManual ? '座位已点中，最后一步由你完成 · 软件不会替你点'
    : isManualOk ? '已查到预约记录'
    : '仅提醒，未选座 · 扫描仍在继续 · 气泡内数字为馆内权重';

  const sub = [];
  if(p.libname) sub.push(p.libname);
  if(p.tier) sub.push(p.tier + '档');
  if(poolN) sub.push('共 ' + poolN + ' 个空座');
  if((isManualOk || isAlarm) && p.seat) sub.push('座位 ' + p.seat);
  if(isAlarm && !sub.length) sub.push('该看一眼座位了');
  const subEl = document.getElementById('wmSub');
  if(subEl) subEl.textContent = sub.length ? sub.join(' · ') : (ev.msg || '');

  // 醒目提示：只说前 10 个 / 为什么停止 / 去点确认
  if(alertEl){
    if(isAlarm){
      const am = parseInt(p.minutes, 10) || 0;
      alertEl.innerHTML = '<div class="wm-alert ok"><i>⏰</i><div>'
        + (am > 0 ? ('<b>' + am + ' 分钟到了</b>，回来看一眼座位')
                  : '<b>闹铃试响</b>：真响的时候就是这个样子')
        + '<div class="wm-sub2">去「我的预约」核对是否成功 / 需要换座就趁现在 / 快到点就去签到</div></div></div>';
    }else if(isStop){
      let tail = '';
      if(seats.length){
        tail = '<div class="wm-sub2">以下为权重最高的 ' + seats.length + ' 个'
             + (extra > 0 ? '，另有 ' + extra + ' 个未列出' : '') + '</div>';
      }
      alertEl.innerHTML = '<div class="wm-alert stop"><i>🛑</i><div>空座 '
        + poolN + ' 个，超过上限 ' + (p.limit || 30) + ' 个，<b>监控已自动停止</b>'
        + tail + '</div></div>';
    }else if(isManual){
      alertEl.innerHTML = '<div class="wm-alert"><i>👉</i><div>座位 <b>' + wmEsc(p.seat || '')
        + '</b> 已自动点中，<b>没有替你点「确认选座」</b>'
        + '<div class="wm-sub2">请切到微信那个座位图窗口，点一下底部的「确认选座」完成预约</div></div></div>';
    }else if(isManualOk){
      alertEl.innerHTML = '<div class="wm-alert ok"><i>✅</i><div>已查到预约记录：<b>'
        + wmEsc(p.seat || '') + '</b>，本次抢座完成</div></div>';
    }else if(extra > 0){
      alertEl.innerHTML = '<div class="wm-alert"><i>⚠</i><div><b>只列出权重最高的 '
        + seats.length + ' 个空座</b>，另有 ' + extra + ' 个未列出</div></div>';
    }else{
      alertEl.innerHTML = '';
    }
  }

  const box = document.getElementById('wmSeats');
  if(box){
    if(isAlarm){
      box.innerHTML = p.seat
        ? '<span class="seatbub top"><b>' + wmEsc(p.seat) + '</b></span>'
        : (p.libname ? '<span class="seatbub"><b>' + wmEsc(p.libname) + '</b></span>' : '');
    }else if(isManual || isManualOk){
      box.innerHTML = '<span class="seatbub top"><b>' + wmEsc(p.seat || '') + '</b></span>';
    }else if(seats.length){
      box.innerHTML = seats.map(function(s, i){
        const w = (s.w === null || s.w === undefined) ? '' : '<i class="w">' + wmEsc(s.w) + '</i>';
        return '<span class="seatbub' + (i === 0 ? ' top' : '') + '"><b>' + wmEsc(s.name) + '</b>' + w + '</span>';
      }).join('');
    }else{
      box.innerHTML = '<div class="wm-empty">' + wmEsc(ev.msg || '发现空座') + '</div>';
    }
  }

  const mask = document.getElementById('watchMask');
  if(mask) mask.style.display = 'flex';
  clearTimeout(wmTimer);
  wmKind = kind;                    // 关掉卡片时要按类型善后（闹铃要停声）
  // 停止通知、手动确认、闹铃都不自动关，避免人不在电脑前时错过
  wmTimer = (isStop || isManual || isAlarm) ? null : setTimeout(hideWatchModal, 60000);
}
function hideWatchModal(){
  const mask = document.getElementById('watchMask');
  if(mask) mask.style.display = 'none';
  clearTimeout(wmTimer);
  document.title = WM_TITLE0;
  if(wmKind === 'alarm'){           // 点「知道了」= 停止响铃
    wmKind = '';
    try{ api('/api/alarm/cancel', {method:'POST'}); }catch(e){}
  }
}

// 仅通知模式：轮询后端的通知队列，命中空座就弹出来
let watchLastId = 0;
async function watchPoll(){
  try{
    const d = await api('/api/watch/events?since='+watchLastId);
    if(!d || !d.ok) return;
    (d.events||[]).forEach(function(ev){
      watchLastId = Math.max(watchLastId, parseFloat(ev.id)||0);
      showWatchModal(ev);
      const k = (ev.payload && ev.payload.kind) || '';
      const pre = k === 'stop' ? '🛑 监控已停止 · '
                : k === 'manual' ? '👆 请手动确认 · '
                : k === 'manual_ok' ? '✅ 已预约 · '
                : k === 'alarm' ? '⏰ 闹铃 · '
                : '🔔 有空座了 · ';
      document.title = pre + '图书馆抢座';
    });
  }catch(e){}
}
const _wmOk = document.getElementById('wmOk');
if(_wmOk) _wmOk.onclick = hideWatchModal;
const _wmX = document.getElementById('wmClose');
if(_wmX) _wmX.onclick = hideWatchModal;
const _wmMask = document.getElementById('watchMask');
if(_wmMask) _wmMask.onclick = function(e){ if(e.target === this) hideWatchModal(); };

setInterval(watchPoll, 1500);

$('#btnStart').onclick = async ()=>{
  const body = grabBody(false);
  if(!body) return;
  const d=await api('/api/grab/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  if(d.ok) toast('已开始监控('+body.interval+'s/轮)'); else toast(d.message||'启动失败');
};

const tmCondBodies = {};
const tmSeatLabel = {1:'目标座位（可选，可多个；在空座列表内则最优先）',
  3:'座位（必填，可多个；相邻改抢见下方勾选）', 4:'目标座位（可选，可多个；出现即优先，留空=纯权重最高）'};
function tmSyncCond(){
  const c = $('#tmCond').value;
  Object.values(tmCondBodies).forEach(sel=>$(sel).style.display='none');
  if(tmCondBodies[c]) $(tmCondBodies[c]).style.display='';
  $('#tmSeatLabel').textContent = tmSeatLabel[c] || '座位（name 或 key）';
}
$('#tmCond').onchange = tmSyncCond;
tmSyncCond();

// ---------------- 常用座位 (写入官方账号的两个槽位) ----------------
let ofSlots = [];
function ofLabel(s){
  return String((s && (s.info || s.seat_key)) || '').trim();
}
function ofPickSlot(i){
  const s = ofSlots[i];
  if($('#ofSlot')) $('#ofSlot').value = String(i);
  if($('#ofSeatInput')){
    $('#ofSeatInput').value = s ? String(s.seat_key || '') : '';
    $('#ofSeatInput').focus();
  }
  toast(s ? ('已把槽位' + (i===0?'①':'②') + ' 的座位带到输入框，改完点「写入」')
          : ('将写入槽位' + (i===0?'①':'②')));
}
function renderOfSlots(){
  const box = $('#ofSlots');
  if(!box) return;
  box.innerHTML = '';
  for(let i=0;i<2;i++){
    const s = ofSlots[i];
    const el = document.createElement('span');
    el.className = 'favchip favblue';
    el.style.cursor = 'pointer';
    el.title = s ? ('点击把槽位' + (i===0?'①':'②') + ' 的座位带回输入框')
                 : ('点击选中槽位' + (i===0?'①':'②'));
    el.onclick = ()=>ofPickSlot(i);
    const nm = document.createElement('b');
    nm.textContent = (i===0?'①':'②') + ' ' + (s ? ofLabel(s) : '未设置');
    el.appendChild(nm);
    if(s){
      const x = document.createElement('span');
      x.textContent = '改';
      x.style.cssText = 'color:#3d6f9e;font-size:12px;padding:0 5px 0 2px';
      el.appendChild(x);
    }
    box.appendChild(el);
  }
  if(ofSlots.length < 2 && $('#ofSlot')) $('#ofSlot').value = String(ofSlots.length);
  const h = $('#ofHint');
  if(h) h.textContent = ofSlots.length
    ? '官方系统里已有 ' + ofSlots.length + ' 个常用座位。官方接口只支持替换、不支持删除；点气泡可把该槽的座位带回输入框。'
    : '官方系统里还没有常用座位；写入后微信 H5 的常用座位也会跟着变。';
}
async function loadOfSlots(quiet){
  try{
    const d = await api('/api/oftenseat');
    if(d && d.ok){ ofSlots = Array.isArray(d.slots) ? d.slots : []; renderOfSlots(); return; }
    if(!quiet) toast((d && d.message) || '读取常用座位失败');
  }catch(e){ if(!quiet) toast('读取常用座位失败'); }
}
async function ofSave(){
  const lib = ($('#tmLib').value || '').trim();
  const seat = ($('#ofSeatInput').value || '').trim();
  const slot = parseInt($('#ofSlot').value, 10) || 0;
  if(!lib){ toast('请先选择场馆'); return; }
  if(!seat){ toast('请输入座位名或 key'); return; }
  const d = await api('/api/oftenseat/set',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({slot, lib, seat})});
  if(d && d.ok){
    ofSlots = Array.isArray(d.slots) ? d.slots : [];
    renderOfSlots();
    $('#ofSeatInput').value = '';
    toast(d.message || '已写入官方常用座位');
  }else toast((d && d.message) || '写入失败');
}
$('#ofSave').onclick = ofSave;

// ---------------- 窗口标定（多场馆，写在设置里） ----------------
let wxCals = {}, wxLibs = [], wxPollTimer = null, wxPermWatch = null;
let uiCal = new Set();   // 已标定的场馆 id（界面识别只让选这些）
let wxDetectPainted = '';   // 上次绘制时的检测方式（变了就重画场馆卡片）
let wxPermState = {screen: false, ax: false};

function wxPermStop(){
  if(wxPermWatch){ clearInterval(wxPermWatch); wxPermWatch = null; }
}

// 看完权限回来会自己变绿：在设置面板开着的时候每 1.2 秒问一次，最多 90 秒
function wxPermWatchStart(sec){
  wxPermStop();
  const end = Date.now() + (sec || 90) * 1000;
  wxPermWatch = setInterval(async function(){
    if(Date.now() > end){ wxPermStop(); return; }
    await wxPermRefresh();
  }, 1200);
}

async function wxPermRefresh(){
  let d = null;
  try{ d = await api('/api/wx/perm'); }catch(e){ return; }
  if(!d || !d.ok) return;
  wxPermState.screen = !!d.screen;
  wxPermState.ax = !!d.accessibility;
  wxPill($('#wxPermScreen'), d.screen, '屏幕录制');
  wxPill($('#wxPermAx'), d.accessibility, '辅助功能');
  const miss = [];
  if(!d.screen) miss.push('屏幕录制');
  if(!d.accessibility) miss.push('辅助功能');
  const tip = $('#wxPermTip');
  if(tip){
    if(miss.length){
      tip.style.display = '';
      tip.textContent = '缺「' + miss.join('」「') + '」→ 点「请求权限」后到「+」里勾选；'
        + '若已经勾着却仍是红的，点「重置授权」清掉旧记录再勾一次';
    }else{
      tip.style.display = 'none';
    }
  }
  const rer = $('#wxReReg');
  if(rer){
    rer.style.display = miss.length ? '' : 'none';
    rer.title = '诊断：post_access=' + d.post_access + ' / ax_api=' + d.ax_api
      + (typeof d.ax_capable !== 'undefined' ? ' / ax_capable=' + d.ax_capable : '');
  }
  if(!miss.length) wxPermStop();
}

async function wxOpenPrivacy(kind){
  const on = (kind === 'screen') ? wxPermState.screen : wxPermState.ax;
  if(on){
    toast((kind === 'screen' ? '屏幕录制' : '辅助功能') + ' 已开启');
    return;
  }
  // 先 request：不调这一步，系统列表里根本不会出现本程序（服务端只在首次真的弹窗）
  toast('正在处理…', 1200);
  try{
    await api('/api/wx/request_perm', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({kind: kind})});
  }catch(e){}
  const d = await api('/api/wx/open_privacy', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({kind: kind})});
  toast((d && d.message) || '已打开系统设置', 4600);
  wxPermWatchStart(90);
}

async function wxRequestAll(){
  toast('正在处理…', 1200);
  let r = null;
  try{
    r = await api('/api/wx/request_perm', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({kind: 'all'})});
  }catch(e){}
  await wxPermRefresh();
  // 屏幕录制在旧系统上不能弹窗，只能靠面板勾选，所以顺手把面板打开
  try{
    await api('/api/wx/open_privacy', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({kind: 'ax'})});
  }catch(e){}
  toast((r && r.message) || '已请求权限', 5200);
  wxPermWatchStart(120);
}

async function wxReReg(){
  toast('正在清除旧授权记录…', 1800);
  let r1 = null, r = null;
  try{
    r1 = await api('/api/wx/perm_reset', {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'});
  }catch(e){}
  try{
    r = await api('/api/wx/request_perm', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({kind: 'all', force: true})});
  }catch(e){}
  await wxPermRefresh();
  try{
    await api('/api/wx/open_privacy', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({kind: 'ax'})});
  }catch(e){}
  toast(((r1 && r1.message) ? r1.message + ' · ' : '') + '请勾选后重试', 6000);
  wxPermWatchStart(120);
}

if($('#wxPermScreen')) $('#wxPermScreen').onclick = ()=> wxOpenPrivacy('screen');
if($('#wxPermAx')) $('#wxPermAx').onclick = ()=> wxOpenPrivacy('ax');
if($('#wxReqPerm')) $('#wxReqPerm').onclick = ()=> wxRequestAll();
if($('#wxReReg')) $('#wxReReg').onclick = ()=> wxReReg();

function wxPill(el, ok, label){
  if(!el) return;
  el.className = 'wxpill ' + (ok ? 'wxp-on' : 'wxp-off');
  el.innerHTML = '<i></i>' + label + (ok ? ' 已开启' : ' 未开启');
}

// ---------------- 目标窗口（座位图在微信弹出的网页窗口里） ----------------
let wxWinList = [], wxTargetWin = null;

async function wxLoadWindows(){
  const sel = $('#wxWinSel');
  let d = null;
  try{ d = await api('/api/wx/windows'); }catch(e){}
  wxWinList = (d && d.windows) || [];
  if(!sel) return;
  const opts = ['<option value="auto">自动识别（推荐）</option>'];
  wxWinList.forEach(function(w){
    const nm = (w.title || '无标题') + ' · ' + w.w + '×' + w.h;
    opts.push('<option value="' + w.id + '">' + nm.replace(/</g,'&lt;') + '</option>');
  });
  sel.innerHTML = opts.join('');
  if(wxTargetWin && !wxWinList.some(function(x){ return x.id == wxTargetWin; })) wxTargetWin = null;
  sel.value = wxTargetWin ? String(wxTargetWin) : 'auto';
  if($('#wxWinTip')){
    if(!wxWinList.length){
      $('#wxWinTip').textContent = '没找到微信窗口：先在微信里点开场馆链接，等它弹出网页窗口';
    }else if(wxTargetWin){
      const cur = wxWinList.filter(function(x){ return x.id == wxTargetWin; })[0] || {};
      $('#wxWinTip').textContent = '当前指定：「' + (cur.title || '') + '」' + cur.w + '×' + cur.h
        + '（选错了会导致标定坐标偏移，不确定就用「自动识别」）';
    }else{
      $('#wxWinTip').textContent = '自动识别：标定时按你点的两个座位位置来认窗口，'
        + '记得把座位图开在微信弹出的那个网页窗口里';
    }
  }
}

if($('#wxWinSel')) $('#wxWinSel').onchange = function(){
  wxTargetWin = (!this.value || this.value === 'auto') ? null : parseInt(this.value, 10);
  wxLoadWindows();
};
if($('#wxWinReload')) $('#wxWinReload').onclick = ()=> wxLoadWindows();

// ---------------- 标定：在截图里点座位（不用来回切窗口） ----------------
let wxCal = null;   // {lib, a, b, scale, win, pts:[]}
let wxCalLast = null;  // 预览通过后待保存的参数

function wxCalDotsClear(){ const d = $('#wxCalDots'); if(d) d.innerHTML = ''; }

function wxCalDot(px, py, label){
  const img = $('#wxCalImg'), box = $('#wxCalDots');
  if(!img || !box) return;
  const iw = img.naturalWidth || 1, ih = img.naturalHeight || 1;
  const el = document.createElement('div');
  el.style.cssText = 'position:absolute;left:' + (px / iw * 100) + '%;top:' + (py / ih * 100) +
    '%;transform:translate(-50%,-50%);width:20px;height:20px;border-radius:50%;' +
    'background:#3B8043;color:#fff;font:600 12px/20px -apple-system,sans-serif;' +
    'text-align:center;box-shadow:0 1px 5px rgba(0,0,0,.35)';
  el.textContent = label;
  box.appendChild(el);
}

async function wxCalOpen(lib, na, nb){
  toast('正在截取微信窗口…', 1500);
  const d = await api('/api/wx/shotimg' + (wxTargetWin ? ('?win=' + wxTargetWin) : ''));
  if(!d || !d.ok){ toast((d && d.message) || '截图失败', 5000); return; }
  wxCal = {lib: lib, a: na, b: nb, scale: d.scale, win: d.win, pts: []};
  wxCalLast = null;
  if($('#wxCalOk')) $('#wxCalOk').style.display = 'none';
  $('#wxCalImg').src = d.img;
  wxCalDotsClear();
  $('#wxCalLib').textContent = lib + ' · ' + na + ' / ' + nb;
  $('#wxCalStep').textContent = '① 点「' + na + '」';
  $('#wxCalHint').textContent = '截图来自「' + (d.win.title || '微信窗口') + '」'
    + (d.win.title && d.win.title.indexOf('微信') === 0 ? '。如果这里不是你要抢的场馆座位图，先去微信里切好再回来' : '')
    + '。请挑两个相距最远的座位（先①后②），点错就「重新截图」重来。';
  $('#wxCalPane').style.display = 'flex';
}

function wxCalClose(){ const p = $('#wxCalPane'); if(p) p.style.display = 'none'; wxCal = null; wxCalLast = null; }

if($('#wxCalImg')) $('#wxCalImg').onclick = async function(e){
  if(!wxCal) return;
  const r = this.getBoundingClientRect();
  const px = (e.clientX - r.left) * (this.naturalWidth / r.width);
  const py = (e.clientY - r.top) * (this.naturalHeight / r.height);
  wxCal.pts.push([px, py]);
  wxCalDot(px, py, String(wxCal.pts.length));
  if(wxCal.pts.length === 1){
    $('#wxCalStep').textContent = '② 点「' + wxCal.b + '」';
    return;
  }
  $('#wxCalStep').textContent = '计算中…';
  const body = {lib: wxCal.lib, a: wxCal.a, b: wxCal.b, win: wxCal.win.id,
                scale: wxCal.scale, p1: wxCal.pts[0], p2: wxCal.pts[1], preview: 1};
  const d = await api('/api/wx/cal/points', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify(body)});
  if(d && d.ok && d.preview){
    wxCalLast = Object.assign({}, body, {preview: 0});
    $('#wxCalImg').src = d.img;      // 回显「所有座位都标上蓝点」的图
    wxCalDotsClear();
    $('#wxCalStep').textContent = '核对蓝点';
    $('#wxCalHint').textContent = '每个蓝点应该正压在一个座位上（' + (d.message || '') + '）。'
      + '对得上就点「确认无误」，整体偏移或错位就点「重新截图」重点一次。';
    if($('#wxCalOk')) $('#wxCalOk').style.display = '';
  }else{
    toast((d && d.message) || '标定失败', 6000);
    wxCal.pts = [];
    wxCalDotsClear();
    $('#wxCalStep').textContent = '① 点「' + wxCal.a + '」';
  }
};

if($('#wxCalOk')) $('#wxCalOk').onclick = async function(){
  if(!wxCalLast) return;
  $('#wxCalStep').textContent = '保存中…';
  const d = await api('/api/wx/cal/points', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify(wxCalLast)});
  if(d && d.ok){
    toast(d.message || '标定完成', 5200);
    wxCalClose();
    wxLoad(true);
  }else{
    toast((d && d.message) || '保存失败', 6000);
  }
};

if($('#wxCalCancel')) $('#wxCalCancel').onclick = ()=> wxCalClose();
if($('#wxCalRedo')) $('#wxCalRedo').onclick = function(){
  if(wxCal) wxCalOpen(wxCal.lib, wxCal.a, wxCal.b);
};

function wxRender(){
  const box = $('#wxLibList');
  if(!box) return;
  if(!wxLibs.length){
    box.innerHTML = '<div class="hint">还没有场馆数据。先在主界面登录，再回来看这里。</div>';
    return;
  }
  box.innerHTML = wxLibs.map(function(l){
    const key = String(l.id);
    const cal = wxCals[key];
    let tag, color, sub;
    if(cal){
      const bad = (cal.ok === false);
      tag = bad ? '已失效' : '已标定';
      color = bad ? '#c0392b' : '#3B8043';
      const t = cal.ts ? new Date(cal.ts * 1000).toLocaleString() : '';
      sub = (cal.anchors || []).join(' / ') + (t ? ' · ' + t : '') + (bad && cal.why ? ' · ' + cal.why : '');
    }else{
      tag = '未标定'; color = '#8a8f98'; sub = '点右侧「标定」→ 在窗口截图里点两个相距最远的座位（先确认微信里开的是这个场馆）';
    }
    const nm = (l.name || l.id) + (l.floor ? ' ' + l.floor : '');
    return '<div class="wxrow">'
      + '<div style="flex:1;min-width:0">'
      + '<div class="wxname">' + nm + ' <span class="wxtag" style="color:' + color + '">' + tag + '</span></div>'
      + '<div class="hint" style="margin:2px 0 0">' + sub + '</div>'
      + '</div>'
      + '<button class="ghost" data-wxcal="' + key + '" style="padding:0 12px;height:32px;min-height:0;font-size:12px">' + (cal ? '重新标定' : '标定') + '</button>'
      + (cal ? '<button class="ghost" data-wxclear="' + key + '" style="padding:0 10px;height:32px;min-height:0;font-size:12px">清除</button>' : '')
      + '</div>'
      + '<div id="wxexp-' + key + '" class="row" style="display:none;padding:8px 0 10px;gap:8px">'
      + '<input class="wxA" data-lib="' + key + '" placeholder="座位A（如 A101）" style="width:150px">'
      + '<input class="wxB" data-lib="' + key + '" placeholder="座位B（如 A110）" style="width:150px">'
      + '<button class="ghost" data-wxstart="' + key + '" style="padding:0 14px;height:34px;min-height:0;font-size:12.5px">开始</button>'
      + '<button class="ghost" data-wxcancel="' + key + '" style="padding:0 10px;height:34px;min-height:0;font-size:12.5px">取消</button>'
      + '</div>';
  }).join('');
}

async function wxLoad(verify){
  try{
    const st = await api('/api/wx/status' + (verify ? '?verify=1' : ''));
    if(st && st.ok){
      wxCals = st.cals || {};
      wxDetect = st.detect || 'api';
      wxAct = st.act || 'click_manual';
      wxPaintSeg();
      const p = st.perm || {};
      wxPermState.screen = !!p.screen;
      wxPermState.ax = !!p.accessibility;
      if($('#wxHelperPath') && st.helper){
        $('#wxHelperPath').textContent = '弹窗没出现？点列表左下角「+」，选 tools 里的 ScreenTool';
        $('#wxHelperPath').title = st.helper;
        const btn = $('#wxCopyHelper');
        if(btn) btn.onclick = ()=>{
          navigator.clipboard.writeText(st.helper).then(
            ()=> toast('路径已复制，去系统设置点「+」粘贴选择'),
            ()=> toast('复制失败，请手动复制：' + st.helper, 5000));
        };
      }
      if($('#wxAppPath') && st.app && st.app.path){
        $('#wxAppPath').textContent = '授权对象：' + st.app.path.split('/').pop()
          + (st.app.bundle ? ('（' + st.app.bundle + '）') : '') + ' —— 勾选时认准这一条';
      }
      wxPill($('#wxPermScreen'), p.screen, '屏幕录制');
      wxPill($('#wxPermAx'), p.accessibility, '辅助功能');
      wxPermRefresh();
    }
    const d = await api('/api/libs');
    wxLibs = (d && d.ok && d.libs) ? d.libs : [];
    wxRender();
    wxLoadWindows();
  }catch(e){
    // 以前这里是空的 catch：里面一报错就静默变成「列表空白」，很难查
    console.error('[wxLoad]', e);
    const box = $('#wxLibList');
    if(box) box.innerHTML = '<div class="hint" style="color:#c0392b">场馆列表加载失败：'
      + (e && e.message ? e.message : e) + '（可点「返回」再进来重试）</div>';
  }
}

async function wxPoll(){
  try{
    const d = await api('/api/wx/cal/status');
    const j = (d && d.job) || {};
    const box = $('#wxCalMsg');
    if(box){
      box.textContent = j.msg || '';
      box.style.color = (String(j.stage || '').indexOf('wait') === 0) ? '#c0392b' : '';
    }
    if(j.stage === 'done' || j.stage === 'error'){
      if(wxPollTimer){ clearInterval(wxPollTimer); wxPollTimer = null; }
      wxLoad(true);
    }
  }catch(e){}
}

$('#setCalItem').onclick = ()=>{ setView('cal'); wxLoad(); };

// ---------------- 选座模式（检测方式 + 点击方式，两步选择） ----------------
let wxDetect = 'api', wxAct = 'click_manual';

const MODE_DESC = {
  'api|click_auto': {
    tag: '全自动', t: '接口读取 + 微信点击（自动确认）',
    body: '每轮向服务器请求座位表；发现空座后在微信窗口里点中座位，再自动点「确认选座」，<b>点完即结束</b> —— 不再查询预约记录核对结果。',
    ul: ['<b>要准备</b>：屏幕录制 + 辅助功能权限；每个场馆各标定一次；先在微信里打开该场馆座位图',
         '<b>优点</b>：全自动，人不用守着；提交由页面自己发出，不是接口裸请求',
         '<b>点完就收工</b>：确认选座后不再补查询、不再截图，提交那一刻不额外发请求',
         '<b>缺点</b>：监控期会持续请求接口；依赖标定与窗口位置',
         '<b>适合</b>：人不在电脑前、需要连续抢多个座位'],
    warn: ''
  },
  'api|click_manual': {
    tag: '推荐', t: '接口读取 + 微信点击（手动确认）',
    body: '程序只做「快」：读接口发现空座、在微信里点中座位；<b>「确认选座」留给你亲手点</b>。',
    ul: ['<b>要准备</b>：同上（权限 + 每馆标定 + 打开座位图）',
         '<b>为什么降风控</b>：提交由真人完成，「发现 → 提交」之间夹着你的手速与停顿，节律不像脚本',
         '<b>附带好处</b>：条件判断有偏差也不会把不想要的座位订下去',
         '<b>代价</b>：需要你 1~2 分钟内回来点一下'],
    warn: '降低的是「被判定为脚本」的概率，不是免除风控。'
  },
  'api|http': {
    tag: '备用', t: '接口读取 + 接口提交（HTTP 直连）',
    body: '读空座和提交预约都由程序直接请求接口，不依赖微信窗口。',
    ul: ['<b>要准备</b>：什么都不用，登录后直接能用',
         '<b>优点</b>：最快、不受窗口影响，不用开微信、不用标定',
         '<b>缺点</b>：请求特征与真实页面点击不同，账号被风控关注时更容易被拦',
         '<b>适合</b>：临时试一次、或还没做标定的时候'],
    warn: '监控期请求全部由程序发出，风控风险最高。'
  },
  'ui|click_auto': {
    tag: '零请求', t: '界面识别 + 微信点击（自动确认）',
    body: '截取微信窗口 → 逐格识别空座 → 点中座位 → 自动点「确认选座」。<b>整个监控过程不向服务器发任何请求</b>。',
    ul: ['<b>要准备</b>：权限 + 该场馆已标定 + <b>整张座位图完整显示在窗口内</b>（不缩放、不遮挡）',
         '<b>优点</b>：风控画像最干净；不依赖登录态接口',
         '<b>缺点</b>：视野被裁就会漏座位；换馆/缩放都要重标；没有接口核对预约结果',
         '<b>冷却更宽松</b>：不请求接口，冷却自动放宽为轮次 ×2、单次时长 ×½（主页那组冷却设置照旧生效）',
         '<b>选座规则与接口模式完全一致</b>：场馆 / 权重 / 目标座位 / 选座条件 / 黑名单都沿用主页那套，无需另外配置',
         '<b>实测</b>：某阅览室 174 个可见座位全部识别正确，单次识别约 130ms'],
    warn: '座位图没显示全时会漏掉右侧座位 —— 开跑前先把窗口拉宽。'
  },
  'ui|click_manual': {
    tag: '零请求 · 最稳', t: '界面识别 + 微信点击（手动确认）',
    body: '截图识别空座 + 点中座位，<b>「确认选座」留给你点</b>；全程零请求，提交动作也是真人做的。',
    ul: ['<b>要准备</b>：权限 + 该场馆已标定 + 座位图完整可见',
         '<b>优点</b>：风控画像最干净的一档 —— 既不请求接口，提交也由你亲手完成',
         '<b>缺点</b>：仍需你及时回来点确认；识别依赖窗口状态',
         '<b>冷却更宽松</b>：不请求接口，冷却自动放宽为轮次 ×2、单次时长 ×½（主页那组冷却设置照旧生效）',
         '<b>选座规则与接口模式完全一致</b>：场馆 / 权重 / 目标座位 / 条件 / 黑名单都沿用主页那套',
         '<b>适合</b>：对风控最敏感、且能守在电脑前的时候'],
    warn: '两条前提同时成立才有意义：整图可见 + 你人在附近。'
  }
};

function wxPaintSeg(){
  // 检测方式变了：主页场馆卡片要跟着更新（界面识别下未标定的置灰）
  if(wxDetectPainted && wxDetect !== wxDetectPainted) loadLibs();
  wxDetectPainted = wxDetect;
  const detTip = $('#segDetectTip');
  const actTip = $('#segActTip');
  document.querySelectorAll('#segDetect button').forEach(function(b){
    b.classList.toggle('on', b.dataset.v === wxDetect);
  });
  document.querySelectorAll('#segAct button').forEach(function(b){
    const off = (wxDetect === 'ui' && b.dataset.v === 'http');
    b.disabled = off;
    b.classList.toggle('on', b.dataset.v === wxAct && !off);
    b.title = off ? '界面识别拿不到接口的登录态，不能直接提交；请选「微信点击」' : '';
  });
  if(detTip){
    detTip.innerHTML = (wxDetect === 'ui')
      ? '截图后逐格判断，<b>监控期不发任何请求</b>；要求座位图完整显示在窗口内，且该场馆已标定。'
      : '每轮向服务器请求座位表，范围全、实现简单；<b>监控期会持续产生请求</b>。';
  }
  if(actTip){
    actTip.innerHTML = (wxAct === 'http')
      ? '由程序直接向接口提交预约，速度最快，但请求特征最容易被识别。'
      : (wxAct === 'click_manual'
        ? '程序点中座位后停下，弹窗提醒你去点「确认选座」—— 提交由真人完成，风控风险更低。'
        : '程序自动点座位并点「确认选座」，全程无需人工介入。');
  }

  const uiHint = $('#uiHint');
  if(uiHint) uiHint.style.display = (wxDetect === 'ui') ? '' : 'none';
  const gHint = $('#grabUiHint');
  if(gHint) gHint.style.display = (wxDetect === 'ui') ? '' : 'none';
  const tip = $('#wxModeTip');
  if(tip) tip.style.display = (wxAct === 'http') ? 'none' : '';

  const m = MODE_DESC[wxDetect + '|' + wxAct];
  const box = $('#modeDesc');
  if(box && m){
    box.innerHTML = '<div class="md-hd">' + m.t + '<span class="md-tag">' + m.tag + '</span></div>'
      + '<div class="md-body">' + m.body + '<ul>' + m.ul.map(function(x){ return '<li>' + x + '</li>'; }).join('') + '</ul>'
      + (m.warn ? '<div class="md-warn">⚠ ' + m.warn + '</div>' : '') + '</div>';
  }
  const now = $('#wxModeNow');
  if(now && m) now.textContent = m.t;
  const msg = $('#wxModeMsg');
  if(msg){
    const n = Object.keys(wxCals || {}).length;
    if(wxAct === 'http'){
      msg.textContent = '这套组合不需要标定和系统权限，登录后即可使用。';
    }else if(wxDetect === 'ui'){
      msg.innerHTML = (n
        ? ('界面识别直接用主页勾选的场馆（当前已标定 <b>' + n + '</b> 个），'
           + '目标座位 / 排号 / 权重 / 黑名单照常生效。')
        : '还没有任何标定 —— 先去<b>「窗口标定」</b>标一个，否则界面识别没得用。');
    }else{
      msg.innerHTML = (n
        ? ('当前已标定 <b>' + n + '</b> 个场馆；没标定的场馆会跳过并报错。')
        : '还没有任何场馆标定 —— 先去「窗口标定」标一个，否则会跳过所有场馆。');
    }
  }
}

async function wxSetMode(detect, act){
  if(detect) wxDetect = detect;
  if(act) wxAct = act;
  wxPaintSeg();
  const d = await api('/api/wx/mode', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({detect: wxDetect, act: wxAct})});
  if(d && d.ok){
    const changed = (wxDetect !== (d.detect || wxDetect));
    wxDetect = d.detect || wxDetect;
    wxAct = (d.act === 'http' && wxDetect === 'ui') ? 'click_auto' : (d.act || wxAct);
    wxPaintSeg();
    if(changed) loadLibs();     // 界面识别下未标定的场馆要变灰
    toast(d.message || '已切换', 2600);
  }else{
    toast((d && d.message) || '切换失败', 3200);
    wxLoad();
  }
}

document.querySelectorAll('#segDetect button').forEach(function(b){
  b.onclick = ()=> wxSetMode(b.dataset.v, null);
});
document.querySelectorAll('#segAct button').forEach(function(b){
  b.onclick = ()=>{
    if(b.disabled) return;
    wxSetMode(null, b.dataset.v);
  };
});

// 开机先把服务端的选座模式同步过来：否则主页面不知道现在是「界面识别」，
// 未标定的场馆不会置灰、提示也不会出现（用户不进设置页就永远对不上）
(async function wxInitMode(){
  try{
    const st = await api('/api/wx/status');
    if(st && st.ok){
      wxDetect = st.detect || wxDetect;
      wxAct = st.act || wxAct;
      if(st.cals) wxCals = st.cals;
      wxPaintSeg();
      await loadLibs();
    }
  }catch(e){}
})();

if($('#setModeItem')) $('#setModeItem').onclick = ()=>{ setView('mode'); wxLoad(); };
if($('#wxModeBack')) $('#wxModeBack').onclick = ()=> setView('menu');
if($('#wxModeGo')) $('#wxModeGo').onclick = ()=>{ setView('mode'); wxLoad(); };
if($('#wxModeToCal')) $('#wxModeToCal').onclick = ()=>{ setView('cal'); wxLoad(); };

// ---------------- 选座成功闹铃 ----------------
let alarmCfg = null;
function alarmLeftTxt(sec){
  sec = Math.max(0, parseInt(sec, 10) || 0);
  const m = Math.floor(sec / 60), s = sec % 60;
  return m ? (m + ' 分 ' + s + ' 秒') : (s + ' 秒');
}
function renderAlarmState(st){
  const el = $('#alarmState'); if(!el) return;
  if(!st || !st.scheduled){
    const c = alarmCfg || {};
    el.textContent = c.enabled
      ? ('当前没有待响的闹铃（已启用：选座成功后 ' + (c.minutes || 10) + ' 分钟响）')
      : '当前没有待响的闹铃（闹铃未启用）';
    el.style.color = '';
    return;
  }
  if(st.ringing){
    el.textContent = '🔔 正在响铃 —— 在提醒卡上点「知道了」或按上面的「取消当前闹铃」即停';
    el.style.color = '#A32D2D';
    return;
  }
  const t = new Date(st.deadline * 1000);
  const p = n => String(n).padStart(2, '0');
  const who = (st.info && (st.info.libname || st.info.seat)) ?
    (' · ' + [st.info.libname, st.info.seat].filter(Boolean).join(' ')) : '';
  el.textContent = '⏰ 闹铃已排定：还有 ' + alarmLeftTxt(st.left)
    + '（' + p(t.getHours()) + ':' + p(t.getMinutes()) + ':' + p(t.getSeconds()) + ' 响）' + who;
  el.style.color = '';
}
async function loadAlarm(){
  try{
    const d = await api('/api/alarm');
    if(!d || !d.ok) return;
    const cfg = d.cfg || {};
    alarmCfg = cfg;
    const snd = $('#alarmSound');
    if(snd && !snd.dataset.done){
      snd.innerHTML = Object.keys(d.sounds || {}).map(function(k){
        return '<option value="' + k + '">' + d.sounds[k] + '</option>';
      }).join('');
      snd.dataset.done = '1';
    }
    $('#alarmMin').value = cfg.minutes || 10;
    $('#alarmSec').value = String(cfg.ring_sec || 20);
    if(snd) snd.value = cfg.sound || 'Submarine';
    $('#alarmEnabled').checked = !!cfg.enabled;
    $('#alarmDialog').checked = cfg.dialog !== false;
    renderAlarmState(d.state);
  }catch(e){}
}
function alarmForm(){
  return { enabled: $('#alarmEnabled').checked,
           minutes: parseInt($('#alarmMin').value, 10) || 10,
           ring_sec: parseInt($('#alarmSec').value, 10) || 20,
           sound: $('#alarmSound').value || 'Submarine',
           dialog: $('#alarmDialog').checked };
}
if($('#setAlarmItem')) $('#setAlarmItem').onclick = ()=>{ setView('alarm'); loadAlarm(); };
if($('#alarmBack')) $('#alarmBack').onclick = ()=> setView('menu');
if($('#alarmSave')) $('#alarmSave').onclick = async ()=>{
  const d = await api('/api/alarm', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({cfg: alarmForm()})});
  if(!d || !d.ok){ toast('保存失败'); return; }
  alarmCfg = d.cfg;
  renderAlarmState(d.state);
  toast(d.cfg.enabled ? ('闹铃已启用：选座成功后 ' + d.cfg.minutes + ' 分钟响')
                      : '闹铃已关闭');
};
if($('#alarmTrySound')) $('#alarmTrySound').onclick = async ()=>{
  const d = await api('/api/alarm/test', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify(Object.assign({mode:'sound'}, alarmForm()))});
  toast(d && d.ok ? '试听中…' : ((d && d.message) || '试听失败'));
};
if($('#alarmTryFull')) $('#alarmTryFull').onclick = async ()=>{
  const d = await api('/api/alarm/test', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify(Object.assign({mode:'full'}, alarmForm()))});
  if(d && d.ok){ toast('8 秒后响一次，想中止就按「取消当前闹铃」'); setTimeout(function(){ loadAlarm(); }, 400); }
  else toast((d && d.message) || '试响失败');
};
if($('#alarmCancelBtn')) $('#alarmCancelBtn').onclick = async ()=>{
  await api('/api/alarm/cancel', {method:'POST'});
  toast('已取消当前闹铃');
  loadAlarm();
};
// 设置页开着时刷新倒计时，响了也能第一时间看到
setInterval(function(){
  const v = $('#setAlarmView');
  if(v && v.style.display !== 'none' && $('#settingsModal').classList.contains('show')){
    api('/api/alarm').then(function(d){ if(d && d.ok) renderAlarmState(d.state); }).catch(function(){});
  }
}, 2000);

// 一键清除所有场馆标定
if($('#wxClearAll')) $('#wxClearAll').onclick = async ()=>{
  const n = Object.keys(wxCals || {}).length;
  const tip = '确定清除全部标定？\n\n'
    + (n ? ('将删除 ' + n + ' 个场馆的坐标映射。') : '当前没有任何标定。')
    + '\n清除后「微信窗口点击」模式会跳过所有场馆，需要重新标定才能用；'
    + 'HTTP 直连不受影响。此操作不可撤销。';
  if(!confirm(tip)) return;
  const d = await api('/api/wx/clear', {method:'POST', headers:{'Content-Type':'application/json'},
    body: '{}'});
  toast((d && d.message) || '已清除', 3600);
  wxCals = {};
  wxLoad(true);
};
if($('#wxCalBack')) $('#wxCalBack').onclick = ()=> setView('menu');
if($('#wxReload')) $('#wxReload').onclick = ()=> wxLoad(true);

if($('#wxVerifyAll')) $('#wxVerifyAll').onclick = async ()=>{
  const d = await api('/api/wx/verify', {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'});
  toast((d && d.message) || '已校验', 3200);
  wxLoad(true);
};

if($('#wxLibList')) $('#wxLibList').addEventListener('click', async function(ev){
  const t = ev.target.closest('button');
  if(!t) return;
  const kCal = t.getAttribute('data-wxcal');
  const kGo = t.getAttribute('data-wxstart');
  const kCancel = t.getAttribute('data-wxcancel');
  const kClear = t.getAttribute('data-wxclear');

  if(kCal){
    const box = $('#wxexp-' + kCal);
    if(box) box.style.display = (box.style.display === 'none' || !box.style.display) ? 'flex' : 'none';
    return;
  }
  if(kCancel){
    const box = $('#wxexp-' + kCancel);
    if(box) box.style.display = 'none';
    return;
  }
  if(kClear){
    if(!confirm('清除这个场馆的标定？')) return;
    const d = await api('/api/wx/clear', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({lib: kClear})});
    toast((d && d.message) || '已清除');
    wxLoad(true);
    return;
  }
  if(kGo){
    const ea = document.querySelector('.wxA[data-lib="' + kGo + '"]');
    const eb = document.querySelector('.wxB[data-lib="' + kGo + '"]');
    const a = ea ? ea.value.trim() : '';
    const b = eb ? eb.value.trim() : '';
    if(!a || !b){ toast('两个座位名都要填'); return; }
    await wxCalOpen(kGo, a, b);
    return;
  }
});


$('#ofSeatInput').addEventListener('keydown', e=>{ if(e.key === 'Enter'){ e.preventDefault(); ofSave(); } });
$('#tmLib').addEventListener('change', ()=>{ loadOfSlots(true); });

$('#btnTomorrow').onclick = ()=> startTomorrow(false);
$('#btnTomorrowNow').onclick = ()=> startTomorrow(true);
async function startTomorrow(now){
  const cond = parseInt($('#tmCond').value,10);
  const body={lib_id:$('#tmLib').value.trim(), seat:listItems('tmSeat').join(' '), at:$('#tmAt').value||'20:10:00', now, fallback:$('#tmFallback').checked,
    cond, cond_val:'', include_nb:true, ban:listItems('tmBan')};
  if(cond===3){
    if(!body.seat){ toast('请填写目标座位（常用座位由排队成功后单独直抢）'); return; }
    body.fallback = true;   // 指定座位包含相邻 4 座改抢
  }
  const d=await api('/api/tomorrow/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  toast(d.ok?'明日预约任务已启动':(d.message||'启动失败'));
}
$('#btnStop').onclick = async ()=>{ await api('/api/stop',{method:'POST'}); toast('已停止'); };
$('#btnTomorrowStop').onclick = async ()=>{ const r=await api('/api/tomorrow/stop',{method:'POST'}); toast(r.ok?'已停止明日预约':(r.message||'停止失败')); };
$('#btnStopAll').onclick = async ()=>{ const r=await api('/api/stop_all',{method:'POST'});  toast(r.ok?(r.message||'已停止所有功能'):(r.message||'停止失败')); };

// ---------------- 邮件通知 ----------------
const NT_PRESETS = {qq:["smtp.qq.com",465,"1"], wechat:["smtp.qq.com",465,"1"], "163":["smtp.163.com",465,"1"], "126":["smtp.126.com",465,"1"], yeah:["smtp.yeah.net",465,"1"], sina:["smtp.sina.com",465,"1"], "139":["smtp.139.com",465,"1"], "189":["smtp.189.cn",465,"1"], aliyun:["smtp.aliyun.com",465,"1"], exmail:["smtp.exmail.qq.com",465,"1"], gmail:["smtp.gmail.com",465,"1"], outlook:["smtp.office365.com",587,"0"], icloud:["smtp.mail.me.com",587,"0"], yahoo:["smtp.mail.yahoo.com",465,"1"], zoho:["smtp.zoho.com",465,"1"], yandex:["smtp.yandex.com",465,"1"], gmx:["smtp.gmx.com",587,"0"]};
const NT_PH = {qq:"your@qq.com", wechat:"your@qq.com", "163":"your@163.com", "126":"your@126.com", yeah:"your@yeah.net", sina:"your@sina.com", "139":"your@139.com", "189":"your@189.cn", aliyun:"your@aliyun.com", exmail:"your@company.com", gmail:"your@gmail.com", outlook:"your@outlook.com", icloud:"your@icloud.com", yahoo:"your@yahoo.com", zoho:"your@zoho.com", yandex:"your@yandex.com", gmx:"your@gmx.com", custom:"your@example.com"};
function ntPh(){ $('#ntSender').placeholder = NT_PH[$('#ntPreset').value] || 'your@example.com'; }
let ntHost = 'smtp.qq.com', ntPort = 465, ntSsl = true;   // 高级项: 由「邮箱预设」决定, UI 不展示
function notifyFormCfg(){
  const em = $('#ntSender').value.trim();
  return {enabled:$('#ntEnabled').checked, host:ntHost, port:ntPort, ssl:ntSsl,
          sender:em, auth_code:$('#ntCode').value.trim(), to:em,
          login_on:$('#ntLoginOn').checked,
          expire_on:$('#ntExpOn').checked,
          expire_min:parseInt($('#ntExpMin').value, 10),
          events:{grab:$('#ntEvGrab').checked, tomorrow:$('#ntEvTomorrow').checked,
                  swap:$('#ntEvSwap').checked,
                  renew:$('#ntEvRenew').checked}};
}
async function loadNotify(){
  try{
    const d = await api('/api/notify'); const c = d.cfg || {};
    $('#ntEnabled').checked = !!c.enabled;
    $('#ntSender').value = c.sender || c.to || '';
    $('#ntCode').value = c.auth_code || '';
    ntHost = c.host || 'smtp.qq.com';
    ntPort = c.port || 465;
    ntSsl = (c.ssl !== false);
    const ev = c.events || {};
    $('#ntEvGrab').checked = ev.grab !== false;
    $('#ntEvTomorrow').checked = ev.tomorrow !== false;
    $('#ntEvSwap').checked = ev.swap !== false;
    $('#ntEvRenew').checked = ev.renew !== false;
    $('#ntLoginOn').checked = !!c.login_on;
    $('#ntExpOn').checked = !!c.expire_on;
    $('#ntExpMin').value = String(c.expire_min || 5);
    let psel = 'custom';
    for(const k in NT_PRESETS){ const p = NT_PRESETS[k];
      if(p[0] === ntHost && String(p[1]) === String(ntPort) && ((p[2] === '1') === ntSsl)){ psel = k; break; } }
    $('#ntPreset').value = psel;
    ntPh();
  }catch(e){}
}
$('#ntPreset').addEventListener('change', ev=>{
  const p = NT_PRESETS[ev.target.value];
  if(p){ ntHost = p[0]; ntPort = parseInt(p[1], 10); ntSsl = (p[2] === '1'); }
  else { toast('自定义：沿用当前服务器设置（如需改动请编辑 ~/.ti_notify-plus31.json）'); }
  ntPh();
});
$('#btnNotifySave').onclick = async ()=>{
  const d = await api('/api/notify', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(notifyFormCfg())});
  toast(d.ok ? '邮件通知配置已保存' : (d.message||'保存失败'));
};
$('#btnNotifyTest').onclick = async ()=>{
  const d = await api('/api/notify/test', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(notifyFormCfg())});
  toast(d.ok ? ('测试邮件已发送：' + (d.message||'')) : ('发送失败：' + (d.message||'未知错误')), 4200);
};

// ---------------- 设置 ----------------
const SET_APP_NAME = '图书馆抢座NEXT __APP_VER__';
const SET_APP_VER = '__APP_VER__';
// 更新日志规则：每次更新须在下方追加条目（难描述的返工修改写「修复了部分问题」）。
const SET_CHANGELOG = [
  ['V0.7', '界面识别与立即抢座完全打通：只换「怎么发现空座」，其余流程一致 —— 权重、目标座位、选座条件、黑名单、仅通知、手动确认全部照常生效；座位名取自本地缓存的座位表，运行时零请求。<br>未登录也能用：主页场馆列表改为显示已标定的场馆（名称取自本地缓存），可直接用界面识别选座；登录后恢复显示账号下的全部场馆与空座数。<br>「选座模式」里不再有「界面识别设置」面板：场馆 / 目标座位 / 排号 / 权重 / 黑名单全部沿用主页，未标定的场馆在主页自动置灰；勾选多个场馆时按页面指纹自动认出微信当前打开的是哪一个。<br>界面识别每轮先点页面右上角「刷新」再截图判断（刷新频率与冷却沿用主页同一套轮询设置），看到的不再是页面几十分钟前的旧快照；页面上方图例的小色块也不再被当成座位。<br>每轮截图都覆盖同名临时文件（不会越跑越多，常驻约 1~2 MB），并在启动与每次开始任务时清掉 6 小时前的旧图；「界面识别」的截图次数/写入量/内存峰值可在 /api/wx/status 查看。<br>退出应用会清掉这些临时截图：正常退出立即清，强制退出由后台服务在 ~30 秒内发现并清理。<br>界面识别点完「确认选座」即结束：不再做拦截检测、不查询预约记录、不再截图，避免额外请求抬高风控；「接口读取 + 微信点击」同样如此，确认选座之后一个补查询都不发。<br>设置新增「选座成功闹铃」：抢到座位（点完确认选座 / 手动确认完成 / 明日预约成功 / 换座成功）后隔 X 分钟响铃，X 由你填（1~180 分钟），响铃时长与铃声可选；响铃时循环播放铃声并弹系统对话框 + 应用内白底提醒卡，点「知道了」立即停铃。<br>界面识别模式下轮询冷却自动放宽：轮次 ×2、单次时长 ×½（接口模式 20 轮 6~10 秒 → 界面识别 40 轮 3~5 秒），少打断、少漏座。<br>修复界面识别下「停止」不够及时：刷新等待、识别、点击各环节都会检查停止信号，点中座位后按停止不会再点确认。'],
  ['V0.6', '新增「纯界面模式（零请求）」：不调用任何接口，直接截取微信窗口 → 识别每个格子是空座还是有人 → 符合条件就点中座位并点「确认选座」。<br>识别按标定网格逐格判定（填充色 + 描边 + 座位号墨迹），实测某阅览室 174 个可见座位全部识别正确、空座精确率 100%、单次识别约 130ms。<br>界面识别最初需要在设置里单独指定场馆与坐标范围（V0.7 起已取消，改为沿用主页的场馆勾选与目标座位）。<br>选座模式改为两步选择：① 怎么发现空座（接口读取 / 界面识别）② 怎么选座与确认（微信点击·自动 / 微信点击·手动 / 接口直接提交），选完自动显示该组合的说明与前提；「界面识别 + 手动确认」是新增组合（零请求且提交由真人完成）。'],
  ['V0.5', '选座模式新增「微信窗口点击 · 手动确认」：立即抢座时程序自动挑座位并在微信里点中它，<b>但不点最后的「确认选座」</b>，而是弹窗加系统通知提醒你手动点一下；点完会自动核对预约结果并更新状态（任务状态显示「待确认」）。<br>手动确认只作用于立即抢座，明日预约 / 换座 / 常用座位仍按所选模式自动提交。<br>默认模式改为「微信窗口点击 · 手动确认」，并在选座模式页排在第一位（全自动点击、HTTP 直连依次在后）。<br>选座模式页新增提示：使用微信窗口模式前，需要先在微信里打开该场馆的座位图并保持不缩放、不遮挡；切到 HTTP 直连该提示自动隐藏。'],
  ['V0.4', '新增「开始监控（仅通知）」：只弹窗提醒，不点座位、不提交预约，扫描不会停；同馆有多个空座时按抢座权重列出最高的 10 个并醒目标注，空座超过 30 个则自动停止监控（停止弹窗同样列出前 10）。<br>设置新增「选座模式」子菜单并排在第一项：默认使用「微信窗口点击」，也可切到 HTTP 直连，页面里说明两种模式的前置条件、优缺点与适用场景。<br>窗口标定新增「清除所有标定」按钮，可一键清空全部场馆的坐标映射。'],
  ['V0.3', '抢座点击的节奏改成随机：看到空座→点座位、点座位→点确认选座之间各有 0.3~0.7 秒不等的停顿，不再每次一样快。<br>点完「确认选座」后改为按实际预约记录判定成败，被风控拦截或被抢先都会明确说明。<br>窗口标定改为在窗口截图里点座位，并自动核对微信当前显示的是否为该场馆。'],
  ['V0.2', '修复了部分UI问题。'],
  ['V0.1', '新增「微信窗口点击」写入方式：读仍走 HTTP，点座位与点确认改在微信窗口里用真实鼠标事件完成。<br>设置里新增坐标标定：选场馆 + 两个座位，在微信座位图上点两下即可，支持校验与清除。<br>「写入方式」可在 HTTP 直连与微信点击之间随时切换，抢座 / 明日预约 / 换座 / 常用座位全部跟随。'],
  ['V5.5', '常用座位改为直接读写官方系统：界面上可设置两个常用座位，改或删都会同步到微信 H5。<br>明日预约排队成功后先用常用座位抢座，抢不到再按选座条件进馆；常规选座只看目标座位。'],
  ['V5.4', '完善了预约流程，降低风控风险。<br>补齐了与官方 H5 一致的请求特征（跨域预检、页面来源、会话标识自动更新），排队请求不再密集重发。'],
  ['V5.3', '优化了明日预约流程。'],
  ['V5.2', '新增 Cookie 到期时间显示。<br>登录失效提醒改为失效前 5 分钟与失效时各提醒一次。'],
  ['V5.1', '自动续预约新增退座后延迟（默认 0.8 秒，可调 0~5 秒）；<br>重约时若座位已被抢或被风控拦截则立即停止。'],
  ['V5.0', '调整了明日抢座流程，降低风控风险。<br>加入了冷却机制。'],
  ['V4.9', '新增开抢校时：启动时自动与时间服务器对时，准点发出排队请求。'],
  ['V4.8', '新增跳转到运行日志功能：页面右侧新增一个可拖动的悬浮按钮，点击即可自动滚动到运行日志位置。'],
  ['V4.7', '新增座位权重：在「设置 → 选座偏好 → 座位权重」打开座位图，按 1–10 给单个座位或框选区域设置权重并保存；立即抢座、明日预约、自动换座都会按新权重挑座，未设置的座位沿用原有默认权重。'],
  ['V4.6', '新增「恢复默认设置」：可清除已保存的目标座位 / 常用座位 / 黑名单座位，或将全部设置（含选座偏好、通知选项）恢复默认。'],
  ['V4.5', '新增座位黑名单：黑名单座位在抢座、明日预约、自动换座时不再被选择。'],
  ['V4.4', '座位图支持点选目标座位。'],
  ['V4.3', '新增座位图：在场馆列表点「座位图」即可查看该场馆实时座位分布；每个座位标注座位号，空闲 / 预约中 / 已占用三色区分，支持缩放与滚动查看。'],
  ['V4.2', '新增「选座偏好 → 场馆偏好」功能并优化了自动换座功能。'],
  ['V4.1', '进一步升级界面：优化字体层级、分组列表与按钮布局；<br>加入更自然的动效、材质。<br>修复了明日抢座功能的部分问题。'],
  ['V4.0', '全新界面，采用绿色主题配色并保留原有布局；<br>优化了视觉、交互与移动端显示。'],
  ['V3.3', '新增了登录方法提示；<br>优化了定时抢明天座位功能，响应速度更快。'],
  ['V3.2', '新增了检测到预约失败后停止操作的功能，降低被风控的风险。'],
  ['V3.1', '轮询间隔采用选定范围内的随机数，降低风控风险；<br>新增到期提醒 / 登录失效提醒（与邮件通知联动）；<br>新增常用座位（按场馆分别保存）；<br>预约计数升级为「成功 / 尝试」双计数并接入风控提醒；<br>新增「设置」栏（关于 / 更新日志）；<br>完善了各模块的停止键；<br>修复了部分问题。'],
  ['V3.0', '新增风控提醒功能；<br>新增邮件通知：抢座 / 预约 / 换座 / 续约成功自动发邮件（支持测试邮件）；<br>新增自动续预约：到期前自动「取消 → 立即重约同一座位」刷新到期时间；<br>自动换座防违规保护由「自动退选」升级为「自动续预约」；<br>修复了部分问题。'],
  ['v2.4', '楼层权重层级调整：按楼层从高到低给基础权重；<br>明日预约改为空座列表直选，不再逐座试探发请求；<br>目标座位视同馆内最高权重。'],
  ['v2.1', '新增自动换座（已预约未签到 / 已签到使用中两种模式）；<br>新增四种选座条件（指定场馆 / 指定排 / 指定座位 / 更好座位）；<br>新增目标座位设定与「同时尝试相邻 4 座」。'],
  ['v2.0 及更早', '免抓包扫码登录（V1.5 起）；<br>查看账号下全部场馆与实时空座；<br>多场馆监控抢座（可指定座位 / 前缀 / 坐标范围）；<br>定时明日预约（默认 20:10:00）；<br>更早为手动 Cookie + GraphQL 接口的原型脚本。']
];
function setView(v){
  $('#setMenuView').style.display = v==='menu' ? '' : 'none';
  $('#setPrefsView').style.display = v==='prefs' ? '' : 'none';
  $('#setAboutView').style.display = v==='about' ? '' : 'none';
  $('#setLogView').style.display = v==='log' ? '' : 'none';
  $('#setResetView').style.display = v==='reset' ? '' : 'none';
  $('#setResetConfirmView').style.display = v==='resetconfirm' ? '' : 'none';
  if($('#setCalView')) $('#setCalView').style.display = v==='cal' ? '' : 'none';
  if($('#setModeView')) $('#setModeView').style.display = v==='mode' ? '' : 'none';
  if($('#setAlarmView')) $('#setAlarmView').style.display = v==='alarm' ? '' : 'none';
}
let resetScope = 'seats';
const RESET_TEXT = {
  seats: {t: '清除座位清单', b: '将清空目标座位、常用座位、黑名单座位，并把场馆偏好与座位权重恢复默认。此操作不可撤销。'},
  all:   {t: '所有设置恢复默认', b: '将清空座位清单，场馆偏好与座位权重恢复默认，轮询间隔、明日触发时间、自动续预约提前量、通知等选项全部恢复默认。此操作不可撤销。'}
};
function showResetConfirm(){
  const c = RESET_TEXT[resetScope] || RESET_TEXT.seats;
  $('#resetConfirmTitle').textContent = c.t;
  $('#resetConfirmBody').textContent = c.b;
  setView('resetconfirm');
}
function resetUiDefaults(){
  const setV = (sel, v)=>{ const el = $(sel); if(el) el.value = v; };
  const setC = (sel, v)=>{ const el = $(sel); if(el) el.checked = v; };
  setV('#grabCond', '1'); if(typeof grabSyncCond === 'function') grabSyncCond();
  setV('#interval', '1');
  setV('#cdEvery', '20'); setV('#cdMin', '6'); setV('#cdMax', '10');
  setC('#grabNB', false);
  setV('#grabRow', '');
  setV('#tmCond', '1'); if(typeof tmSyncCond === 'function') tmSyncCond();
  setV('#tmAt', '20:10');
  setC('#tmFallback', true);
  setV('#swapCond', '4'); if(typeof swapSyncCond === 'function') swapSyncCond();
  setV('#swapInterval', '1.5');
  setV('#swapCdEvery', '20'); setV('#swapCdMin', '6'); setV('#swapCdMax', '10');
  setC('#swapNB', true);
  setV('#swapSeat', '');
  setV('#renewMin', '5');
  setV('#renewGap', '0.8');
  const m1 = document.querySelector('input[name=swapMode][value="1"]');
  if(m1) m1.checked = true;
  ['#wantInput','#banInput','#tmSeatInput','#tmBanInput','#swapWantInput','#swapBanInput']
    .forEach(sel=>{ const el = $(sel); if(el) el.value = ''; });
}
$('#setResetItem').onclick = ()=> setView('reset');
$('#btnResetBack').onclick = ()=> setView('menu');
$('#setResetSeats').onclick = ()=>{ resetScope = 'seats'; showResetConfirm(); };
$('#setResetAll').onclick = ()=>{ resetScope = 'all'; showResetConfirm(); };
$('#btnResetCancel').onclick = ()=> setView('reset');
$('#btnResetConfirm').onclick = async ()=>{
  const d = await api('/api/reset', {method:'POST', headers:{'Content-Type':'application/json'},
    body:JSON.stringify({scope:resetScope})});
  if(!d || !d.ok){ toast((d && d.message) || '操作失败'); return; }
  Object.keys(CHIPLISTS).forEach(k=>{ CHIPLISTS[k].items = []; renderChips(k); });
  try{ loadOfSlots(true); }catch(e){}
  swDraft = {}; swDirtyLibs.clear(); swResetAll = false;
  venuePrefsDirty = false; venuePrefsLoaded = false;
  if(resetScope === 'all'){ resetUiDefaults(); try{ await loadNotify(); }catch(e){} }
  toast(resetScope === 'seats' ? '座位清单已清除' : '所有设置已恢复默认');
  setView('menu');
};
$('#settingsEntry').onclick = ()=>{ setView('menu'); $('#settingsModal').classList.add('show'); };
$('#btnSettingsClose').onclick = ()=>{
  if((venuePrefsDirty || swDirtyLibs.size || swResetAll)
     && !confirm('选座偏好有未保存的修改，确定关闭？')) return;
  $('#settingsModal').classList.remove('show');
};
$('#setAboutItem').onclick = ()=> setView('about');
$('#setLogItem').onclick = ()=>{
  const box = $('#changelogList');
  if(!box.dataset.done){
    box.innerHTML = SET_CHANGELOG.map(function(it){
      return '<div class="clog-item"><div class="clog-v">'+it[0]+'</div><div class="clog-t">'+it[1]+'</div></div>';
    }).join('');
    box.dataset.done = '1';
  }
  setView('log');
};
$('#btnAboutBack').onclick = ()=> setView('menu');
$('#btnLogBack').onclick = ()=> setView('menu');
$('#btnPrefsBack').onclick = ()=> setView('menu');

// ---------------- 场馆偏好 ----------------
let venuePrefsData = [];
let venuePrefsDirty = false, venuePrefsLoaded = false, venuePrefsSaving = false;
const VENUE_TIERS = ['A','B','C'];
function venueEsc(v){
  return String(v == null ? '' : v).replace(/[&<>"']/g, c => (
    {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function venueTierName(t){
  return t === 'A' ? 'A 档（优先）' : t === 'B' ? 'B 档（次选）' : 'C 档（兜底）';
}
function venuePrefsNotice(){
  if(venuePrefsDirty) return '有未保存的修改，点击「保存设置」生效。';
  if(!venuePrefsData.length) return '暂无场馆，请稍后刷新。';
  if(venuePrefsData.every(x => x.closed))
    return '当前无开放场馆，已显示最近一次登录扫描到的全部场馆（闭馆）；调整后请点击「保存设置」。';
  return '场馆列表来自最近一次登录扫描；默认：电子阅览室 3F 为 A，2F 为 B，其余为 C。调整后请点击「保存设置」。';
}
function renderVenuePrefs(){
  const board = $('#venuePrefBoard');
  if(!board) return;
  const saveBtn = $('#btnVenueSave');
  if(saveBtn){
    saveBtn.disabled = !(venuePrefsDirty || swDirtyLibs.size > 0 || swResetAll)
      || venuePrefsSaving || !venuePrefsData.length;
    saveBtn.textContent = venuePrefsSaving ? '保存中…' : '保存设置';
  }
  board.innerHTML = VENUE_TIERS.map(function(t){
    const items = venuePrefsData.filter(x => (x.tier || 'C') === t)
      .sort((a,b) => String(a.name || '').localeCompare(String(b.name || ''), 'zh-CN'));
    const chips = items.length ? items.map(function(x){
      const fl = String(x.floor || '');
      const sub = [x.closed ? '闭馆' : '', fl ? (fl.endsWith('楼') ? fl : fl + ' 楼') : '',
        x.overridden ? '已自定义' : '默认'].filter(Boolean).join(' · ');
      return '<div class="venue-chip" draggable="true" data-lib="' + venueEsc(x.id) + '">'
        + '<div class="nm">' + venueEsc(x.name || x.id) + '</div>'
        + '<div class="fl">' + venueEsc(sub) + '</div>'
        + '<div class="venue-move">' + VENUE_TIERS.map(function(k){
            return '<button type="button" data-move="' + k + '">移到 ' + k + '</button>';
          }).join('') + '</div></div>';
    }).join('') : '<div class="venue-empty">拖到这里</div>';
    return '<div class="venue-col" data-tier="' + t + '">'
      + '<h3>' + t + ' 档 <span class="hint">' + (t === 'A' ? '优先' : t === 'B' ? '次选' : '兜底') + '</span></h3>'
      + '<div class="venue-list">' + chips + '</div></div>';
  }).join('');
}
async function loadVenuePrefs(force){
  const msg = $('#venuePrefMsg');
  if(venuePrefsLoaded && !force){
    renderVenuePrefs();
    if(msg) msg.textContent = venuePrefsNotice();
    syncSwLibs();
    return;
  }
  if(msg) msg.textContent = '加载中…';
  try{
    const d = await api('/api/prefs/venues');
    if(!d.ok) throw new Error(d.message || '读取失败');
    venuePrefsData = d.libs || [];
    venuePrefsLoaded = true;
    venuePrefsDirty = false;
    renderVenuePrefs();
    if(msg) msg.textContent = venuePrefsNotice();
    syncSwLibs();
  }catch(e){
    venuePrefsData = [];
    venuePrefsLoaded = false;
    venuePrefsDirty = false;
    renderVenuePrefs();
    if(msg) msg.textContent = '读取失败：' + (e.message || e);
    syncSwLibs();
  }
}
function moveVenuePref(lib, tier){
  const item = venuePrefsData.find(x => String(x.id) === String(lib));
  if(!item || item.tier === tier) return;
  item.tier = tier;
  item.overridden = tier !== item.default;
  venuePrefsDirty = true;
  renderVenuePrefs();
  const msg = $('#venuePrefMsg');
  if(msg) msg.textContent = venuePrefsNotice();
}
async function saveVenuePrefs(){
  if(venuePrefsSaving) return;
  if(!venuePrefsDirty && !swDirtyLibs.size && !swResetAll){ toast('没有需要保存的修改'); return; }
  const msg = $('#venuePrefMsg');
  venuePrefsSaving = true;
  renderVenuePrefs();
  try{
    if(venuePrefsDirty){
      const venues = {};
      venuePrefsData.forEach(x => { venues[String(x.id)] = x.tier; });
      const d = await api('/api/prefs/venues/save', {method:'POST', headers:{'Content-Type':'application/json'},
        body:JSON.stringify({venues: venues})});
      if(!d.ok) throw new Error(d.message || '场馆偏好保存失败');
      venuePrefsDirty = false;
      venuePrefsData.forEach(x => { x.overridden = x.tier !== x.default; });
    }
    if(swResetAll){
      const r = await api('/api/seatweights/reset', {method:'POST', headers:{'Content-Type':'application/json'},
        body:'{}'});
      if(!r.ok) throw new Error(r.message || '座位权重恢复默认失败');
      swResetAll = false; swDraft = {}; swDirtyLibs.clear();
    }else if(swDirtyLibs.size){
      for(const lib of Array.from(swDirtyLibs)){
        const r = await api('/api/seatweights/save', {method:'POST', headers:{'Content-Type':'application/json'},
          body:JSON.stringify({lib: lib, weights: swDraft[lib] || {}})});
        if(!r.ok) throw new Error(r.message || '座位权重保存失败');
      }
      swDirtyLibs.clear();
    }
    if(msg) msg.textContent = '设置已保存，长期生效。';
    toast('场馆偏好与座位权重已保存');
  }catch(e){
    if(msg) msg.textContent = '保存失败：' + (e.message || e);
    toast('保存失败：' + (e.message || e), 3800);
  }finally{
    venuePrefsSaving = false;
    renderVenuePrefs();
    swSummary();
  }
}
$('#setPrefsItem').onclick = ()=>{ setView('prefs'); loadVenuePrefs(); syncSwLibs(); };
const venueBoard = $('#venuePrefBoard');
if(venueBoard){
  venueBoard.onclick = function(ev){
    const move = ev.target.closest('[data-move]');
    if(move){
      ev.stopPropagation();
      const chip = move.closest('.venue-chip');
      if(chip) moveVenuePref(chip.dataset.lib, move.dataset.move);
      return;
    }
    const chip = ev.target.closest('.venue-chip');
    if(chip){
      const was = chip.classList.contains('active');
      venueBoard.querySelectorAll('.venue-chip.active').forEach(x => x.classList.remove('active'));
      if(!was) chip.classList.add('active');
    }
  };
  venueBoard.addEventListener('dragstart', function(ev){
    const chip = ev.target.closest('.venue-chip');
    if(!chip) return;
    ev.dataTransfer.setData('text/plain', chip.dataset.lib);
    ev.dataTransfer.effectAllowed = 'move';
    chip.classList.add('dragging');
  });
  venueBoard.addEventListener('dragend', function(ev){
    const chip = ev.target.closest('.venue-chip');
    if(chip) chip.classList.remove('dragging');
    venueBoard.querySelectorAll('.venue-col.over').forEach(x => x.classList.remove('over'));
  });
  venueBoard.addEventListener('dragover', function(ev){
    const col = ev.target.closest('.venue-col');
    if(!col) return;
    ev.preventDefault();
    ev.dataTransfer.dropEffect = 'move';
    venueBoard.querySelectorAll('.venue-col.over').forEach(x => { if(x !== col) x.classList.remove('over'); });
    col.classList.add('over');
  });
  venueBoard.addEventListener('dragleave', function(ev){
    const col = ev.target.closest('.venue-col');
    if(col && !col.contains(ev.relatedTarget)) col.classList.remove('over');
  });
  venueBoard.addEventListener('drop', function(ev){
    const col = ev.target.closest('.venue-col');
    if(!col) return;
    ev.preventDefault();
    col.classList.remove('over');
    const lib = ev.dataTransfer.getData('text/plain');
    if(lib) moveVenuePref(lib, col.dataset.tier);
  });
}
$('#btnVenueReset').onclick = ()=>{
  if(!confirm('恢复默认场馆档位与座位权重？点击「保存设置」后生效。')) return;
  venuePrefsData.forEach(x => { x.tier = x.default; x.overridden = false; });
  venuePrefsDirty = true;
  swResetAll = true; swDraft = {}; swDirtyLibs.clear();
  renderVenuePrefs();
  swSummary();
  const msg = $('#venuePrefMsg');
  if(msg) msg.textContent = venuePrefsNotice();
};
$('#btnVenueSave').onclick = saveVenuePrefs;

/* ---------------- 座位图 ---------------- */
let smLib = null, smData = null, smCell = 34;
function smLabel(name, cell){
  const n = String(name || '');
  if(!n) return '';
  if(cell >= 20) return n;                       // 20px 以上显示完整座位名(字号自适应)
  if(cell >= 14) return n.length > 2 ? n.slice(-2) : n;  // 小格子只留末两位
  return '';                                     // 再小就不显示, 靠悬浮/点击查看
}
function smFont(name, cell){
  const n = Math.max(2, String(name || '').length);
  const fit = Math.floor((cell - 5) / (n * 0.62));   // 按字符数估算可用字号
  return Math.max(8, Math.min(12, fit));
}
function smClass(s){
  if(s.type === 2) return 's-table';
  if(s.type === 6) return 's-pillar';
  if(s.st === 1) return 's-free';
  if(s.st === 2) return 's-book';
  return 's-used';
}
const CHIPLISTS = {};
function regList(key, inputSel, chipsSel, emptyText){
  CHIPLISTS[key] = {input: inputSel, chips: chipsSel, empty: emptyText, items: []};
}
function listItems(key){
  return (CHIPLISTS[key] && CHIPLISTS[key].items) || [];
}
function chipEl(text, title, onRemove, red){
  const el = document.createElement('span');
  el.className = 'favchip' + (red ? ' badchip' : '');
  const nm = document.createElement('b'); nm.textContent = text;
  const x = document.createElement('button'); x.textContent = '✕'; x.title = title;
  x.onclick = onRemove;
  el.append(nm, x);
  return el;
}
function renderChips(key){
  const L = CHIPLISTS[key];
  if(!L) return;
  const box = $(L.chips);
  if(!box) return;
  if(!L.items.length){
    box.innerHTML = '<span class="hint" style="margin:0">' + L.empty + '</span>';
    return;
  }
  box.innerHTML = '';
  const isBan = (key === 'ban' || key === 'tmBan' || key === 'swapBan');
  L.items.forEach(v=>{
    box.appendChild(chipEl(v, '移除', ()=>listDel(key, v), isBan));
  });
}
function listAdd(key, vals){
  const L = CHIPLISTS[key];
  if(!L) return 0;
  const seen = new Set(L.items.map(x=>String(x).toUpperCase()));
  let n = 0;
  (Array.isArray(vals) ? vals : [vals]).forEach(v=>{
    const t = String(v == null ? '' : v).trim();
    if(!t || seen.has(t.toUpperCase())) return;
    L.items.push(t); seen.add(t.toUpperCase()); n++;
  });
  if(n){ renderChips(key); saveLists(); }
  return n;
}
function listDel(key, val){
  const L = CHIPLISTS[key];
  if(!L) return;
  L.items = L.items.filter(v=>v !== val);
  renderChips(key);
  saveLists();
}
let saveListsTimer = null;
function saveLists(){
  clearTimeout(saveListsTimer);
  saveListsTimer = setTimeout(async ()=>{
    const payload = {};
    Object.keys(CHIPLISTS).forEach(k=>{ payload[k] = CHIPLISTS[k].items; });
    try{
      await api('/api/lists/save', {method:'POST', headers:{'Content-Type':'application/json'},
        body:JSON.stringify({lists:payload})});
    }catch(e){}
  }, 150);
}
async function loadLists(){
  try{
    const d = await api('/api/lists');
    if(d && d.ok && d.lists){
      Object.keys(CHIPLISTS).forEach(k=>{
        const v = d.lists[k];
        if(Array.isArray(v)) CHIPLISTS[k].items = v.map(x=>String(x).trim()).filter(Boolean);
      });
    }
  }catch(e){}
  Object.keys(CHIPLISTS).forEach(k=>renderChips(k));
}
function bindAdd(key, btnSel){
  const b = $(btnSel), L = CHIPLISTS[key];
  if(!b || !L) return;
  const doAdd = ()=>{
    const raw = String(($(L.input).value) || '').trim();
    if(!raw){ toast('请先输入座位号'); return; }
    const n = listAdd(key, raw.split(/[\s，、]+/).filter(Boolean));
    $(L.input).value = '';
    if(!n) toast('已在列表中');
  };
  b.onclick = doAdd;
  const inp = $(L.input);
  if(inp) inp.addEventListener('keydown', e=>{ if(e.key === 'Enter'){ e.preventDefault(); doAdd(); } });
}
let smCtx = {wantKey:'want', banKey:'ban', fav:false, lib:''};
function wantSeatList(){ return listItems(smCtx.wantKey); }
let smPicked = null;
function smPickSeat(s, el, cv){
  cv.querySelectorAll('.pick').forEach(x=>x.classList.remove('pick'));
  el.classList.add('pick');
  smPicked = {s: s, el: el};
  const nm = String(s.name || '').trim();
  $('#smPick').textContent = (nm || '无名座位') + ' · key ' + s.key + ' · 权重 ' + s.w;
  updateWantBtn();
}
function updateWantBtn(){
  const btn = $('#smSetWant');
  if(!btn) return;
  const s = smPicked && smPicked.s;
  const nm = s ? String(s.name || '').trim() : '';
  const ok = !!nm;
  const favBtn = $('#smAddFav'), banBtn = $('#smAddBan');
  if(favBtn) favBtn.disabled = !ok;
  if(banBtn) banBtn.disabled = !ok;
  if(!ok){
    btn.disabled = true;
    btn.textContent = '设为目标座位';
    return;
  }
  btn.disabled = false;
  btn.textContent = wantSeatList().indexOf(nm) >= 0 ? '取消目标座位' : '设为目标座位';
}
$('#smAddBan').onclick = ()=>{
  const s = smPicked && smPicked.s;
  const nm = s ? String(s.name || '').trim() : '';
  if(!nm){ toast('该座位无座位号, 无法加入黑名单'); return; }
  if(listItems(smCtx.banKey).indexOf(nm) >= 0){ toast(nm + ' 已在黑名单中'); return; }
  listAdd(smCtx.banKey, [nm]);
  if(smPicked && smPicked.el) smApplyMark(smPicked.el, nm);
  toast(nm + ' 已加入黑名单');
};
let smFavSlot = 0;
function smFavSlotSet(i){
  smFavSlot = (i === 1) ? 1 : 0;
  [['#smFavS0', 0], ['#smFavS1', 1]].forEach(function(p){
    const el = $(p[0]);
    if(!el) return;
    const on = (smFavSlot === p[1]);
    el.style.background = on ? 'rgba(60,60,67,.12)' : 'transparent';
    el.style.fontWeight = on ? '700' : '400';
    el.style.borderRadius = '11px';
  });
}
if($('#smFavS0')) $('#smFavS0').onclick = ()=>smFavSlotSet(0);
if($('#smFavS1')) $('#smFavS1').onclick = ()=>smFavSlotSet(1);
$('#smAddFav').onclick = async ()=>{
  const s = smPicked && smPicked.s;
  const nm = s ? String(s.name || '').trim() : '';
  if(!nm){ toast('该座位无座位号, 无法写入常用座位'); return; }
  if(!smCtx.lib){ toast('该入口不支持常用座位'); return; }
  if(ofSlots.some(x=>String(x.seat_key||'') === String((s&&s.key)||''))){ toast(nm + ' 已在官方常用座位中'); return; }
  const slot = smFavSlot === 1 ? 1 : 0;
  const d = await api('/api/oftenseat/set',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({slot, lib:smCtx.lib, seat:nm})});
  if(d && d.ok){
    ofSlots = Array.isArray(d.slots) ? d.slots : [];
    renderOfSlots();
    toast(nm + ' 已写入官方常用座位' + (slot===0?'①':'②'));
  }else toast((d && d.message) || '写入失败');
  if(smPicked && smPicked.el) smApplyMark(smPicked.el, nm);
};
$('#tmSeatmap').onclick = ()=>{
  const lib = ($('#tmLib').value || '').trim();
  if(!lib){ toast('请先选择场馆'); return; }
  openSeatMap(lib, (libNames && libNames[lib]) || '', {wantKey:'tmSeat', banKey:'tmBan', fav:true, lib:lib, plain:true});
};
$('#smSetWant').onclick = ()=>{
  if(!smPicked || !smPicked.s) return;
  toggleWantSeat(smPicked.s, smPicked.el);
  updateWantBtn();
};
function toggleWantSeat(s, el){
  const nm = String(s.name || '').trim();
  const base = (nm || '无名座位') + ' · key ' + s.key + ' · 权重 ' + s.w;
  if(!nm){ $('#smPick').textContent = base + ' · 该座位无座位号, 无法设为目标'; return; }
  const key = smCtx.wantKey;
  if(listItems(key).indexOf(nm) >= 0){
    listDel(key, nm);
    toast(nm + ' 已取消目标座位');
  }else{
    listAdd(key, [nm]);
    toast(nm + ' 已设为目标座位');
  }
  smApplyMark(el, nm);
}
function smMarkOf(nm){
  if(!nm) return '';
  if(listItems(smCtx.banKey).indexOf(nm) >= 0) return 's-ban';
  if(smCtx.fav && ofSlots.some(x=>String(x.info||'').indexOf(nm) >= 0)) return 's-fav';
  if(listItems(smCtx.wantKey).indexOf(nm) >= 0) return 's-want';
  return '';
}
function smApplyMark(el, nm){
  ['s-want','s-fav','s-ban'].forEach(c=>el.classList.remove(c));
  const m = smMarkOf(nm);
  if(m) el.classList.add(m);
}
function renderSeatMap(){
  const cv = $('#smCanvas');
  if(!smData) return;
  smPicked = null;
  const b = smData.bounds, cell = smCell;
  cv.style.width = ((b.x1 - b.x0 + 1) * cell) + 'px';
  cv.style.height = ((b.y1 - b.y0 + 1) * cell) + 'px';
  const frag = document.createDocumentFragment();
  smData.seats.forEach(s=>{
    const d = document.createElement('div');
    const isW = smCtx.mode === 'weight' && s.type === 1;
    const cls = isW ? 's-wt' : ((smCtx.plain && s.type === 1) ? 's-plain' : smClass(s));
    d.className = 'smc ' + cls + (s.type === 1 ? ' s-seat' : '')
      + (isW && smW[String(s.key)] ? ' s-wset' : '');
    d.style.left = ((s.x - b.x0) * cell) + 'px';
    d.style.top = ((s.y - b.y0) * cell) + 'px';
    d.style.width = (cell - 1) + 'px';
    d.style.height = (cell - 1) + 'px';
    const lb = smLabel(s.name, cell);
    if(lb){
      d.textContent = lb;
      d.style.fontSize = smFont(lb, cell) + 'px';
    }
    if(s.type === 1){
      if(isW){
        const wk = String(s.key), uw = smW[wk] || s.sw || 1, col = swColor(uw);
        d.style.background = col[0];
        d.style.color = col[1];
        d.style.borderColor = smW[wk] ? '#27500A' : 'rgba(0,0,0,.12)';
        d.title = s.name + ' · 权重 ' + uw + (smW[wk] ? '（自定义）' : '（默认）');
        d.dataset.key = wk;
      }else{
        d.title = s.name + ' · key ' + s.key;
        smApplyMark(d, String(s.name || '').trim());
        d.onclick = ()=>smPickSeat(s, d, cv);
      }
    }
    frag.appendChild(d);
  });
  cv.innerHTML = '';
  cv.appendChild(frag);
  $('#smZoom').textContent = cell + 'px';
  updateWantBtn();
}
async function loadSeatMap(){
  if(!smLib) return;
  const d = await api('/api/seatmap?lib=' + encodeURIComponent(smLib));
  if(!d.ok){
    $('#smSub').textContent = '';
    $('#smCanvas').style.width = 'auto';
    $('#smCanvas').innerHTML = '<div class="hint">' + (d.message || '加载失败') + '</div>';
    return;
  }
  smData = d;
  $('#smTitle').textContent = d.name;
  $('#smSub').textContent = smCtx.mode === 'weight'
    ? ('共 ' + d.counts.total + ' 座 · 权重编辑')
    : (smCtx.plain
      ? ('共 ' + d.counts.total + ' 座')
      : ('共 ' + d.counts.total + ' 座 · 空闲 ' + d.counts.free
         + ' · 预约中 ' + d.counts.booking + ' · 已占 ' + d.counts.used));
  renderSeatMap();
  $('#smPick').textContent = '点击座位查看信息；选中后点右侧按钮设为目标座位';
  updateWantBtn();
}
async function openSeatMap(libId, libName, ctx){
  smLib = String(libId);
  smData = null;
  smCell = 34;
  smCtx = Object.assign({wantKey:'want', banKey:'ban', fav:false, lib:'', plain:false}, ctx || {});
  const isW = smCtx.mode === 'weight';
  const favChip = $('#smFavChip');
  if(favChip) favChip.style.display = smCtx.fav ? 'flex' : 'none';
  if(smCtx.fav) smFavSlotSet(ofSlots.length < 2 ? ofSlots.length : 0);
  const lgFav = $('#smLgFav');
  if(lgFav) lgFav.style.display = smCtx.fav ? '' : 'none';
  document.querySelectorAll('.smstat').forEach(el=>{ el.style.display = smCtx.plain ? 'none' : ''; });
  const bar = $('#smWeightBar'), lg = document.querySelector('.smlegend'), tip = document.querySelector('.smtip');
  if(bar) bar.style.display = isW ? '' : 'none';
  if(lg) lg.style.display = isW ? 'none' : '';
  if(tip) tip.style.display = isW ? 'none' : '';
  const rl = $('#smReload'); if(rl) rl.style.display = isW ? 'none' : '';
  const cv0 = $('#smCanvas'); if(cv0) cv0.style.touchAction = (isW && smWSel) ? 'none' : 'auto';
  const modal = $('#seatmapModal'); if(modal) modal.style.zIndex = isW ? '25' : '';
  if(isW){
    smW = {}; smWDirty = false;
    if(!swResetAll && swDraft[String(smLib)]){
      smW = Object.assign({}, swDraft[String(smLib)]);
    }else if(!swResetAll){
      try{
        const d = await api('/api/seatweights?lib=' + encodeURIComponent(smLib));
        if(d && d.weights) smW = d.weights;
      }catch(e){}
    }
    swSetBrush(5); swRefreshMsg();
  }
  $('#seatmapModal').classList.add('show');
  $('#smTitle').textContent = libName || '座位图';
  $('#smSub').textContent = '载入中…';
  $('#smCanvas').innerHTML = '';
  loadSeatMap();
}
// ---------------- 座位权重编辑 ----------------
let smW = {}, smWBrush = 5, smWDirty = false, smWSel = true, smWDrag = null;
let swDraft = {}, swDirtyLibs = new Set(), swResetAll = false;
const SW_COLORS = [['#F6FAF0','#1F3D0B'],['#E8F4D6','#1F3D0B'],['#D6EBBA','#1F3D0B'],['#C0DF9A','#1F3D0B'],
  ['#A8D079','#1F3D0B'],['#8DBE5B','#1F3D0B'],['#71A741','#1F3D0B'],['#578E2C','#FFFFFF'],
  ['#3F731C','#FFFFFF'],['#28540F','#FFFFFF']];
function swColor(w){
  const i = Math.min(10, Math.max(1, parseInt(w, 10) || 1)) - 1;
  return SW_COLORS[i];
}
function swCount(){ return Object.keys(smW).length; }
function swRefreshMsg(){
  const el = $('#smWMsg');
  if(el) el.textContent = '已改 ' + swCount() + ' 座；点选座位或拖框批量设置，选「默认」刷子可还原。';
}
function swSetBrush(w){
  smWBrush = w;
  document.querySelectorAll('#smWeightBar .swbtn').forEach(b=>{
    b.classList.toggle('on', String(b.dataset.w) === String(w));
  });
}
function swApply(keys){
  if(!keys || !keys.length) return;
  keys.forEach(k=>{ if(!k) return; if(smWBrush > 0) smW[String(k)] = smWBrush; else delete smW[String(k)]; });
  smWDirty = true;
  renderSeatMap();
  swRefreshMsg();
}
function swMarqueeShow(x0, y0, x1, y1){
  const cv = $('#smCanvas'); if(!cv) return;
  let m = $('#smMarq');
  if(!m){ m = document.createElement('div'); m.id = 'smMarq'; cv.appendChild(m); }
  m.style.left = Math.min(x0, x1) + 'px';
  m.style.top = Math.min(y0, y1) + 'px';
  m.style.width = Math.abs(x1 - x0) + 'px';
  m.style.height = Math.abs(y1 - y0) + 'px';
}
function swMarqueeHide(){ const m = $('#smMarq'); if(m) m.remove(); }
function swDown(e){
  if(smCtx.mode !== 'weight' || !smWSel || !smData) return;
  if(e.button !== undefined && e.button !== 0) return;
  const cv = $('#smCanvas'), r = cv.getBoundingClientRect();
  const t = e.target;
  const seat = (t && t.dataset && t.dataset.key) ? t.dataset.key : '';
  smWDrag = {x0: e.clientX - r.left, y0: e.clientY - r.top, x1: e.clientX - r.left, y1: e.clientY - r.top,
             id: e.pointerId, seat: seat, moved: false};
  try{ cv.setPointerCapture(e.pointerId); }catch(err){}
  e.preventDefault();
}
function swMove(e){
  if(!smWDrag || e.pointerId !== smWDrag.id) return;
  const cv = $('#smCanvas'), r = cv.getBoundingClientRect();
  const px = e.clientX - r.left, py = e.clientY - r.top;
  smWDrag.x1 = px; smWDrag.y1 = py;
  if(Math.abs(px - smWDrag.x0) > 4 || Math.abs(py - smWDrag.y0) > 4) smWDrag.moved = true;
  if(smWDrag.moved) swMarqueeShow(smWDrag.x0, smWDrag.y0, px, py);
  e.preventDefault();
}
function swUp(e){
  if(!smWDrag || e.pointerId !== smWDrag.id) return;
  const d = smWDrag; smWDrag = null;
  swMarqueeHide();
  if(!d.moved){ if(d.seat) swApply([d.seat]); return; }
  if(!smData) return;
  const b = smData.bounds, cell = smCell;
  const cx0 = Math.floor(Math.min(d.x0, d.x1) / cell) + b.x0;
  const cx1 = Math.floor(Math.max(d.x0, d.x1) / cell) + b.x0;
  const cy0 = Math.floor(Math.min(d.y0, d.y1) / cell) + b.y0;
  const cy1 = Math.floor(Math.max(d.y0, d.y1) / cell) + b.y0;
  const keys = smData.seats.filter(s=>s.type === 1 && s.x >= cx0 && s.x <= cx1 && s.y >= cy0 && s.y <= cy1)
                           .map(s=>String(s.key));
  if(!keys.length){ toast('该区域没有座位'); return; }
  swApply(keys);
}
function swSave(){
  if(smCtx.mode !== 'weight') return;
  swDraft[String(smLib)] = Object.assign({}, smW);
  swDirtyLibs.add(String(smLib));
  swResetAll = false;
  smWDirty = false;
  toast('已暂存，回到「选座偏好」点「保存设置」生效');
  $('#seatmapModal').classList.remove('show');
  swSummary();
  renderVenuePrefs();
}
function smCloseModal(){
  if(smCtx.mode === 'weight' && smWDirty && !confirm('权重修改尚未保存，确定关闭？')) return;
  const wasW = smCtx.mode === 'weight';
  smWDirty = false;
  $('#seatmapModal').classList.remove('show');
  if(wasW) swSummary();
}
function syncSwLibs(){
  const sel = $('#swLib'); if(!sel) return;
  const prev = sel.value;
  const libs = (venuePrefsData || []).map(x=>({id:String(x.id), name:(x.name || '') + (x.floor ? '-' + x.floor : '')}));
  if(!libs.length){ sel.innerHTML = '<option value="">（暂无场馆，请先登录）</option>'; }
  else{
    sel.innerHTML = libs.map(l=>'<option value="' + l.id + '">' + l.name + '</option>').join('');
    if(libs.some(l=>l.id === prev)) sel.value = prev;
  }
  swSummary();
}
async function swSummary(){
  const sel = $('#swLib'), box = $('#swSummary');
  if(!sel || !box) return;
  const lib = sel.value;
  if(!lib){ box.textContent = ''; return; }
  if(swResetAll){ box.textContent = '将恢复默认权重（点「保存设置」生效）'; return; }
  if(swDirtyLibs.has(String(lib))){
    box.textContent = '已修改 ' + Object.keys(swDraft[String(lib)] || {}).length
      + ' 个座位的权重（点「保存设置」生效）';
    return;
  }
  try{
    const d = await api('/api/seatweights?lib=' + encodeURIComponent(lib));
    const n = (d && d.count) || 0;
    box.textContent = n ? ('该场馆已自定义 ' + n + ' 个座位的权重') : '该场馆暂未自定义权重（沿用默认权重）';
  }catch(e){ box.textContent = ''; }
}
document.querySelectorAll('#smWeightBar .swbtn').forEach(b=>{
  const w = parseInt(b.dataset.w, 10);
  if(w > 0){
    const c = swColor(w);
    b.style.background = c[0];
    b.style.color = c[1];
    b.style.borderColor = c[0];
  }
  b.onclick = ()=> swSetBrush(w);
});
(function swBuildLegend(){
  const box = $('#smWLegend'); if(!box) return;
  for(let w = 1; w <= 10; w++){
    const c = swColor(w);
    const el = document.createElement('span');
    el.style.cssText = 'height:18px;border-radius:4px;display:flex;align-items:center;'
      + 'justify-content:center;font-size:11px;border:1px solid rgba(0,0,0,.12);'
      + 'background:' + c[0] + ';color:' + c[1];
    el.textContent = String(w);
    box.appendChild(el);
  }
})();
$('#smWSel').onclick = ()=>{
  smWSel = !smWSel;
  $('#smWSel').textContent = '框选：' + (smWSel ? '开' : '关');
  const cv = $('#smCanvas'); if(cv) cv.style.touchAction = smWSel ? 'none' : 'auto';
};
$('#smWClear').onclick = ()=>{ smW = {}; smWDirty = true; renderSeatMap(); swRefreshMsg(); toast('已还原为默认权重，点「保存」生效'); };
$('#smWCancel').onclick = smCloseModal;
$('#smWSave').onclick = swSave;
$('#swLib').onchange = swSummary;
$('#btnSwEdit').onclick = ()=>{
  const sel = $('#swLib');
  const lib = sel && sel.value;
  if(!lib){ toast('请先选择场馆'); return; }
  const nm = sel.options[sel.selectedIndex] ? sel.options[sel.selectedIndex].textContent : '';
  openSeatMap(lib, nm, {mode:'weight', lib: lib});
};
const smCvEl = $('#smCanvas');
if(smCvEl){
  smCvEl.addEventListener('pointerdown', swDown);
  smCvEl.addEventListener('pointermove', swMove);
  smCvEl.addEventListener('pointerup', swUp);
  smCvEl.addEventListener('pointercancel', ()=>{ smWDrag = null; swMarqueeHide(); });
  smCvEl.addEventListener('click', (e)=>{
    if(smCtx.mode !== 'weight' || smWSel) return;
    const t = e.target;
    if(t && t.dataset && t.dataset.key) swApply([t.dataset.key]);
  });
}

$('#smIn').onclick = ()=>{ smCell = Math.min(46, smCell + 4); if(smData) renderSeatMap(); };
$('#smOut').onclick = ()=>{ smCell = Math.max(14, smCell - 4); if(smData) renderSeatMap(); };
$('#smFit').onclick = ()=>{
  if(!smData) return;
  const w = $('#smWrap').clientWidth - 26;
  const cols = smData.bounds.x1 - smData.bounds.x0 + 1;
  if(w > 0 && cols > 0){ smCell = Math.max(10, Math.min(46, Math.floor(w / cols))); renderSeatMap(); }
};
$('#smReload').onclick = ()=>loadSeatMap();
$('#smBack').onclick = smCloseModal;
$('#seatmapModal').onclick = (e)=>{ if(e.target.id === 'seatmapModal') smCloseModal(); };

(async function init(){
  await refreshStatus();
  if($('#loginPill').classList.contains('ok')){ await loadLibs(); } else { await loadOfSlots(true); }
  await refreshMySeat(); restartMySeatTimer();
  loadNotify();
  regList('want', '#wantInput', '#wantChips', '暂无目标座位（可在座位图中点选添加）');
  regList('ban', '#banInput', '#banChips', '暂无黑名单座位');
  regList('tmSeat', '#tmSeatInput', '#tmSeatChips', '暂无目标座位（可在座位图中点选添加）');
  regList('tmBan', '#tmBanInput', '#tmBanChips', '暂无黑名单座位');
  regList('swapWant', '#swapWantInput', '#swapWantChips', '暂无目标座位（可在座位图中点选添加）');
  regList('swapBan', '#swapBanInput', '#swapBanChips', '暂无黑名单座位');
  ['want','ban','tmSeat','tmBan','swapWant','swapBan'].forEach(k=>renderChips(k));
  bindAdd('want','#wantAdd'); bindAdd('ban','#banAdd');
  bindAdd('tmSeat','#tmSeatAdd'); bindAdd('tmBan','#tmBanAdd');
  bindAdd('swapWant','#swapWantAdd'); bindAdd('swapBan','#swapBanAdd');
  await loadLists();
  polling = setInterval(poll, 1000);
})();
// ---------------- 运行日志悬浮跳转 ----------------
(function(){
  const fab = document.getElementById('logFab');
  const box = document.getElementById('consoleBox');
  if(!fab || !box) return;
  const M = 14, KEY = 'tiLogFabPos';
  let drag = false, moved = false, sx = 0, sy = 0, ox = 0, oy = 0;
  let managed = false;

  function clamp(v, lo, hi){ return v < lo ? lo : (v > hi ? hi : v); }
  function place(x, y){
    const w = fab.offsetWidth || 46, h = fab.offsetHeight || 46;
    x = clamp(x, M, Math.max(M, window.innerWidth - w - M));
    y = clamp(y, M, Math.max(M, window.innerHeight - h - M));
    fab.style.left = x + 'px'; fab.style.top = y + 'px'; fab.style.right = 'auto';
    managed = true;
  }
  function reclamp(){
    if(!managed) return;
    place(parseFloat(fab.style.left) || 0, parseFloat(fab.style.top) || 0);
  }
  function save(){
    try{ localStorage.setItem(KEY, JSON.stringify({
      x: parseFloat(fab.style.left) || 0, y: parseFloat(fab.style.top) || 0 })); }catch(e){}
  }
  function jump(){
    const t = box.getBoundingClientRect().top +
      (window.pageYOffset || document.documentElement.scrollTop || 0) - 12;
    try{ window.scrollTo({top: Math.max(0, t), behavior:'smooth'}); }
    catch(e){ window.scrollTo(0, Math.max(0, t)); }
  }

  // 默认位置交给 CSS(right:14px / top:52%)，避免按脚本执行瞬间的视口算死；
  // 只有读过存档或拖动过，才改为按像素定位，并在视口变化时重新夹紧。
  let saved = null;
  try{ saved = JSON.parse(localStorage.getItem(KEY) || 'null'); }catch(e){}
  if(saved && isFinite(saved.x) && isFinite(saved.y)){
    place(saved.x, saved.y);
    setTimeout(reclamp, 300);
  }

  window.addEventListener('resize', reclamp);
  window.addEventListener('orientationchange', function(){ setTimeout(reclamp, 250); });

  fab.addEventListener('pointerdown', function(e){
    e.preventDefault();
    drag = true; moved = false;
    sx = e.clientX; sy = e.clientY;
    const r = fab.getBoundingClientRect();
    ox = r.left; oy = r.top;
    fab.classList.add('dragging');
    try{ fab.setPointerCapture(e.pointerId); }catch(err){}
  });
  fab.addEventListener('pointermove', function(e){
    if(!drag) return;
    const dx = e.clientX - sx, dy = e.clientY - sy;
    if(!moved && Math.abs(dx) + Math.abs(dy) > 4) moved = true;
    if(moved) place(ox + dx, oy + dy);
  });
  fab.addEventListener('pointerup', function(e){
    if(!drag) return;
    drag = false;
    fab.classList.remove('dragging');
    try{ fab.releasePointerCapture(e.pointerId); }catch(err){}
    if(moved) save(); else jump();
  });
  fab.addEventListener('pointercancel', function(){
    drag = false; fab.classList.remove('dragging');
  });
  fab.addEventListener('keydown', function(e){
    if(e.key === 'Enter' || e.key === ' '){ e.preventDefault(); jump(); }
  });
})();

</script>
</body>
</html>"""


def open_standalone(url):
    """优先用 Edge/Chrome 的 --app 模式开独立窗口(独立私有配置, 不混入日常浏览器标签页)。"""
    if sys.platform == "darwin":
        for name in ("Microsoft Edge", "Google Chrome"):
            exe = f"/Applications/{name}.app"
            if not os.path.isdir(exe):
                continue
            profile = os.path.expanduser("~/Library/Application Support/图书馆抢座/webapp-profile")
            try:
                subprocess.Popen(["open", "-n", "-a", exe, "--args",
                                  f"--app={url}", f"--user-data-dir={profile}",
                                  "--no-first-run", "--no-default-browser-check"])
                return True
            except OSError:
                pass
    return False


def main():
    url = f"http://127.0.0.1:{PORT}"
    print(f"网页版 UI 已启动: {url}   (Ctrl+C 退出)")
    try:
        threading.Timer(1.0, lambda:
                        open_standalone(url) or webbrowser.open(url)).start()
    except Exception:
        pass
    threading.Thread(target=_startup_renew_check, daemon=True).start()
    threading.Thread(target=cookie_watch_loop, daemon=True).start()
    app.run(host="127.0.0.1", port=PORT, debug=False, threaded=True)


if __name__ == "__main__":
    try:
        threading.Thread(target=_watch_app_exit, daemon=True).start()
    except Exception:
        pass
    main()
