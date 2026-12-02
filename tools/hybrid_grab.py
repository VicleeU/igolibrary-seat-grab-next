# -*- coding: utf-8 -*-
"""hybrid_grab.py —— 混合抢座：HTTP 读 + 微信窗口点击写

设计原则：
  · 读（轮询空座、排队、结果验证）仍然走 tigrab 的 HTTP 通道 —— 快，且不产生点击
  · 写（点座位、点确认）在微信窗口里用真实鼠标事件完成 —— 请求由微信自己发出
  · 两者共用一个账号，但**不是同一个会话**：微信里是它自己的 OAuth 会话。
    这一点无法消除，只能由使用者知情。

用法：
  python3 hybrid_grab.py check                      # 自检：权限 / 窗口 / 标定
  python3 hybrid_grab.py grab   --lib 123456 --seat A101 --interval 1.5
  python3 hybrid_grab.py grab   --lib 123456 --seat A101 --dry      # 只算不点
  python3 hybrid_grab.py tomorrow --lib 123456 --at 20:10:00 --seat A101
  python3 hybrid_grab.py tomorrow --lib 123456 --at 20:10:00 --now
"""

import argparse
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import tigrab as ti          # noqa: E402
import wx_click as wxc       # noqa: E402


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


# ---------------------------------------------------------------- 选座
def choose(seats, wants, cond, cond_val, bans, lib, wmap=None):
    """从座位表里挑一个：目标座位优先，其次按选座条件 + 权重。"""
    free = [s for s in seats if ti.is_free(s) and not ti.is_banned(s, bans)]
    if not free:
        return None, 0

    if wants:
        up = {str(w).strip().upper() for w in wants}
        for s in free:
            if (str(s.get("name") or "").strip().upper() in up
                    or str(s.get("key") or "").strip().upper() in up):
                return s, len(free)

    try:
        pool = ti.cond_filter_seats(free, cond, cond_val or "", False, log) or free
    except Exception:
        pool = free
    try:
        seat = ti.pick_best_seat(pool, lib.get("lib_name") or "",
                                 lib.get("lib_floor") or "", None, wmap=wmap)
    except TypeError:
        seat = ti.pick_best_seat(pool, lib.get("lib_name") or "", lib.get("lib_floor") or "")
    return seat, len(free)


# ---------------------------------------------------------------- 写动作
def attack(cal, seat, win, dry=False, settle=0.28):
    """点座位 → 等底部栏 → 点确认。返回 (ok, 文案)。"""
    name = seat.get("name") or seat.get("key")
    sx, sy = wxc.seat_screen(cal, seat)
    if dry:
        log("[演练] 应点击 %s @ (%.0f, %.0f)" % (name, sx, sy))
        btn = wxc.find_confirm_btn(win)
        log("[演练] 确认按钮位置: %s" % (btn,))
        return False, "dry"

    wxc.focus(win)
    if wxc.btn_visible(win):
        log("底部已有「确认选座」按钮 —— 上一次点击没被取消，先刷新一下页面再抢")
        return False, "stale-btn"

    t0 = time.perf_counter()
    wxc.click_at(sx, sy)
    time.sleep(settle)
    btn = wxc.find_confirm_btn(win)
    if not btn:
        return False, "点完没出现确认按钮（可能没点中 / 被弹窗挡住 / 标定漂了）"
    dt = (time.perf_counter() - t0) * 1000
    log("已选中 %s（%.0f ms），点确认 …" % (name, dt))

    t1 = time.perf_counter()
    wxc.click_at(btn[0], btn[1])
    log("确认已点出（%.0f ms）" % ((time.perf_counter() - t1) * 1000))
    return True, "clicked"


def verify_today(cookie, tries=6, gap=0.45, log_fn=log):
    """点完之后用 HTTP 查结果（比截图 OCR 可靠）。"""
    for i in range(tries):
        try:
            info = ti.pre_info(cookie)
        except Exception as e:
            log_fn("查询结果失败: %s" % e)
            info = None
        if info and info.get("seat_name"):
            return info
        time.sleep(gap)
    return None


