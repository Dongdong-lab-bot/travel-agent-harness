# 旅游 LLM Agent Harness

> 从零手写的 Agent 运行时 —— 不用 LangChain，不用 openai SDK。
> 自己拼 HTTP 请求、自己解析 `tool_calls`、自己执行工具、自己维护多步 messages。

一句话说清它是什么：**把 `LLM → Tool → LLM` 这条链路完整、可观测地跑起来，并做成一个能用自然语言对话的旅游助手。**

**项目进度**（可打钩的完整看板见 [`docs/项目计划表.md`](docs/项目计划表.md)，按「定需求 → 定架构 → 定契约 → 最小骨架 → 核心循环 → 个性化与工程化 → 验收交付」七步组织）：

```
1 定需求  2 定架构  3 定契约  4 最小骨架  5 核心循环  6 个性化工程化  7 验收交付
 [x]       [x]       [x]       [x]          [x]         [~] 只差真机    [~] 待终验
                                                          ^ 当前在这里：真机实测（6C.13，要你的手机）
```

底线（PPT 要求的 7 个 Milestone + 终端完整 trace）**已全部达成**；此后每一项都是超额交付。

```
你 > 我爸妈七十多岁，想十月去杭州玩三天，帮我安排一下，预算大概五千

  模型理解意图 → search 查适合老人的景点 → fetch 读景点网页正文
  → get_weather 查十月天气 → estimate_budget 算账 → plan_itinerary 排行程
  → 输出：行程 + 预算明细 + 天气提醒 + 给老人的建议（带理由）
```

再换一个：**让真实车次时刻去约束行程能不能排得开**。

```
你 > 我10月20日从北京坐高铁去上海，玩三天，10月22日回北京。
     帮我查去程和返程的车次和票价，然后按真实的到站和发车时间给我排一个三天的行程。

  search_train（去程） → search_train（返程） → get_weather → poi_info ×3
  → spot_photos ×1（三个景点各配一张图，下载到本地后同源显示）
  → plan_itinerary(arrive_time="11:24", depart_time="08:00")   ← 时刻是查来的，不是编的
  → 输出：首日上午不排（11:24 才落地）／末日不排景点（08:00 发车）
          + 主动提醒"返程太早，第三天等于没有，建议改乘更晚班次"
```

---

## 快速开始

### 1. 装依赖

```bat
pip install -r requirements.txt -i https://pypi.org/simple
```

**可选增强**：想让 Agent 能读 **JS 动态渲染**的页面（`fetch_js` 工具），再装一层：

```bat
pip install -r requirements-web.txt -i https://pypi.org/simple
playwright install chromium
```

> 不装也完全没关系 —— 其余工具照常工作，`fetch_js` 会返回结构化的"不可用"提示，
> 模型据此改用 `fetch`。**离线测试也全绿**（浏览器相关用例自动跳过）。

### 2. 配 Key

```bat
copy .env.example .env
```

然后编辑 `.env`，把 `DEEPSEEK_API_KEY=` 填成你的真实 Key。

**其余 Key 全部可选，缺了不影响启动与离线测试**（核心链路能在**零 Key** 环境下跑通）：

| 变量 | 作用 | 怎么验 |
|---|---|---|
| `BOCHA_API_KEY` | 搜索走博查（国内授权搜索接口，**排在后端链第一位**） | `"%PY%" scripts\probe_bocha_key.py` |
| `TENCENT_MAP_KEY` | **地图唯一源 · 服务端**：路线距离耗时（`plan_route`）/ 住宿 POI（`find_stay`）/ 景点坐标 / 折线几何。产品勾 `WebServiceAPI`，白名单选「授权 IP」填 `0.0.0.0/0` | `"%PY%" scripts\probe_tmap_key.py`、`"%PY%" examples\map_smoke.py` |
| `TENCENT_MAP_KEY_2` … `_9` | **备用服务端 Key（可留空）**：按编号顺序优先使用，撞 `121` 自动换下一把并把这次请求补上。熔断按「第几把 + 哪个接口」记 —— `_2` 的 `place` 用尽不影响 `_2` 的 `geocoder` | 同上（体检脚本只试第一把） |
| `TENCENT_MAP_JS_KEY` | **网页底图 · 浏览器端**：只给 TMap GL 签名。产品勾 `JavaScript API GL`，白名单选「授权 Referer」填 `*`。**留空就回落 `TENCENT_MAP_KEY`**（同一把 Key 两种产品都能用，已实测） | `"%PY%" scripts\probe_basemap.py`（真浏览器数瓦片） |
| `TAVILY_API_KEY` | 搜索走 Tavily（后端链第二位） | —— |
| `FETCH_JS_FALLBACK` | 默认 `1`；设 `0` 可关掉 `fetch` 的浏览器兜底 | —— |

