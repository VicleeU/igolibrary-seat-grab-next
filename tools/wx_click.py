# -*- coding: utf-8 -*-
"""wx_click.py —— 微信窗口的视觉层

职责只有四件：
  1. 找到微信窗口、把它提到最前
  2. 截窗口的图（按窗口 id 截，不受遮挡影响）
  3. 标定「座位坐标 (x,y) → 屏幕点」的线性映射
  4. 按屏幕坐标点击

不碰网络、不碰 GraphQL。所有请求仍由 tigrab 的 HTTP 层发出。

坐标约定：一律用「逻辑点」（左上原点，与 CGEvent 一致）。
Retina 截图是 2 倍像素，内部自己除。
"""

import base64
import glob
import json
import math
import os
import random
import subprocess
import sys
import time

import numpy as np
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.join(HERE, "ScreenTool")
CALIB_FILE = os.path.expanduser("~/.ti_wxcal.json")


class WxError(Exception):
    pass


# ---------------------------------------------------------------- 底层命令
def _run(*args, timeout=120):
    if not os.path.exists(TOOL):
        raise WxError("找不到 ScreenTool，先运行 build_screentool.sh")
    p = subprocess.run([TOOL] + [str(a) for a in args],
                       capture_output=True, text=True, timeout=timeout)
    out = (p.stdout or "").strip()
    if not out:
        raise WxError("ScreenTool 无输出: %s" % (p.stderr or "")[:200])
    try:
        d = json.loads(out.splitlines()[-1])
    except Exception:
        raise WxError("ScreenTool 输出无法解析: %s" % out[:200])
    if not d.get("ok"):
        raise WxError(d.get("error") or "ScreenTool 失败")
    return d


def perms():
    """返回 {screen: 屏幕录制, accessibility: 辅助功能, scale: 缩放, main: 主屏}"""
    return _run("perms")


def request_perms(kind="all"):
    """主动向系统请求权限：只有调 request 系列 API，本程序才会出现在设置列表里。

    kind: "all" | "screen" | "ax"
    """
    return _run("request", kind, timeout=120)


def require_perms(need_click=True):
    p = perms()
    miss = []
    if not p.get("screen"):
        miss.append("屏幕录制")
    if need_click and not p.get("accessibility"):
        miss.append("辅助功能")
    if miss:
        raise WxError(
            "缺少系统权限：%s\n"
            "  设置 → 窗口标定 → 点「请求权限」，勾选后会自动变绿" % "、".join(miss))
    return p


def windows():
    return _run("windows").get("windows") or []


def find_wechat(min_w=300):
    """找微信**主窗口**：owner 含「微信 / WeChat」，窗口足够大，取面积最大的那个。"""
    cand = [w for w in windows()
            if ("微信" in w["owner"] or "WeChat" in w["owner"])
            and w["w"] >= min_w and w["h"] >= 400 and w.get("layer") == 0]
    if not cand:
        cand = [w for w in windows()
                if ("微信" in w["owner"] or "WeChat" in w["owner"]) and w["w"] >= min_w]
    if not cand:
        raise WxError("没找到微信窗口（微信是不是没开窗口？）")
    # 主窗口叫「微信」，辅助窗口叫「微信 (窗口)」；优先主窗口，再按面积
    def rank(w):
        nm = (w.get("name") or "").strip()
        exact = 0 if nm in ("微信", "WeChat", "Weixin") else 1
        return (exact, -(w["w"] * w["h"]))
    cand.sort(key=rank)
    return cand[0]


# 微信主窗口的标题就这几个；网页窗口的标题不是它们（实测微信内置浏览器
# 那个窗口叫「微信 (窗口)」，所以这里只把纯「微信」当主窗口）
MAIN_TITLES = ("微信", "WeChat", "Weixin", "WeChatMainWindow", "微信主窗口")


def wechat_windows(min_w=280, min_h=320):
    """微信进程下的所有正常窗口（主窗口 + 内嵌浏览器弹出的网页窗口）。"""
    out = []
    for w in windows():
        o = w.get("owner") or ""
        if not ("微信" in o or "WeChat" in o or "Weixin" in o):
            continue
        if w.get("layer") != 0:
            continue
        if w["w"] < min_w or w["h"] < min_h:
            continue
        out.append(w)
    return out


def is_page_window(w):
    """判断是不是「微信内置浏览器」弹出的那个网页窗口。

    实测：微信主窗口标题就是「微信」，而它内嵌浏览器弹出来的那个窗口叫
    「微信 (窗口)」。所以只要不是纯「微信/WeChat/Weixin」，就按网页窗口对待
    （宁可认错——认错了界面上的截图一眼就能看出来，可以手动指定）。
    """
    nm = (w.get("name") or "").strip()
    if not nm:
        return False
    return nm not in MAIN_TITLES


