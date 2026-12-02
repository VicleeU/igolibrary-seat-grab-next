#!/bin/bash
# 双击运行：蹲守指定场馆的空座，抢到即止（1.5s/轮）
cd "$(dirname "$0")" || exit 1
read -p "场馆 libId（先运行 python3 tigrab.py libs 查看）: " LIB
if [ -z "$LIB" ]; then
  echo "必须填写场馆 libId"
  read -n1 -p "按任意键关闭窗口"
  exit 1
fi
python3 tigrab.py grab --lib-id "$LIB"
echo
read -n1 -p "按任意键关闭窗口"