> 搜索是**降级链**：`博查 -> Tavily -> 百度 -> Bing -> ddgs`，**没配 Key 的后端自动跳过**，
> 所以"一个 Key 都不配"也能搜。返回里的 `source` 字段会如实告诉你这次走的哪个后端。
>
> 地图**只走腾讯一家**：`_geo.PROVIDERS = ("tencent",)`，2026-11-25 起停用百度。
> 百度、高德的实现**一行没删** —— 想加回来只改 `PROVIDERS` 这一行
> （写成 `("tencent", "baidu")` 就是"腾讯先试、百度接额度"），切换留痕、错误码分表都还在。
>
> **折线（地图上那条真路线）腾讯现在也有了**：`_tencent.route_path` 从
> `routes[0].polyline` 解压缩串（首点绝对、其后差分的 1e-6 度），
> 驾车 77 点 / 步行 217 点 / 骑行 281 点都实测出点。
> 腾讯这里骑行叫 `bicycling`，是同一件事的另一种叫法。
> 没配 Key 时地图退成虚线示意，会明确报 `no_key`，不静默兜底。
>
> **换成单源腾讯的代价，直说**：腾讯的个人账号**买不了配额**（配额提升要营业执照），
> 免费额度是地点检索 200 次/日、地理编码与路线 6000 次/日，撞线只能等次日 0 点，
> 或者换账号换 Key 手工重启。原本选百度排第一，恰恰因为它是三家里**唯一**能
> 30 元/万次买配额的 —— 单源腾讯等于把这层保险换掉了。
> 为什么仍然值得换、以及额度撞线时的应急顺序，见 `docs/数据来源策略.md`。
>
> **底图 Key 和服务端 Key 可以是同一把**（腾讯的 Key 是"一个 Key 下按产品分别配白名单"），
> 不像百度那样两把 AK 混用会报 `203` / `220`。`/api/state` 只下发底图那把，
> 服务端那把**永不出现在前端**。
>
> `source` 报 `tencent_lbs`；额度用尽报 `121`（先看控制台"已分配"是不是 0），
> 来源没授权报 `110` / `112`，没勾 `WebServiceAPI` 报 `113`，Key 填错报 `190` ——
> 每种都翻成人话并给出排查顺序（**不静默兜底**）。
>
> Key **不配也能跑**：`plan_route` / `find_stay` 会返回明确的配置指引，
> `poi_info` 只是少一个 `location` 字段、**正文资料照旧返回** —— 附加功能绝不砸主功能。
> 详见 `docs/如何运行.md` §2.9（建 Key、勾产品、配白名单三步）。

### 3. 怎么跑（**只有一个启动器**）

**双击项目根目录的 `启动网页演示.bat`** —— 起本地服务，端口开始监听后自动打开
`http://127.0.0.1:8001`，**用的是 `.env` 里的真模型**，三栏并排。

| 想做什么 | 怎么做 |
|---|---|
| **网页（真模型，读 `.env`）** | 双击 `启动网页演示.bat`，或 `E:\Python\python.exe -m app.main --port 8001 --open` |
| **网页（换端口 / 开发热重载）** | `E:\Python\python.exe -m app.main --port 8002 --reload` |
| **命令行对话** | `"%PY%" main.py` |
| **一键验收**（M1~M8 + 离线测试） | `"%PY%" run_milestones.py --all` |
| **界面冒烟（真浏览器）** | `E:\Python\python.exe scripts/ui_smoke.py --url http://127.0.0.1:8001` |

> **2026-11-24 起只有一个前端**：旧的单文件演示页（`web/` + `web_server.py`，端口 8000）
> 已整体删除。两套并存时，启动器指的正是旧的那套 —— 双击后看到的页面里
> **没有跨城三段、没有公交逐段几何**，新功能等于白做。现在启动器直接起 `app.main`，
> 端口 8001；`/demo` 也不再指向旧页面。
>
> **为什么只剩一个 bat**：旧版有 6 个（验收 / 命令行 / 网页 / 手机版 ×2 / 通用 `run`），
> 每个都把项目路径**写死成绝对路径**，项目目录一改名就全部打不开。
> 现在这一个按 `%~dp0`（本文件所在目录）定位，并自动挑一个装了依赖的 Python，
> **文件夹改名、挪盘、拷到别的电脑都能用**。其余场景都是上表里的一条命令。
>
> **别开着旧窗口改代码**：服务只在启动那一刻读一次代码，旧窗口不关，页面永远用旧代码应答
> 且**不报错**。启动器会先探 8001：占用时问 `输入 R 重启`。
> 见 `docs/如何运行.md` §1「我改了代码，页面怎么还是旧回答」。

> **`PY` 是什么**：本机直接敲 `python` 命中的是 **没装依赖**的系统解释器
> （`E:\Python\python.exe`，`import requests` 就报错）。所以文档里的命令统一写成
> `"%PY%" ...`。在项目目录开一个 cmd，先跑一次：
>
> ```bat
> set "PY=C:\Users\Hi\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
> ```
>
> 之后本文所有命令都能直接粘贴。`启动网页演示.bat` 内部做的就是这件事，
> 所以双击它不需要你设任何变量。
>
> **[注意] 网页与全量测试要 `fastapi` + `uvicorn`**：本机这两个装在
> `E:\Python\python.exe` 上（`%PY%` 里没有）。所以：
>
> | 跑什么 | 用哪个 |
> |---|---|
> | `app.main`（网页前后端） | `E:\Python\python.exe` |
> | `pytest` 全量测试 | `E:\Python\python.exe` |
> | CLI、离线脚本、验收 | `%PY%` |
>
> 换机器时 `pip install -r requirements-web.txt` 装到哪个解释器，就用哪个跑 `app.main`。