# ---------------------------------------------------------------- 自检
def check():
    ok = True
    try:
        p = wxc.perms()
        log("屏幕录制: %s   辅助功能: %s   缩放: %s"
            % ("有" if p.get("screen") else "缺", "有" if p.get("accessibility") else "缺", p.get("scale")))
        if not p.get("screen") or not p.get("accessibility"):
            ok = False
            log("缺权限 → 系统设置 → 隐私与安全 → 屏幕录制 / 辅助功能，勾上后重启终端")
    except Exception as e:
        log("权限查询失败: %s" % e)
        ok = False

    try:
        win = wxc.find_wechat()
        log("微信窗口: %s  %.0fx%.0f @ (%.0f,%.0f) id=%s"
            % (win["owner"], win["w"], win["h"], win["x"], win["y"], win["id"]))
    except Exception as e:
        log("找不到微信窗口: %s" % e)
        return False

    cal = wxc.load_calib()
    if not cal:
        log("还没标定 → 先跑：python3 wx_click.py calibrate <场馆id> <座位A> <座位B>")
        return False
    good, why = wxc.verify(cal)
    log("标定: %s" % ("有效" if good else "失效 —— " + why))
    ok = ok and good

    try:
        ck = open(ti.COOKIE_FILE).read().strip()
        info = ti.cookie_expiry(ck) or {}
        exp = int(info.get("expire_at") or 0)
        left = exp - int(time.time())
        log("HTTP 登录态: %s（剩 %d 分钟）"
            % (time.strftime("%m-%d %H:%M", time.localtime(exp)) if exp else "未知", left // 60))
        if left < 600:
            log("  ⚠️ 不足 10 分钟，去重新扫码")
    except Exception as e:
        log("读 cookie 失败: %s" % e)

    log("结论: %s" % ("可以开抢" if ok else "先把上面的问题处理掉"))
    return ok


# ---------------------------------------------------------------- 立即抢座
def grab(lib_id, wants, cond, cond_val, interval, bans, dry, max_rounds=0):
    ck = open(ti.COOKIE_FILE).read().strip()
    cal = wxc.load_calib()
    good, why = wxc.verify(cal)
    if not good:
        log("标定不可用: %s" % why)
        return 2
    win = wxc.find_wechat()
    wmap = None
    try:
        wmap = ti.load_seat_weights(str(lib_id))
    except Exception:
        pass

    rounds = 0
    while True:
        rounds += 1
        t0 = time.perf_counter()
        try:
            lib, lay, seats = ti.fetch_layout(ck, lib_id)
        except Exception as e:
            log("拉座位表失败: %s" % e)
            time.sleep(interval)
            continue
        seat, nfree = choose(seats, wants, cond, cond_val, bans, lib, wmap)
        ms = (time.perf_counter() - t0) * 1000
        if seat:
            log("第 %d 轮 %.0fms | 空座 %d | 选中 %s"
                % (rounds, ms, nfree, seat.get("name") or seat.get("key")))
            ok, why2 = attack(cal, seat, win, dry=dry)
            if ok:
                info = verify_today(ck)
                if info:
                    log("★ 抢到了: %s %s" % (info.get("day"), info.get("seat_name")))
                    return 0
                log("点击已发出但查不到预约 —— 可能被别人抢先，继续")
            else:
                log("动作失败: %s" % why2)
                if why2 in ("stale-btn",):
                    return 3
        else:
            log("第 %d 轮 %.0fms | 空座 0" % (rounds, ms))
        if max_rounds and rounds >= max_rounds:
            log("达到轮数上限，停止")
            return 0
        time.sleep(interval)


# ---------------------------------------------------------------- 明日预约
def tomorrow(lib_id, at, wants, cond, cond_val, bans, dry, now=False, prep_lead=90):
    ck = open(ti.COOKIE_FILE).read().strip()
    cal = wxc.load_calib()
    good, why = wxc.verify(cal)
    if not good:
        log("标定不可用: %s" % why)
        return 2
    win = wxc.find_wechat()

    trigger = _at_dt(at, now)
    log("目标时刻: %s" % trigger.strftime("%H:%M:%S"))
    prep = trigger.timestamp() - prep_lead
    if prep > time.time():
        log("提前 %d 秒做「打开页面」动作 …" % prep_lead)
        time.sleep(prep - time.time())
        try:
            ti._ti_bootstrap(ck, time.time() + 7)
            log("页面链路已补")
        except Exception as e:
            log("页面链路失败(继续): %s" % e)

    log("进排队 …")
    status, msg, ws = ti.enter_queue_until(ck, log=log, open_at=trigger)
    log("排队结果: %s %s" % (status, msg))
    if ws:
        try:
            ws.close()
        except Exception:
            pass
    if status not in ("ok", "queued", "success"):
        log("没排进去，退出")
        return 4

    time.sleep(0.6)
    lay, seats = ti.fetch_pre_layout(ck, lib_id)
    seat, nfree = choose(seats, wants, cond, cond_val, bans, {"lib_name": "", "lib_floor": ""})
    log("明日空座 %d，选中 %s" % (nfree, (seat or {}).get("name")))
    if not seat:
        return 5
    ok, why2 = attack(cal, seat, win, dry=dry)
    if not ok:
        log("动作失败: %s" % why2)
        return 6
    for _ in range(8):
        time.sleep(0.5)
        try:
            info = ti.pre_info(ck)
        except Exception:
            continue
        if info and info.get("seat_name"):
            log("★ 抢到了: %s %s" % (info.get("day"), info.get("seat_name")))
            return 0
    log("点击已发出，但未查到预约")
    return 7


def _at_dt(at, now):
    from datetime import datetime as _dt
    import re
    if now:
        return _dt.now()
    try:
        h, m, s = [int(x) for x in re.split(r"[:：]", str(at))]
    except Exception:
        h, m, s = 20, 10, 0
    t = _dt.now().replace(hour=h, minute=m, second=s, microsecond=0)
    return t if t > _dt.now() else _dt.now()


# ---------------------------------------------------------------- CLI
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["check", "grab", "tomorrow"])
    ap.add_argument("--lib", default="")
    ap.add_argument("--seat", action="append", default=[])
    ap.add_argument("--at", default="20:10:00")
    ap.add_argument("--now", action="store_true")
    ap.add_argument("--cond", type=int, default=1)
    ap.add_argument("--cond-val", default="")
    ap.add_argument("--interval", type=float, default=1.5)
    ap.add_argument("--ban", action="append", default=[])
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--rounds", type=int, default=0)
    ap.add_argument("--prep", type=int, default=90)
    a = ap.parse_args()

    if a.cmd == "check":
        sys.exit(0 if check() else 1)
    if a.cmd == "grab":
        sys.exit(grab(int(a.lib), a.seat, a.cond, a.cond_val, a.interval, a.ban, a.dry, a.rounds))
    sys.exit(tomorrow(int(a.lib), a.at, a.seat, a.cond, a.cond_val,
                      a.ban, a.dry, a.now, a.prep))


if __name__ == "__main__":
    main()
