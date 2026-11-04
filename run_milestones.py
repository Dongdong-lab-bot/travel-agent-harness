"""一键执行全部 Milestone 验收。

用法::

    python run_milestones.py          # 没配 Key 时自动跳过 M1，其余照常验证
    python run_milestones.py --all    # 强制尝试全部（需要 Key）
    python run_milestones.py --web    # 额外跑联网验收 W1~W11（需要网络；W2 还需 Key）
                                      # W4/W9/W10 需可选依赖 playwright、W7/W8 需地图 Key，W11 纯离线，
                                      # 不可用都记为"跳过"（退出码 77），不是失败

设计要点：**没有 API Key 也能证明大部分东西是对的**。
M2~M7 的逻辑正确性由离线断言保证（``tests/`` 里用 FakeLLM 扮演模型），
只有 M1 真正需要联网；联网工具本身再由 ``--web`` 单独验证。

**解释器自愈**：电脑上可能装了多个 Python。如果当前这个没装项目依赖
（典型症状：``ModuleNotFoundError: No module named 'requests'``），
本脚本会自动改用装有依赖的解释器重新执行自己，而不是抛一屏红色报错。
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PYTHON = sys.executable

#: 项目运行所需的第三方包（缺任何一个都跑不起来）
REQUIRED_MODULES = (
    "requests",
    "dotenv",
    "rich",
    "ddgs",
    "bs4",
    "lxml",
    "trafilatura",
    "pytest",
)

#: 候选解释器（按优先级）。项目自己的虚拟环境优先，其次是本机已知的受管环境。
CANDIDATE_PYTHONS = (
    ROOT / ".venv" / "Scripts" / "python.exe",
    ROOT / "venv" / "Scripts" / "python.exe",
    Path(r"C:\Users\Hi\.workbuddy\binaries\python\envs\default\Scripts\python.exe"),
)

#: 防止自动重启无限套娃
_RELAUNCH_FLAG = "AGENT_HARNESS_RELAUNCHED"

BAR = "=" * 68

#: (编号, 脚本, 说明, 是否需要 API Key)
CHECKS = [
    ("M1", "examples/m1_ping.py", "跑通一次 OpenAI-compatible API 调用", True),
    ("M2", "examples/m2_tool_schema.py", "定义至少一个 function tool", False),
    ("M3", "examples/m3_force_tool.py", "让模型主动产生 tool_call", False),
    ("M4", "examples/m4_execute.py", "Python 执行对应函数", False),
    ("M5", "examples/m5_tool_result.py", "Tool Result 正确放回 messages", False),
    ("M6", "examples/m6_final_answer.py", "模型根据结果生成最终答案", False),
    ("M7", "examples/m7_multi_tool.py", "支持至少连续两次 Tool Calling", False),
]

#: (编号, 脚本, 说明, 是否需要 API Key) —— 都还需要**可用的网络**
WEB_CHECKS = [
    ("W1", "examples/web_smoke.py", "联网工具冒烟（search + fetch）", False),
    ("W2", "examples/real_travel_agent.py", "真实模型 + 真实联网端到端", True),
    ("W3", "examples/travel_smoke.py", "旅游工具箱冒烟（天气/汇率/预算/行程/景点）", False),
    ("W4", "examples/fetch_js_smoke.py", "渲染抓取冒烟（fetch_js / Playwright）", False),
    ("W5", "examples/train_smoke.py", "12306 火车票冒烟（余票 + 真实票价）", False),
    ("W6", "examples/flight_smoke.py", "航司官网机票冒烟（真实特价票价）", False),
    # W7 的 ``needs_key`` 特意写 False：它自带"没配地图 Key 就返回 SKIP_EXIT"的逻辑，
    # 而且地图 Key 与大模型 Key 是**两把不同的 Key**，用这里的大模型 Key 去判会判错。
    # 配额没分配/用尽时脚本返回 77 → 会被记为"跳过"而不是"失败"，不会造成误报。
    ("W7", "examples/map_smoke.py", "地图类工具冒烟（百度地图 + 真实路线折线 + 三处购票链接）", False),
    # W8 同 W7：脚本自带"没配 Key 就 77"的逻辑，且用的是地图 Key 不是大模型 Key。
    # 第 1 段（报价公式）纯计算，断网也能跑；只有第 3 段要联网。
    ("W8", "examples/hotel_smoke.py", "住宿报价冒烟（真实 POI + 模拟报价 + 支付边界）", False),
    # W9 用**真实浏览器**验证前端（6C.4 ~ 6C.11）：卡片有没有渲染、"排不了"有没有
    # 显式画出来、"演示报价"角标在不在、手机视口会不会横向溢出。
    # 需要可选依赖 playwright，没装时脚本自己返回 77 → 记"跳过"。
    # 它自带一个临时服务（端口交给系统分配），不依赖 web_server 已经在跑。
    ("W9", "examples/web_ui_smoke.py", "网页界面冒烟（真浏览器：卡片 / 地图 / 响应式）", False),
    # W10 验 PWA（6C.12）：SW 注册并接管、预缓存里有骨架**且没有任何 /api/ 条目**、
    # 断网重载后页面还能打开。同样是真浏览器 + 自带临时服务，需要 playwright。
    ("W10", "examples/pwa_smoke.py", "PWA 冒烟（真浏览器：安装 + 断网重载）", False),
    # W11 演练**多源兜底链**（6B.15 / FR-46）：生产是 `("baidu", "tencent", "amap")`，
    # `_run` 按这个顺序逐个试、第一个成功就返回。这些用例用假 Session 走**生产那条链**：
    # 百度正常 / 百度 302 切腾讯 / 连切两家到高德 / 三家都失败 / 公交由腾讯接住（高德跳过）。
    # **纯离线、不需要任何 Key、永不返回 77**。
    # 注：单源期间它曾把 PROVIDERS 临时钉成两家，三家启用后已去掉那个权宜 ——
    # 钉住的那条链和生产跑的不是同一条，等于用假配置证明另一套配置没问题。
    (
        "W11",
        "examples/map_fallback_smoke.py",
        "地图多源兜底链（纯离线演练：百度 -> 腾讯 -> 高德）",
        False,
    ),
]

#: (编号, 脚本, 说明, 是否需要 API Key) —— **纯离线**，事件流 / 会话落盘 / resume
OFFLINE_CHECKS = [
    ("E1", "examples/session_smoke.py", "事件流 + 会话落盘 + resume", False),
    ("E2", "examples/cli_smoke.py", "CLI 交互链路（命令 / 落盘 / --resume）", False),
    (
        "E3",
        "examples/itinerary_transport_smoke.py",
        "行程的交通时刻约束（有/无对比，纯本地）",
        False,
    ),
]

#: 子脚本用这个退出码表示"本项跳过"（不是失败）。
#: 典型场景：W4 需要可选依赖 playwright，没装时跳过而非报错。
SKIP_EXIT = 77


def _safe_console() -> None:
    """控制台遇到编码不出的字符时替换而非崩溃（中文 cmd 用 cp936）。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass


