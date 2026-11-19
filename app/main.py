"""服务启动入口。

    python -m app.main              # 默认 127.0.0.1:8001
    python -m app.main --port 8000  # 换端口

**为什么默认 8001 而不是 8000**：根目录的 ``web_server.py``（老演示页）常年占着
8000，两个一起起会撞端口。想用新界面的 8000，先停掉老的。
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
    args = parser.parse_args()

    from app.api import create_app
    from app.config import AppConfig
    from app.db import init_db

    config = AppConfig.from_env(os.path.join(ROOT, ".env"))
    path = init_db(config)

    print(f"[旅小游] 数据库 {path}")
    print(f"[旅小游] 开发模式（自动登录 demo 用户）{config.dev_auto_login}")
    print(f"[旅小游] 打开 http://{args.host}:{args.port}/")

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