def find_page_window(prefer_id=None, need_click=True):
    """定位「座位图所在的那个窗口」——优先微信内嵌浏览器的网页窗口。

    prefer_id：标定时记下的窗口 id，还活着就直接用（最稳）。
    """
    cands = wechat_windows()
    if not cands:
        if need_click:
            raise WxError("没找到微信窗口（微信是不是没开？）")
        return find_wechat()
    if prefer_id:
        for w in cands:
            if int(w["id"]) == int(prefer_id):
                return w
    pages = [w for w in cands if is_page_window(w)]
    if pages:
        # CGWindowList 是从前到后给的，第一个就是最靠前的那个网页窗口
        return pages[0]
    if not need_click:
        # 截图/标定这类场景：认不出来就用最前面那个，用户从截图上立刻能看出来
        return cands[0]
    raise WxError("没找到微信里的网页窗口：先在微信里点开场馆链接，"
                  "等它弹出网页窗口（座位图开在那个窗口里）再试")


def window_by_id(wid):
    """按窗口 id 找窗口（不限属主：网页窗口未必挂在「微信」名下）。"""
    if not wid:
        return None
    try:
        wid = int(wid)
    except Exception:
        return None
    for w in windows():
        if w.get("layer") != 0:
            continue
        if int(w["id"]) == wid:
            return w
    return None


def resolve_win(cal=None, prefer_id=None, strict=False):
    """统一定位：标定里记了窗口 id 且还活着 → 用它；否则重新找网页窗口。

    窗口 id 会变（关掉重开页面、重启微信），这时不能直接报错：用标定里存的
    页面指纹把「同一个页面」找回来，并就地更新 cal["win"]，免得每次都重新扫。

    strict=True 且连指纹都对不上时直接报错，绝不猜一个窗口去点 ——
    猜错就会把座位点到别的窗口里，比报错糟糕得多。
    """
    wid = prefer_id
    if wid is None and cal:
        wid = (cal.get("win") or {}).get("id")
    w = window_by_id(wid) if wid else None
    if w:
        return w
    if cal and cal.get("sig"):
        for cand in wechat_windows():
            try:
                im, _sc = grab_window(cand, "/tmp/wx_find.png")
            except WxError:
                continue
            same, _why = page_sig_score(cal.get("sig"), im)
            if same:
                cal["win"] = {"id": cand["id"], "x": cand["x"], "y": cand["y"],
                              "w": cand["w"], "h": cand["h"],
                              "title": (cand.get("name") or "").strip()}
                return cand
    if wid and strict:
        raise WxError("标定时用的那个网页窗口不在了，而且当前微信里也没有同一个场馆的页面，"
                      "请重新打开座位图（必要时重新标定）")
    return find_page_window()


def topmost_at(x, y):
    """(x,y) 这一点最上面是哪个窗口（只看普通窗口层）。列表是从前到后的顺序。"""
    for w in windows():
        if w.get("layer") != 0:
            continue
        if w["x"] <= x <= w["x"] + w["w"] and w["y"] <= y <= w["y"] + w["h"]:
            return w
    return None


# 本程序自己的窗口（点击不能被它截走）
SELF_OWNERS = ("图书馆抢座", "tigrab", "ScreenTool", "seatwindow", "SeatWindow")


def window_containing_points(p1, p2, min_w=240, min_h=240):
    """两个点击点一定在同一个窗口里 —— 反过来用它校正「目标窗口」。

    微信主窗口和它弹出的网页窗口标题往往拉不开差距（都叫「微信」/「微信 (窗口)」），
    但用户点的那两个座标必然落在座位图那个窗口内。
    优先在微信的窗口里找；找不到再退到任意窗口（网页窗口有可能挂在别的进程下）。
    """
    pts = [(float(p1["x"]), float(p1["y"])), (float(p2["x"]), float(p2["y"]))]
    allw = [w for w in windows()
            if w.get("layer") == 0 and w["w"] >= min_w and w["h"] >= min_h
            and not any(s in (w.get("owner") or "") for s in SELF_OWNERS)
            and all(w["x"] <= x <= w["x"] + w["w"] and w["y"] <= y <= w["y"] + w["h"]
                    for x, y in pts)]
    if not allw:
        return None
    wx = [w for w in allw if ("微信" in (w.get("owner") or "")
                              or "WeChat" in (w.get("owner") or ""))]
    pool = wx or allw
    pool.sort(key=lambda w: w["w"] * w["h"])
    return pool[0]


def ensure_clickable(win, x, y, log=print, timeout=2.0, stop=None):
    """保证 (x,y) 这一点最上面就是目标窗口，必要时把本程序藏一下。

    返回 ("ok"|"hid"|"blocked", 阻断窗口)。真实环境里用户往往把本程序窗口摆在
    微信前面看日志，那样点击就落到自己界面上 —— 这里临时把本程序隐藏，点完再
    显示回来。
    """
    deadline = time.time() + timeout
    while True:
        if stop is not None and stop.is_set():
            return "stopped", None
        top = topmost_at(x, y)
        if top and int(top["id"]) == int(win["id"]):
            return "ok", top
        if top is not None and any(s in (top.get("owner") or "") for s in SELF_OWNERS):
            # 被自己挡住 → 藏起来点，点完恢复
            try:
                _run("hideown")
                top2 = topmost_at(x, y)
                if top2 and int(top2["id"]) == int(win["id"]):
                    return "hid", top2
            except WxError:
                raise
            try:
                _run("showown")
            except WxError:
                pass
            return "blocked", top2 if top2 else top
        try:
            _run("activate", win["pid"])
            _run("raisewin", win["pid"], win["id"])
        except WxError:
            pass
        if time.time() > deadline:
            return "blocked", top
        time.sleep(0.08)


