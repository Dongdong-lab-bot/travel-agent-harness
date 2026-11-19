"""应用层配置。

与 ``agent_harness/config.py`` 分工明确：那份管"Agent 怎么跑"（模型、步数上限），
这份管"服务怎么跑"（库在哪、要不要登录、算钱用什单价）。

**为什么单价也放这里**：token 花费要给用户看，而单价会变。写死在代码里，
涨价那天所有历史消息的金额都会跟着变（前端每次重新算）—— 所以金额在写入
消息时就算好存进 ``meta_json``，这里只是当时的折算依据。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _env_str(name: str, default: str) -> str:
    raw = os.getenv(name)
    if raw is None:
        return default
    raw = raw.strip()
    return raw if raw else default


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


@dataclass(frozen=True)
class AppConfig:
    """服务侧配置。全部可用环境变量覆盖，便于换机器。"""

    db_path: Path = field(default_factory=lambda: ROOT / "data" / "app.db")
    webapp_dir: Path = field(default_factory=lambda: ROOT / "webapp")
    legacy_web_dir: Path = field(default_factory=lambda: ROOT / "web")

    #: 开发期开关：未登录请求自动视为 demo 用户（契约 D-5）。
    #: M7 做完登录后把它设成 0，业务代码不用动。
    dev_auto_login: bool = True
    demo_user_id: str = "u_demo"
    demo_user_email: str = "demo@travel.local"
    demo_user_nick: str = "旅小游体验号"

    #: 会话令牌签名/加密用。M7 之前只做占位，不参与鉴权。
    app_secret: str = "dev-only-not-a-secret"

    #: HTTPS 下必须开；本机 http 开了会导致 Cookie 不下发（契约 Q-3）。
    cookie_secure: bool = False

    #: 每百万 token 单价（人民币）。置 0 表示不展示金额，只展示 token 数 ——
    #: 宁可不说，也不要给一个假的价格。
    price_in_per_m: float = 0.0
    price_out_per_m: float = 0.0

    #: 同一会话能否并发跑两次（不允许，返回 409）。
    max_runs_per_conversation: int = 1

    @classmethod
    def from_env(cls, env_path: str | os.PathLike[str] | None = None) -> "AppConfig":
        """读 ``.env``（若存在）并叠加环境变量。

        复用项目既有的 ``.env``：模型 Key 已经在里面，不必再维护第二份。
        """
        if env_path and Path(env_path).exists():
            _load_dotenv(Path(env_path))

        db = _env_str("APP_DB_PATH", "")
        return cls(
            db_path=Path(db) if db else ROOT / "data" / "app.db",
            dev_auto_login=_env_flag("DEV_AUTO_LOGIN", True),
            demo_user_id=_env_str("DEMO_USER_ID", "u_demo"),
            app_secret=_env_str("APP_SECRET", "dev-only-not-a-secret"),
            cookie_secure=_env_flag("COOKIE_SECURE", False),
            price_in_per_m=_env_float("PRICE_IN_PER_M", 0.0),
            price_out_per_m=_env_float("PRICE_OUT_PER_M", 0.0),
        )


def _load_dotenv(path: Path) -> None:
    """最小 .env 解析（不引 python-dotenv 的新依赖）。

    已存在的环境变量优先 —— 命令行临时覆盖要能生效。
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value
