#!/bin/sh
# 容器入口：为有头 Chromium 启动一个仅容器内可见的虚拟显示器（Xvfb）。
#
# 为什么不用 xvfb-run：Debian trixie 的 xvfb-run 在本镜像里会卡在等待
# Xvfb 就绪信号那一步（2026-12-18 实测）。手动起 Xvfb 并等它的 UNIX socket
# 出现更直接；`-nolisten tcp` 不暴露任何端口，`-ac` 只对容器内进程开放。
set -eu

if command -v Xvfb >/dev/null 2>&1; then
    Xvfb :99 -screen 0 1440x1000x24 -ac -nolisten tcp >/tmp/xvfb.log 2>&1 &
    i=0
    while [ ! -S /tmp/.X11-unix/X99 ] && [ "$i" -lt 20 ]; do
        i=$((i + 1))
        sleep 0.25
    done
    export DISPLAY=:99
fi

exec "$@"