# ---------------------------------------------------------------- 拟人停顿
# 两段动作各自留一点"人味"的停顿，但每段总时长（含准备动作）硬压在 SEG_BUDGET 内：
#   A 段 = 发现空座 → 点中座位
#   B 段 = 点中座位 → 点确认选座
# 用 Beta 分布而不是「均匀 + 截断」：均匀是平顶直方图，截断会在上限堆一个尖峰，
# 两者都太像机器；Beta(2.2,3.2) 在区间内右偏、两端密度趋零。
SEG_BUDGET = 0.70
CLICK_SETTLE = 0.16          # 点完座位后只等页面重绘，不再当"思考时间"


def _pause(seg_start, reserve=0.30, shape=(2.2, 3.2)):
    """在本段剩余预算内取一个右偏的停顿时长（秒），保证整段 ≤ SEG_BUDGET。"""
    left = SEG_BUDGET - (time.time() - seg_start) - 0.05   # 预留 50ms 给最后那一下点击
    if left <= 0.02:
        return 0.0
    u = random.betavariate(shape[0], shape[1])
    return max(0.0, min(reserve * (0.4 + 0.6 * u), left))


def human_lead(seg_start):
    """A 段：看到空座 → 手落到座位。"""
    return _pause(seg_start, reserve=0.30, shape=(2.2, 3.2))


def human_move(seg_start, seat_xy, btn_xy):
    """B 段：鼠标从座位挪到屏幕底部的确认按钮，距离越远停顿越长、越靠上限。"""
    dist = math.hypot(float(seat_xy[0]) - float(btn_xy[0]),
                      float(seat_xy[1]) - float(btn_xy[1]))
    d = min(1.0, dist / 900.0)
    return _pause(seg_start, reserve=0.18 + 0.16 * d, shape=(2.2, 3.2))


def focus(win):
    """把「这一个」窗口提到最前。

    activate 只能把应用主窗口提到前面，微信内置浏览器是另一个窗口，必须用
    AX 的 raise 动作精确抬起 —— 否则点击永远落在别的窗口上。
    这里只等很短一下，真正的"到没到最前"由 ensure_clickable 按坐标校验（会重试）。
    """
    try:
        _run("activate", win["pid"])
    except WxError:
        pass
    try:
        _run("raisewin", win["pid"], win["id"])
    except WxError:
        pass
    time.sleep(0.04)
    return True


def click_at(x, y, double=False, pid=None):
    """点屏幕坐标。给了 pid 就按进程投递 —— 窗口被别的 App 挡住也点得中。"""
    args = ["click", round(x), round(y)]
    if double:
        args.append("--double")
    if pid:
        args += ["--pid", str(int(pid))]
    return _run(*args)


def pick_point():
    """等用户用鼠标点一下，返回该点的逻辑坐标。"""
    return _run("pick", timeout=130)


# ---------------------------------------------------------------- 截图
# 截图统计 & 临时文件（给「界面识别会写多少东西」留个可查的数）
SHOT_STATS = {"n": 0, "bytes": 0, "ts": 0.0}
# 程序自己写在 /tmp 的所有临时图（都按固定名字覆盖写，数量不随运行时长增长）
TEMP_PAT = ("wx_*.png", "tigrab_cal*.png", "tigrab_shot_*.png", "seatvision_shot.png")


def shot_stats():
    """最近一段时间的截图次数与写入量（进程内累计，重启清零）。"""
    d = dict(SHOT_STATS)
    return {"n": d["n"], "mb": round(d["bytes"] / 1048576.0, 2),
            "temp_mb": round(_temp_bytes() / 1048576.0, 2),
            "temp_files": len(_temp_files())}


def _temp_files():
    out = set()          # 用集合去重，避免同一文件被多个通配命中
    for pat in TEMP_PAT:
        try:
            out.update(glob.glob(os.path.join("/tmp", pat)))
        except Exception:
            pass
    return sorted(out)


def _temp_bytes():
    n = 0
    for f in _temp_files():
        try:
            n += os.path.getsize(f)
        except OSError:
            pass
    return n


def purge_temp(max_age=6 * 3600):
    """删掉自己产生的旧截图（默认 6 小时前）。

    截图每次都是覆盖同一个文件名，所以数量不涨；这里清的是「以前运行留下的」，
    免得换过窗口 id 的旧图一直躺在 /tmp 里。
    """
    killed = 0
    now = time.time()
    for f in _temp_files():
        try:
            if now - os.path.getmtime(f) > max_age:
                os.remove(f); killed += 1
        except OSError:
            pass
    return killed


