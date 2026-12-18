# 旅小游 Web 服务
#
#   docker compose build
#   docker compose up -d
#
# 基础镜像是 python:3.12-slim —— 与本地开发版本（3.12.10）一致。
# 2026-12-18 起安装 requirements-web.txt（Playwright + Chromium + Xvfb）：
#   - fetch_js 可用；
#   - 个人自用实时机票工具 search_live_flights 需要**有头** Chromium（携程对
#     headless 返回空壳页）。容器里没有物理显示器，所以用 Xvfb 提供一个
#     1440×1000 的虚拟屏，由容器入口脚本启动应用。酒店工具优先走公开 HTML，
#     不依赖浏览器；浏览器只是它的兜底。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai \
    DEBIAN_FRONTEND=noninteractive \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

# tzdata 只为让日志时间是北京时间。
# xvfb 给有头浏览器提供虚拟显示器（只在本容器内）。
# lxml / Pillow / trafilatura 在 x86_64 + cp312 上都有预编译 wheel，不需要 build-essential。
# 若某次 pip 阶段报 "error: command 'gcc' failed"，把下面那行注释打开即可。
RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata xvfb xauth libatomic1 \
 && rm -rf /var/lib/apt/lists/*
# && apt-get install -y --no-install-recommends build-essential libxml2-dev libxslt1-dev \

WORKDIR /app

COPY requirements.txt requirements-web.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-web.txt \
 && playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/*

COPY . .

# 两个持久化目录：compose 会把宿主机目录挂到这里，先把挂载点建好
RUN mkdir -p /app/data /app/webapp/assets/spots
RUN chmod +x scripts/docker-entrypoint.sh

EXPOSE 8001

# 用标准库探活，镜像里没有 curl。
# start-period 给 40 秒：首次启动要建表、跑几何清理。
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8001/api/health',timeout=4).status==200 else 1)"

# **必须是单进程**：SQLite 写锁、内存里的 harness LRU、SSE 订阅队列都在进程内，
# 加 --workers 会让会话"看着像丢了"。要扩容得先换 Postgres + Redis。
ENTRYPOINT ["sh", "scripts/docker-entrypoint.sh"]
CMD ["python", "-m", "app.main", "--host", "0.0.0.0", "--port", "8001"]