### 3.1 新前端（前后端 + 登录）

```bat
E:\Python\python.exe -m app.main --port 8001
```

- 打开 `http://127.0.0.1:8001/`：首页（推荐 / 模板）、对话工作区（右侧规划·路线·预算·流程·来源）、`/me`（偏好与记忆）。
- **「路线」页是一张地图**：铺满右侧面板，先落在你的当前位置（拒绝定位就退到会话城市的
  中心——服务端地理编码一次；连城市都没有才落到全国视图，不会卡在空白地图上），
  对话里 `plan_route` 算过分段后自动全览整条路线；折线是腾讯返回的**真实道路几何**
  （双层描边、起终点与序号标记），底部抽屉可上下拖三档；只画模型算过的分段。
  **一段交通方式一条线、一个颜色**：步行绿、驾车蓝、公交紫、地铁橙、高铁玫红、航班青；
  公交会拆成"步行接驳 → 每趟车"逐段画（腾讯给了 `polyline` 与站点坐标），沿线站点打点、
  换乘处打环点。**跨城（高铁/航班）走的是 12306 与机场的真实数据**：城际段不画铁路/航路，
  只连一条**直虚线**（高铁玫红、航班青），两端各接一段真实的市内公交 —— 所以地图上是
  "起点城内路线 → 高铁站 → 直虚线 → 到达站 → 终点城内路线"的完整四段，
  车站/机场一定打点标名；卡片写明车次、发到时刻与"最晚几点从起点出发"，
  按当前钟点已经赶不上的那趟会标红。底图用 **TMap GL 的默认样式**：
  `baseMap.features` 保留 `point` 与 `label`（POI 图标和地名都留着，认路全靠它们），
  路线靠**白边描边 + 当前段加粗**压在底图上，始终是视野里最跳的那一层。
  想换配色就在腾讯控制台建一个样式 ID 再填进来（`setMapStyleV2` 那套百度写法已删）。
- 默认 `DEV_AUTO_LOGIN=1`：不登录直接当 demo 用户，方便改代码。
- 想走真登录：`set DEV_AUTO_LOGIN=0` 再启动，访问 `/login` 注册（密码只存 bcrypt 哈希，会话用 HttpOnly Cookie）。
- 数据在 `data/app.db`（SQLite，含 FTS5 中文检索）；老演示页 `/demo` 已随旧前端删除。
- 冒烟脚本：`E:\Python\python.exe scripts/ui_smoke.py --url http://127.0.0.1:8001`，
  会截图到 `data/ui-shots/` 并核对"用户气泡 1 条 / 规划·预算·流程都有内容"。
- **换左上角 logo**：把你的图命名为 `logo.png`（或 `.svg` / `.webp` / `.jpg`）放进
  `webapp/brand/`，刷新页面就生效 —— 不用改 HTML、不用重启服务。没放自己的图时退回
  `webapp/brand/logo-default.svg`；连兜底图也没有，就退回原来那个小圆点。
  `GET /api/brand` 返回当前实际生效的地址（该接口不鉴权，登录页也要显示 logo）。

> **新前端是什么**：`app/`（FastAPI + SSE）把同一批 `Event` 推给浏览器，
> `webapp/` 是零构建的原生前端。三块：**对话**、**规划 / 路线 / 预算 / 流程 / 来源**
> （右侧选项卡）、**执行过程**（模型调什么工具 → 返回什么的实时时间线）。
>
> 第三块是这次新做的：`plan_itinerary` 的骨架画成按天 / 按时段的卡片，
> **被交通时刻撤掉的时段会显式写"排不了"并给出原因**（不是留白）；
> `search_hotels` 画成酒店卡片并挂 **「演示报价」**角标；
> 车次与机票带官方购票跳转按钮和免责声明；分段路线画在腾讯地图（TMap GL）上，
> 跨城段由 12306 与机场数据补齐车站 / 机场与"几点前必须出发"。
>
> **产物不重算**：行程、分段、酒店、预算、配图都由工具结果直接落 `artifacts` 表，
> 刷新、换设备、隔天打开都还在 —— 前端不重新问模型。

> **手机 / 局域网访问**：`E:\Python\python.exe -m app.main --host 0.0.0.0 --port 8001`，
> 手机连同一 Wi-Fi 打开 `http://<电脑局域网 IP>:8001`。浏览器只在 **https / localhost**
> 里给定位权限，所以手机上"定位"不可用，地图会退回会话城市的中心 —— 这是浏览器的硬规定，
> 不是实现漏了。
>
> **网页端没有"假模型演示模式"**：旧的 `web_server.py --demo` 随旧前端一起删了。
> 网页这边没配 Key 也能启动，只是对话会明确报"配置缺失"，其余页面照常可看。
> 终端那边仍保留 `main.py --demo`（脚本化假模型，离线冒烟用），两者不是一回事。