def grab_window(win, path=None):
    """按窗口 id 截图，返回 (PIL.Image, scale)。不受遮挡影响。"""
    path = path or os.path.join("/tmp", "wx_%d.png" % win["id"])
    if os.path.exists(path):
        os.remove(path)
    try:
        _run("shotwin", win["id"], path)
    except WxError:
        # 回退：按区域截（此时必须没被遮挡）
        _run("shot", win["x"], win["y"], win["w"], win["h"], path)
    im = Image.open(path)
    im.load()
    scale = im.size[0] / float(win["w"])
    try:
        _sz = os.path.getsize(path)
    except OSError:
        _sz = 0
    if not SHOT_STATS["ts"]:
        SHOT_STATS["ts"] = time.time()
    SHOT_STATS["n"] += 1
    SHOT_STATS["bytes"] += _sz
    return im, scale


def grab_region(win, x, y, w, h):
    path = "/tmp/wx_region.png"
    if os.path.exists(path):
        os.remove(path)
    _run("shot", x, y, w, h, path)
    im = Image.open(path)
    im.load()
    return im


# ---------------------------------------------------------------- 确认按钮：颜色定位
BTN_RGB = (61, 155, 254)        # .footer .btn { background:#3d9bfe }


def find_confirm_btn(win, tol=26, bottom_ratio=0.30, min_px=4000, min_w_ratio=0.35):
    """在窗口底部找「确认选座」蓝色按钮，返回屏幕逻辑坐标 (x, y) 或 None。

    不依赖标定：按钮是页面底部固定的蓝块。注意官方页面的蓝是 #5899F7
    （88,153,247），跟旧的 #3d9bfe 差了 27 个色阶，写死旧值会直接找不到按钮。
    这里按「蓝得非常蓝 + 横向够宽」判定，避免把图标、链接误认成按钮。
    """
    im, scale = grab_window(win, "/tmp/wx_btn.png")
    W, H = im.size
    top = int(H * (1 - bottom_ratio))
    arr = np.asarray(im.crop((0, top, W, H)).convert("RGB")).astype(np.int16)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    mask = (b >= 200) & ((b - r) >= 90) & (g >= 120) & (g <= 195)
    n = int(mask.sum())
    if n < min_px:
        return None
    ys, xs = np.nonzero(mask)
    if (xs.max() - xs.min()) < W * min_w_ratio:
        return None
    cx = (xs.min() + xs.max()) / 2.0 / scale + win["x"]
    cy = (ys.min() + ys.max()) / 2.0 / scale + top / scale + win["y"]
    return (cx, cy)


def page_toast(win):
    """页面中央有没有冒出深色提示条（比如「检测到访问行为异常，请求已拦截」）。"""
    try:
        im, scale = grab_window(win, "/tmp/wx_toast.png")
    except WxError:
        return False
    W, H = im.size
    box = im.crop((int(W * 0.18), int(H * 0.40), int(W * 0.82), int(H * 0.62))).convert("RGB")
    a = np.asarray(box).astype(np.int16)
    dark = ((a[:, :, 0] < 135) & (a[:, :, 1] < 135) & (a[:, :, 2] < 135))
    return float(dark.mean()) > 0.06


def btn_visible(win):
    try:
        return find_confirm_btn(win) is not None
    except Exception:
        return False


# 页面上座位格子的底色 → 状态
SEAT_COLORS = {
    "red": (227, 119, 115),      # 有人
    "orange": (240, 160, 91),    # 监督
    "green": (108, 175, 122),    # 已选（已预约成功）
    "gray": (218, 218, 218),     # 暂离
    "blue": (88, 153, 247),      # 点中/待确认（选中后格子变蓝）
}


def seat_state(im, scale, win, sx, sy, r=5):
    """看某个座位格子现在什么底色 —— 选中是 green，有人是 red。

    底部「确认选座」按钮是一直存在的（没选座也在），所以不能用它判断有没有点中；
    座位格子本身的颜色才是可靠信号。
    """
    px, py = (sx - win["x"]) * scale, (sy - win["y"]) * scale
    rr = r * scale / 2.0
    box = im.crop((int(px - rr), int(py - rr), int(px + rr), int(py + rr))).convert("RGB")
    a = np.asarray(box).astype(np.int16).reshape(-1, 3)
    if a.size == 0:
        return "unknown"
    for name, rgb in SEAT_COLORS.items():
        d = np.abs(a - np.array(rgb, dtype=np.int16))
        if ((d[:, 0] <= 18) & (d[:, 1] <= 18) & (d[:, 2] <= 18)).mean() > 0.30:
            return name
    if (a.mean(axis=1) > 246).mean() > 0.55:
        return "white"
    return "other"


