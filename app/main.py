"""服务启动入口。

    python -m app.main              # 默认 127.0.0.1:8001
    python -m app.main --port 8000  # 换端口

**默认 8001**：老演示页（``web_server.py``）曾长期占用 8000，它已在 2026-11-24
删除、端口空出来了；但文档、脚本与用户习惯都指向 8001，保持不变以免"文档说要
8001、实际在 8001"这条唯一的确定性也没了。
"""

from __future__ import annotations

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def main() -> int:
    parser = argparse.ArgumentParser(description="旅小游 Web 服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--reload", action="store_true", help="改代码自动重启（开发用）")
    parser.add_argument(
        "--open", action="store_true", help="服务就绪后自动打开浏览器（桌面启动器用）"
    )
    args = parser.parse_args()

    from app.api import create_app
    from app.config import AppConfig
    from app.db import init_db

    config = AppConfig.from_env(os.path.join(ROOT, ".env"))
    path = init_db(config)

    print(f"[旅小游] 数据库 {path}")
    print(f"[旅小游] 开发模式（自动登录 demo 用户）{config.dev_auto_login}")
    print(f"[旅小游] 打开 http://{args.host}:{args.port}/")

    if args.open:
        import threading
        import time
        import webbrowser

        # 绑 0.0.0.0 时浏览器打不开那个地址，本地一律用 127.0.0.1
        host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
        url = f"http://{host}:{args.port}/"

        def _open_later() -> None:
            # **等 bind 完再开**：立刻 open 会先弹一个"无法连接"的错误页，
            # 而那个页面不会自动刷新，用户会以为服务没起来。
            time.sleep(1.2)
            webbrowser.open(url)

        threading.Thread(target=_open_later, daemon=True).start()

    if args.reload:
        import uvicorn

        uvicorn.run(
            "app.api:create_app",
            factory=True,
            host=args.host,
            port=args.port,
            reload=True,
            reload_dirs=[os.path.join(ROOT, "app"), os.path.join(ROOT, "webapp")],
        )
        return 0

    import uvicorn

    uvicorn.run(create_app(config), host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
