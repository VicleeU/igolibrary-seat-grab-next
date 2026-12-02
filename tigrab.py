#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""图书馆抢座 V1.5 (我去图书馆 traceint) —— 单文件版

功能:
  1) 扫码登录(免抓包): 微信扫码 -> 复制含 code 的链接 -> 自动换取 Cookie, 存到 ~/.ti_cookie
  2) 查看账号下所有场馆与实时空座
  3) 监控指定场馆, 检测到空座立即预约(可指定座位/前缀/坐标范围)

用法:
  python3 tigrab.py                 # 交互菜单 (推荐)
  python3 tigrab.py login           # 只做登录, 更新 ~/.ti_cookie
  python3 tigrab.py libs            # 列出账号下所有场馆与空座数
  python3 tigrab.py seats  --lib-id 123456 654321
  python3 tigrab.py grab   --lib-id 123456 654321 [--want A101 A102]
                          # 可同时监控多个阅览室, 谁先空先抢谁
  python3 tigrab.py tomorrow --lib-id 123413 --seat A101 [--at 20:10:00]
                          # 定时(默认每晚 20:10:00)自动预约"明天"的座位

说明:
  * 需要 requests 与 qrcode: pip3 install --user requests qrcode
  * 登录链接(含 code)只能用一次, 过期需重新扫码。
  * 本脚本可能违反图书馆规定, 账号有被限制风险, 请谨慎、合理使用。
