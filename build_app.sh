#!/bin/bash
# 打包脚本: 把本项目(图书馆抢座NEXT V0.7)重新打包到 /Applications/图书馆抢座NEXT V0.7.app
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
APP="/Applications/图书馆抢座NEXT V0.7.app"
APP_E="Contents/MacOS/tigrab"
APP_R="Contents/Resources"
VERSION="$(python3 -c "import re;print(re.search(r'^VERSION\s*=\s*[\x22\x27]([\d.]+)',open('$SRC/tigrab.py').read(),re.M).group(1))" 2>/dev/null || echo 0.7)"
HAVE_SWIFT=0
if command -v swiftc >/dev/null 2>&1; then HAVE_SWIFT=1; fi

mkdir -p "$APP/Contents/MacOS" "$APP/$APP_R"

cat > "$APP/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>CFBundleName</key>
	<string>图书馆抢座NEXT</string>
	<key>CFBundleDisplayName</key>
	<string>图书馆抢座NEXT</string>
	<key>CFBundleExecutable</key>
	<string>__EXE__</string>
	<key>CFBundleIconFile</key>
	<string>icon.icns</string>
	<key>CFBundleIdentifier</key>
	<string>com.vic.tigrabnext</string>
	<key>CFBundlePackageType</key>
	<string>APPL</string>
	<key>CFBundleVersion</key>
	<string>__VER__</string>
	<key>CFBundleShortVersionString</key>
	<string>__VER__</string>
	<key>LSMinimumSystemVersion</key>
	<string>10.13</string>
	<key>NSHighResolutionCapable</key>
	<true/>
	<key>NSPrincipalClass</key>
	<string>NSApplication</string>
</dict>
</plist>
EOF
if [ "$HAVE_SWIFT" = "1" ]; then
  MAIN_EXE="SeatWindow"; KEEPER_MODE="keeper"; GUI_MODE="swift"
else
  MAIN_EXE="tigrab"; KEEPER_MODE="full"; GUI_MODE="edge"
fi
/usr/bin/sed -i '' "s/__VER__/$VERSION/g" "$APP/Contents/Info.plist"
/usr/bin/sed -i '' "s/__EXE__/$MAIN_EXE/g" "$APP/Contents/Info.plist"

cp "$SRC/assets/icon.icns" "$APP/$APP_R/icon.icns"

# 1) 程序源码放进 app 内部 (launchd 启动的进程无桌面访问权限, 必须自带源码)
rsync -a --delete \
  --exclude 'assets/' --exclude '__pycache__/' --exclude '.DS_Store' \
  --exclude '*.command' --exclude '/README.md' \
  "$SRC/tigrab.py" "$SRC/webui.py" "$SRC/tools" "$APP/$APP_R/app/" 2>/dev/null || {
  mkdir -p "$APP/$APP_R/app"
  cp "$SRC/tigrab.py" "$SRC/webui.py" "$APP/$APP_R/app/"
  cp -R "$SRC/tools" "$APP/$APP_R/app/" 2>/dev/null || true
}
chmod +x "$APP/$APP_R/app/tools/ScreenTool" "$APP/$APP_R/app/tools/build_screentool.sh" 2>/dev/null || true
cp "$SRC/assets/icon1024.png" "$APP/$APP_R/app/icon.png"

cat > "$APP/$APP_E" <<'EOF'
#!/bin/bash
# 图书馆抢座 服务器守护(被 SeatWindow 拉起; 无 swift 环境时兼作完整启动器)
set -u
# 不写 .pyc: app 内资源一变, 代码签名就失效, 权限也跟着掉
export PYTHONDONTWRITEBYTECODE=1
PROJ_DIR="__APPPATH__/Contents/Resources/app"
LOG="$HOME/Library/Logs/图书馆抢座NEXT V0.7.log"
URL="http://127.0.0.1:${TIGRAB_PORT:-8802}"
MODE="__KEEPMODE__"
PY=""

for p in /usr/bin/python3 /usr/local/bin/python3 /opt/homebrew/bin/python3; do
  if "$p" -c "" 2>/dev/null; then PY="$p"; break; fi
done
if [ -z "$PY" ]; then
  osascript -e 'display alert "图书馆抢座NEXT" message "未找到 python3，请安装后再试" as critical'
  exit 1
fi

is_up() { /usr/bin/curl -s -o /dev/null -m 2 "$URL/api/status"; }

if ! "$PY" -c "import requests,qrcode,websocket.client" >/dev/null 2>&1; then
  osascript -e 'display notification "首次运行，正在后台安装依赖…" with title "图书馆抢座NEXT"'
  "$PY" -m pip3 install --quiet requests qrcode websocket-client >/dev/null 2>&1
fi

if ! [ -f "$PROJ_DIR/webui.py" ]; then
  PROJ_DIR="$HOME/Desktop/图书馆抢座NEXT V0.7"
fi
if ! [ -f "$PROJ_DIR/webui.py" ]; then
  osascript -e 'display alert "图书馆抢座NEXT" message "程序缺失 (webui.py)，请重新打包" as critical'
  exit 1
fi

mkdir -p "$(dirname "$LOG")"
PORT="${TIGRAB_PORT:-8802}"
STAMP="$("$PY" -c "import os;print(int(os.path.getmtime('$PROJ_DIR/webui.py')))" 2>/dev/null || echo 0)"
if is_up; then
  CUR="$("$PY" - "$URL" <<'PYB'
