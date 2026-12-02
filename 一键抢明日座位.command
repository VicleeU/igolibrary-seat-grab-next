#!/bin/bash
# 双击运行：定时抢【明天】的座位（默认 20:10:00 触发）
cd "$(dirname "$0")" || exit 1
read -p "场馆 libId（先运行 python3 tigrab.py libs 查看）: " LIB
if [ -z "$LIB" ]; then
  echo "必须填写场馆 libId"
  read -n1 -p "按任意键关闭窗口"
  exit 1
fi
read -p "座位(name 或 key, 如 A101 / 3,4): " SEAT
read -p "触发时间 HH:MM:SS(默认 20:10:00, 回车即默认): " AT
AT=${AT:-20:10:00}
python3 tigrab.py tomorrow --lib-id "$LIB" --seat "$SEAT" --at "$AT"
echo
read -n1 -p "按任意键关闭窗口"
