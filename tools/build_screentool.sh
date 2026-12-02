#!/bin/sh
# 重新编译 ScreenTool（改了 ScreenTool.swift 之后跑这个）
set -e
cd "$(dirname "$0")"
swiftc -Osize -o ScreenTool ScreenTool.swift -framework Cocoa -framework ApplicationServices
echo "已生成 $(pwd)/ScreenTool"
