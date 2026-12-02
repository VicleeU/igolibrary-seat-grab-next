#!/bin/bash
# 空座识别诊断：微信里先把该场馆座位图打开（不缩放、不遮挡），再双击本文件。
cd "$(dirname "$0")" || exit 1
echo "=== 空座识别诊断 ==="
echo "（如果提示截不到窗口，说明那份标定记的微信窗口已经关了：回设置里重新标定一次即可）"
echo
/usr/bin/python3 tools/diag_seats.py "$@"
echo
read -n 1 -s -r -p "按任意键关闭…"
echo