---

## 架构

五层，各自只管一件事。**模型和工具是可替换的零件，Harness 才是主体。**

```
   你（终端）
        |
        v
+-------------------------------------------------------+
|  CLI 层        main.py + cli.py                       |  Step / Tool Call / Tool Result / Final Answer
|                让 ReAct 过程肉眼可见                    |  内建命令：/tools /trace /save /sessions /resume ...
+-------------------------------------------------------+
|  Harness 层    harness.py        <<<  核心            |  Agent Loop / 终止条件 / 死循环检测
|                                                        |  消息维护 / 异常包装 / 上下文裁剪
+-------------------------------------------------------+
|  LLM 客户端    llm_client.py                          |  手写 requests 调 /chat/completions
|                                                        |  重试 · 退避 · 超时
+-------------------------------------------------------+
|  工具层        tools/  (16 个工具，注册表统一管理)      |  函数 + JSON Schema 绑定
|                                                        |  自动生成 API tools 参数
+-------------------------------------------------------+
|  配置与持久化  config.py / events.py / session.py      |  .env -> Config
|                                                        |  事件流 jsonl + 会话 json 落盘
+-------------------------------------------------------+
        |
        v
   DeepSeek API (deepseek-v4-flash)  +  开放网络（免付费 Key）
```

### 核心循环（`harness.py`）

```python
messages = [system] + [user]
for step in 1..max_steps:
    resp = llm.chat(messages, tools=registry.openai_tools())
    messages.append(resp.message)          # 必须回填带 tool_calls 的 assistant
    if not resp.tool_calls:
        return resp.content                # 终止条件①：模型不再要工具
    for call in resp.tool_calls:           # 支持并行多调用，逐个回填
        result = execute_tool(call.name, call.args)
        messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
else:
    return force_final_answer()            # 终止条件②：达到 max_steps
```

### 三条铁律（任何一条写错，接口直接 400）

| # | 铁律 | 为什么 |
|---|---|---|
| 1 | `tool_calls[].arguments` 恒为**原始 JSON 字符串**，不再二次 `json.dumps` | 二次序列化会让模型看到一层转义乱码 |
| 2 | assistant 带工具调用且无文本时，`content` 必须是显式 `None`，且 `tool_calls` 键必须存在 | 省略 `content` 键或写成空串都不合法 |
| 3 | **最终答案的 assistant 必须省略 `tool_calls` 键** | 这正是终止条件①的判定依据；误带上会死循环 |

---

## 7 个 Milestone 对照

| # | Milestone | 验证方式 | 需要 Key |
|---|---|---|---|
| M1 | 跑通一次 API 调用 | `"%PY%" examples/m1_ping.py` | 是 |
| M2 | 定义至少一个 function tool | `"%PY%" examples/m2_tool_schema.py` | 否 |
| M3 | 模型主动产生 tool_call | `"%PY%" examples/m3_force_tool.py` | 否 |
| M4 | Python 执行对应函数 | `"%PY%" examples/m4_execute.py` | 否 |
| M5 | Tool Result 正确回填 messages | `"%PY%" examples/m5_tool_result.py` | 否 |
| M6 | 模型据结果生成最终答案 | `"%PY%" examples/m6_final_answer.py` | 否 |
| M7 | **至少连续两次 Tool Calling** | `"%PY%" examples/m7_multi_tool.py` | 否 |

**一次全跑**：`run_milestones.py --all`（加了 `--web` 会额外跑联网验收 W1~W11；离线验收项为 E1~E3）。

> M1 需要 Key；其余六个由 `tests/test_loop.py` 用**脚本化的假模型**在无 Key、无网络下断言，
> 所以"M3~M7 的逻辑是对的"这件事，在拿到 Key 之前就能证明。

**当前状态**：`pytest tests` → **1450 passed**（46 个测试文件）；`run_milestones.py` → **11 / 0 / 0**
（加 `--web`：**22 / 0 / 0**，这是 2026-10-19 百度时代的实测记录，
2026-11-25 换腾讯单源后**没有重跑 `--web`**，需要连真接口的 W 项请以本机现跑为准）。
其中 W4 渲染抓取、W9 网页界面、W10 PWA 需可选依赖 playwright；
W7/W8 需**腾讯**地图 Key 且当天额度可用（`place` 个人只有 200/日，是最紧的一口井），
配置类（`110` / `112` 来源未授权、`113` 没勾 WebServiceAPI）与额度类（`121`）
一律记为"跳过"而非失败；
W11 是**纯离线**的多源兜底链演练，不需要 Key —— 它**故意把三家都钉上**
（`DRILL_PROVIDERS = ("baidu", "tencent", "amap")`），因为生产链已经是腾讯单源，
照生产配就只有一家可切、"切换"这件事等于没被测到。七段覆盖
"第一家正常 / 切第二家 / 连切到第三家 / 三家都失败 / 公交跳过没能力的那家 / 只配第三家"。

---

## 16 个工具