import json,sys,urllib.request
try:
    d=json.load(urllib.request.urlopen(sys.argv[1]+"/api/build", timeout=2))
    print(int(d.get("build") or 0))
except Exception:
    print(0)
PYB
)"
  if [ -n "$CUR" ] && [ "$CUR" != "0" ] && [ "$CUR" = "$STAMP" ]; then
    exit 0
  fi
  echo "--- $(date '+%F %T') 检测到旧实例(build=${CUR:-?} 磁盘=${STAMP:-?}), 重启 ---" >>"$LOG"
  for pid in $(/usr/sbin/lsof -ti tcp:"$PORT" 2>/dev/null); do kill "$pid" 2>/dev/null; done
  sleep 1
fi
if [ "$MODE" = "keeper" ]; then
  nohup "$PY" "$PROJ_DIR/webui.py" >>"$LOG" 2>&1 &
  for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do is_up && exit 0; sleep 0.5; done
  exit 1
else
  {
    echo ""
    echo "--- $(date '+%F %T') 启动 ---"
    exec "$PY" "$PROJ_DIR/webui.py"
  } >>"$LOG" 2>&1
fi
EOF
/usr/bin/sed -i '' -e "s/__KEEPMODE__/$KEEPER_MODE/g" -e "s|__APPPATH__|$APP|g" "$APP/$APP_E"
chmod +x "$APP/$APP_E"

# 4) Swift 独立窗口(WebKit 引擎)编译进 bundle
if [ "$HAVE_SWIFT" = "1" ]; then
  PORT_DEFAULT="$(/usr/bin/grep -o 'TIGRAB_PORT:-[0-9]*' "$APP/$APP_E" | head -1 | /usr/bin/sed 's/.*:-//')"
  [ -n "$PORT_DEFAULT" ] || PORT_DEFAULT="8791"
  SWIFT_TMP_DIR="$(mktemp -d)"
  /usr/bin/sed -e "s/__PORT__/$PORT_DEFAULT/g" -e "s/__VER__/$VERSION/g" \
    "$SRC/assets/SeatWindow.swift" > "$SWIFT_TMP_DIR/SeatWindow.swift"
  if ! swiftc -Osize -o "$APP/Contents/MacOS/SeatWindow" "$SWIFT_TMP_DIR/SeatWindow.swift" \
      -framework WebKit -framework Cocoa; then
    echo "  ! Swift 外壳编译失败，已中止（否则会悄悄沿用旧外壳）" >&2
    rm -rf "$SWIFT_TMP_DIR"
    exit 1
  fi
  echo "SeatWindow(WebKit 独立窗口) 编译完成 (端口 $PORT_DEFAULT, 版本 $VERSION)"
  rm -rf "$SWIFT_TMP_DIR"
else
  # 无 swiftc 环境: 依赖 Edge/Chrome --app 独立窗口, 在 keeper(full) 起服务后再拉窗口
  cat >> "$APP/$APP_E" <<'EOF'
EOF
  /usr/bin/sed -i '' 's/exec "$PY" "$PROJ_DIR\/webui.py"/exec "$PY" "$PROJ_DIR\/webui.py"/' "$APP/$APP_E"
fi
# 5) 代码签名 —— 给 TCC 一个「重新打包也不会变」的身份
#
#    不签名的 ad-hoc 二进制，系统给它的 designated requirement 是 cdhash；
#    二进制一改（每次重新打包）cdhash 就变，用户之前勾的权限立刻变成假勾：
#    界面显示已勾，程序里查出来是 false，再点「请求权限」时 macOS 还会按新的
#    cdhash 重写这条记录，看起来就是「勾选被自动关掉」。
#    这里显式把 DR 写成 identifier "…"，只认标识符不认二进制内容。
#    顺序：先签内部可执行文件，再签外层 bundle（外层会封印全部资源）。
SIGN_ID="com.vic.tigrabnext"
if [ -x /usr/bin/codesign ]; then
  # 清掉 .pyc 与可能残留的旧签名目录，否则资源封印对不上
  rm -rf "$APP/$APP_R/app/__pycache__" "$APP/$APP_R/app/tools/__pycache__"
  sign_one() {  # $1=路径 $2=标识符
    [ -e "$1" ] || return 0
    /usr/bin/codesign --force --timestamp=none -s - --identifier "$2" \
      --requirements "=designated => identifier \"$2\"" "$1" >/dev/null 2>&1 || return 1
  }
  # 启动脚本(纯 shell)也要签，否则签 bundle 时会报 "code object is not signed at all"
  /usr/bin/codesign --force --timestamp=none -s - "$APP/$APP_E" >/dev/null 2>&1 || true
  sign_one "$APP/$APP_R/app/tools/ScreenTool" "$SIGN_ID.screentool" \
    && echo "  签名 ScreenTool (DR=identifier $SIGN_ID.screentool)" || echo "  ! ScreenTool 签名失败"
  /usr/bin/codesign --force --timestamp=none -s - --identifier "$SIGN_ID" \
    --requirements "=designated => identifier \"$SIGN_ID\"" "$APP" >/dev/null 2>&1 \
    && echo "  bundle 签名完成 (DR=identifier $SIGN_ID)" || echo "  ! bundle 签名失败"
  /usr/bin/codesign -d -r- "$APP" 2>&1 | tail -1
fi

touch "$APP"
echo "已打包: $APP (版本 $VERSION)"