def missing_modules() -> list[str]:
    """当前解释器缺哪些依赖（本进程内探测，不启动子进程）。"""
    missing: list[str] = []
    for name in REQUIRED_MODULES:
        try:
            if importlib.util.find_spec(name) is None:
                missing.append(name)
        except (ImportError, ValueError):
            missing.append(name)
    return missing


def _probe_other_python(candidate: Path) -> list[str]:
    """在另一个解释器里探测依赖，返回缺失清单（探测本身失败则视为全缺）。"""
    probe = (
        "import importlib.util,json,sys;"
        "mods=json.loads(sys.argv[1]);"
        "print(json.dumps([m for m in mods if importlib.util.find_spec(m) is None]))"
    )
    import json as _json

    try:
        proc = subprocess.run(
            [str(candidate), "-c", probe, _json.dumps(list(REQUIRED_MODULES))],
            capture_output=True,
            text=True,
            timeout=90,
        )
    except Exception:
        return list(REQUIRED_MODULES)
    if proc.returncode != 0:
        return list(REQUIRED_MODULES)
    try:
        return _json.loads((proc.stdout or "").strip().splitlines()[-1])
    except Exception:
        return list(REQUIRED_MODULES)


def _same_file(a: Path, b: str) -> bool:
    return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(b))


def _print_missing_help(missing: list[str], good_python: Path | None) -> None:
    print(BAR)
    print("环境检查未通过")
    print(BAR)
    print(f"当前解释器 : {sys.executable}")
    print(f"缺少依赖   : {', '.join(missing)}")
    print()
    if good_python is not None:
        print("请改用这个解释器（它已装好全部依赖）：")
        print(f'  "{good_python}" run_milestones.py --all')
    else:
        print("请用下面任一种方式补齐依赖：")
        print("  1) 双击项目根目录的 `启动网页演示.bat` 先确认环境可用（它会自动挑解释器）")
        print(
            '  2) 给当前解释器装依赖：'
            f'\n     "{sys.executable}" -m pip install -r requirements.txt -i https://pypi.org/simple'
        )
    print()
    print("提示：本机 pip 默认的清华镜像不可达，务必带 -i https://pypi.org/simple。")