| 工具 | 用途 | 数据来源 |
|---|---|---|
| `search` | 找信息源（不知道去哪找时） | 博查 → Tavily → 百度 → Bing → ddgs 降级链 |
| `fetch` | 读具体网页正文（已知网址时） | trafilatura → bs4 抽取；正文过短/JS 挑战页**有条件**兜底到 `fetch_js` |
| `fetch_js` | 读 **JS 动态渲染**的页面（`fetch` 读不到时） | 无头 Chromium 渲染（可选依赖） |
| `get_weather` | 天气预报（出行穿衣、避开雨天） | Open-Meteo（免 Key） |
| `convert_currency` | 汇率换算（跨境消费） | Frankfurter / ECB（免 Key） |
| `estimate_budget` | 预算估算（住宿/餐饮/交通/门票明细） | 内置城市单价表 × 档位系数 |
| `poi_info` | 景点门票 / 开放时间 / 优惠政策（+ 坐标 + 配图） | 内部组合 `search` + `fetch`；坐标与配图**尽力而为** |
| **`spot_photos`** | **给一批景点各配一张能显示的图**（回答里配图） | **百度百科摘要图**（免 Key）；没图且有城市时兜一次高德 POI 图片 |
| `plan_itinerary` | 按天排出上午/下午/晚上骨架，**并按真实到站/发车时刻收缩首尾两天** | 本地编排 + `search_train` / `flight_deals` 提供的真实时刻 |
| **`search_train`** | **火车票时刻 / 余票 / 真实票价**（+ 12306 跳转入口） | **12306 官网（免 Key）** |
| **`flight_deals`** | **机票真实特价（航司官网）**（+ 南航预订入口） | **中国南方航空官网（免 Key）** |
| **`plan_route`** | **两地之间的真实距离与耗时**（判断一天排不排得下；含驾车/步行/公交） | **腾讯位置服务（`direction` + `direction/bicycling`，一家给距离、耗时和折线）** |
| **`plan_intercity`** | **跨城门到门**：去哪个高铁站/机场、坐哪一趟、到站怎么进城、**最晚几点出发**、当天赶不赶得上 | **12306 真实车次与时刻** + 机场 POI + 地图公交接驳 |
| **`find_stay`** | **住宿候选：住哪一片 / 离景点近不近**（+ 携程预订入口） | **腾讯地点检索（`place/v1/search`）** |
| **`search_hotels`** | **住宿报价：住哪家、几晚、总价多少**（+ 携程入口） | **真实 POI 身份（腾讯地点检索）+ 本机规则算出的模拟报价** |
| `calculator` | 精确算术 | 本地（不心算） |
| `get_current_time` | 当前时间（推算"明天""下周末"） | 本地 |

> **配图为什么要"下载到本地"**：图片是**浏览器**去加载的，后端走代理也救不了页面上的
> `<img>`；而外链图还带防盗链与签名过期两个坑。所以 `spot_photos` 取到 URL 后
> 立刻下载进 `webapp/assets/spots/`，只把同源的 `/assets/spots/…` 交给前端 ——
> 无 Referer 校验、无时效、断网也能从 Service Worker 缓存里出来。
> 详见 `docs/数据来源策略.md` 第 3.5 节。

> **配图的三条铁律**（2026-11-16 补）：
>
> 1. **工具返回 ≠ 已展示**。只有真正出现在助手回答正文里的图才算"看过"；记录按
>    一轮回复作用域（`agent_harness/photo_shown.py`），每轮从本会话历史正文重建。
>    工具返回过但模型漏贴的图，下一轮还能再给。
> 2. **跨会话也要认得出来**。只知道"这一轮"不够 —— 换个对话又是同一张图，用户
>    一样觉得重复。真出现过的图会落进 `shown_photos` 表（按用户、近 7 天），
>    下一轮连同历史正文一起种入去重集合。
> 3. **重复点名先换角度**。用户说"再来一张 / 换一张"时传 `repeat=true`：先找没
>    发过的角度，确实没有才复用旧图并标 `reused`，模型必须如实说明是同一张。
>
> **判重三层**（`agent_harness/photo_gate.py`，所有出图路径的唯一出口）：
> `origin`（下载前就能跳，省等待）→ `sha1`/文件名（字节完全相同，零误判）→
> `aHash`+`dHash`（8×8 感知哈希，挡"换站重压/缩放/浅水印"；两个同时过阈值才算
> 同图）。阈值用 `python scripts/calibrate_phash.py` 在本地图库上标定 —— 实测
> 40 张图 780 对里，aHash 的最小距离只有 1（不同图！），加上 dHash 才判得开，
> 这正是"不能只用 aHash"的原因。大裁切/加白边拦不住，这是能力边界：**宁漏勿杀**。
>
> 前端：一条回复的图收成**一个图集**（`webapp/gallery.js`）—— 点开全屏、多张时
> 左/右箭头翻页，单张不显示箭头、首/末张各少一个；右侧「图片」选项卡汇总本会话全部
> 配图；模型漏贴 markdown 时，图会从 `artifacts` 并进同一个图集（正文里已有的
> url 不重复补）。落到库里的正文会先规整字面 `<br>`（`app/text.py`），因为
> `messages.content` 会被导出/转发/搜索，不能指望每个消费方都跑一遍前端渲染。