# ---------------------------------------------------------------- 标定
def load_cals():
    """返回 {lib_id(str): cal}。兼容旧的单场馆格式（顶层直接是 ax/bx）。"""
    if not os.path.exists(CALIB_FILE):
        return {}
    try:
        d = json.load(open(CALIB_FILE, encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(d, dict):
        return {}
    if isinstance(d.get("libs"), dict):
        return {str(k): v for k, v in d["libs"].items()}
    if d.get("ax") is not None:
        return {str(d.get("lib_id") or "0"): d}
    return {}


def load_calib(lib_id=None):
    """lib_id 给定时返回该场馆的标定；不给则返回全部（dict）。"""
    cals = load_cals()
    if lib_id is None:
        return cals
    return cals.get(str(lib_id))


def save_calib(cal):
    """按 cal["lib_id"] 写入，其它场馆的标定保持不动。"""
    cals = load_cals()
    cals[str(cal["lib_id"])] = cal
    json.dump({"version": 2, "libs": cals},
              open(CALIB_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    return cal


def remove_calib(lib_id=None):
    """lib_id 给定时只删那个场馆；不给则全清。"""
    if lib_id is None:
        if os.path.exists(CALIB_FILE):
            os.remove(CALIB_FILE)
        return
    cals = load_cals()
    cals.pop(str(lib_id), None)
    json.dump({"version": 2, "libs": cals},
              open(CALIB_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=2)


def page_sig(im):
    """页面「身份指纹」：标题栏文字的形态 + 灰度缩略图。

    座位图页面顶部永远是「<场馆名>」，同一场馆字符数固定、位置固定；换场馆
    （电子阅览室 5 字 vs 自然科学阅览室B区 9 字）宽度就完全不同。不用 OCR
    也能判断「现在开着的到底是不是标定时那个场馆」。
    """
    W, H = im.size
    g = im.convert("L")
    band = g.crop((int(W * 0.18), int(H * 0.075), int(W * 0.82), int(H * 0.165)))
    a = np.asarray(band).astype(np.float32)
    if a.size == 0:
        return None
    dark = a < 110
    cols = np.nonzero(dark.any(axis=0))[0]
    tw = float(cols.max() - cols.min()) / max(1, a.shape[1]) if cols.size else 0.0
    small = np.asarray(band.resize((96, 12), Image.LANCZOS)).astype(np.float32)
    small = (small - small.mean()) / (small.std() + 1e-6)
    return {"tw": round(tw, 4),
            "fp": base64.b64encode(small.astype(np.float16).tobytes()).decode()}


def page_sig_score(sig, im):
    """返回 (是否同一页, 说明)。sig 为空视为「没记录」，放行。"""
    if not sig or not sig.get("fp"):
        return True, "无指纹"
    cur = page_sig(im)
    if not cur:
        return True, "取不到指纹"
    try:
        old = np.frombuffer(base64.b64decode(sig["fp"]), dtype=np.float16).astype(np.float32)
        new = np.frombuffer(base64.b64decode(cur["fp"]), dtype=np.float16).astype(np.float32)
        ncc = float(np.dot(old, new) / max(len(old), 1))
    except Exception:
        return True, "指纹解析失败"
    tw0, tw1 = float(sig.get("tw") or 0), float(cur["tw"] or 0)
    dt = abs(tw1 - tw0) / max(tw0, 1e-3)
    if tw0 > 0 and dt > 0.18:
        return False, "标题宽度 %.0f%% → %.0f%%，不是同一个场馆" % (tw0 * 100, tw1 * 100)
    if ncc < 0.70:
        return False, "标题图案差异过大 (NCC %.2f)" % ncc
    return True, "NCC %.2f" % ncc


def cell_present(im, scale, win, sx, sy, r=6):
    """(sx,sy) 附近是不是一个座位格子（白底格子有边框，纯空白处全白）。

    用来兜住「映射算错、点到空白」这种失败：真正点中座位时，周围一定有
    边框/文字/底色这些非纯白像素。
    """
    px, py = (sx - win["x"]) * scale, (sy - win["y"]) * scale
    box = im.crop((int(px - r), int(py - r), int(px + r), int(py + r))).convert("L")
    a = np.asarray(box)
    if a.size == 0:
        return False
    non_white = float((a < 246).mean())
    return non_white > 0.10


def _avg_rgb(im, scale, sx, sy, win, r=4):
    px = int((sx - win["x"]) * scale)
    py = int((sy - win["y"]) * scale)
    W, H = im.size
    box = im.crop((max(0, px - r), max(0, py - r),
                   min(W, px + r), min(H, py + r))).convert("RGB")
    n = 0
    s = [0, 0, 0]
    for p in box.getdata():
        s[0] += p[0]; s[1] += p[1]; s[2] += p[2]
        n += 1
    return [round(c / max(1, n)) for c in s]


def verify(cal, log=print):
    """检查窗口几何与页面是否还是标定时的样子。返回 (ok, 原因)。"""
    if abs(float(cal.get("ax") or 0)) < 5e-4 or abs(float(cal.get("ay") or 0)) < 5e-4:
        return False, "标定数据无效（缩放系数为 0，说明标定时两次点到了同一处），请重新标定"
    try:
        win = resolve_win(cal, strict=True)
    except WxError as e:
        return False, str(e)
    w0 = cal.get("win") or {}
    for k in ("w", "h"):
        if abs(win[k] - w0.get(k, 0)) > 4:
            return False, "标定用的窗口大小变了（%s: %.0f → %.0f），请重新标定" % (
                k, w0.get(k, 0), win[k])
    im, scale = grab_window(win)
    same, why = page_sig_score(cal.get("sig"), im)
    if not same:
        return False, ("微信现在显示的不是这个场馆的座位图（%s），"
                       "请先在微信里切到该场馆再抢座" % why)
    for i, a in enumerate(cal.get("anchors") or []):
        if not cell_present(im, scale, win, a["sx"], a["sy"]):
            return False, ("锚点 %d 位置现在是空白（座位图不在这个位置了），请重新标定" % (i + 1))
    return True, "ok"


def save_calib_from_points(lib_id, seat_a, seat_b, p1, p2, win=None):
    """用两对 (座位坐标, 屏幕点) 解线性映射并存盘。

    seat_a / seat_b: {"name","x","y"}；p1 / p2: (屏幕x, 屏幕y)。
    webui 的标定 UI 分两步拿 p1/p2，拿到后调这个函数。
    """
    win = win or find_page_window()
    xa, ya = float(seat_a["x"]), float(seat_a["y"])
    xb, yb = float(seat_b["x"]), float(seat_b["y"])
    if abs(xb - xa) < 0.5 or abs(yb - ya) < 0.5:
        raise WxError("这两个座位的 x 或 y 相同，请选对角线上的两个（同一排最左和最右）")

    # 两次点击必须真的落在两个不同的位置，否则算出来 ax=ay=0，
    # 所有座位都会映射到同一个点（表现就是「怎么点都没反应」）
    gap = ((float(p2[0]) - float(p1[0])) ** 2 + (float(p2[1]) - float(p1[1])) ** 2) ** 0.5
    if gap < 8:
        raise WxError("两次点在同一个位置了（%.0f, %.0f），请重新标定：两个座位各点一次"
                      % (float(p1[0]), float(p1[1])))

    ax = (p2[0] - p1[0]) / (xb - xa)
    bx = p1[0] - ax * xa
    ay = (p2[1] - p1[1]) / (yb - ya)
    by = p1[1] - ay * ya
    if abs(ax) < 5e-4 or abs(ay) < 5e-4:
        raise WxError("标定失败：算出的缩放系数接近 0（x %.4f / y %.4f），请重新标定" % (ax, ay))

    im, scale = grab_window(win)
    cal = {
        "lib_id": int(lib_id),
        "ts": int(time.time()),
        "win": {"id": win["id"], "x": win["x"], "y": win["y"], "w": win["w"], "h": win["h"],
                "title": (win.get("name") or "").strip()},
        "ax": ax, "bx": bx, "ay": ay, "by": by,
        "sig": page_sig(im),
        "anchors": [
            {"name": seat_a.get("name"), "x": xa, "y": ya, "sx": p1[0], "sy": p1[1],
             "rgb": _avg_rgb(im, scale, p1[0], p1[1], win)},
            {"name": seat_b.get("name"), "x": xb, "y": yb, "sx": p2[0], "sy": p2[1],
             "rgb": _avg_rgb(im, scale, p2[0], p2[1], win)},
        ],
    }
    save_calib(cal)
    return cal


def calibrate(lib_id, seat_a, seat_b, log=print):
    """交互标定：在终端里等用户点两下（webui 走 save_calib_from_points）。

    seat_a / seat_b: (name, x, y)
    """
    (na, xa, ya), (nb, xb, yb) = seat_a, seat_b
    if abs(xb - xa) < 0.5 or abs(yb - ya) < 0.5:
        raise WxError("这两个座位的 x 或 y 相同，请选对角线的两个（比如同一排最左和最右各一个）")

    win = find_page_window()
    focus(win)
    log("窗口: %s「%s」%.0fx%.0f @ (%.0f,%.0f)" % (
        win["owner"], (win.get("name") or "").strip(), win["w"], win["h"], win["x"], win["y"]))
    log("请确认座位图就开在这个网页窗口里（不要缩放、不要左右拖动）")

    pts = []
    for nm in (na, nb):
        log(">>> 现在用鼠标点击「%s」这个座位 …" % nm)
        p = pick_point()
        log("    记到 (%.0f, %.0f)" % (p["x"], p["y"]))
        pts.append((p["x"], p["y"]))
        time.sleep(0.3)

    cal = save_calib_from_points(
        lib_id,
        {"name": na, "x": xa, "y": ya},
        {"name": nb, "x": xb, "y": yb},
        pts[0], pts[1], win)
    log("标定完成：x → %.3f·x %+.1f   y → %.3f·y %+.1f" % (cal["ax"], cal["bx"], cal["ay"], cal["by"]))
    log("已写入 %s（换窗口大小 / 换场馆 / 缩放座位图后需重标）" % CALIB_FILE)
    return cal


def seat_screen(cal, seat):
    """座位 → 屏幕逻辑坐标（点到格子中心）。"""
    return (cal["ax"] * float(seat["x"]) + cal["bx"],
            cal["ay"] * float(seat["y"]) + cal["by"])


# ---------------------------------------------------------------- 页面刷新
def _refresh_center(im, scale, win):
    """在窗口右上角找蓝色的「刷新」字样+图标，返回屏幕坐标或 None。

    页面顶部一直是「< 返回   场馆名   刷新 ⟳」，刷新是唯一一块蓝色文字，
    所以按「蓝色像素聚成的横向小块」就能定位，不用写死坐标（窗口宽度变了也不怕）。
    """
    W, H = im.size
    x0, x1 = int(W * 0.72), W
    y0, y1 = int(H * 0.055), int(H * 0.115)
    if x1 - x0 < 20 or y1 - y0 < 10:
        return None
    arr = np.asarray(im.crop((x0, y0, x1, y1)).convert("RGB")).astype(np.int16)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    mask = (b >= 150) & ((b - r) >= 50) & (g >= 60) & (g <= 200) & (r <= 170)
    n = int(mask.sum())
    if n < 30:
        return None
    ys, xs = np.nonzero(mask)
    bw = int(xs.max() - xs.min()) + 1
    bh = int(ys.max() - ys.min()) + 1
    if bw < (x1 - x0) * 0.06 or bw > (x1 - x0) * 0.9 or bh > (y1 - y0) * 0.95:
        return None
    cx = (int(xs.min()) + int(xs.max())) / 2.0 / scale + win["x"] + x0 / scale
    cy = (int(ys.min()) + int(ys.max())) / 2.0 / scale + win["y"] + y0 / scale
    return (cx, cy)


def find_refresh_btn(win):
    """截一张图，定位右上角「刷新」按钮的屏幕坐标。"""
    im, scale = grab_window(win, "/tmp/wx_refresh.png")
    return _refresh_center(im, scale, win)


def _diff_ratio(a, b):
    """两张图有多少像素明显不同（0~1）。"""
    try:
        if a.size != b.size:
            return 1.0
        x = np.asarray(a.convert("L")).astype(np.int16)
        y = np.asarray(b.convert("L")).astype(np.int16)
        return float((np.abs(x - y) > 12).mean())
    except Exception:
        return 0.0


def reload_page(win, log=print, wait=2.2, settle=0.2, stop=None):
    """点页面右上角的「刷新」，等它重绘完。返回 (ok, msg)。

    界面识别读的是屏幕像素，不点刷新就永远是页面最后一次加载时的快照。
    这里只点一次按钮，节奏由调用方（轮询间隔 / 冷却）控制，不额外加定时器。
    """
    if stop is not None and stop.is_set():
        return False, "已停止"
    try:
        pos = find_refresh_btn(win)
    except WxError as e:
        return False, "截图失败: %s" % e
    if not pos:
        return False, "页面上没找到「刷新」按钮"
    state, top = ensure_clickable(win, pos[0], pos[1], log=log)
    if state == "blocked":
        nm = ""
        if top:
            nm = (top.get("name") or "").strip() or (top.get("owner") or "").strip()
        return False, "刷新按钮被「%s」挡住" % (nm or "其它窗口")
    log("点击刷新 @ (%.0f, %.0f)" % pos)
    try:
        click_at(pos[0], pos[1])
    finally:
        if state == "hid":
            try:
                _run("showown")
            except WxError:
                pass
    # 等页面重绘完：连续两次截图几乎一致 = 渲染稳定。
    # 不能「一有变化就截」—— 加载中的画面座位全是空的，会被误判成大量空座。
    t0 = time.time()
    deadline = t0 + wait
    prev = None
    stable = 0
    while time.time() < deadline:
        if stop is not None and stop.is_set():
            return False, "已停止"
        time.sleep(0.3)
        try:
            cur, _sc2 = grab_window(win)
        except WxError:
            continue
        if prev is not None and _diff_ratio(prev, cur) <= 0.0002:
            stable += 1
            if stable >= 2 and (time.time() - t0) >= 0.6:
                break
        else:
            stable = 0
        prev = cur
    else:
        log("刷新后画面一直没稳定（已等 %.1fs），按当前画面继续" % (time.time() - t0))
    time.sleep(settle)
    return True, "页面已刷新"


# ---------------------------------------------------------------- 高层动作
def click_seat(cal, seat, win=None, settle=CLICK_SETTLE, log=print, stop=None):
    """点一个座位，然后看格子是不是变蓝/变绿（蓝=选中待确认，绿=已预约）。"""
    if stop is not None and stop.is_set():
        return False, "已停止", None
    t0 = time.time()                       # A 段计时起点：发现空座之后进入这里
    win = win or resolve_win(cal, strict=True)
    focus(win)
    sx, sy = seat_screen(cal, seat)
    state, top = ensure_clickable(win, sx, sy, log=log, stop=stop)
    if state == "stopped":
        return False, "已停止", None
    if state == "blocked":
        nm = ""
        if top:
            nm = (top.get("name") or "").strip() or (top.get("owner") or "").strip()
        return False, "座位坐标被「%s」挡住，请把它挪开或最小化" % (nm or "其它窗口"), None
    gap = human_lead(t0)
    log("A 段停顿 %.2fs → 点座位 %s @ (%.0f, %.0f)"
        % (gap, seat.get("name") or seat.get("key"), sx, sy))
    time.sleep(gap)
    if stop is not None and stop.is_set():     # 停顿期间用户按了停止：不点了
        return False, "已停止", None
    try:
        click_at(sx, sy)
    finally:
        if state == "hid":
            try:
                _run("showown")
            except WxError:
                pass
    time.sleep(settle)
    im, sc = grab_window(win, "/tmp/wx_after_click.png")
    st = seat_state(im, sc, win, sx, sy)
    if st in ("blue", "green"):
        return True, "ok", (sx, sy)    # 蓝色=刚选中待确认，绿色=已预约成功
    if st in ("red", "orange", "gray"):
        return False, "这个座位现在不可选（%s），换一个" % {"red": "已有人", "orange": "监督中",
                                                       "gray": "暂离"}[st], (sx, sy)
    if st == "white":
        return False, "点下去格子还是白的，没点中 —— 页面可能不是这个场馆，或标定偏了", (sx, sy)
    return True, "ok", (sx, sy)        # 认不出的颜色不当失败，交给「确认选座 + 查结果」判定


def click_confirm(win=None, cal=None, from_xy=None, log=print, stop=None):
    """点底部的「确认选座」。from_xy 是刚点过的座位坐标，用来算 B 段停顿。"""
    if stop is not None and stop.is_set():
        return False, "已停止", None
    t1 = time.time()                       # B 段计时起点：点完座位那一刻
    win = win or resolve_win(cal, strict=True)
    pos = find_confirm_btn(win)
    if not pos:
        return False, "没找到「确认选座」按钮（页面结构变了？）", None
    if from_xy:
        gap = human_move(t1, from_xy, pos)
        log("B 段停顿 %.2fs（移动 %.0fpx）→ 点确认选座"
            % (gap, math.hypot(from_xy[0] - pos[0], from_xy[1] - pos[1])))
        time.sleep(gap)
    if stop is not None and stop.is_set():
        return False, "已停止", pos
    state, top = ensure_clickable(win, pos[0], pos[1], log=log, stop=stop)
    if state == "stopped":
        return False, "已停止", pos
    if state == "blocked":
        nm = (top.get("name") or top.get("owner") or "").strip() if top else ""
        return False, "确认按钮被「%s」挡住" % (nm or "其它窗口"), pos
    if stop is not None and stop.is_set():
        return False, "已停止", pos
    log("确认选座 @ (%.0f, %.0f)" % pos)
    try:
        click_at(pos[0], pos[1])
    finally:
        if state == "hid":
            try:
                _run("showown")
            except WxError:
                pass
    return True, "ok", pos


# ---------------------------------------------------------------- CLI
def _cli():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "perms":
        print(json.dumps(perms(), ensure_ascii=False, indent=2))
    elif cmd == "windows":
        for w in wechat_windows():
            tag = "网页窗口" if is_page_window(w) else "主窗口"
            print("%-10s %4dx%-4d @ (%5.0f,%5.0f) id=%s %s 「%s」"
                  % (w["owner"], w["w"], w["h"], w["x"], w["y"], w["id"], tag,
                     (w.get("name") or "")[:30]))
    elif cmd == "find":
        print(json.dumps(find_page_window(), ensure_ascii=False, indent=2))
    elif cmd == "shot":
        win = find_page_window()
        im, sc = grab_window(win)
        out = os.path.expanduser("~/Desktop/微信窗口截图.png")
        im.save(out)
        print("已保存", out, im.size, "scale", sc)
    elif cmd == "btn":
        win = find_page_window()
        print("确认按钮:", find_confirm_btn(win))
    elif cmd == "pick":
        print(pick_point())
    elif cmd == "verify":
        cal = load_calib()
        print(verify(cal) if cal else "还没标定")
    elif cmd == "calibrate":
        import tigrab
        if len(sys.argv) < 5:
            print("用法: python3 wx_click.py calibrate <lib_id> <座位A名> <座位B名>")
            sys.exit(1)
        lib_id = int(sys.argv[2])
        na, nb = sys.argv[3], sys.argv[4]
        ck = open(tigrab.COOKIE_FILE).read().strip()
        _lay, _meta, seats = tigrab.fetch_layout(ck, lib_id)
        want = {na: None, nb: None}
        for s in seats:
            nm = str(s.get("name") or "")
            if nm in want:
                want[nm] = s
        miss = [k for k, v in want.items() if not v]
        if miss:
            print("座位表里找不到:", miss)
            sys.exit(1)
        calibrate(lib_id,
                  (na, want[na]["x"], want[na]["y"]),
                  (nb, want[nb]["x"], want[nb]["y"]))
    else:
        print(__doc__)
        print("命令: perms | windows | find | shot | btn | pick | verify | calibrate")


if __name__ == "__main__":
    _cli()
