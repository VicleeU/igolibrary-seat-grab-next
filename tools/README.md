# 混合方案：HTTP 读 + 微信窗口点击写

一句话：**读取和验证仍走 tigrab 的 HTTP 通道，点座位和点确认用真实鼠标事件在微信窗口里完成。**

```
┌──────────────────────────────┐
│  tigrab.py（HTTP，48ms/次）   │  轮询空座 / 排队 / 查结果
└──────────────┬───────────────┘
               │ 座位 key + x,y
┌──────────────▼───────────────┐
│  wx_click.py（视觉层）        │  截图 · 标定 · 点坐标
└──────────────┬───────────────┘
               │ 屏幕坐标
┌──────────────▼───────────────┐
│  ScreenTool（Swift 二进制）   │  CGWindowList / screencapture / CGEvent
└──────────────────────────────┘
```

## 文件

| 文件 | 作用 |
|---|---|
| `ScreenTool` | 编译好的二进制：窗口枚举 / 截图 / 点击 / 拾取鼠标点 |
| `ScreenTool.swift` | 源码，改了跑 `./build_screentool.sh` |
| `wx_click.py` | 找窗口、截图、标定、坐标映射、找确认按钮 |
| `hybrid_grab.py` | 业务层：立即抢座 / 明日预约 |

## 第一次用，四步

### 1. 给权限（必须，缺一个都不行）

```
系统设置 → 隐私与安全 → 屏幕录制    → 勾上终端 / WorkBuddy
系统设置 → 隐私与安全 → 辅助功能    → 勾上终端 / WorkBuddy
```

勾完**退出终端再重开**，然后：

```bash
cd ~/Desktop/图书馆抢座neo/tools
python3 hybrid_grab.py check
```

看到 `屏幕录制: 有   辅助功能: 有` 才算过。缺辅助功能时点击会**静默失效**
（实测 `trusted:false`，窗口层级一点不变，没有任何报错）。

### 2. 在微信里打开座位图

微信里打开 `https://web.traceint.com/web/index.html`，进到你要抢的那个场馆的座位图。
**不要缩放、不要拖动**——标定是按当前视图算的。

### 3. 标定（一次，约 30 秒）

挑同一场馆里**对角线**的两个座位（x 和 y 都不同，比如同一排最左和最右各一个）：

```bash
python3 wx_click.py calibrate 123456 A101 A110
```

终端会提示「现在用鼠标点击 A101」——你就用鼠标在微信座位图上点那个格子。
点完再点 A110。程序解出映射写进 `~/.ti_wxcal.json`。

之后每次开跑前 `check` 会校验：窗口尺寸变了、页面换了、颜色对不上，都会要求重标。

### 4. 跑

```bash
# 先演练，不真的点
python3 hybrid_grab.py grab --lib 123456 --seat A101 --dry --rounds 3

# 真的抢（立即）
python3 hybrid_grab.py grab --lib 123456 --seat A101 --interval 1.5

# 明日预约（20:10:00，提前 90 秒补页面链路 + 排队）
python3 hybrid_grab.py tomorrow --lib 123456 --at 20:10:00 --seat A101
```

## 关键实现细节

### 坐标映射为什么是线性的

官方座位页的渲染是：

```js
style: {
  left: seat.x * positionDistin + "px",
  top:  seat.y * positionDistin + "px",
  width: t.width + "px", height: t.height + "px"
}
```

外面套 `transform: scale(...)` 和 iscroll 的平移——全是仿射变换，所以：

```
屏幕x = ax · seat.x + bx
屏幕y = ay · seat.y + by
```

**两个点就能解四个参数**，不需要理解缩放倍率。前提是视图不动。

### 确认按钮不靠标定

页面底部是：

```css
.footer { position:fixed; bottom:0; height:72px }
.footer .btn { width:82%; height:55px; background:#3d9bfe }
```

所以直接在窗口底部 30% 的区域里找 `#3d9bfe` 的色块，取包围盒中心。
这样即使标定有轻微漂移，按钮也点得准；而且**按钮不出现就说明座位没点中**，
可以立刻判定失败，不去瞎点。

### 截图能绕过遮挡，点击不能

`shotwin` 用 `screencapture -l <窗口id>`，窗口被别的窗口盖住也能截到（实测有效）。

但点击是按屏幕坐标发的，窗口被遮挡就会点到上层窗口。所以点击前会：

1. `activate` 微信
2. 重新枚举窗口，确认它排在前 3 位
3. 否则直接报错退出，不盲点

## 已知成本

| 环节 | 实测 |
|---|---|
| 截图（一次） | **155 ms** |
| 颜色找按钮 | 3 ms（numpy） |
| 点座位 → 底部栏出现 | 约 280 ms（代码里的 settle） |
| 点确认 | 立即 |
| **一轮「点座 + 确认」** | **约 600 ms** |

对比：纯 HTTP 提交是 48 ms。慢 12 倍，这是这条路线的固有代价。

优化的空间在截图那 155 ms —— 其中大部分是 `screencapture` 进程启动。
把 ScreenTool 改成常驻进程（JSON 行协议，和 BrowserHost 一样）能压到 30 ms 左右，
但那是下一步的事，先让链路跑通。

## 已知风险（一次说清，之后不再重复）

1. **两个会话**：HTTP 用 `~/.ti_cookie` 的会话，微信里是它自己的 OAuth 会话。
   同一账号、两套 TLS 指纹、两个 SERVERID。这是方案的结构性特征，消除不掉。
2. **窗口必须前台**，抢座那几秒不能碰鼠标。
3. **视图一动标定就废**：缩放、拖动、换场馆、改窗口大小，都要重标。
4. **微信里要有登录态**：超过 2 小时没操作，H5 会掉登录，点下去只会弹授权页。

## 排查

```bash
python3 wx_click.py windows     # 看所有窗口（确认微信窗口 id 和位置）
python3 wx_click.py shot        # 存一张微信窗口截图到桌面
python3 wx_click.py btn         # 单独测「确认按钮」能不能找到
python3 wx_click.py pick        # 单独测鼠标拾取
python3 wx_click.py verify      # 只跑标定校验
```