> `search_train` 与 `flight_deals` 都是**信息所有者自己的官方渠道** ——
> 12306 是铁路票务的所有者，航司是机票的所有者。
> OTA（携程/去哪儿）的接口在本机全部被风控拦死（403 / `whaleguard`），
> **连无头浏览器都过不去**（实测渲染 4 秒只回 168 字节）。
> 详见 `docs/数据来源策略.md` 第 3.1 节。

> **`find_stay` 只回答"住哪一片"，不回答"多少钱"。** 地图 POI 里没有房价与房态，
> 所以它的返回里**一个价格字段都没有**（有用例守着这条），并附一句
> "报价以官方预订页为准"。**编一个价格比不给价格糟得多。**

> **`search_hotels` 的返回里一半真一半假**，所以它自己把这件事说清楚：
> 顶层带 `is_mock: true`，外加两个**机器可读数组** ——
> `real_fields`（店名 / 地址 / 坐标 / 区县 / 电话，来自腾讯地点检索）与
> `mock_fields`（星级 / 房型 / 每晚价 / 房量 / 取消政策，本机规则算出）。
> 价格公式是 `城市基准价 x 酒店系数 x 房型系数 x 季节 x 周末`，
> 逐项因子写在 `rate_basis` 里**可以现场手算复现**。
> 为什么不写一句"仅供参考"了事：**散文会被忽略，数组可以被前端打角标、被测试断言。**

> **购票入口（`booking_url`）**：`search_train` / `flight_deals` / `find_stay`
> 的返回里各带一个**官方跳转链接**与 `booking_note`。
> 工具**只给入口**：不下单、不支付、不持有任何购票凭据；
> 界面上必须同时出现"本工具不售卖车票机票"的声明（约束 C-5 / FR-38）。
> 12306 的链接**预填了出发/到达/日期**（参数实测可用）；携程**只预填日期、不预填城市**
> （携程用内部城市编号，我们无法可靠推导 —— 填错一个数字就是把用户送到别的城市）；
> 南航的预订页**不预填**（其查询参数没有公开口径，填错比不填更糟）。

> 所有工具都**只读**，不会产生任何副作用。
> `poi_info` / `plan_itinerary` **不在内部调用模型** —— 工具只给事实与骨架，结论由外层主模型生成，
> 避免递归调用与费用失控。
>
> `fetch_js` 是**唯一带可选依赖**的工具：需 `pip install -r requirements-web.txt`
> 并 `playwright install chromium`。没装时它会返回结构化的"不可用"错误，
> 模型据此改用 `fetch` —— **不装也不影响项目其余部分**（离线用例照常全绿）。

---

## 会话与可观测

每轮对话落盘两个文件到 `sessions/`：

| 文件 | 内容 |
|---|---|
| `{id}.json` | 完整 messages，**格式与 API 请求体完全一致**，可直接粘贴到任意 OpenAI 兼容工具复现 |
| `{id}.events.jsonl` | 每行一个事件（`step_start` / `llm_response` / `tool_result` / `loop_detected` / `max_steps_reached` / `final_answer` / `error`），可直接 `jq` 复盘 |

CLI 里敲 **`/trace`** 就能打印完整 messages（含 `role` / `tool_calls` / `tool_call_id`）与事件序列 —— 这是本项目对"能完整输出 messages 与每次 Tool Call"这条要求的直接兑现。

---

## 目录结构

```
├─ main.py                  # CLI 入口：交互式 REPL + 内建命令 + --resume
├─ app/                     # 网页服务端（FastAPI + SSE + SQLite）
│  ├─ main.py               #   唯一入口：python -m app.main（默认 8001）
│  ├─ api.py                #   认证 / 会话 / 事件流 / 地图 / 静态资源
│  ├─ mapview.py            #   折线几何 + 浏览器 AK + 缓存
│  ├─ intercity.py          #   跨城段缓存与清洗
│  ├─ runs.py / store.py    #   Agent 工作线程、事件落库、产物入库
│  └─ schema.sql            #   conversations / messages / events / artifacts
├─ webapp/                  # 网页前端（零构建，原生 JS）
│  ├─ index.html
│  ├─ app.js / chat.js      #   会话、SSE、登录
│  ├─ tabs.js               #   行程 / 路线 / 预算 / 流程 / 来源
│  ├─ route_map.js          #   腾讯 TMap GL 懒加载 + WGS→GCJ + 画线/全览
│  ├─ md.js / gallery.js    #   Markdown 渲染（先转义）、图集
│  ├─ style.css
│  └─ assets/spots/         #   景点配图（运行时下载，同源 /assets/spots/）
├─ run_milestones.py        # 一键验收（含解释器自愈）
├─ 启动网页演示.bat          # 唯一启动器：按 %~dp0 定位 + 自选解释器（GBK 编码，勿手改）
├─ agent_harness/           # ★ 核心包
│  ├─ models.py             #   数据契约真源（Message / ToolCall / LLMResponse）
│  ├─ config.py             #   读 .env；缺 Key 给可复制指引
│  ├─ registry.py           #   工具注册表：@tool 装饰器 + schema 生成 + 参数校验
│  ├─ llm_client.py         #   手写 HTTP + 重试退避
│  ├─ harness.py            #   ★ Agent Loop（主体）
│  ├─ events.py             #   事件流 + EventBus + TraceLogger
│  ├─ session.py            #   会话落盘与恢复
│  ├─ cli.py                #   终端渲染层（rich 优先，可降级纯文本）
│  ├─ prompts.py            #   旅游助手 system prompt
│  ├─ fake_llm.py           #   脚本化 LLM 替身（离线测试与演示共用）
│  └─ tools/                #   16 个工具（web_search / web_fetch / fetch_js / travel /
│                           #              train / flight / map / stay / hotel / builtin）
├─ examples/                # m1~m7 + 冒烟/端到端脚本（web / travel / session / cli /
│                           #                        fetch_js / train / flight / itinerary / map / real）
├─ tests/                   # 30 个测试文件；无 Key、无网络也能全绿
└─ docs/                    # 需求基线 / 架构方案 / 数据契约 / 里程碑对照 /
                            # 术语表 / 数据来源策略 / Agent功能说明 / 如何运行 /
                            # 5分钟汇报讲稿 / 结题汇报讲稿 / 汇报讲解稿 / 演示脚本 / 验收结果快照
```