def ensure_environment() -> int | None:
    """确认依赖齐全；不齐则自动换成可用的解释器重跑自己。

    返回 ``None`` 表示可以继续执行；返回整数表示本进程应以此退出码结束。
    """
    global PYTHON

    missing = missing_modules()
    if not missing:
        return None

    # 已经重启过一次还是缺依赖，就不再套娃，直接给解决办法
    if os.environ.get(_RELAUNCH_FLAG) == "1":
        _print_missing_help(missing, None)
        return 2

    print(BAR)
    print("检测到解释器缺少项目依赖，正在自动切换解释器…")
    print(BAR)
    print(f"当前解释器 : {sys.executable}  (缺 {', '.join(missing)})")
    print()
    sys.stdout.flush()  # 先冲干净，免得子进程的输出抢在前面

    for candidate in CANDIDATE_PYTHONS:
        if not candidate.exists() or _same_file(candidate, sys.executable):
            continue
        still_missing = _probe_other_python(candidate)
        if still_missing:
            print(f"  跳过 {candidate}（也缺 {', '.join(still_missing)}）")
            sys.stdout.flush()
            continue

        print(f"改用       : {candidate}")
        print(BAR)
        print()
        sys.stdout.flush()
        env = dict(os.environ)
        env[_RELAUNCH_FLAG] = "1"
        try:
            proc = subprocess.run(
                [str(candidate), str(Path(__file__).resolve()), *sys.argv[1:]],
                cwd=str(ROOT),
                env=env,
            )
        except Exception as exc:  # 理论上不会发生；兜底给指引
            print(f"自动切换失败：{exc}")
            _print_missing_help(missing, candidate)
            return 2
        return proc.returncode

    _print_missing_help(missing, None)
    return 2


def has_api_key() -> bool:
    sys.path.insert(0, str(ROOT))
    try:
        from agent_harness import Config, ConfigError

        try:
            Config.from_env(str(ROOT / ".env"))
        except ConfigError:
            return False
        return True
    except Exception:
        return False


