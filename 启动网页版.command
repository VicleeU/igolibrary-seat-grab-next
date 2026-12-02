#!/bin/bash
# 双击运行：我去图书馆 抢座助手 · 网页版 UI（自动打开浏览器）
cd "$(dirname "$0")" || exit 1

PY=python3
command -v $PY >/dev/null 2>&1 || { echo "未找到 python3，请先安装 Python 3"; read -n1 -p "按任意键退出"; exit 1; }

$PY -c "import flask"     2>/dev/null || { echo "安装依赖 flask ...";            pip3 install --user flask; }
$PY -c "import requests"  2>/dev/null || { echo "安装依赖 requests ...";         pip3 install --user requests; }
$PY -c "import qrcode"    2>/dev/null || { echo "安装依赖 qrcode ...";           pip3 install --user qrcode; }
$PY -c "import websocket" 2>/dev/null || { echo "安装依赖 websocket-client ..."; pip3 install --user websocket-client; }

$PY webui.py
echo
read -n1 -p "按任意键关闭窗口"