---

## 已知限制（如实记录）

| 限制 | 表现 | 应对 |
|---|---|---|
| 部分站点禁止程序化抓取 | 知乎、百度百科、小红书等返回 403 或验证页 | `fetch` 如实返回 `BlockedByAntiBot`；`search` 把这类域名排到候选**后面**（只排序、不过滤）。**不绕过反爬** —— 既违反站点条款，也极其脆弱 |
| JS 渲染页面读不到正文 | 地图、部分旅游平台列表页返回空 | ① `fetch_js` 用真实浏览器渲染后再读（需可选依赖 playwright，见上文）；② 未装时 `fetch` 降级到 bs4 兜底，仍为空则**如实报错**，让模型换个来源 |
| 预算为**规则估算**，不是实时报价 | 数字是量级参考 | 工具输出明确标注这一点；精确报价需接付费接口，超出课程范围 |
| 天气/汇率为免 Key 公共数据 | 汇率为 ECB 日频（周末取上周五值） | 返回里带 `rate_date`，提示模型在回答里说明数据日期 |
| 地图接口按 Key 限流 | 腾讯位置服务 `status=121`（**该 Key 当日调用量已达上限**）/ `110`（来源未被授权，多半是域名或 IP 白名单）/ `112`（IP 未被授权）/ `113`（**没勾 WebServiceAPI**）/ `190`（Key 无效）/ `301`（**同一请求里带了两个 key**）—— **HTTP 仍返回 200**，必须看 body 的 `status` | 工具把它翻成人话 + **分岔的排查顺序**（`113` 去控制台"启用产品"里勾 WebServiceAPI；`121` **先看「配额管理 → 账户额度」里该接口"已分配"是不是 0**，那是新 Key 最常见的情况，点"配额分配"就好；`110`/`112` 检查白名单类型与值）；**绝不把失败当成功**；额度类错误码会**熔断当天**、不再空转重试；`poi_info` 取不到坐标只少一个字段，正文照旧返回；`examples/map_smoke.py` 遇到环境类错误码记"跳过"而非失败 |
| **腾讯 `place` 200 次/日是最紧的一口井** | 个人开发者 `place/v1/search` 只有 **200 次/日**（百度 100、高德 100）；而 `geocoder` 与 `direction` 各有 **6000/日** | 真正省 POI 的是**少打 POI**：坐标优先走地理编码（6000 池）、前端**先用工具已有坐标**（`find_stay` / `search_hotels` / `poi_info` 都带）、失败也缓存。一次请求最多解析 12 个地名，刷新页面不重打 |
| **个人账号买不了腾讯配额** | 免费额度撞线后**没有"充值"这条路** —— 配额提升要营业执照。这是选单源腾讯换来的代价（当初选百度正是因为它能 30 元/万次买） | ①次日 0 点自动重置；②填 `TENCENT_MAP_KEY_2` … `_9`，**自动轮换**（2026-11-25 起）：撞 `121` 当场换下一把并把请求补上，熔断按「第几把 + 接口」记。但**不保证 N 倍额度** —— 实测两把新 Key 十几分钟内三项全 `121`（见 `docs/数据来源策略.md`）；③回滚把百度加回 `PROVIDERS` |
| **底图 Key 与服务端 Key 可以同一把，也可以分开** | 腾讯是一个 Key 下**按产品分别配白名单**：`WebServiceAPI` 用「授权 IP」、`JavaScript API GL` 用「授权 Referer」，所以同一把 Key 两边都能用（2026-11-25 实测：同一把 Key 底图 18 个请求全 200） | 想分开就填 `TENCENT_MAP_JS_KEY`，留空则回落 `TENCENT_MAP_KEY`。`/api/state` **只下发底图那把**，服务端那把永不出后端。只配服务端时：数据（POI / 路线 / 编码）全都有，只是地图区显示"未启用" |
| **公交已经能画线了** | `plan_route(mode="transit")` 的 `segments`（`walk` / `ride` 交替，`ride` 带线路名、上/下车站、站数）只报文字；真正的**逐段几何**走 `GET /api/transit_path`，腾讯 `direction/v1/transit` 给每段 `polyline` 与站点坐标 | 前端把每段拆开画：步行绿、公交紫、地铁橙，沿线站点打点、换乘处打环点。缺几何时**退回一条单色直线**（不假装有细节）。换乘链**只报接口给了的**：不补方向、首末班、票价 |
| 携程城市编号无法可靠推导 | 酒店跳转链接**只预填日期、不预填城市** | 不猜编号（填错就是送到别的城市）；`booking_note` 里明说"城市请在页面上选" |
| **酒店报价没有可自助接入的真实源** | 国内 B2B 聚合 API（携程 / 同程 / 美团 / 飞猪开放平台）**全部要商务签约，没有自助沙箱**；抓取又违反"不强抓"的纪律 | 自建 **Mock 酒店 API**（确定性规则生成，返回必带 `is_mock` 与 `price_note`），**只做跳转、不做站内支付**（约束 C-7）；方案见 `docs/数据来源策略.md` §3.4（阶段 6D 落地） |
| **手机走局域网时没有离线能力** | `http://192.168.x.x` **不是安全上下文**，浏览器不给注册 service worker → 页面正常但没有离线缓存，Android 也不弹"安装应用" | 不绕它、也不假装能用：前端在非安全上下文时**明说**「未启用离线（http 局域网）」，文档给出"什么场景能做什么"的表。要真离线只有 https 一条路（见 `docs/如何运行.md` §2.8） |
| **底图 Key 会下发到前端** | TMap GL 的 Key 本来就是前端 Key，不注入就画不出地图；页面上任何脚本都能读到它 | 服务**只绑 `127.0.0.1`**，不对外。按 6C.12 开放到局域网（手机访问）时，必须去控制台给**这把** Key 的 `JavaScript API GL` 产品配 **「授权 Referer」白名单**（本地填 `*`，端口会变）；服务端产品走自己的「授权 IP」，**两者互不替代**。商用则改为后端代理签名。Key 由用户自己在 `.env` 里配，代码里不含任何可用 Key（`/api/state` 只下发底图 Key，服务端 Key 永不出后端） |
| 地图打点要额外消耗配额 | 行程里的地名要靠地理编码解析坐标，而**地点检索**（带商户名/评分的那种）个人只有 200 次/日 | 一次请求最多解析 12 个地名；前端**先用工具结果里已有的坐标**（`find_stay` / `search_hotels` / `poi_info` 都带），只对剩下的查；进程内缓存**失败也缓存**，刷新页面不会重打。解析不到就少一个点，地图照常显示其余点位。详见 `docs/如何运行.md` §2.9 |
| `deepseek-chat` 已退役 | 沿用旧模型名会直接报错 | 默认 `deepseek-v4-flash`，可配 |