def run(cmd: list[str]) -> tuple[int, str]:
    proc = subprocess.run(
        cmd,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def main() -> int:
    _safe_console()

    # 先确认解释器带齐依赖；不带则自动换成能跑的那个再继续
    early_exit = ensure_environment()
    if early_exit is not None:
        return early_exit

    global PYTHON
    PYTHON = sys.executable

    force_all = "--all" in sys.argv
    want_web = "--web" in sys.argv
    key_available = has_api_key()
    total_steps = 4 if want_web else 3

    print(BAR)
    print("旅游 LLM Agent Harness —— Milestone 验收")
    print(BAR)
    print(f"Python        : {PYTHON}")
    print(f"API Key       : {'已配置' if key_available else '未配置（M1 将跳过）'}")
    # 地图只有百度（两把 AK：服务端管后端、浏览器端管底图）。
    # 只打印状态、**不参与判定** —— 判定在各脚本里，它们自己知道 77 的含义。
    try:
        from agent_harness.tools import _baidu

        server = "已配置" if _baidu.get_key() else "未配置"
        js = "已配置" if _baidu.get_js_key() else "未配置"
        print(f"地图 Key      : baidu 服务端 {server} / 浏览器端 {js}（唯一地图源）")
    except Exception:  # noqa: BLE001 —— 表头打印失败不该挡住验收
        pass
    print(f"模式          : {'全部尝试' if force_all else '自动'}"
          f"{' + 联网验收' if want_web else ''}")
    print()

    results: list[tuple[str, str, str]] = []

    # ---------- 第一步：离线测试套件 ----------
    print(f"{BAR}\n[1/{total_steps}] 离线测试套件（不需要 Key / 不需要网络）\n{BAR}")
    # 两个坑叠在一起，所以要"项目内 + 每次全新"：
    #   1) pytest 默认 basetemp 在系统 Temp（pytest-of-<user>/garbage-*），
    #      收尾清理时一次删几十个文件，可能触发沙箱的批量删除确认，
    #      让退出码变非 0（测试其实全绿）。所以指到项目内。
    #   2) 但**目录已存在时** pytest 会先清空它 —— 同样会撞上批量删除确认
    #      （表现为 fixture setup 阶段 SystemExit）。所以目录名必须每次全新。
    tmp_dir = ROOT / ".pytest_tmp" / f"run_{os.getpid()}_{int(time.time())}"
    code, output = run(
        [PYTHON, "-m", "pytest", "tests", "-q", "--basetemp", str(tmp_dir)]
    )
    tail = "\n".join(line for line in output.strip().splitlines()[-6:])
    print(tail)
    results.append(("pytest", "通过" if code == 0 else "失败", "离线断言"))
    print()

    # ---------- 第二步：逐条 Milestone ----------
    print(f"{BAR}\n[2/{total_steps}] 逐条 Milestone\n{BAR}")
    for mid, script, desc, needs_key in CHECKS:
        if needs_key and not key_available and not force_all:
            results.append((mid, "跳过", desc + "（需要 Key）"))
            print(f"  {mid}  跳过    {desc}")
            continue

        code, output = run([PYTHON, script])
        status = "通过" if code == 0 else "失败"
        mark = "" if code == 0 else "  <-- 看下面的输出"
        print(f"  {mid}  {status}    {desc}{mark}")
        if code != 0:
            print("      " + "\n      ".join(output.strip().splitlines()[-8:]))
        results.append((mid, status, desc))

    # ---------- 第三步：工程化旁路（纯离线，任何时候都跑） ----------
    print(f"\n{BAR}\n[3/{total_steps}] 工程化验收（事件流 / 会话落盘 / resume，纯离线）\n{BAR}")
    for eid, script, desc, needs_key in OFFLINE_CHECKS:
        code, output = run([PYTHON, script])
        if code == SKIP_EXIT:
            note = "（跳过：未装可选依赖，或缺 Key / 配额不可用）"
            results.append((eid, "跳过", desc + note))
            print(f"  {eid}  跳过    {desc}{note}")
            continue
        status = "通过" if code == 0 else "失败"
        mark = "" if code == 0 else "  <-- 看下面的输出"
        print(f"  {eid}  {status}    {desc}{mark}")
        if code != 0:
            print("      " + "\n      ".join(output.strip().splitlines()[-8:]))
        results.append((eid, status, desc))

    # ---------- 第四步（可选）：联网验收 ----------
    if want_web:
        print(f"\n{BAR}\n[4/{total_steps}] 联网验收（需要网络；W2 还需 Key）\n{BAR}")
        for wid, script, desc, needs_key in WEB_CHECKS:
            if needs_key and not key_available and not force_all:
                results.append((wid, "跳过", desc + "（需要 Key）"))
                print(f"  {wid}  跳过    {desc}")
                continue

            code, output = run([PYTHON, script])
            if code == SKIP_EXIT:
                note = "（跳过：未装可选依赖，或缺 Key / 配额不可用）"
                results.append((wid, "跳过", desc + note))
                print(f"  {wid}  跳过    {desc}{note}")
                continue
            status = "通过" if code == 0 else "失败"
            mark = "" if code == 0 else "  <-- 看下面的输出"
            print(f"  {wid}  {status}    {desc}{mark}")
            if code != 0:
                print("      " + "\n      ".join(output.strip().splitlines()[-8:]))
            results.append((wid, status, desc))

    # ---------- 汇总 ----------
    print(f"\n{BAR}\n汇总\n{BAR}")
    passed = sum(1 for _, status, _ in results if status == "通过")
    failed = sum(1 for _, status, _ in results if status == "失败")
    skipped = sum(1 for _, status, _ in results if status == "跳过")
    for name, status, desc in results:
        print(f"  {name:<7} {status:<5} {desc}")
    print(f"\n  通过 {passed} / 失败 {failed} / 跳过 {skipped}")

    if failed:
        print("\n存在失败项，请查看上面的输出。")
        return 1

    if skipped:
        print(
            f"\n{skipped} 项被跳过（缺少 API Key，或未装可选依赖如 playwright）。"
            "补齐对应的 Key / 依赖后重新运行本脚本即可补验。"
        )
    else:
        print("\n全部验收项通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