"""

import argparse
import base64
import hashlib
import json
import os
import random
import re
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timedelta

try:
    import requests
except ImportError:
    sys.exit("缺少依赖 requests, 请运行: pip3 install --user requests")

APPID_FILE = os.path.expanduser("~/.ti_appid")
HOST = "wechat.v2.traceint.com"
GRAPHQL_URL = f"https://{HOST}/index.php/graphql/"
AUTH_URL = f"https://{HOST}/index.php/urlNew/auth.html"
APP_VERSION = "2.2.9"


def appid():
    """本校图书馆公众号的 appid。

    「我去图书馆」这套系统各校的 appid 不同，所以不写死在代码里：
    优先环境变量 TIGRAB_APPID，其次 ~/.ti_appid（一行纯文本）。
    appid 可以从微信里打开选座页面的那条授权链接里看到（?appid=wx...）。
    """
    for v in (os.environ.get("TIGRAB_APPID"),):
        if v and v.strip():
            return v.strip()
    try:
        with open(APPID_FILE, encoding="utf-8") as f:
            v = f.read().strip()
            if v:
                return v
    except Exception:
        pass
    raise RuntimeError(
        "未配置公众号 appid：请把本校图书馆公众号的 appid 写进 ~/.ti_appid（一行纯文本），"
        "或设置环境变量 TIGRAB_APPID。appid 可从微信里打开选座页的授权链接中看到。")


COOKIE_FILE = os.path.expanduser("~/.ti_cookie")
QR_PNG = os.path.expanduser("~/.ti_login_qr.png")

# 本程序版本
APP_NAME = "图书馆抢座NEXT"
VERSION = "0.7"

UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 15_0 like Mac OS X) "
      "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 "
      "MicroMessenger/8.0.49(0x18003129) NetType/WIFI Language/zh_CN")
# 换取 Cookie 时服务端只认“微信内置浏览器”UA
UA_WXWIN = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/107.0.0.0 Safari/537.36 NetType/WIFI "
            "MicroMessenger/7.0.20.1781(0x6700143B) WindowsWechat(0x63090719) XWEB/8391 Flue")

# ==================== 反风控传输层 V1（可整块删除） ====================
# 设计原则「最小可疑面」: 发出去的每个请求, 都要能在官方 H5 前端代码里找到对应。
#
# 官方前端是 uni-app 编译的 H5, 页面在 web.traceint.com, 接口在
# wechat.v2.traceint.com, 两条域跨域。所以浏览器会给每个请求自动:
#   ① 带 Origin(白名单只认 https://web.traceint.com) 和页面真实 Referer
#   ② 带 Accept-Language
#   ③ 在每个非简单请求(有 App-Version 自定义头)前先发 OPTIONS 预检
#   ④ 把响应里的 set-cookie(SERVERID 轮换) 采纳进下一个请求
# 原实现这四件事一件都没做, 这里补齐。业务逻辑、发送时刻、重试规则一律不动。
#
# 回退: 删掉本块并把 gql() 恢复成原样 = 回到 V5.3 行为。
TI_VENDOR = os.path.expanduser("~/Library/Application Support/ti_grab/vendor")
if os.path.isdir(TI_VENDOR) and TI_VENDOR not in sys.path:
    sys.path.insert(0, TI_VENDOR)

try:
    from curl_cffi import requests as _cf
    from curl_cffi.requests import exceptions as _cf_exc
    _CF_ON = True
except Exception:
    _cf = None
    _cf_exc = None
    _CF_ON = False       # 未装 curl_cffi -> 自动退回 requests.Session, 业务无感

TI_ORIGIN = "https://web.traceint.com"
TI_REFERER = "https://web.traceint.com/web/index.html"   # 官方落地页真实路径, 不是根路径
TI_ACCEPT = "*/*"                                        # XHR 默认值, 官方前端也是这个
TI_ACCEPT_LANG = "zh-CN,zh;q=0.9"                        # 浏览器自动带
TI_PREFLIGHT = True                                      # 是否补 CORS 预检
TI_PF_MIN_GAP = 0.8                                      # 两次预检最小间隔(秒)
TI_PREP_LEAD = 30.0                                      # 开抢前多少秒做"打开页面"动作
TI_PREP_BUDGET = 7.0                                     # 准备动作总预算(秒), 超时即收手
TI_BOOT_URL = f"https://{HOST}/index.php/index/boot"
TI_PAGE_URL = "https://web.traceint.com/web/index.html"

_TI_SESS = None
_TI_AUTH = None
_TI_PF_LOCK = threading.Lock()
_TI_PF_BUSY = False
_TI_PF_LAST = 0.0


def _ti_session(cookie):
    """按 Authorization 复用同一个 Session; 登录凭证变了才重建。

    走 cookie jar 而不是手拼 Cookie 头, 是为了让服务端下发的
    set-cookie(SERVERID) 真正被采纳 —— 这是官方浏览器一直在做、
    而原实现一直在丢的事(实测 SERVERID 里的时间戳会冻结在登录那一刻)。
    """
    global _TI_SESS, _TI_AUTH
    pairs = []
    for part in str(cookie).split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        pairs.append((k.strip(), v.strip()))
    auth = dict(pairs).get("Authorization", "")
    if _TI_SESS is None or auth != _TI_AUTH:
        if _CF_ON:
            # impersonate: TLS 指纹伪装成 iOS Safari, 协议升到 HTTP/2。
            # default_headers=False 必须开: 否则它会自动加
            # sec-fetch-dest:document / accept:text/html / accept-language:en-US
            # 这套"浏览器打开网页"的头, 对 GraphQL 接口来说反而更假。
            _TI_SESS = _cf.Session(impersonate="safari_ios", default_headers=False)
        else:
            _TI_SESS = requests.Session()
        _TI_AUTH = auth
        for k, v in pairs:
            try:
                _TI_SESS.cookies.set(k, v, domain=HOST, path="/")
            except Exception:
                pass
    return _TI_SESS


def _ti_headers():
    return {
        "Content-Type": "application/json",
        "App-Version": APP_VERSION,
        "Origin": TI_ORIGIN,
        "Referer": TI_REFERER,
        "Accept": TI_ACCEPT,
        "Accept-Language": TI_ACCEPT_LANG,
        "User-Agent": UA,
    }


def _ti_preflight(sess):
    """后台线程补发一次 CORS 预检, 不阻塞业务请求。

    官方页面与接口跨域, 浏览器对每个带自定义头的请求都会先发 OPTIONS;
    服务端预检响应没有 access-control-max-age, 所以真人每个 POST 前面
    都跟着一个 OPTIONS。原实现一次都没发过。

    实测三种方式的单请求耗时: 纯 POST 48ms / 串行 OPTIONS+POST 254ms /
    并行(后台线程) 119ms。选并行, 并做 0.8s 节流, 避免预检本身变成洪水。
    """
    global _TI_PF_BUSY, _TI_PF_LAST
    if not TI_PREFLIGHT:
        return
    now = time.time()
    with _TI_PF_LOCK:
        if _TI_PF_BUSY or now - _TI_PF_LAST < TI_PF_MIN_GAP:
            return
        _TI_PF_BUSY = True
        _TI_PF_LAST = now

    def _run():
        global _TI_PF_BUSY
        try:
            sess.options(GRAPHQL_URL, headers={
                "Origin": TI_ORIGIN,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "app-version,content-type",
                "User-Agent": UA,
            }, timeout=5)
        except Exception:
            pass
        finally:
            with _TI_PF_LOCK:
                _TI_PF_BUSY = False

    threading.Thread(target=_run, daemon=True).start()


def _ti_bootstrap(cookie, deadline=None):
    """模拟真人打开 H5: 先走入口跳转, 再拉页面与静态资源。

    真人从微信进系统, 第一跳是 index.php/index/boot(它决定去微信授权还是去页面),
    然后才加载 index.html 与几个 js/css。原实现直接拿 cookie 打 graphql,
    整条访问链路是断的 —— 服务端只看到"一个凭空出现的 API 调用"。
    这里补齐, 让服务端看到一次完整的"进页面"过程。

    deadline: epoch 秒上限, 到点立刻收手, 绝不能拖到开抢时刻之后。
    返回成功加载的资源个数。
    """
    sess = _ti_session(cookie)

    def _left():
        return deadline is None or time.time() < deadline

    try:
        sess.get(TI_BOOT_URL, timeout=3, allow_redirects=False)
    except Exception:
        pass

    if not _left():
        return 0

    n = 0
    try:
        r = sess.get(TI_PAGE_URL, timeout=3)
        base = TI_PAGE_URL.rsplit("/", 1)[0] + "/"
        for m in re.finditer(r'(?:src|href)\s*=\s*["\']?(\.?/?static/[^"\'\s>]+\.(?:js|css))',
                             r.text):
            if not _left():
                break
            try:
                sess.get(urllib.parse.urljoin(base, m.group(1)), timeout=3)
                n += 1
            except Exception:
                pass
    except Exception:
        pass
    return n

def _ti_login_check(cookie, trigger, log=None):
    """本地体检登录态是否撑得过 trigger: 只读 JWT 里的 expireAt, 不发任何请求。

    页面与静态资源对过期 Cookie 照样返回 200, boot 也照样 303,
    真正的过期只有业务接口才会暴露 —— 而那已经是开抢那一刻了。
    所以这里用本地数据提前把话说明白。不阻断流程, 只提示。
    """
    try:
        exp = int((cookie_expiry(cookie) or {}).get("expire_at") or 0)
    except Exception:
        exp = 0
    if not exp or log is None:
        return exp
    now = time.time()
    if exp <= now:
        log("!!! 登录已失效(本地判断): 现在重新扫码, 否则开始后一定失败")
    elif trigger is not None and exp < trigger.timestamp():
        left = max(0, int(exp - now))
        log(f"!!! 登录将在 {datetime.fromtimestamp(exp).strftime('%H:%M:%S')} 过期, "
            f"而任务 {trigger.strftime('%H:%M:%S')} 才触发"
            f"(还剩 {left // 60} 分 {left % 60} 秒), 请重新扫码后再点开始")
    return exp

# ==================== 反风控传输层 V1 END ====================

QUERY_LAYOUT = """query libLayout($libId: Int, $libType: Int) {
  userAuth { reserve { libs(libType: $libType, libId: $libId) {
    lib_id lib_name is_open lib_floor
    lib_layout { seats_total seats_used seats_booking max_x max_y
      seats { x y key type name seat_status status } } } } } }"""

QUERY_LIST = """query list { userAuth { reserve { libs(libType: -1) {
  lib_id lib_name lib_floor is_open
  lib_rt { seats_total seats_used seats_booking seats_has } } } } }"""

MUT_RESERVE = """mutation reserueSeat($libId: Int!, $seatKey: String!, $captchaCode: String, $captcha: String!) {
  userAuth { reserve { reserueSeat(libId: $libId, seatKey: $seatKey, captchaCode: $captchaCode, captcha: $captcha) } } }"""

# ---- 明日预约 (prereserve) ----
QUEUE_URL = f"wss://{HOST}/ws?ns=prereserve/queue"
QUEUE_PAYLOAD = '{"ns":"prereserve/queue","msg":""}'
# 排队通道的“尚未开放”提示: 应继续重试, 不能当作已进入排队。
QUEUE_NOT_OPEN_HINTS = ("不在预约时间", "未到预约时间", "未开始", "还没开始")
# 「请在 20:10」这类提示里的时间不写死: 站点把开抢时刻改到 09:00 之后仍然匹配。
# 只认「请在 + HH:MM」这种形式, 避免把「排队成功, 请在2分钟之内选座」误判成未开放。
QUEUE_NOT_OPEN_RE = re.compile(r"请在\s*\d{1,2}[:：]\d{2}")
# 排队通道的终止提示: 重试没有意义。
QUEUE_FATAL_HINTS = ("已闭馆", "闭馆", "场馆未开放", "尚未开放",
                     "预约已结束", "已结束", "名额已满", "名额已用完", "临时限制预约用户")
QUEUE_CONTINUE = ["ok", "排队成功", "您已经预定了座位", "不需要排队", "已经预定", "已预定"]
# 收到「未到预约时间」后的退避策略(指数退避)。
# 官方前端(qianduan pages-prereserve-index)遇到这个提示是弹窗让用户确认重连, 人要点 1~5 秒;
# 原实现把节流清零后立刻重发, 配合 0.4s 的 recv 超时会形成约 2.5 次/秒的请求洪水,
# 这是日志里「访问行为异常」最可能的直接来源。
# 但固定长退避又会让"服务端晚开闸"时错过黄金窗口, 所以改成前快后慢:
#   0.4s → 0.64s → 1.02s → 1.64s → 2.62s → 3.0s(封顶)
# 服务端只慢 1 秒: 0.4s 内就重试上了, 几乎不损失;
# 服务端久未开: 稳在约 20 次/分钟, 不会轰炸。
QUEUE_BACKOFF_BASE = 0.4
QUEUE_BACKOFF_GROWTH = 1.6
QUEUE_BACKOFF_MAX = 3.0
QUERY_PRE_WARMUP = """query libLayout($libId: Int!) {
  userAuth { prereserve { libLayout(libId: $libId) { seats_booking seats_total seats_used } } } }"""
# 明日座位表: 与 H5「明日预约 → 选座」页(pages/prereserve/seat)完全一致的查询。
# 注意: 不能复用 QUERY_LAYOUT —— 那个走 reserve 命名空间, 拿到的是「今天此刻」的占用。
QUERY_PRE_LAYOUT = """query libLayout($libId: Int!) {
  userAuth { prereserve { libLayout(libId: $libId) {
    max_x max_y seats_booking seats_total seats_used
    seats { key name seat_status status type x y } } } } }"""

QUERY_PRE_INFO = """query prereserve {
  userAuth { prereserve { prereserve { day lib_id seat_key seat_name is_used } } } }"""
MUT_PRE_SAVE = """mutation save($key: String!, $libid: Int!, $captchaCode: String, $captcha: String) {
  userAuth { prereserve { save(key: $key, libId: $libid, captcha: $captcha, captchaCode: $captchaCode) } } }"""

MUT_CANCEL = """mutation reserveCancle($sToken: String!) {
  userAuth { reserve { reserveCancle(sToken: $sToken) { timerange img hours mins per } } } }"""

MUT_PRE_CANCEL = """mutation cancle {
  userAuth { prereserve { cancle } } }"""


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


class ApiError(Exception):
    def __init__(self, msg, code):
        super().__init__(msg)
        self.code = code

# ---------------------------------------------------------------- 风控计数
QUOTA_FILE = os.path.join(os.path.expanduser("~"), ".ti_quota.json")
POLL_WARN = 4000
TRY_WARN = 30
try:
    import fcntl as _fcntl
except ImportError:
    _fcntl = None
_QUOTA_LOCK = threading.Lock()


def quota_read():
    """读取当日风控计数 {date, n, polls, tries}, 跨天自动清零(两版共用同一文件)。"""
    today = time.strftime("%Y-%m-%d")
    try:
        with open(QUOTA_FILE, encoding="utf-8") as fp:
            d = json.load(fp)
    except Exception:
        d = {}
    if not isinstance(d, dict) or d.get("date") != today:
        d = {"date": today, "n": 0, "polls": 0, "tries": 0}
    for k in ("n", "polls", "tries"):
        try:
            d[k] = int(d.get(k) or 0)
        except Exception:
            d[k] = 0
    return d


def quota_add(n=0, polls=0, tries=0):
    """当日风控计数累加(线程锁+文件锁, 跨进程安全)。返回 {date, n, polls, tries}。"""
    today = time.strftime("%Y-%m-%d")
    with _QUOTA_LOCK:
        try:
            fp = open(QUOTA_FILE, "a+", encoding="utf-8")
        except Exception:
            return {"date": today, "n": 0, "polls": 0, "tries": 0}
        try:
            if _fcntl is not None:
                _fcntl.flock(fp.fileno(), _fcntl.LOCK_EX)
            fp.seek(0)
            try:
                cur = json.load(fp)
            except Exception:
                cur = {}
            if not isinstance(cur, dict) or cur.get("date") != today:
                cur = {"date": today, "n": 0, "polls": 0, "tries": 0}
            for k in ("n", "polls", "tries"):
                try:
                    cur[k] = int(cur.get(k) or 0)
                except Exception:
                    cur[k] = 0
            cur["n"] += n
            cur["polls"] += polls
            cur["tries"] += tries
            fp.seek(0)
            fp.truncate()
            fp.write(json.dumps(cur))
            fp.flush()
        except Exception:
            return {"date": today, "n": 0, "polls": 0, "tries": 0}
        finally:
            try:
                if _fcntl is not None:
                    _fcntl.flock(fp.fileno(), _fcntl.LOCK_UN)
            except Exception:
                pass
            fp.close()
        return cur


def quota_count_poll():
    """监测空座轮询一次: 计数+1。返回当日轮询次数。"""
    return quota_add(polls=1)["polls"]


# ---------------------------------------------------------------- 轮询节流
POLL_JITTER_RATIO = 0.30   # 在基准间隔上下随机浮动 ±30%
POLL_MIN_DELAY = 0.8       # 随机后的最小等待秒数
POLL_BACKOFF_FACTOR = 2.0  # 连续失败时逐次放大
POLL_BACKOFF_MAX = 8.0     # 最多放大到基准的 8 倍

# ---------------------------------------------------------------- 拟人点击延迟
# 复刻 H5 里「看到空座 → 手指落到座位 → 弹窗点确定」的两段动作。
# 这两步在官方 H5 里不产生任何请求, 所以只能用时间来体现。
# 合计 0.30~0.70 秒, 均值 0.50 秒。
CLICK_LEAD_MIN = 0.15      # 看到空座 → 点中座位
CLICK_LEAD_MAX = 0.35
CLICK_CONFIRM_MIN = 0.15   # 点中座位 → 弹窗点确定
CLICK_CONFIRM_MAX = 0.35


def human_click_gap():
    """返回 (点座延迟, 确认延迟), 两段各自随机, 合计约 0.5 秒。"""
    return (random.uniform(CLICK_LEAD_MIN, CLICK_LEAD_MAX),
            random.uniform(CLICK_CONFIRM_MIN, CLICK_CONFIRM_MAX))


def jittered_delay(base, ratio=POLL_JITTER_RATIO, minimum=POLL_MIN_DELAY):
    """每次调用重新抽样, 返回基准间隔附近随机波动的等待秒数。"""
    try:
        base = max(float(base), minimum)
    except (TypeError, ValueError):
        base = 1.5
    return max(minimum, base * random.uniform(1.0 - ratio, 1.0 + ratio))


def poll_delay(base, failures=0, ratio=POLL_JITTER_RATIO, minimum=POLL_MIN_DELAY,
               factor=POLL_BACKOFF_FACTOR, max_factor=POLL_BACKOFF_MAX):
    """随机间隔 + 连续失败指数退避 (failures 为连续失败轮数)。"""
    try:
        failures = max(0, int(failures))
    except (TypeError, ValueError):
        failures = 0
    mult = min(float(max_factor), float(factor) ** min(failures, 32))
    return jittered_delay(float(base) * mult, ratio=ratio, minimum=minimum)


def request_gap(low=0.12, high=0.32):
    """多场馆连续查询之间的短随机间隔, 避免同一秒内连续打多个请求。"""
    return random.uniform(low, high)


# ---------------------------------------------------------------- 轮询冷却
# 借鉴「每 N 轮插入一次随机等待」的思路: 不改变单轮行为, 只把整体节奏打散、降低请求总量。
# 只用于「持续盯着看」的监控型循环; 排队通道与明日预约候选遍历不加(那两处需要抢速度)。
COOLDOWN_EVERY = 15      # 每 N 轮插入一次冷却(0 = 关闭)
COOLDOWN_MIN = 6.0       # 冷却时长下限(秒)
COOLDOWN_MAX = 15.0      # 冷却时长上限(秒)


def _sleep_interruptible(seconds, stop=None):
    """可被 stop 打断的等待。stop 可以是 threading.Event、可调用对象或 None。"""
    try:
        end = time.time() + max(0.0, float(seconds))
    except (TypeError, ValueError):
        return True
    while True:
        remain = end - time.time()
        if remain <= 0:
            return True
        if stop is not None:
            try:
                halted = stop() if callable(stop) else stop.is_set()
            except Exception:
                halted = False
            if halted:
                return False
        time.sleep(min(remain, 0.2))


class Cooldown:
    """轮询冷却: 每 every 轮插入一次 lo~hi 秒的随机等待。every<=0 或 hi<=0 时关闭。"""

    def __init__(self, every=COOLDOWN_EVERY, lo=COOLDOWN_MIN, hi=COOLDOWN_MAX):
        try:
            self.every = max(0, int(every))
        except (TypeError, ValueError):
            self.every = COOLDOWN_EVERY
        try:
            self.lo = max(0.0, float(lo))
        except (TypeError, ValueError):
            self.lo = COOLDOWN_MIN
        try:
            self.hi = max(0.0, float(hi))
        except (TypeError, ValueError):
            self.hi = COOLDOWN_MAX
        if self.hi < self.lo:
            self.lo, self.hi = self.hi, self.lo
        self.cycle = 0

    @property
    def enabled(self):
        return self.every > 0 and self.hi > 0

    def tick(self, log_fn=None, stop=None):
        """每轮调用一次。返回 True 表示本轮执行了冷却。"""
        self.cycle += 1
        if not self.enabled or self.cycle % self.every:
            return False
        wait = random.uniform(self.lo, self.hi)
        if log_fn:
            log_fn(f"已连续轮询 {self.every} 轮, 冷却 {wait:.1f} 秒 ...")
        _sleep_interruptible(wait, stop)
        return True

    def describe(self):
        if not self.enabled:
            return "已关闭"
        return f"每 {self.every} 轮冷却 {self.lo:g}~{self.hi:g} 秒"


# ---------------------------------------------------------------- 登录
def build_authorize_url():
    # 关键: redirect_uri 只用裸路径(不带 query), 落地页才不消费 code
    target = f"https://{HOST}/index.php/graphql"
    params = {
        "appid": appid(), "redirect_uri": target, "response_type": "code",
        "scope": "snsapi_userinfo", "state": "1", "connect_redirect": "1",
    }
    return ("https://open.weixin.qq.com/connect/oauth2/authorize?"
            + urllib.parse.urlencode(params, safe="") + "#wechat_redirect")


def show_qr(url):
    try:
        import qrcode
        qr = qrcode.QRCode(border=1)
        qr.add_data(url)
        qr.make()
        qr.print_ascii(invert=True)
        qrcode.make(url).save(QR_PNG)
        print(f"二维码图片: {QR_PNG}")
    except Exception as e:
        print(f"(二维码生成失败: {e})")
    if sys.platform == "darwin":
        try:
            os.system(f'open "{QR_PNG}"')
        except Exception:
            pass


def extract_code(text):
    m = re.search(r"[?&]code=([^&#\s]+)", text or "")
    return m.group(1) if m else None


def exchange_code(code):
    """按 igolib-ldu 的方式换取 Cookie。"""
    cookies = {}
    for ua, ret in ((UA_WXWIN, f"https://{HOST}/web/index.html"),
                    (UA_WXWIN, "https://web.traceint.com/web/index.html"),
                    (UA, f"https://{HOST}/web/index.html")):
        s = requests.Session()
        try:
            s.get(f"https://{HOST}/", headers={"User-Agent": ua}, timeout=15)
        except Exception:
            pass
        try:
            r = s.get(AUTH_URL, params={"r": ret, "code": code, "state": "1"},
                      headers={"User-Agent": ua, "Accept": "*/*"},
                      timeout=15, allow_redirects=False)
        except Exception:
            continue
        cookies = dict(s.cookies.get_dict())
        cookies.update(r.cookies.get_dict())
        if "Authorization" in cookies:
            return cookies
    return cookies


def save_cookie(cookies):
    order = [k for k in ("SERVERID", "Authorization") if k in cookies]
    order += [k for k in cookies if k not in order]
    s = "; ".join(f"{k}={cookies[k]}" for k in order)
    with open(COOKIE_FILE, "w") as f:
        f.write(s)
    os.chmod(COOKIE_FILE, 0o600)
    save_cookie_meta(s)          # 登录成功时解析一次到期时间, 之后只读缓存
    return s


def load_cookie():
    if os.path.exists(COOKIE_FILE):
        return open(COOKIE_FILE).read().strip()
    return ""


# ------------------------------------------------------------ Cookie 到期时间
# Authorization 是 JWT(RS256), payload 里直接带 expireAt(Unix 秒)。
# 只在登录成功保存 Cookie 时解析一次, 结果写 COOKIE_META_FILE;
# 其余时间(界面刷新/定时检查)只读缓存, 不重复解析。
COOKIE_META_FILE = os.path.expanduser("~/.ti_cookie_meta.json")


def _b64url_json(seg):
    seg = str(seg or "").strip()
    if not seg:
        return None
    try:
        raw = base64.urlsafe_b64decode((seg + "=" * (-len(seg) % 4)).encode("ascii"))
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return None


def cookie_expiry(cookie=None):
    """解析 Authorization JWT 的 expireAt。

    返回 {"expire_at","issued_at","user_id","tag"}；解析失败返回 None。
    只在登录成功时调用一次(由 save_cookie 触发), 不要放进轮询里。
    """
    ck = cookie if cookie is not None else load_cookie()
    if not ck:
        return None
    m = re.search(r"Authorization=([^;\s]+)", ck)
    token = m.group(1) if m else ""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    payload = _b64url_json(parts[1])
    if not isinstance(payload, dict):
        return None
    try:
        exp = int(payload.get("expireAt") or 0)
    except (TypeError, ValueError):
        return None
    if exp <= 0:
        return None
    issued = None
    m2 = re.search(r"SERVERID=[^;|]*\|(\d{9,11})", ck)   # 服务端签发时刻
    if m2:
        try:
            issued = int(m2.group(1))
        except (TypeError, ValueError):
            issued = None
    return {"expire_at": exp, "issued_at": issued,
            "user_id": payload.get("userId"), "tag": payload.get("tag") or ""}


def save_cookie_meta(cookie_str):
    """登录成功后写一份到期信息(含 Cookie 指纹)。解析失败则清掉旧缓存。"""
    info = cookie_expiry(cookie_str)
    if not info:
        try:
            if os.path.exists(COOKIE_META_FILE):
                os.remove(COOKIE_META_FILE)
        except Exception:
            pass
        return None
    info["saved_at"] = int(time.time())
    info["sig"] = hashlib.sha256((cookie_str or "").encode("utf-8")).hexdigest()[:16]
    try:
        with open(COOKIE_META_FILE, "w", encoding="utf-8") as f:
            json.dump(info, f, ensure_ascii=False)
        os.chmod(COOKIE_META_FILE, 0o600)
    except Exception:
        return None
    return info


def cookie_meta():
    """读取登录时缓存的到期信息(不解析 Cookie)。Cookie 已被替换则返回 None。"""
    try:
        with open(COOKIE_META_FILE, encoding="utf-8") as f:
            info = json.load(f)
    except Exception:
        return None
    if not isinstance(info, dict) or not info.get("expire_at"):
        return None
    cur = load_cookie()
    if not cur:
        return None
    if info.get("sig") and info["sig"] != hashlib.sha256(cur.encode("utf-8")).hexdigest()[:16]:
        return None
    try:
        info["remaining"] = int(info["expire_at"] - time.time())
    except (TypeError, ValueError):
        return None
    info["expired"] = info["remaining"] <= 0
    return info


def do_login():
    url = build_authorize_url()
    print("=" * 66)
    print("用【手机微信】扫码, 或把下面的链接在微信里打开(发到文件传输助手):")
    print("=" * 66)
    print(url)
    print("=" * 66)
    show_qr(url)
    print("步骤: 1.微信打开链接->允许  2.页面显示 Access Denied(正常)")
    print("      3.右上角 '...' -> 复制链接  4.把链接粘贴到下面")
    try:
        pasted = input("粘贴含 code 的链接: ").strip()
    except EOFError:
        return None
    code = extract_code(pasted)
    if not code:
        print("未找到 code, 请确认粘贴的是含 code=... 的链接。")
        return None
    print(f"已提取 code = {code}, 正在换取 Cookie ...")
    cookies = exchange_code(code)
    if "Authorization" not in cookies:
        print(f"换取失败(code 可能已过期/已用): {cookies}")
        return None
    s = save_cookie(cookies)
    print(f"登录成功, Cookie 已保存到 {COOKIE_FILE}")
    return s


# ---------------------------------------------------------------- 接口
def gql(cookie, operation, query, variables):
    """所有 GraphQL 请求的唯一出口。

    V5.4: 传输层换成「按 Authorization 复用的 Session」, 请求头按官方 H5
    真实形态补齐(Origin 白名单唯一值 + 页面真实 Referer + Accept-Language),
    并在后台并行补发 CORS 预检。payload、返回值、异常类型、超时全部保持原样。
    """
    payload = {"operationName": operation, "query": query, "variables": variables}
    sess = _ti_session(cookie)
    _ti_preflight(sess)
    try:
        r = sess.post(GRAPHQL_URL, json=payload, headers=_ti_headers(),
                      timeout=20, allow_redirects=False)
    except Exception as e:
        # curl_cffi 的异常不是 requests.RequestException 的子类,
        # 这里包回去, 上层 4 处 except requests.RequestException 照旧生效。
        if _CF_ON and isinstance(e, _cf_exc.RequestException):
            raise requests.RequestException(str(e))
        raise
    data = r.json()
    if data.get("errors"):
        e = data["errors"][0]
        raise ApiError(e.get("msg", "unknown"), e.get("code"))
    return data.get("data") or {}


def list_libs(cookie):
    d = gql(cookie, "list", QUERY_LIST, {})
    return (((d.get("userAuth") or {}).get("reserve") or {}).get("libs")) or []


def fetch_layout(cookie, lib_id):
    d = gql(cookie, "libLayout", QUERY_LAYOUT, {"libId": int(lib_id), "libType": None})
    libs = (((d.get("userAuth") or {}).get("reserve") or {}).get("libs")) or []
    if not libs:
        raise ApiError("未返回场馆数据(可能登录失效)", None)
    lib = libs[0]
    return lib, (lib.get("lib_layout") or {}), ((lib.get("lib_layout") or {}).get("seats") or [])


_LIB_META_CACHE = {}          # lib_id -> (时间戳, {"lib_name","lib_floor"})
_LIB_META_TTL = 600


def lib_meta(cookie, lib_id):
    """场馆名/楼层(权重计算需要)。prereserve.libLayout 不返回这两项, 用 list_libs 结果缓存 10 分钟。"""
    key = str(lib_id)
    hit = _LIB_META_CACHE.get(key)
    if hit and time.time() - hit[0] < _LIB_META_TTL:
        return hit[1]
    meta = {"lib_name": "", "lib_floor": ""}
    try:
        for it in (list_libs(cookie) or []):
            if str(it.get("lib_id")) == key:
                meta = {"lib_name": it.get("lib_name") or "",
                        "lib_floor": it.get("lib_floor") or ""}
                break
    except Exception:
        return meta
    if meta["lib_name"]:
        _LIB_META_CACHE[key] = (time.time(), meta)
    return meta


def fetch_pre_layout(cookie, lib_id):
    """抓「明日」座位表: prereserve.libLayout。返回 (libLayout dict, seats 列表)。

    与 H5 明日选座页同一查询, seats[].status/type 就是明天的预约状态。
    """
    d = gql(cookie, "libLayout", QUERY_PRE_LAYOUT, {"libId": int(lib_id)})
    lay = ((d.get("userAuth") or {}).get("prereserve") or {}).get("libLayout")
    if not lay:
        raise ApiError("未返回明日座位表(可能尚未进入选座阶段或登录失效)", None)
    return lay, (lay.get("seats") or [])


# ---------------------------------------------------------------- 坐标点击写入（NEXT 新增）
# 默认 None: 一切照旧走 HTTP。
# webui 在「写入方式 = 微信点击」时会注入一个回调:
#     fn(lib_id, seat_key, kind) -> dict
#     kind: "today" | "tomorrow"
# 回调成功返回 dict（reserve_result_ok 会判为成功），失败抛 ApiError。
# 这样抢座 / 明日预约 / 换座 / 常用座位直抢全部自动改走点击，业务层一行不用改。
CLICK_WRITER = None


def click_writer_set(fn):
    global CLICK_WRITER
    CLICK_WRITER = fn
    return CLICK_WRITER


def click_writer_on():
    return CLICK_WRITER is not None


def reserve(cookie, lib_id, seat_key, captcha_code="", captcha=""):
    if CLICK_WRITER is not None:
        return CLICK_WRITER(int(lib_id), str(seat_key).strip(), "today")
    try:
        d = gql(cookie, "reserueSeat", MUT_RESERVE,
                {"libId": int(lib_id), "seatKey": seat_key,
                 "captchaCode": captcha_code, "captcha": captcha})
    except ApiError as e:
        quota_add(n=1 if "成功" in str(e) else 0, tries=1)
        _check_risk_stop(e)
        raise
    val = (((d.get("userAuth") or {}).get("reserve") or {}).get("reserueSeat"))
    _check_risk_stop(val)
    ok = reserve_result_ok(val)
    quota_add(n=1 if ok else 0, tries=1)
    return val


def is_free(s):
    # type==1 才是可预约座位; 占用看布尔字段 status: False=空闲, True=已占/预约中
    # (等价于 seat_status==1;  seat_status: 0=非座位元素, 1=空闲, 2=预约中, 3=已占用)
    return s.get("type") == 1 and not s.get("status")


def ban_set(ban):
    """把黑名单列表规范为大写集合(座位名或 key 均可)。"""
    try:
        return {str(x).strip().upper() for x in (ban or []) if str(x).strip()}
    except Exception:
        return set()


def is_banned(s, bans):
    """座位是否在黑名单内(座位名或 key 命中均算)。"""
    if not bans:
        return False
    return (str(s.get("name") or "").strip().upper() in bans
            or str(s.get("key") or "").strip().upper() in bans)


# ---------------------------------------------------------------- 座位权重
_ROOM_HINT = "电子阅览室"

# ---------------------------------------------------------------- 场馆档位
VENUE_TIERS = ("A", "B", "C")
VENUE_TIER_TEXT = {"A": "A 档（优先）", "B": "B 档（次选）", "C": "C 档（兜底）"}


def default_venue_tier(lib_name, lib_floor=""):
    """场馆默认档位：电子阅览室 3F=A，2F=B，其余场馆=C（只影响多场馆扫描顺序）。"""
    if _ROOM_HINT in str(lib_name or ""):
        fl = str(lib_floor or "").strip()
        if fl.startswith("3"):
            return "A"
        if fl.startswith("2"):
            return "B"
    return "C"


def venue_tier_rank(tier):
    """档位比较值，越小越优先；非法值按 C 处理。"""
    return {"A": 0, "B": 1, "C": 2}.get(str(tier or "C").strip().upper(), 2)


def sort_lib_ids_by_tier(lib_ids, venue_tiers=None):
    """按场馆档位稳定排序（同档维持调用方传入顺序）。"""
    tiers = venue_tiers or {}
    return sorted(list(lib_ids), key=lambda lid: venue_tier_rank(tiers.get(str(lid), "C")))


def _decay_from_top(row, max_row, top=10, bottom=1):
    """排号在 1..max_row 之间: max_row 排得 top 分, 1 排得 bottom 分, 其间线性递减。"""
    if max_row <= 1:
        return top
    row = min(max(int(row), 1), max_row)
    return max(bottom, min(top, top - (top - bottom) * (max_row - row) // (max_row - 1)))


def _peak_symmetric(row, peak_row, top=6, low=1):
    """峰值排得 top 分, 向两侧每排递减, 到 low 为止(越界排也按 low)。"""
    d = abs(int(row) - peak_row)
    if d == 0:
        return top
    return max(low, top - (5 * d + 1) // 2)


def floor_base(lib_name, lib_floor):
    """楼层基数: 电子阅览室 3 楼=200 / 2 楼=100 / 其他场馆=0。"""
    if _ROOM_HINT not in str(lib_name or ""):
        return 0
    fl = str(lib_floor or "")
    return 200 if fl.startswith("3") else (100 if fl.startswith("2") else 0)


def seat_weight_intra(lib_name, lib_floor, seat):
    """馆内相对权重 1..10（不含楼层基数），即软件内置的默认权重。

    座位号: 首位字母=区号, 第二位数字=排号, 末两位=座号, 如 A704/A区7排04号。
      电子阅览室-2楼: C区 C9XX=10, 按 C8XX..C1XX 递减到 1;
                      B区 B3XX=6(B区最高), 向两侧 B1XX/B5XX 递减到 1(B6XX同按1)。
      电子阅览室-3楼: A区 A6XX=10, 按 A6XX..A1XX 递减到 1;
                      例外: A6 排 A601..A610 按座号两两分组, 权重等同 A1..A5 排
                      (A601-02=A1, A603-04=A2, A605-06=A3, A607-08=A4, A609-10=A5),
                      A611 及以后仍按 A6 排最高档;
                      A7 排 A705/A704=6(A7排最高), 向两侧 A703/A706..递减到 1。
    同排座位默认权重相同; 非电子阅览室场馆/无法解析的座位名均为 1。
    """
    name = str(seat.get("name") if isinstance(seat, dict) else seat or "").strip().upper()
    if _ROOM_HINT not in str(lib_name or ""):
        return 1
    fl = str(lib_floor or "")
    m = re.match(r"^([A-Z])(\d)(\d{2})$", name)
    if not m:
        return 1
    zone, row, col = m.group(1), int(m.group(2)), int(m.group(3))
    if fl.startswith("2"):
        if zone == "C":
            return _decay_from_top(row, 9)
        if zone == "B":
            return _peak_symmetric(row, 3)
        return 1
    if fl.startswith("3"):
        if zone == "A":
            if row == 6 and 1 <= col <= 10:
                # A6 排前 10 座按座号两两分组, 权重降级到 A1..A5 排的水平
                return _decay_from_top((col + 1) // 2, 6)
            if row <= 6:
                return _decay_from_top(row, 6)
            if row == 7:
                return max(1, 6 - int(abs(col - 4.5)))
            return 1
        return 1
    return 1


def seat_weight(lib_name, lib_floor, seat):
    """最终权重 = 楼层基数 + 馆内权重(1..10)。

    电子-3楼 201..210 > 电子-2楼 101..110 > 其余场馆 1..10。
    """
    return floor_base(lib_name, lib_floor) + seat_weight_intra(lib_name, lib_floor, seat)


def eff_weight(seat, lib_name, lib_floor, wmap=None):
    """优先用用户自定义权重(1..10)，未设置时回落到内置规则。

    seat 可为座位 dict(需含 key/name) 或座位名字符串; wmap 为 {seat_key: 1..10}。
    """
    key, name = "", seat
    if isinstance(seat, dict):
        key, name = str(seat.get("key") or ""), seat.get("name")
    if wmap and key:
        try:
            v = int(wmap.get(key))
        except (TypeError, ValueError):
            v = 0
        if 1 <= v <= 10:
            return floor_base(lib_name, lib_floor) + v
    return seat_weight(lib_name, lib_floor, name)


def seat_neighbors(seat):
    """相邻座位名: 左右(|座号±1|)与前后(|排号±1|同座号), 如 A704 -> A703/A705/A604/A804。"""
    name = str(seat.get("name") if isinstance(seat, dict) else seat or "").strip().upper()
    m = re.match(r"^([A-Z])(\d)(\d{2})$", name)
    if not m:
        return set()
    z, r, c = m.group(1), int(m.group(2)), int(m.group(3))
    out = set()
    for dr, dc in ((0, -1), (0, 1), (-1, 0), (1, 0)):
        out.add(f"{z}{r + dr}{c + dc:02d}")
    return out


def pick_best_seat(free, lib_name="", lib_floor="", want=None, wmap=None):
    """多空座时: ①填写目标座位(优先级最高) > ②目标座位相邻(权重提升) > ③权重最高。

    同权重保持接口返回顺序不变; want 支持座位名或 key("3,5")。
    """
    want_up = [str(w).strip().upper() for w in (want or []) if str(w).strip()]
    if want_up:
        by_key = {str(s.get("key", "")).upper(): s for s in free}
        by_name = {str(s.get("name", "")).strip().upper(): s for s in free}
        for w in want_up:
            if w in by_key:
                return by_key[w]
            if w in by_name:
                return by_name[w]
    nb_keys, nb_names = set(), set()
    for w in want_up:
        m = re.match(r"^(\d+)\s*,\s*(\d+)$", w)
        if m:
            x, y = int(m.group(1)), int(m.group(2))
            nb_keys |= {f"{x - 1},{y}", f"{x + 1},{y}", f"{x},{y - 1}", f"{x},{y + 1}"}
        nb_names |= {n.upper() for n in seat_neighbors(w)}
    if nb_keys or nb_names:
        for s in free:
            if str(s.get("key", "")).upper() in nb_keys or str(s.get("name", "")).strip().upper() in nb_names:
                return s
    best, best_w = None, -1
    for s in free:
        w = eff_weight(s, lib_name, lib_floor, wmap)
        if w > best_w:
            best_w, best = w, s
    return best


# ---------------------------------------------------------------- 明日预约
def resolve_seat_key(cookie, lib_id, seat):
    """把座位名(如 A101)或 key(如 3,4) 解析成 key。"""
    seat = str(seat).strip()
    if re.match(r"^\d+\s*,\s*\d+$", seat):
        return seat.replace(" ", "")
    _, _, seats = fetch_layout(cookie, lib_id)
    up = seat.upper()
    for s in seats:
        if str(s.get("name", "")).upper() == up or str(s.get("key", "")).upper() == up:
            return s.get("key")
    raise ApiError(f"未找到座位: {seat}", None)


def resolve_seat_keys(cookie, lib_id, seats_text):
    """把多个座位(空白分隔, name 或 key)解析成 key 列表(按填写顺序, 去重)。"""
    out = []
    for part in re.split(r"[\s，、]+", str(seats_text or "").strip()):
        if not part:
            continue
        k = resolve_seat_key(cookie, lib_id, part)
        if k and str(k) not in out:
            out.append(str(k))
    return out


def pre_warmup(cookie, lib_id):
    gql(cookie, "libLayout", QUERY_PRE_WARMUP, {"libId": int(lib_id)})


def pre_save(cookie, lib_id, seat_key, captcha_code="", captcha="", raw=False):
    if CLICK_WRITER is not None:
        return CLICK_WRITER(int(lib_id), str(seat_key).strip(), "tomorrow")
    # 常规选座的 key 需要追加一个 ".";
    # 官方「常用座位-选座」用的是服务端返回的原始 seat_key(不带 "."), 用 raw=True 保持原样。
    try:
        key = str(seat_key).strip()
        if not raw and not key.endswith("."):
            key = f"{key}."
        d = gql(cookie, "save", MUT_PRE_SAVE,
                {"key": key, "libid": int(lib_id),
                 "captchaCode": captcha_code, "captcha": captcha})
    except ApiError as e:
        _check_risk_stop(e)
        raise
    _check_risk_stop(d)
    return d


def pre_info(cookie):
    d = gql(cookie, "prereserve", QUERY_PRE_INFO, {})
    return (((d.get("userAuth") or {}).get("prereserve") or {}).get("prereserve"))


# ---------------------------------------------------------------- 官方常用座位(两个槽位)
# 官方 H5 的常用座位存在账号里(最多两个槽位), 每条 {id, info, lib_id, seat_key, status}。
# 写入只有一个入口: mutation set, 参数是**整表数组**, 所以每次都要把两个槽位一起带上。
QUERY_OFTENSEAT = """query index {
  userAuth { oftenseat {
    prereserveList { id info lib_id seat_key status }
  } } }"""

MUT_OFTENSEAT_SET = """mutation set($oftenSeats: [OffenSeat]) {
  userAuth { oftenseat { set(oftenSeats: $oftenSeats) } } }"""


def often_seats(cookie):
    """读取账号里「明日预约」视角的常用座位(prereserveList)。"""
    d = gql(cookie, "index", QUERY_OFTENSEAT, {})
    node = ((d.get("userAuth") or {}).get("oftenseat") or {})
    out = []
    for x in (node.get("prereserveList") or []):
        out.append({"id": x.get("id"), "info": x.get("info"),
                    "lib_id": x.get("lib_id"), "seat_key": x.get("seat_key"),
                    "status": x.get("status")})
    return out


def often_seats_set(cookie, seats):
    """整表写入常用座位, 返回写入后的真实结果(以服务端为准)。"""
    payload = []
    for s in (seats or []):
        if not s.get("lib_id"):
            continue
        payload.append({"id": int(s.get("id") or 0),
                        "lib_id": str(s.get("lib_id")),
                        "seat_key": (str(s["seat_key"]) if s.get("seat_key") else None)})
    gql(cookie, "set", MUT_OFTENSEAT_SET, {"oftenSeats": payload})
    return often_seats(cookie)


def often_seats_arrange(cur, slot, lib_id, seat_key):
    """把第 slot(0/1) 个槽位换成 lib_id+seat_key, 另一个槽位原样保留。

    服务端 set 的覆盖语义没法从读接口看出来, 所以每次都提交两个槽位:
    要改的那条沿用原 id(没有则 0=新增), 另一条原值回传 —— 两种语义下结果一致。
    """
    arr = []
    for i in range(2):
        if i == slot:
            old = cur[i] if i < len(cur) else {}
            arr.append({"id": old.get("id") or 0,
                        "lib_id": str(lib_id), "seat_key": str(seat_key)})
        elif i < len(cur) and cur[i].get("seat_key"):
            arr.append({"id": cur[i].get("id") or 0,
                        "lib_id": cur[i].get("lib_id"),
                        "seat_key": cur[i].get("seat_key")})
    return arr


# 今日预约状态官方语义(源自 web.traceint.com 首页状态机):
#   1 -> 签到提醒(开馆前预约) 2 -> 已预约·待签到 3 -> 已签到(学习中)
#   4 -> 已签到·暂离中 5 -> 已签到·被监督
RESERVE_STATE = {
    1: ("wait", "已预约·待签到"),
    2: ("wait", "已预约·待签到"),
    3: ("used", "已签到·学习中"),
    4: ("used", "已签到·暂离中"),
    5: ("used", "已签到·被监督"),
}

QUERY_CURRENT = """query index {
  userAuth {
    reserve {
      reserve { token status lib_id lib_name lib_floor seat_key seat_name
                date exp_date exp_date_str validate_date diff isRecord isChooseSeat }
      getSToken
    }
    currentUser { user_id user_nick }
  } }"""


def _sane_epoch(v, now, back=2 * 86400, ahead=3 * 86400):
    """把可能是 秒/毫秒 时间戳的数字规范为秒级 epoch; 不在合理窗口内返回 None。"""
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    if n > 1e12:        # 毫秒
        n /= 1000.0
    if 1e9 <= n <= 1e11 and (now - back) <= n <= (now + ahead):
        return n
    return None


def reserve_exp_epoch(r, now=None):
    """解析今日预约的「到期(最晚签到)」时刻, 返回秒级 epoch 或 None。

    字段优先级: exp_date(epoch) → validate_date(epoch) → diff(剩余) → exp_date_str(文本)。
    """
    if not r:
        return None
    now = now if now is not None else time.time()
    for f in ("exp_date", "validate_date"):
        ep = _sane_epoch(r.get(f), now)
        if ep:
            return ep
    try:
        diff = float(r.get("diff"))
        if 0 < diff:
            if diff > 259200:       # 明显是毫秒 (超过 3 天)
                diff /= 1000.0
            if 0 < diff <= 259200:
                return now + diff
    except (TypeError, ValueError):
        pass
    s = str(r.get("exp_date_str") or "").strip()
    if not s:
        return None
    if s.isdigit() and len(s) >= 10:
        ep = _sane_epoch(s, now)
        if ep:
            return ep
    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?", s)
    if not m:
        m2 = re.search(r"(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?", s)
        if m2:
            y = datetime.fromtimestamp(now).year
            m = None
            try:
                dt = datetime(y, int(m2.group(1)), int(m2.group(2)),
                              int(m2.group(3)), int(m2.group(4)), int(m2.group(5) or 0))
                if dt.timestamp() < now - 7 * 86400:
                    dt = dt.replace(year=y + 1)
                return dt.timestamp()
            except ValueError:
                return None
        return None
    try:
        dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                      int(m.group(4)), int(m.group(5)), int(m.group(6) or 0))
    except ValueError:
        return None
    return dt.timestamp()


def my_seats(cookie):
    """查询「我的座位」: 今日已预约 + 明日预约。返回 dict。

    今日预约附带状态(官方 H5 状态机):
      status=2 -> 已预约·待签到; 3 -> 已签到(学习中); 4 -> 已签到·暂离中; 5 -> 已签到·被监督
    """
    out = {"ok": True, "user": None, "today": None, "tomorrow": None, "s_token": None}
    try:
        d = gql(cookie, "index", QUERY_CURRENT, {})
        ua = d.get("userAuth") or {}
        out["user"] = ua.get("currentUser")
        reserve = ua.get("reserve") or {}
        out["today"] = reserve.get("reserve")
        out["s_token"] = reserve.get("getSToken")
        r = out["today"]
        if r:
            st = r.get("status")
            r["state_kind"], r["state_text"] = (
                RESERVE_STATE.get(st, ("other", f"状态{st}") if st is not None else (None, "")))
    except ApiError as e:
        out["ok"] = False
        out["error"] = f"{e}"
        return out
    try:
        out["tomorrow"] = pre_info(cookie)
        m = out["tomorrow"]
        if m:
            used = bool(m.get("is_used"))
            m["state_kind"], m["state_text"] = (("used", "已使用") if used else ("pending", "已预约·明日待用"))
    except ApiError:
        pass
    return out


def cancel_reservation(cookie, s_token=None):
    """退选(取消)当前预约。s_token 缺省时自动从 my_seats 获取。"""
    if not s_token:
        s_token = my_seats(cookie).get("s_token")
    if not s_token:
        raise ApiError("当前没有可退选的预约", 0)
    try:
        return gql(cookie, "reserveCancle", MUT_CANCEL, {"sToken": s_token})
    except ApiError as e:
        if "成功" in str(e):
            return {"data": {"userAuth": {"reserve": {"reserveCancle": {"msg": str(e)}}}}}
        raise


def pre_cancel(cookie):
    """退选(取消)明日预约。"""
    try:
        return gql(cookie, "cancle", MUT_PRE_CANCEL, {})
    except ApiError as e:
        if "成功" in str(e):
            return {"userAuth": {"prereserve": {"cancle": True}}}
        raise


# ---------------------------------------------------------------- 自动换座
SWAP_CONDS = {1: "换到指定场馆(有空座就换)", 2: "换到指定排(整排任一空座)",
              3: "换到指定座位", 4: "换到更好座位(权重更高; 目标座位视同馆内最高)"}

# 选座条件: 四种条件与换座一致, 仅作为候选池过滤层;
# 底层多种空座时的挑选(pick_best_seat / 权重降序)对所有模式通用。
SEAT_CONDS = {1: "指定场馆(出现空座即选)", 2: "指定排(该排任一空座)",
              3: "指定座位(可含相邻 4 座)", 4: "更好座位(权重最高)"}


def cond_filter_seats(free, cond_type, cond_val="", include_nb=False, log_fn=None):
    """条件的候选过滤层 (底层权重挑选在此之上, 对抢座/明日预约/换座通用)。

    cond_type: 1=不过滤(场馆内全部空座)  2=按排过滤(区+排, 如 C5)
               3=指定座位(名字或 key, include_nb 时连同其相邻 4 座)  4=不过滤(权重最高由底层实现)
    """
    log_fn = log_fn or (lambda m: None)
    if cond_type == 2:
        rowpref = str(cond_val or "").strip().upper()
        if not re.match(r"^[A-Z]\d$", rowpref):
            log_fn(f"排号格式错误「{rowpref}」(应为 区+排, 如 C5)")
            return []
        return [s for s in free if _row_prefix(s.get("name")) == rowpref]
    if cond_type == 3:
        v = str(cond_val or "").strip().upper()
        if not v:
            log_fn("未填写指定座位")
            return []
        want_names, want_keys = set(), set()
        for tok in re.split(r"[\s，、]+", v):
            if not tok:
                continue
            if "," in tok:
                want_keys.add(tok)
                if include_nb:
                    want_keys |= _seat_neighbor_keys(tok)
            else:
                want_names.add(tok)
                if include_nb:
                    want_names |= seat_neighbors(tok)
        return [s for s in free
                if str(s.get("name", "")).strip().upper() in want_names
                or str(s.get("key", "")).upper() in want_keys]
    return list(free)  # cond 1/4


def _wants_in(seats, want_up):
    """从座位列表中挑出与目标座位(name 或 key)匹配的座位。"""
    wt = {str(w).strip().upper() for w in (want_up or []) if str(w).strip()}
    if not wt:
        return []
    return [s for s in seats
            if str(s.get("name", "")).strip().upper() in wt
            or str(s.get("key", "")).upper() in wt]


def _merge_seats(*pools):
    """合并多个座位列表(按 key 去重, 保持先出现的顺序)。"""
    out, seen = [], set()
    for pool in pools:
        for s in pool:
            k = str(s.get("key", ""))
            if k not in seen:
                seen.add(k)
                out.append(s)
    return out


def _swap_state(cur):
    """由当日预约 status 映射换座可用状态: wait(1/2)=已预约未签到, used(3/4/5)=已签到使用中。"""
    st = cur.get("status")
    return "wait" if st in (1, 2) else ("used" if st in (3, 4, 5) else "other")


def _row_prefix(name):
    """座位所在排: A504 -> A5 (区+排两位); 非标准名返回 None。"""
    m = re.match(r"^([A-Z])(\d)\d{2}$", str(name or "").strip().upper())
    return (m.group(1) + m.group(2)) if m else None


def _seat_neighbor_keys(seat_key):
    """按 key(x,y) 的相邻 4 座: 用于指定座位(key 形式)时的邻接。"""
    m = re.match(r"^(\d+)\s*,\s*(\d+)$", str(seat_key or "").strip())
    if not m:
        return set()
    x, y = int(m.group(1)), int(m.group(2))
    return {f"{x - 1},{y}", f"{x + 1},{y}", f"{x},{y - 1}", f"{x},{y + 1}"}


def swap_round(cookie, cur, lib_ids, cond_type, cond_val="", include_nb=True, log_fn=None,
               stats=None, ban=None, wmaps=None):
    bans = ban_set(ban)
    """扫描一轮目标场馆, 返回符合换座条件的候选座位 dict 或 None。

    cond_type: 1=指定场馆空座  2=指定排(区+排)  3=指定座位(可含相邻)  4=权重更高
    候选挑选与权重规则共用 pick_best_seat (指定 > 相邻提升 > 权重降序);
    条件过滤层统一走 cond_filter_seats (与抢座/明日预约共用)。
    """
    log_fn = log_fn or (lambda m: None)
    cur_key = str(cur.get("seat_key") or "").strip().upper()
    cur_name = str(cur.get("seat_name") or "").strip().upper()
    cur_w = eff_weight({"key": cur.get("seat_key"), "name": cur_name},
                       cur.get("lib_name") or "", cur.get("lib_floor") or "",
                       (wmaps or {}).get(str(cur.get("lib_id"))))
    if cond_type == 3 and not str(cond_val or "").strip():
        log_fn("未填写指定座位")
        return None

    for idx, lid in enumerate(lib_ids):
        if idx:
            time.sleep(request_gap())
        try:
            quota_count_poll()
            lib, _, seats = fetch_layout(cookie, lid)
        except ApiError as e:
            log_fn(f"场馆 {lid}: {e}")
            if stats is not None:
                stats["errors"] = stats.get("errors", 0) + 1
            continue
        ln, lf = (lib or {}).get("lib_name", ""), (lib or {}).get("lib_floor", "")
        wmap = (wmaps or {}).get(str(lid))
        if stats is not None:
            stats["libs"] += 1
            stats["free"] += sum(1 for s in seats if is_free(s))
        free = [s for s in seats if is_free(s)
                and str(s.get("key", "")).upper() != cur_key
                and str(s.get("name", "")).strip().upper() != cur_name
                and not is_banned(s, bans)]
        if not free:
            continue
        cands = cond_filter_seats(free, cond_type, cond_val, include_nb, log_fn)
        if cond_type == 4:
            cands = [s for s in cands if eff_weight(s, ln, lf, wmap) > cur_w]
        if stats is not None:
            stats["ok"] += len(cands)
        if not cands:
            continue
        cand = pick_best_seat(cands, ln, lf, [cond_val.strip().upper()] if cond_type == 3 else None, wmap=wmap)
        if cand:
            return {"lib_id": lid, "lib_name": ln, "lib_floor": lf,
                    "key": cand.get("key"), "name": cand.get("name"),
                    "weight": eff_weight(cand, ln, lf, wmap)}
    return None


def swap_round_best(cookie, cur, lib_ids, log_fn=None, want=None, stats=None,
                    venue_tiers=None, ban=None, wmaps=None):
    """条件 4 专用: 跨多个场馆全局找权重更高的空座, 取最高者。

    目标座位(可选, name 或 key, 空格分隔可多个): 视为「该馆默认权重最高的座位」——
    有效权重 = 该场馆座位中的最高权重, 以此参与换座判断(仍需严格高于当前座位);
    挑选时目标座位优先于同权重其他座位。
    目标留空 = 纯权重最高。同权重保持场馆列表顺序 → 接口顺序 (稳定排序, 不随机)。
    返回候选 dict 或 None。
    """
    log_fn = log_fn or (lambda m: None)
    want = want if isinstance(want, (list, tuple, set)) else [want]
    bans = ban_set(ban)
    want_up = [str(w).strip().upper() for w in want if str(w or "").strip()]
    venue_tiers = venue_tiers or {}
    cur_key = str(cur.get("seat_key") or "").strip().upper()
    cur_name = str(cur.get("seat_name") or "").strip().upper()
    cur_w = eff_weight({"key": cur.get("seat_key"), "name": cur_name},
                       cur.get("lib_name") or "", cur.get("lib_floor") or "",
                       (wmaps or {}).get(str(cur.get("lib_id"))))
    cur_tier = venue_tier_rank(venue_tiers.get(str(cur.get("lib_id")), "C"))
    pool = []
    for idx, lid in enumerate(lib_ids):
        if idx:
            time.sleep(request_gap())
        try:
            quota_count_poll()
            lib, _, seats = fetch_layout(cookie, lid)
        except ApiError as e:
            log_fn(f"场馆 {lid}: {e}")
            if stats is not None:
                stats["errors"] = stats.get("errors", 0) + 1
            continue
        ln, lf = (lib or {}).get("lib_name", ""), (lib or {}).get("lib_floor", "")
        wmap = (wmaps or {}).get(str(lid))
        lid_tier = venue_tier_rank(venue_tiers.get(str(lid), "C"))
        if lid_tier > cur_tier:
            continue
        if stats is not None:
            stats["libs"] += 1
            stats["free"] += sum(1 for s in seats if is_free(s))
        w_top = max((eff_weight(s, ln, lf, wmap) for s in seats), default=1)
        for s in seats:
            if not is_free(s) or is_banned(s, bans):
                continue
            if str(s.get("key", "")).upper() == cur_key:
                continue
            if str(s.get("name", "")).strip().upper() == cur_name:
                continue
            w = eff_weight(s, ln, lf, wmap)
            hit = (str(s.get("key", "")).strip().upper() in want_up
                   or str(s.get("name", "")).strip().upper() in want_up)
            w_eff = w_top if hit else w     # 目标座位: 视为该馆默认权重最高
            # 档位优先: 更高档可直接换; 同档仍要求严格高于当前座位; 更低档不换。
            if lid_tier < cur_tier or (lid_tier == cur_tier and w_eff > cur_w):
                pool.append({"lib_id": lid, "lib_name": ln, "lib_floor": lf,
                             "key": s.get("key"), "name": s.get("name"),
                             "weight": w, "eff_weight": w_eff, "is_want": hit,
                             "tier_rank": lid_tier})
    if stats is not None:
        stats["ok"] += len(pool)
    if not pool:
        return None
    pool.sort(key=lambda c: (c["tier_rank"], 0 if c["is_want"] else 1, -c["eff_weight"]))
    return pool[0]


def list_libs_text(cookie, lib_ids):
    """把一批 libId 转成「名字」列表标题, 失败返回 None。"""
    try:
        info = {int(lb.get("libId")): lb.get("lib_name") or "" for lb in list_libs(cookie)}
    except Exception:
        return None
    parts = [info.get(lid) or str(lid) for lid in lib_ids]
    return "、".join(parts) or None


SWAP_PROG_EVERY = 30.0    # 换座监测进度日志刷新间隔(秒)
RENEW_TRIES = 3          # 换座期间自动续预约的重约尝试次数
RENEW_GAP = 0.8          # 退座后到重约的基准延迟(秒); 0 = 取消后立即重约


def renew_gap_seconds(base=None):
    """退座到重约之间的等待秒数: base × (1 ± POLL_JITTER_RATIO), 不小于 0。"""
    try:
        base = float(RENEW_GAP if base is None else base)
    except (TypeError, ValueError):
        base = RENEW_GAP
    if base <= 0:
        return 0.0
    return max(0.0, base * random.uniform(1 - POLL_JITTER_RATIO, 1 + POLL_JITTER_RATIO))


def _emit_swap_event(on_event, ev):
    """安全回调换座过程事件(供 webui 发送邮件), 回调异常不影响换座。"""
    try:
        if callable(on_event):
            on_event(ev)
    except Exception:
        pass


def run_auto_swap(cookie, mode, lib_ids, cond_type, cond_val="", include_nb=True,
                  interval=2, log=None, stop=None, want=None, on_event=None,
                  venue_tiers=None, ban=None, wmaps=None, cooldown=None,
                  renew_gap=None):
    """自动换座任务主循环 (只读监控; 退选→立即抢占→失败 forgiveness/回抢)。

    mode: 1=已预约未签到换座  2=已签到使用中换座
    want: cond 4 专用目标座位(可多个), 视为该馆默认权重最高的座位, 空出即优先换。
    完成一次换座(或回抢恢复)后整任务结束。
    on_event: 可选回调; 未签到模式临近最晚签到自动续预约, 成功/失败回调事件 dict(邮件通知用)。
    """
    interval = max(0.5, float(interval or 1.5))
    stop = stop or (lambda: False)
    log = log or (lambda m: None)
    venue_tiers = {str(k): str(v or "C").strip().upper()
                   for k, v in (venue_tiers or {}).items()}
    renew_streak = 0
    last_prog = 0.0
    n_round = 0
    failures = 0
    if cond_type not in SWAP_CONDS:
        cond_type = 4
    if cond_type == 1 and not lib_ids:
        log("自动换座: 请至少选择 1 个目标场馆")
        return
    if cond_type == 2 and not re.match(r"^[A-Z]\d$", str(cond_val or "").strip().upper()):
        log("自动换座: 请填写有效的排号(区+排, 如 C5)")
        return
    if cond_type == 3 and not str(cond_val or "").strip():
        log("自动换座: 请填写指定座位")
        return
    c_txt = SWAP_CONDS[cond_type]
    if cond_type == 4:
        if lib_ids:
            ids_txt = " ".join(str(x) for x in lib_ids)
            c_txt += " (限定场馆: " + (list_libs_text(cookie, lib_ids) or ids_txt) + ")"
        else:
            c_txt += " (全部场馆)"
        want = want if isinstance(want, (list, tuple, set)) else [want]
        want = [str(w).strip() for w in want if str(w or "").strip()]
        if want:
            c_txt += " | 目标座位: " + " ".join(want)
    mode_txt = "已预约未签到换座" if mode == 1 else "已签到使用中换座"
    log(f"自动换座启动: {mode_txt} | 条件: {c_txt} | 场馆: {lib_ids or '—'} | "
        f"每 {interval:g}s 扫描(随机浮动 ±{int(POLL_JITTER_RATIO * 100)}%)")
    cd = cooldown if isinstance(cooldown, Cooldown) else Cooldown()
    log(f"轮询冷却: {cd.describe()}")
    if venue_tiers:
        groups = {t: [str(i) for i in (lib_ids or []) if venue_tiers.get(str(i), "C") == t]
                  for t in VENUE_TIERS}
        log("场馆档位: " + " | ".join(
            f"{t}档={','.join(groups[t]) or '—'}" for t in VENUE_TIERS))
    while not stop():
        n_round += 1
        cd.tick(log, stop)
        try:
            ms = my_seats(cookie)
        except ApiError as e:
            log(f"读取当前预约失败: {e}")
            failures += 1
            time.sleep(poll_delay(interval, failures))
            continue
        failures = 0
        cur = ms.get("today")
        if not cur:
            log("当前没有今日预约, 自动换座结束")
            return
        cur_lid = str(cur.get("lib_id") or "")
        if cur_lid and cur_lid not in venue_tiers:
            venue_tiers[cur_lid] = default_venue_tier(cur.get("lib_name"), cur.get("lib_floor"))
        kind = _swap_state(cur)
        need = "wait" if mode == 1 else "used"
        if kind != need:
            if mode == 1 and kind == "used":
                log("检测到当前座位已完成签到, 自动换座结束")
            else:
                log(f"所选模式与当前状态不符: 当前「{cur.get('state_text') or kind}」, "
                    f"请使用{'未签到' if need == 'wait' else '使用中'}换座模式")
            return
        if mode == 1:
            exp = reserve_exp_epoch(cur)
            if exp is not None and exp - time.time() < 120:
                seat_desc = (f"{cur.get('lib_name') or ''}"
                             f"{'-' + str(cur.get('lib_floor')) if cur.get('lib_floor') else ''} "
                             f"{cur.get('seat_name') or cur.get('seat_key')}").strip()
                log(f"距最晚签到不足 2 分钟, 开始自动续预约: 取消预约并立即重约 {seat_desc} ...")
                cancel_ok, cancel_err = True, ""
                try:
                    cancel_reservation(cookie, ms.get("s_token"))
                except ApiError as e:
                    cancel_ok, cancel_err = False, str(e)
                if not cancel_ok:
                    log(f"自动续预约失败(取消预约失败): {cancel_err} — 未做任何改动, 自动换座结束")
                    _emit_swap_event(on_event, {"type": "renew_fail", "stage": "cancel",
                                                "err": cancel_err, "cur": cur, "exp": exp})
                    return
                gap = renew_gap_seconds(renew_gap)
                log(f"已取消原预约, {gap:.2f}s 后重约同一座位 ..." if gap > 0
                    else "已取消原预约, 立即重约同一座位 ...")
                if gap > 0 and not _sleep_interruptible(gap, stop):
                    log("已停止")
                    return
                ok, err = False, ""
                for i in range(RENEW_TRIES):
                    fatal = ""
                    try:
                        val = reserve(cookie, cur.get("lib_id"),
                                      str(cur.get("seat_key") or "").replace(" ", ""))
                        ok = bool(val) or "成功" in str(val)
                        if ok:
                            break
                        err = f"返回 {val!r}"
                        if _is_taken_error(str(val)):
                            fatal = "座位已被他人占用"
                    except RiskStopError as e:
                        log(f"重约被风控拦截「{e.reason}」, 立即停止 — 原座位已取消, 请尽快手动处理")
                        _emit_swap_event(on_event, {"type": "renew_fail", "stage": "risk",
                                                    "err": str(e.reason), "cur": cur, "exp": exp})
                        return
                    except ApiError as e:
                        err = str(e)
                        ok = "成功" in err
                        if ok:
                            break
                        kind = classify_error(e)
                        if kind == ERR_RISK:
                            fatal = f"风控拦截({e})"
                        elif kind == ERR_TAKEN:
                            fatal = "座位已被他人占用"
                        elif kind in (ERR_AUTH, ERR_CAPTCHA):
                            fatal = f"{ERR_LABELS.get(kind, kind)}({e})"
                    except Exception as e:
                        err = str(e)
                    if fatal:
                        log(f"重约失败: {fatal} — 立即停止, 原座位已取消, 请尽快手动处理")
                        _emit_swap_event(on_event, {"type": "renew_fail", "stage": "reserve",
                                                    "err": fatal, "cur": cur, "exp": exp})
                        return
                    log(f"重约失败(第 {i + 1}/{RENEW_TRIES} 次): {err} — 已计入风控计数")
                    if i < RENEW_TRIES - 1:
                        for _ in range(12):
                            time.sleep(0.1)
                if not ok:
                    log(f"自动续预约失败(重约 {RENEW_TRIES} 次): {err} — 原座位已取消, 自动换座结束")
                    _emit_swap_event(on_event, {"type": "renew_fail", "stage": "reserve",
                                                "err": err, "cur": cur, "exp": exp})
                    return
                new_exp = None
                try:
                    ms3 = my_seats(cookie)
                    cur3 = (ms3 or {}).get("today")
                    if cur3:
                        new_exp = reserve_exp_epoch(cur3)
                except Exception:
                    pass
                if new_exp is not None and abs(new_exp - exp) < 1:
                    renew_streak += 1
                    log("提示: 续约后到期时间未延长(仍为 "
                        + time.strftime("%H:%M:%S", time.localtime(new_exp))
                        + "), 连续第 %d 次" % renew_streak)
                    if renew_streak >= 3:
                        log("连续 3 次续约后到期时间均未延长, 自动换座结束(避免无效循环)")
                        return
                else:
                    renew_streak = 0
                log(f"自动续预约成功! {seat_desc} 已重新预约 ✔ — 继续自动换座")
                _emit_swap_event(on_event, {"type": "renew_ok", "cur": cur,
                                            "exp": exp, "new_exp": new_exp})
                failures = 0
                time.sleep(poll_delay(interval, failures))
                continue
        ids = lib_ids
        if cond_type == 4 and not ids:
            try:
                ids = [lb["libId"] for lb in list_libs(cookie) if lb.get("open")]
            except Exception as e:
                log(f"获取场馆列表失败: {e}")
                failures += 1
                time.sleep(poll_delay(interval, failures))
                continue
        ids = sort_lib_ids_by_tier(ids, venue_tiers)
        stats = {"libs": 0, "free": 0, "ok": 0, "errors": 0}
        if cond_type == 4:
            cand = swap_round_best(cookie, cur, ids, log, want, stats=stats,
                                   venue_tiers=venue_tiers, ban=ban, wmaps=wmaps)
        else:
            cand = swap_round(cookie, cur, ids, cond_type, cond_val, include_nb, log, stats=stats,
                             ban=ban)
        if not cand:
            now_p = time.time()
            if now_p - last_prog >= SWAP_PROG_EVERY:
                last_prog = now_p
                exp_txt = "—"
                try:
                    ep = reserve_exp_epoch(cur)
                    if ep:
                        exp_txt = time.strftime("%H:%M", time.localtime(ep))
                except Exception:
                    exp_txt = "—"
                log(f"监测中(第 {n_round} 轮): 扫描 {stats['libs']}/{len(ids)} 馆, "
                    f"空座 {stats['free']} 个, 符合条件 {stats['ok']} 个 | 当前 "
                    f"{cur.get('seat_name') or cur.get('seat_key')} 到期 {exp_txt}, 继续监测")
            failures = failures + 1 if stats.get("errors") and not stats.get("libs") else 0
            time.sleep(poll_delay(interval, failures))
            continue
        new_name, new_key, nlid = cand.get("name"), cand.get("key"), cand.get("lib_id")
        log(f"发现目标空座 {new_name}({cand.get('lib_name')}-{cand.get('lib_floor')}) — "
            f"退选 {cur.get('seat_name')} 并立即抢占")
        try:
            cancel_reservation(cookie, ms.get("s_token"))
        except ApiError as e:
            log(f"退选失败: {e} (本次放弃, 继续监控)")
            failures += 1
            time.sleep(poll_delay(interval, failures))
            continue
        ok_new = False
        err_new = ""
        try:
            val = reserve(cookie, nlid, new_key)
            ok_new = reserve_result_ok(val)
        except ApiError as e:
            err_new = str(e)
            if "成功" in err_new:
                ok_new = True
            else:
                log(f"抢占 {new_name} 失败: {err_new}")
        if ok_new:
            log(f"换座成功: {cur.get('seat_name')} → {new_name} ✔")
            return
        try:
            val = reserve(cookie, cur.get("lib_id"),
                          str(cur.get("seat_key") or "").replace(" ", ""))
            ok_back = reserve_result_ok(val)
        except ApiError as e:
            log(f"回抢原座 {cur.get('seat_name')} 失败: {e}")
            ok_back = False
        if ok_back:
            log(f"新座未能抢占成功, 已回抢恢复原座位 {cur.get('seat_name')} ✔")
        else:
            log("!!! 新座抢占失败且回抢原座位也失败 — 请立刻在 App 手动选座, 避免失去座位")
        return


def _close_ws(ws):
    if ws is None:
        return
    try:
        ws.close()
    except Exception:
        pass


def enter_queue(cookie, log=None, stop=None, open_at=None, hold=False):
    """明日预约排队通道(websocket)。返回 (status, message, websocket)。

    status:
      entered  已真正进入抢座系统, 可以开始选座
      direct   排队组件不可用, 直接尝试预约
      retry    本次未进入(连接失败/未开放/被拦截等), 应立即重试
      login    登录失效, 应停止
      stopped  用户已停止
      fatal    服务器明确拒绝(闭馆/结束/名额满/风控), 应停止

    - open_at: 最早发送排队请求的时间(epoch 秒); 之前保持 websocket 连接但不发送。
    - hold=True: 进入成功后不关闭连接, 由调用方在选座完成后关闭。
    - 不设排队超时: 连接建立后会一直等待 data==0; 连接断开则返回 retry 由外层重连。
    """
    def _log(t):
        if log:
            log(t)

    def _stopped():
        return stop is not None and stop.is_set()

    try:
        import websocket  # websocket-client
    except ImportError:
        return "direct", "未安装 websocket-client, 跳过排队(仍尝试直接预约)", None
    # ws 握手要带"当前"的 Cookie: 文件里那份的 SERVERID 是登录那一刻的值,
    # 而 HTTP 侧早就被 jar 刷新过。从同一个 jar 取, 让两条连接的口径一致。
    ws_ck = cookie
    try:
        _jar = _ti_session(cookie).cookies.get_dict()
        if _jar.get("Authorization"):
            _order = [k for k in ("SERVERID", "Authorization") if k in _jar]
            _order += [k for k in _jar if k not in _order]
            ws_ck = "; ".join(f"{k}={_jar[k]}" for k in _order)
    except Exception:
        pass
    headers = [f"Cookie: {ws_ck}", "Origin: https://web.traceint.com", f"User-Agent: {UA}"]
    try:
        ws = websocket.create_connection(QUEUE_URL, header=headers, timeout=3.0)
    except Exception as e:
        return "retry", f"排队通道连接异常, 立即重试: {e}", None
    keep_ws = False
    last_send = 0.0
    last_pos = None
    last_pos_log = 0.0
    first_send = True
    not_open_hits = 0        # 连续收到「未到预约时间」的次数, 用于指数退避
    try:
        if open_at is not None and time.time() < open_at:
            _log("已连接排队通道, 等待到点发送排队请求 ...")
            while True:
                if _stopped():
                    return "stopped", "已停止", None
                remain = open_at - time.time()
                if remain <= 0:
                    break
                if remain > 0.005:
                    time.sleep(min(remain, 0.02))
        while True:
            if _stopped():
                return "stopped", "已停止", None
            now = time.time()
            if open_at is not None and now < open_at:
                remain = open_at - now
                time.sleep(min(remain, 0.005) if remain <= 0.005 else min(remain, 0.02))
                continue
            if now - last_send >= 1.0:
                try:
                    ws.send(QUEUE_PAYLOAD)
                except Exception as e:
                    return "retry", f"排队通道发送失败, 立即重试: {e}", None
                last_send = time.time()
                if first_send:
                    first_send = False
                    _log("预约时间到, 已发送排队请求 ...")
            try:
                ws.settimeout(0.4)
                msg = ws.recv()
            except Exception:
                if not getattr(ws, "connected", True):
                    return "retry", "排队通道连接已断开, 立即重连", None
                msg = None
            if msg == "" and not getattr(ws, "connected", True):
                return "retry", "排队通道连接已断开, 立即重连", None
            if not msg:
                continue
            try:
                payload = json.loads(msg)
            except Exception:
                payload = None
            if isinstance(payload, dict):
                raw_msg = str(payload.get("msg") or "").strip()
                if str(payload.get("msg")) == "1000" or payload.get("code") == 40001:
                    return "login", "登录已失效(排队通道), 请重新登录", None
                if any(h in raw_msg for h in QUEUE_FATAL_HINTS):
                    return "fatal", f"排队通道拒绝: {raw_msg}", None
                if any(h in raw_msg for h in QUEUE_NOT_OPEN_HINTS) or QUEUE_NOT_OPEN_RE.search(raw_msg):
                    # 还没到开放时间(或服务器时钟略有偏差): 不当作成功, 也不立刻重发。
                    # 指数退避: 0.4 → 0.64 → 1.02 → 1.64 → 2.62 → 3.0(封顶)。
                    # 前几次很快(保住开闸瞬间的反应速度), 之后拉长(避免请求洪水)。
                    not_open_hits += 1
                    wait = min(QUEUE_BACKOFF_BASE * (QUEUE_BACKOFF_GROWTH ** (not_open_hits - 1)),
                               QUEUE_BACKOFF_MAX)
                    last_send = time.time() + wait - 1.0
                    time.sleep(min(wait, 0.5))
                    continue
                code = payload.get("code")
                if code not in (0, "0", None):
                    if code == 1000:
                        return "fatal", f"服务器要求图形验证码({raw_msg or code})", None
                    return "retry", f"排队通道错误: {raw_msg or code}", None
                d = payload.get("data")
                try:
                    d = int(d) if d is not None else None
                except (TypeError, ValueError):
                    d = None
                if d == 0:
                    if not raw_msg or any(h in raw_msg for h in QUEUE_CONTINUE):
                        keep_ws = bool(hold)
                        text = (f"排队成功, 请在2分钟之内选座 ({raw_msg})"
                                if raw_msg else "排队成功, 请在2分钟之内选座")
                        return "entered", text, (ws if hold else None)
                    return "retry", f"排队通道未确认成功: {raw_msg}", None
                if d is not None and d > 0:
                    if d != last_pos or now - last_pos_log >= 30.0:
                        last_pos = d
                        last_pos_log = now
                        _log(f"排队中, 前方 {d} 人 ...")
                    continue
            low = str(msg).lower()
            if any(k in str(msg) for k in QUEUE_FATAL_HINTS):
                return "fatal", f"排队通道拒绝: {msg}", None
            if any(k in str(msg) for k in QUEUE_NOT_OPEN_HINTS) or QUEUE_NOT_OPEN_RE.search(str(msg)):
                # 同上: 指数退避, 前快后慢。
                not_open_hits += 1
                wait = min(QUEUE_BACKOFF_BASE * (QUEUE_BACKOFF_GROWTH ** (not_open_hits - 1)),
                           QUEUE_BACKOFF_MAX)
                last_send = time.time() + wait - 1.0
                time.sleep(min(wait, 0.5))
                continue
            if any(k in low for k in QUEUE_CONTINUE):
                keep_ws = bool(hold)
                return "entered", f"排队通道返回: {msg}", (ws if hold else None)
    finally:
        if not keep_ws:
            _close_ws(ws)


def enter_queue_until(cookie, log=None, stop=None, open_at=None, hold=False):
    """反复尝试进入排队系统, 直到真正进入、用户停止或服务器终止; 不设时间上限。"""
    delay = 0.02
    last_msg = None
    last_log = 0.0
    while True:
        if stop is not None and stop.is_set():
            return "stopped", "已停止", None
        status, msg, ws = enter_queue(cookie, log=log, stop=stop,
                                      open_at=open_at, hold=hold)
        now = time.time()
        if msg and (msg != last_msg or now - last_log >= 30.0):
            if log:
                log(msg)
            last_msg, last_log = msg, now
        if status != "retry":
            return status, msg, ws
        if stop is not None:
            if stop.wait(delay):
                return "stopped", "已停止", None
        else:
            time.sleep(delay)
        delay = min(0.2, delay * 1.5)


def wait_until(hhmmss, log_every=30):
    now = datetime.now()
    try:
        h, m, s = [int(x) for x in re.split(r"[:：]", str(hhmmss))]
    except ValueError:
        raise SystemExit("时间格式应为 HH:MM:SS, 例如 20:10:00")
    target = now.replace(hour=h, minute=m, second=s, microsecond=0)
    if target <= now:
        target = target.replace(day=now.day) + __import__("datetime").timedelta(days=1)
    log(f"等待到 {target.strftime('%Y-%m-%d %H:%M:%S')} 触发 ...")
    last = time.time()
    while True:
        remain = (target - datetime.now()).total_seconds()
        if remain <= 0:
            break
        if remain > 1.0 and time.time() - last >= log_every:
            log(f"倒计时 {int(remain)} 秒")
            last = time.time()
        time.sleep(0.005 if remain < 0.2 else min(remain, 0.5))
    return target


def cmd_tomorrow(cookie, lib_id, seat, at="20:10:00", now=False, queue=True, attempts=40, fallback=True):
    return reserve_tomorrow(cookie, lib_id, seat, at=at, now=now, queue=queue,
                            attempts=attempts, fallback=fallback)


# 判定"该座位已被别人抢走"的服务器提示
SEAT_TAKEN_HINTS = ("被抢", "被预约", "被人预约", "被人预定", "已被占", "手慢", "已占")
# 判定"还没到开放时间"的提示(允许有限次重试, 不再无限循环)
NOT_OPEN_HINTS = ("不在预约时间", "未到预约时间", "未开始", "还没开始", "还没有开始")
# 判定"该场馆今日名额已满"的提示(致命, 不再重试)
QUOTA_HINTS = ("名额已满", "名额已用完", "预约名额已", "名额满了")
NO_SEAT_HINTS = ("无余座", "没有余座", "余座不足", "已无座位")
# 判定"服务器瞬态/限流"的提示(同候选有限次重试)
RETRY_HINTS = ("请重新尝试", "稍后再试", "服务繁忙", "服务器繁忙", "系统繁忙")
# 明日选座窗口(秒): 服务端给 2 分钟, 留 10 秒余量作本地兜底
SELECT_WINDOW_SEC = 110.0

# 场馆/预约未开放: 直接停止, 不再重试
VENUE_CLOSED_HINTS = (
    "场馆尚未开放", "场馆未开放", "尚未开放",
    "未开放", "不开放", "没有开放", "还没开放",
    "场馆已关闭", "闭馆", "不在开放时间",
)
# 服务器明确拒绝(风控限制/场馆未开放): 必须立即停止所有抢座操作
RISK_STOP_HINTS = (
    "临时限制预约用户",
    "访问行为异常",      # 2026-10 新增: 请求级风控拦截
    "请求已拦截",
    "判定有误",
    "联系管理员核查",
) + VENUE_CLOSED_HINTS
# code 分三档判定:
#   ① 专属码: 一个码只对应一种语义, 可以直接定 kind
#   ② 通用码: code=1 同时用于「该座位已被预约」和「风控拦截」, 必须靠文案仲裁
#   ③ 其它码/无码: 码不可信, 同样靠文案仲裁
# 注意: 「该座位已被预约」也返回 code=1, 所以 1 不能当风控专属码。

# ---------------------------------------------------------------- 错误判定
# 先看 code 分档, 再结合文案: 专属码直接定 kind; code=1 交给文案仲裁(认不出按风控停);
# 其它码/无码也走文案, 认不出返回 UNKNOWN 并在日志里留下原始 code 以便补表。
ERR_RISK      = "risk"        # 风控拦截 → 立即停止
ERR_TAKEN     = "taken"       # 座位被抢 → 下一个候选
ERR_EXHAUSTED = "exhausted"   # 无余座 / 名额已满 → 停止
ERR_AUTH      = "auth"        # 登录态失效 → 停止
ERR_CAPTCHA   = "captcha"     # 要求图形验证码 → 停止
ERR_NOT_OPEN  = "not_open"    # 未到预约时间 → 停止
ERR_REQUEUE   = "requeue"     # 要求重新排队 → 重进一次
ERR_RETRY     = "retry"       # 服务器要求稍后重试 → 重进一次
ERR_UNKNOWN   = "unknown"     # 其他 → 停止 + 记日志

# 专属码: 一码一义, 可以 code 短路(按日志逐步补全)
STRICT_CODES = {
    1000:  ERR_CAPTCHA,   # 要求图形验证码
    40001: ERR_AUTH,      # 登录态失效
    40006: ERR_REQUEUE,   # 请先排队
}
# 通用失败码: 服务器用它表达多种原因(被抢 / 风控 / 名额满 …), 必须结合文案
AMBIGUOUS_CODES = (1,)

ERR_LABELS = {
    ERR_RISK: "风控拦截",
    ERR_TAKEN: "座位被抢",
    ERR_EXHAUSTED: "无余座或名额已满",
    ERR_AUTH: "登录失效",
    ERR_CAPTCHA: "需要图形验证码",
    ERR_NOT_OPEN: "未到预约时间",
    ERR_REQUEUE: "需要重新排队",
    ERR_RETRY: "服务器要求稍后重试",
    ERR_UNKNOWN: "未知错误",
}


def classify_by_message(e):
    """按文案判定语义(不看 code)。风控词优先, 认不出返回 None。"""
    s = str(e or "")
    for kind, hints in (
        (ERR_RISK, RISK_STOP_HINTS),
        (ERR_TAKEN, SEAT_TAKEN_HINTS),
        (ERR_EXHAUSTED, NO_SEAT_HINTS + QUOTA_HINTS),
        (ERR_NOT_OPEN, NOT_OPEN_HINTS),
        (ERR_RETRY, RETRY_HINTS),
    ):
        if any(h in s for h in hints):
            return kind
    return None


def classify_error(e):
    """先看 code 分档, 再结合文案判定。

    ① 专属码(1000/40001/40006): 直接定 kind, 不看文案;
    ② 通用码 code=1: 被抢和风控共用, 交给文案仲裁, 认不出按风控停(保守);
    ③ 其它码 / 无码: 文案优先, 认不出返回 UNKNOWN(停止并记原始 code)。
    """
    code = getattr(e, "code", None)
    try:
        code = int(code) if code is not None else None
    except (TypeError, ValueError):
        code = None
    if code in STRICT_CODES:
        return STRICT_CODES[code]
    kind = classify_by_message(e)
    if code in AMBIGUOUS_CODES:
        return kind or ERR_RISK
    return kind or ERR_UNKNOWN


class RiskStopError(Exception):
    """预约被风控限制或场馆未开放, 调用方应立即停止当前功能。"""

    def __init__(self, reason):
        super().__init__(str(reason))
        self.reason = str(reason)


def _check_risk_stop(text):
    if isinstance(text, dict):
        text = " ".join(str(v) for v in text.values() if v)
    s = str(text or "")
    if any(h in s for h in RISK_STOP_HINTS):
        raise RiskStopError(s)



def _is_taken_error(e):
    m = str(e)
    return any(h in m for h in SEAT_TAKEN_HINTS)


def reserve_result_ok(val):
    """判定预约返回值是否真正成功; 服务器把"已被预约"等提示放在返回值里时不算成功。"""
    if val is True:
        return True
    if not val:
        return False
    text = str(val)
    if any(h in text for h in SEAT_TAKEN_HINTS):
        return False
    if "成功" in text:
        return True
    if isinstance(val, dict):
        inner = " ".join(str(v) for v in val.values())
        if any(h in inner for h in SEAT_TAKEN_HINTS):
            return False
    return True


def _is_not_open_error(e):
    m = str(e)
    return any(h in m for h in NOT_OPEN_HINTS)


def _is_quota_error(e):
    m = str(e)
    return any(h in m for h in QUOTA_HINTS)


def _is_retry_error(e):
    m = str(e)
    return any(h in m for h in RETRY_HINTS)


def _parse_at(hhmmss):
    """解析触发时间, 支持 HH:MM / HH:MM:SS (冒号可全角)。非法时抛 ValueError。"""
    parts = []
    try:
        parts = [int(x) for x in re.split(r"[:：]", str(hhmmss).strip())]
    except ValueError:
        raise ValueError("时间格式应为 HH:MM 或 HH:MM:SS, 例如 20:10 或 20:10:00")
    if not parts or len(parts) > 3 or not all(0 <= p <= 59 for p in parts[1:]) or not (0 <= parts[0] <= 23):
        raise ValueError("时间格式应为 HH:MM 或 HH:MM:SS, 例如 20:10 或 20:10:00")
    while len(parts) < 3:
        parts.append(0)
    return parts[0], parts[1], parts[2]


# ---------------------------------------------------------------- 触发时刻
# V4.9-refactor: 已移除网络校时(SNTP/UDP 123)子系统。
# 现在直接按本机时钟等待到设定时刻再开抢, 不再做任何时钟偏移修正。
def _trigger_datetime(hhmmss):
    """把 HH:MM(:SS) 解析成今天的本机时刻(不做任何时钟偏移修正)。"""
    now = datetime.now()
    h, m, s = _parse_at(hhmmss)
    return now.replace(hour=h, minute=m, second=s, microsecond=0)


def _wait_until_datetime(target, log_fn, stop=None, note=""):
    now = datetime.now()
    if target <= now:
        log_fn(f"已到 {target.strftime('%H:%M:%S')}{note}, 立即开始 ...")
        return
    log_fn(f"等待到 {target.strftime('%Y-%m-%d %H:%M:%S')}{note} ...")
    while True:
        if stop is not None and stop.is_set():
            return
        remain = (target - datetime.now()).total_seconds()
        if remain <= 0:
            break
        time.sleep(0.005 if remain < 0.3 else min(remain, 0.5))


def cond_tomorrow_keys(cookie, lib_id, cond_type, cond_val="", pre_keys=None,
                       include_nb=True, log_fn=None, ban=None, wmap=None):
    """明日预约选座: 抓一次「明日」座位表 → 提取空座 → 按条件筛选 → 候选顺序。

    数据源是 prereserve.libLayout(与 H5「明日预约 → 选座」页同一查询), 反映明天的预约状态。
    不能再用 reserve.lib_layout —— 那是今天此刻的占用, 会得出完全错误的候选池。

    - cond 1: 全馆空座; 目标(在池内)最前, 已被抢则优先相邻, 其余随机。
    - cond 2: 指定排内空座 (目标在该排内则最前, 其余随机, 超出该排的目标忽略)。
    - cond 3: 全馆空座; 目标(在池内)最前, 相邻次之, 其余随机。
    - cond 4: 全馆空座; 目标(在池内)最前, 其余按权重降序 (更好座位)。
    返回 (候选 key 列表, 明日是否已无空座)。
    """
    log_fn = log_fn or (lambda m: None)
    bans = ban_set(ban)
    pre = pre_keys if isinstance(pre_keys, (list, tuple, set)) else [pre_keys]
    pre = [str(k) for k in pre if str(k or "").strip()]
    try:
        quota_count_poll()
        lay, seats = fetch_pre_layout(cookie, lib_id)
    except Exception as e:
        log_fn(f"获取明日座位表失败(仅尝试目标座位): {e}")
        return pre, False
    total, booking = lay.get("seats_total"), lay.get("seats_booking")
    free = [s for s in seats if is_free(s) and s.get("key") and not is_banned(s, bans)]
    if not free:
        log_fn(f"明日座位表已无空座 (总 {total} / 已约 {booking})")
        return [], True
    if cond_type == 2:
        pref = str(cond_val or "").strip().upper()
        free = [s for s in free if _row_prefix(s.get("name")) == pref]
        if not free:
            log_fn(f"指定排 {pref} 内明日暂无空座")
            return [], False
    pool = {str(s.get("key")): s for s in free}
    first = [k for k in pre if k in pool]
    rest = [k for k in pool if k not in set(first)]
    if cond_type == 4:
        lib = lib_meta(cookie, lib_id)
        rest.sort(key=lambda k: -eff_weight(pool[k], lib.get("lib_name", ""),
                                            lib.get("lib_floor", ""), wmap))
    else:
        nb_names = set()
        if cond_type in (1, 3) and include_nb and first:
            pre_set = set(pre)
            for s in seats:
                if str(s.get("key")) in pre_set:
                    nb_names |= seat_neighbors(s.get("name"))
        if nb_names:
            nb = [k for k in rest
                  if str(pool[k].get("name") or "").strip().upper() in nb_names]
            nb_set = set(nb)
            tail = [k for k in rest if k not in nb_set]
            random.shuffle(tail)
            rest = nb + tail
        else:
            random.shuffle(rest)
    return first + rest, False


def _try_often_seats(cookie, lib_id, log=log, stop=None):
    """排队成功后, 先用账号里的「常用座位」直接提交。

    对应官方 H5 明日选座页点常用座位的「选座」: save(key=seat_key, libid=lib_id),
    不查座位图、不排候选。返回 True=抢到 / "stop"=需要终止 / False=没抢到, 继续常规选座。
    """
    try:
        slots = often_seats(cookie)
    except ApiError as e:
        log(f"读取常用座位失败, 跳过该步: {e}")
        return False
    except requests.RequestException as e:
        log(f"读取常用座位网络错误, 跳过该步: {e}")
        return False

    mine = [s for s in slots
            if str(s.get("lib_id")) == str(lib_id) and s.get("seat_key")]
    if not mine:
        log("账号里没有本场馆的常用座位, 直接进入常规选座")
        return False
    log("常用座位 " + "、".join(str(s.get("info") or s.get("seat_key")) for s in mine)
        + " , 按官方「常用座位」先抢")

    for s in mine:
        if stop is not None and stop.is_set():
            return "stop"
        key = str(s.get("seat_key"))
        label = str(s.get("info") or key)
        try:
            pre_save(cookie, lib_id, key, raw=True)
        except RiskStopError as e:
            log(f"检测到风控提示「{e.reason}」, 立即停止程序。")
            return "stop"
        except ApiError as e:
            kind = classify_error(e)
            if kind == ERR_TAKEN:
                log(f"常用座位 {label} 已被占({e}), 换下一个常用座位 ...")
                continue
            if kind == ERR_RISK:
                log(f"预约被风控拦截({e}) code={getattr(e, 'code', None)}, 立即停止程序。")
                return "stop"
            if kind == ERR_AUTH:
                log("登录态失效, 请重新登录。")
                return "stop"
            if kind == ERR_CAPTCHA:
                log(f"常用座位 {label} 需要图形验证码, 请在微信 H5 里手动预约一次。")
                return "stop"
            log(f"常用座位 {label} 提交失败({e}), 转入常规选座 ...")
            return False
        except requests.RequestException as e:
            log(f"常用座位 {label} 网络错误: {e}, 转入常规选座 ...")
            return False
        info = None
        try:
            info = pre_info(cookie)
        except Exception:
            pass
        extra = ""
        if info:
            extra = (f" 明日={info.get('day')} {info.get('seat_name')} "
                     f"key={info.get('seat_key')}")
        log(f"常用座位预约成功! 座位={label} key={key}{extra}")
        return True
    return False


def reserve_tomorrow(cookie, lib_id, seat, at="20:10:00", now=False, queue=True,
                     attempts=40, fallback=True, retries_per_seat=1, log=log, stop=None,
                     cond=1, cond_val="", include_nb=True, fav_seats=None, ban=None,
                     wmap=None):
    """明日预约: 等到设定时刻 → 进队 → 先用官方常用座位直抢 → 再拉空座表逐个提交。

    本轮改造的三条硬规则:
      1) 不做网络校时, 直接按本机时钟等到设定时刻再开抢。
      2) 同一个座位最多提交一次: 用 tried 集合记账, 无论成功失败都不再重复。
      3) 服务器一旦给出风控提示, 立即停止整个任务, 不再换座重试。

    - 不设任何提前量: 准备动作在点击时完成, 到点才建立排队连接并发送排队请求。
    - 排队不设时间上限: 仅用户停止、登录失效、服务器明确闭馆/名额满/风控时终止。
    - 排队成功后先用账号里的「常用座位」(最多 2 个)直接提交, 与官方 H5 的常用座位选座一致;
      抢到即结束, 被占/失败再进入常规选座。
    - 真正进入抢座系统后才抓取「明日」座位表; 明日该场馆已无空座则立即判定选座失败。
    - 常规选座只认目标座位; fav_seats 参数仅为兼容旧调用保留, 已不参与选座。
    - 服务器要求先排队(40006)时重新进入一次, 之后继续用剩余候选。
    - 候选池来自 prereserve.libLayout(明日空座), 不是今天的占用表。
    - cond 1/3: 目标座位(在空座池内)最前; 被抢则优先相邻再随机改抢 (fallback=False 时仅目标)。
    - cond 2: 指定排内空座。cond 4: 全馆空座按权重降序。
    - retries_per_seat 仅为兼容旧调用保留, 已不再生效(每座最多一次)。
    返回 True/False。
    """
    def stopped():
        return stop is not None and stop.is_set()

    cond = int(cond or 1)
    keys = []
    if seat:
        keys = resolve_seat_keys(cookie, lib_id, seat)
    # 常用座位不再参与常规选座: 它由排队成功后的「官方常用座位直抢」负责
    # (见 _try_often_seats)。常规流程只看目标座位。
    targets = list(keys)
    if cond == 3 and not targets:
        log("未填写指定座位(条件 3 需填写目标座位)")
        return False
    if cond == 2 and not str(cond_val or "").strip():
        log("未填写排号(区+排, 如 C5)")
        return False
    cond_txt = SEAT_CONDS.get(cond, str(cond))
    disp_list = []
    for w in ([seat] if seat else []):
        if w.upper() not in [d.upper() for d in disp_list]:
            disp_list.append(w)
    disp = " ".join(disp_list)
    log(f"明日预约目标: 场馆 libId={lib_id} 选座条件={cond_txt}"
        + (f" (排={cond_val})" if cond == 2 else "")
        + (f" 目标座位={disp} keys={targets}" if targets else " 未填目标座位"))

    def check_existing():
        try:
            ex = pre_info(cookie)
        except Exception:
            ex = None
        if ex and ex.get("seat_key"):
            if targets and str(ex.get("seat_key")) in {str(x) for x in targets}:
                log(f"已有明日预约: 明日={ex.get('day')} {ex.get('seat_name')} "
                    f"key={ex.get('seat_key')}, 无需重复。")
                return True
            log(f"检测到已有明日预约(明日={ex.get('day')} {ex.get('seat_name')} "
                f"key={ex.get('seat_key')})。"
                f"服务器限制同时仅一份明日预约, 直接抢新座位会被拒(40006); "
                f"如需更换请先点『退选』取消, 再重新开始预约。")
            return False
        return None

    def warmup():
        """开抢前的「打开页面」动作: 入口跳转 + 页面 + 静态资源。

        整个动作受 TI_PREP_BUDGET 秒预算约束, 到点即收手,
        保证绝不会因为网络慢而拖过开抢时刻。
        """
        # 预算不能超过"到开抢时刻的剩余时间": 晚点开始时(比如 20:09:55 才点)
        # 固定 7 秒预算会拖过开抢时刻, 这里用开抢前 1 秒作为硬上限。
        # 先做本地体检(零请求), 再看预算: 页面与静态资源对过期 Cookie 照样 200,
        # warmup 本身永远不会报错, 所以必须单独查一次。
        _ti_login_check(cookie, trigger, log)
        deadline = min(time.time() + TI_PREP_BUDGET, trigger.timestamp() - 1.0)
        try:
            n = _ti_bootstrap(cookie, deadline)
            # 这里不再查座位图: 真人在入口页不会调 prereserve.libLayout,
            # 那张图要排队成功、跳到选座页之后才拉(由 cond_tomorrow_keys 负责)。
            log(f"已模拟打开明日预约页(加载 {n} 个静态资源)")
        except ApiError as e:
            log(f"准备动作失败(继续): {e}")
        except requests.RequestException as e:
            log(f"准备动作网络错误(继续): {e}")

    # ---- 等待到设定时刻(本机时钟, 不做任何校时, 也不设任何提前量) ----
    if not now:
        trigger = _trigger_datetime(at)
        if trigger <= datetime.now():
            log(f"当前已过 {trigger.strftime('%H:%M:%S')}, 立即开始(未等待) ...")
            trigger = datetime.now()
        else:
            # 查旧预约留在点击时(对应"打开 App 看状态"); 真正的「打开页面」推迟到
            # 开抢前 TI_PREP_LEAD 秒, 让时间线与真人同拍:
            #   进页面 -> 看座位 -> 整点开抢
            # 原实现在点击时就预热, 若 19:00 点开始会留下"一个孤立请求 + 70 分钟静默"。
            existing = check_existing()
            if existing is not None:
                return existing
            prep = trigger - timedelta(seconds=TI_PREP_LEAD)
            if prep > datetime.now():
                _wait_until_datetime(prep, log, stop, f" (开抢前 {int(TI_PREP_LEAD)} 秒)")
            if stopped():
                log("已停止")
                return False
            warmup()
            trigger = _trigger_datetime(at)
            if trigger <= datetime.now():
                trigger = datetime.now()
            _wait_until_datetime(trigger, log, stop, " (正式开抢)")
            if stopped():
                log("已停止")
                return False
            log(f"已到 {trigger.strftime('%H:%M:%S')}, 开始进入抢座系统 (本机时间, 未校时)")
    else:
        trigger = datetime.now()
        existing = check_existing()
        if existing is not None:
            return existing
        warmup()
    if stopped():
        log("已停止")
        return False
    log("开始明日预约流程")

    tried = set()            # 已提交过的座位 key: 同一座位最多提交一次
    refreshed_once = False
    requeue_count = 0
    qws = None
    try:
        if queue:
            qstatus, qmsg, qws = enter_queue_until(
                cookie, log=log, stop=stop, open_at=trigger.timestamp(), hold=True)
            if qstatus == "stopped":
                log("已停止")
                return False
            if qstatus == "login":
                log(qmsg or "登录已失效, 请重新登录")
                return False
            if qstatus == "fatal":
                log(qmsg or "排队通道拒绝, 选座失败")
                return False
            if qstatus == "entered":
                log("已进入抢座系统, 开始选座 ...")
            else:
                log("排队不可用, 继续直接预约 ...")

        if datetime.now() < trigger:
            _wait_until_datetime(trigger, log, stop, " (正式开抢)")
        if stopped():
            log("已停止")
            return False

        # ---- 第一步: 用官方「常用座位」直抢 ----
        # 与官方 H5 一致: 排队成功 → 明日选座页 → 点常用座位的「选座」→ 直接 save。
        # 抢到即结束; 被占/失败则继续走常规选座(只看目标座位)。
        often_res = _try_often_seats(cookie, lib_id, log=log, stop=stop)
        if often_res is True:
            return True
        if often_res == "stop":
            return False
        if stopped():
            log("已停止")
            return False

        select_deadline = time.time() + SELECT_WINDOW_SEC

        while True:
            if time.time() >= select_deadline:
                log("已超过选座窗口, 停止选座。")
                return False

            # ---- 拉取「明日」空座表并按规则排序 ----
            if cond in (1, 3) and not fallback:
                _, no_seats = cond_tomorrow_keys(
                    cookie, lib_id, 1, "", pre_keys=targets,
                    include_nb=include_nb, log_fn=log, ban=ban, wmap=wmap)
                if no_seats:
                    log("明日该场馆已无空座，选座失败。")
                    return False
                cands = list(targets)
                log(f"候选座位 {len(cands)} 个: 仅目标 {targets} (未勾选改抢, 被抢即止)")
            else:
                cands, no_seats = cond_tomorrow_keys(
                    cookie, lib_id, cond, cond_val, pre_keys=targets,
                    include_nb=include_nb, log_fn=log, ban=ban, wmap=wmap)
                if no_seats:
                    log("明日该场馆已无空座，选座失败。")
                    return False
                scope = f"指定排 {cond_val} " if cond == 2 else "全馆"
                if cond == 4:
                    order = "目标最前, 其余按权重降序" if targets else "按权重降序(更好座位)"
                elif targets:
                    order = "目标最前(已被抢则优先相邻), 其余随机"
                else:
                    order = "随机顺序"
                log(f"{scope}明日空座 {len(cands)} 个: {order}")

            # 过滤掉本次任务已经提交过的座位
            todo = [k for k in cands if k not in tried]
            skipped = len(cands) - len(todo)
            if not todo:
                if refreshed_once:
                    log("所有候选座位均已尝试过, 停止。")
                    return False
                refreshed_once = True
                log("候选座位均已尝试, 重新获取一次座位表 ...")
                continue
            log(f"待提交 {len(todo)} 个候选" + (f"(跳过已试过 {skipped} 个)" if skipped else ""))

            requeued = False
            for k in todo:
                if stopped():
                    log("已停止")
                    return False
                if time.time() >= select_deadline:
                    log("已超过选座窗口, 停止选座。")
                    return False

                # 先记账: 无论这次结果如何, 这个座位都不会再被提交第二次
                tried.add(k)
                try:
                    pre_save(cookie, lib_id, k)
                    info = None
                    try:
                        info = pre_info(cookie)
                    except Exception:
                        pass
                    extra = ""
                    if info:
                        extra = (f" 明日={info.get('day')} {info.get('seat_name')} "
                                 f"key={info.get('seat_key')}")
                    if targets and str(k) not in [str(x) for x in targets]:
                        log(f"目标座位({disp})已被抢, 已改抢其他候选座位")
                    log(f"预约成功! 座位key={k}{extra}")
                    return True
                except RiskStopError as e:
                    log(f"检测到风控提示「{e.reason}」, 立即停止程序。")
                    return False
                except ApiError as e:
                    kind = classify_error(e)
                    # 风控拦截: 立即停止, 不再换座
                    if kind == ERR_RISK:
                        log(f"预约被风控拦截({e}) code={e.code}, 立即停止程序。")
                        return False
                    if kind == ERR_AUTH:
                        log("登录态失效, 请重新登录。")
                        return False
                    if kind == ERR_CAPTCHA:
                        log("服务器要求图形验证码, 请在微信 H5 里手动预约一次。")
                        return False
                    if kind == ERR_EXHAUSTED:
                        log(f"明日已无空座或名额已满({e}), 选座失败。")
                        return False
                    if kind == ERR_NOT_OPEN:
                        log(f"服务器提示未到预约时间({e}), 停止。请检查开始时间设置。")
                        return False
                    # 座位已被抢: 尝试下一个备选
                    if kind == ERR_TAKEN:
                        log(f"座位 {k} 已被抢(code={getattr(e, 'code', None)} {e}), 尝试下一个备选座位 ...")
                        continue
                    # 要求重新排队 / 稍后重试: 只允许一次
                    if kind in (ERR_REQUEUE, ERR_RETRY):
                        requeue_count += 1
                        if requeue_count > 1:
                            log(f"重新进队后服务器仍要求排队({e}), 停止。")
                            return False
                        log(f"服务器要求先排队({e}), 重新进入抢座系统 ...")
                        _close_ws(qws)
                        qws = None
                        qstatus, qmsg, qws = enter_queue_until(
                            cookie, log=log, stop=stop,
                            open_at=time.time(), hold=True)
                        if qstatus == "entered":
                            select_deadline = time.time() + SELECT_WINDOW_SEC
                            log("已重新进入抢座系统, 刷新座位表后继续 ...")
                            requeued = True
                            break
                        if qstatus == "stopped":
                            log("已停止")
                            return False
                        log(f"未能重新进入抢座系统: {qmsg or qstatus}, 停止。")
                        return False
                    # 其他未知错误: 停止, 并留下原始 code 便于补表
                    log(f"未知错误 code={getattr(e, 'code', None)} msg={e}, 已停止"
                        f"(请把这条日志反馈以便补表)。")
                    return False
                except requests.RequestException as e:
                    log(f"座位 {k} 网络错误: {e}, 尝试下一个备选座位 ...")
                    continue

            if requeued:
                continue
            if not refreshed_once:
                refreshed_once = True
                log("候选座位均已尝试, 重新获取一次座位表 ...")
                continue
            log("所有候选座位均未预约成功。")
            return False
    finally:
        _close_ws(qws)


class Grabber:
    def __init__(self, cookie, lib_ids, interval=2, jitter=0.0,
                 want=None, name_prefix=None, name_contains=None, max_x=None, max_y=None,
                 cond=1, cond_val="", include_nb=False, cooldown=None):
        self.cookie = cookie
        self.lib_ids = [int(x) for x in lib_ids]
        self.interval = interval
        self.jitter = jitter
        self.want = [w.strip().upper() for w in (want or [])]
        self.name_prefix = name_prefix
        self.name_contains = name_contains
        self.max_x = max_x
        self.max_y = max_y
        self.cond = int(cond or 1)
        self.cond_val = str(cond_val or "").strip()
        self.include_nb = bool(include_nb)
        self.cooldown = cooldown if isinstance(cooldown, Cooldown) else Cooldown()

    def match(self, s):
        name = str(s.get("name") or "")
        if self.max_x is not None and s.get("x", 0) > self.max_x:
            return False
        if self.max_y is not None and s.get("y", 0) > self.max_y:
            return False
        if self.name_prefix and not name.startswith(str(self.name_prefix)):
            return False
        if self.name_contains and str(self.name_contains) not in name:
            return False
        return True

    def pick(self, seats, lib=None):
        free = [s for s in seats if is_free(s) and self.match(s)]
        if not free:
            return None
        if self.cond == 3:
            cv = " ".join(self.want) or self.cond_val
            free = cond_filter_seats(free, 3, cv, self.include_nb)
        elif self.cond == 2:
            row_pool = cond_filter_seats(free, 2, self.cond_val)
            tgt_pool = _wants_in(free, self.want)
            free = _merge_seats(tgt_pool, row_pool)   # 该排任意空座 或 目标座
        if not free:
            return None
        return pick_best_seat(
            free,
            (lib or {}).get("lib_name", ""), (lib or {}).get("lib_floor", ""),
            self.want)

    def run(self, max_attempts=None):
        log(f"开始监控 {len(self.lib_ids)} 个场馆: {self.lib_ids} (Ctrl+C 停止) ...")
        log(f"轮询间隔基准 {self.interval:g}s，随机浮动 ±{int(POLL_JITTER_RATIO * 100)}%")
        log(f"轮询冷却: {self.cooldown.describe()}")
        attempt = 0
        failures = 0
        while max_attempts is None or attempt < max_attempts:
            attempt += 1
            self.cooldown.tick(log)
            statuses, target, target_lib, target_libname, expired = [], None, None, "", False
            round_failed = bool(self.lib_ids)
            for idx, lid in enumerate(self.lib_ids):
                if idx:
                    time.sleep(request_gap())
                try:
                    quota_count_poll()
                    lib, layout, seats = fetch_layout(self.cookie, lid)
                except ApiError as e:
                    if e.code == 40001:
                        expired = True
                        break
                    statuses.append(f"{lid}:ERR({e})")
                    continue
                except requests.RequestException as e:
                    statuses.append(f"{lid}:NET({e})")
                    continue
                round_failed = False
                free = sum(1 for s in seats if is_free(s))
                fl = (lib.get("lib_floor") or "").strip()
                libname = f"{lib.get('lib_name')}{('-' + fl) if fl else ''}"
                statuses.append(f"{libname}({lid}) 余{free}")
                if target is None:
                    cand = self.pick(seats, lib)
                    if cand:
                        target, target_lib, target_libname = cand, lid, libname
            if expired:
                print()
                log("登录态失效(Cookie 过期), 请重新登录(菜单选 1)。")
                return False
            if target is None:
                print(f"\r[{datetime.now().strftime('%H:%M:%S')}] 第{attempt}次  "
                      + " | ".join(statuses) + "   ", end="", flush=True)
            else:
                print()
                log(f"发现目标 [{target_libname}] {target.get('name')} key={target.get('key')}, 尝试预约 ...")
                try:
                    val = reserve(self.cookie, target_lib, target.get("key"))
                    if reserve_result_ok(val):
                        log(f"预约成功! 场馆={target_libname}({target_lib}) 座位={target.get('name')} (返回={val})")
                        return True
                    log(f"预约未成功(返回={val})，继续监控 ...")
                    round_failed = True
                except ApiError as e:
                    if e.code == 1000:
                        log("服务器要求图形验证码; 请在微信 H5 里手动预约一次。")
                        return False
                    log(f"预约失败 code={e.code} msg={e}")
                    round_failed = True
                except requests.RequestException as e:
                    log(f"网络错误: {e}")
                    round_failed = True
            failures = failures + 1 if round_failed else 0
            delay = poll_delay(self.interval, failures) + random.uniform(0, self.jitter)
            time.sleep(max(POLL_MIN_DELAY, delay))
        return False


# ---------------------------------------------------------------- CLI / 菜单
def parse_lib_ids(text):
    parts = re.split(r"[,\s/]+", str(text).strip())
    return [int(p) for p in parts if p]


def cmd_seats(cookie, lib_ids):
    for lib_id in lib_ids:
        try:
            lib, layout, seats = fetch_layout(cookie, lib_id)
        except ApiError as e:
            print(f"libId={lib_id} 失败: {e} (code={e.code})")
            continue
        free = [s for s in seats if is_free(s)]
        print(f"{lib.get('lib_name')} (libId={lib_id}, {lib.get('lib_floor')}) "
              f"开={lib.get('is_open')} 总{layout.get('seats_total')}/"
              f"占{layout.get('seats_used')}/约{layout.get('seats_booking')}")
        print(f"  当前可预约空座: {len(free)}")
        for s in free[:60]:
            print(f"    {s.get('name'):<8} key={s.get('key'):<8} x={s.get('x')} y={s.get('y')}")


def cmd_libs(cookie):
    for l in list_libs(cookie):
        rt = l.get("lib_rt") or {}
        print(f'id={l.get("lib_id"):>7}  {l.get("lib_floor"):<3} 开={l.get("is_open")}  '
              f'{l.get("lib_name"):<16} 总{rt.get("seats_total")}/占{rt.get("seats_used")}/'
              f'约{rt.get("seats_booking")}/余{rt.get("seats_has")}')


def menu():
    while True:
        cookie = load_cookie()
        print(f"\n===== {APP_NAME} V{VERSION} =====")
        print(f"登录态: {'已保存 Cookie' if cookie else '未登录'}")
        print("  1) 登录 / 更新 Cookie")
        print("  2) 查看我的场馆与空座")
        print("  3) 开始抢座")
        print("  4) 抢明天座位(定时 20:10)")
        print("  0) 退出")
        try:
            c = input("请选择: ").strip()
        except EOFError:
            return
        if c == "1":
            do_login()
        elif c == "2":
            if not cookie:
                print("请先登录")
                continue
            try:
                cmd_libs(cookie)
            except ApiError as e:
                print(f"失败: {e} (code={e.code})，请重新登录")
        elif c == "3":
            if not cookie:
                print("请先登录")
                continue
            try:
                cmd_libs(cookie)
            except ApiError as e:
                print(f"读取场馆失败: {e} (code={e.code})，请重新登录")
                continue
            print("\n可监控多个场馆, 用逗号或空格分隔 libId")
            raw = input("场馆 libId(默认 123413 二楼电子阅览室): ").strip() or "123413"
            try:
                lib_ids = parse_lib_ids(raw)
            except ValueError:
                print("libId 必须是数字")
                continue
            want = input("指定座位(name 或 key, 空格分隔, 留空=任意空座): ").strip()
            g = Grabber(cookie, lib_ids, interval=2,
                        want=want.split() if want else None)
            try:
                g.run()
            except KeyboardInterrupt:
                print("\n已停止。")
        elif c == "4":
            if not cookie:
                print("请先登录")
                continue
            lib_id = input("场馆 libId(先运行 libs 命令查看): ").strip()
            if not lib_id:
                print("必须指定场馆 libId")
                continue
            seat = input("座位(name 或 key, 如 A101 / 3,4): ").strip()
            if not seat:
                print("必须指定座位")
                continue
            at = input("触发时间 HH:MM 或 HH:MM:SS(默认 20:10:00; 已过则立即执行): ").strip() or "20:10:00"
            try:
                cmd_tomorrow(cookie, lib_id, seat, at=at)
            except KeyboardInterrupt:
                print("\n已停止。")
        elif c == "0":
            return
        else:
            print("无效选择")


def main():
    ap = argparse.ArgumentParser(
        prog=f"{APP_NAME} V{VERSION}",
        description=f"{APP_NAME} V{VERSION} —— 我去图书馆 抢座助手")
    ap.add_argument("-v", "--version", action="version",
                    version=f"{APP_NAME} V{VERSION}")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("login", help="扫码登录并保存 Cookie")
    sub.add_parser("libs", help="列出所有场馆")
    ps = sub.add_parser("seats", help="查看某(些)场馆空座")
    ps.add_argument("--lib-id", nargs="+", required=True,
                    help="一个或多个 libId, 如 --lib-id 123456")
    pg = sub.add_parser("grab", help="监控并抢座(可多场馆)")
    pg.add_argument("--lib-id", nargs="+", required=True,
                    help="一个或多个 libId, 如 --lib-id 123456 654321")
    pg.add_argument("--cookie", default="")
    pg.add_argument("--interval", type=float, default=1.5)
    pg.add_argument("--jitter", type=float, default=0.0)
    pg.add_argument("--want", nargs="*", default=None)
    pg.add_argument("--name-prefix", default=None)
    pg.add_argument("--name-contains", default=None)
    pg.add_argument("--max-x", type=int, default=None)
    pg.add_argument("--max-y", type=int, default=None)
    pg.add_argument("--attempts", type=int, default=None)

    pt = sub.add_parser("tomorrow", help="定时抢明天座位(默认 20:10:00)")
    pt.add_argument("--lib-id", default="", required=True, help="场馆 libId（先运行 libs 命令查看）")
    pt.add_argument("--seat", required=True, help="座位名或 key, 如 A101 或 3,4")
    pt.add_argument("--at", default="20:10:00", help="触发时间 HH:MM 或 HH:MM:SS (默认 20:10:00; 已过则立即执行)")
    pt.add_argument("--now", action="store_true", help="立即执行(不等待)")
    pt.add_argument("--no-queue", action="store_true", help="跳过 websocket 排队")
    pt.add_argument("--no-fallback", action="store_true",
                    help="只抢填写的座位, 被抢后不自动改抢同场馆其他座位")
    args = ap.parse_args()

    if args.cmd is None:
        menu()
        return

    cookie = getattr(args, "cookie", "") or load_cookie()
    if args.cmd == "login":
        do_login()
        return
    if not cookie:
        sys.exit("未找到 Cookie，请先运行: python3 tigrab.py login")
    try:
        lib_ids = parse_lib_ids(" ".join(map(str, args.lib_id))) if getattr(args, "lib_id", None) else []
        if args.cmd == "libs":
            cmd_libs(cookie)
        elif args.cmd == "seats":
            cmd_seats(cookie, lib_ids)
        elif args.cmd == "grab":
            g = Grabber(cookie, lib_ids, interval=args.interval, jitter=args.jitter,
                        want=args.want, name_prefix=args.name_prefix,
                        name_contains=args.name_contains, max_x=args.max_x, max_y=args.max_y)
            g.run(max_attempts=args.attempts)
        elif args.cmd == "tomorrow":
            cmd_tomorrow(cookie, args.lib_id, args.seat, at=args.at,
                         now=args.now, queue=not args.no_queue,
                         fallback=not args.no_fallback)
    except ApiError as e:
        sys.exit(f"接口错误: {e} (code={e.code})")


if __name__ == "__main__":
    main()