---

## 数据来源与署名

- 天气数据来自 **[Open-Meteo](https://open-meteo.com/)**，按 **CC BY 4.0** 许可使用，工具返回值内已附带署名。
- 汇率数据来自 **[Frankfurter](https://www.frankfurter.app/)**（欧洲央行 ECB 参考汇率）。
- 以上服务均**免费、无需付费 Key**。

---

## 明确不做（Out of Scope）

- **Web 前端 / GUI 属于核心范围外**（PPT 已声明「UI 不在当前实现范围内」）。
  本项目在此之外**额外交付**了一个网页前端（见上文）—— 它是**并列入口，不是替换**：
  删掉 `webapp/` + `app/`，CLI 与全部离线验收照常全绿。
- 评测体系与基准打分（PPT 已声明）
- **真实下单、支付、退款**（约束 C-5）：三个含 `booking_url` 的工具**只给官方入口**，
  界面上必须写明"本工具不售卖车票机票"
- 用户认证 / 多租户 / 权限
- 引入第三方 Agent 框架（LangChain / LangGraph 等）—— 那等于把要考的核心包掉了
- 向量检索 / RAG 分块

---

## 文档导航

| 想了解 | 看这份 |
|---|---|
| **现在做到哪了、还剩什么** | **[`docs/项目计划表.md`](docs/项目计划表.md)** |
| 需求从哪来、验收标准是什么 | [`docs/需求基线.md`](docs/需求基线.md) |
| 架构怎么分、为什么这么分 | [`docs/架构方案.md`](docs/架构方案.md) |
| 数据结构的精确约定 | [`docs/数据契约.md`](docs/数据契约.md) |
| 每个 Milestone 的验证结果与踩坑 | [`docs/里程碑对照.md`](docs/里程碑对照.md) |
| 文档里的术语是什么意思 | [`docs/术语表.md`](docs/术语表.md) |
| 跑不起来怎么办 | [`docs/如何运行.md`](docs/如何运行.md) |
| 现场演示怎么讲 | [`docs/演示脚本.md`](docs/演示脚本.md) |
