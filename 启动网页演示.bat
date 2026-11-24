@echo off
rem ============================================================
rem 旅游 AI 助手 —— 网页演示（本项目唯一启动入口）
rem
rem 1. 按「本文件所在目录」定位，文件夹改名/搬家都不会失效
rem    （旧版写死绝对路径，项目目录一改就全部打不开）
rem 2. 自动找一个装了依赖的 Python：先受管解释器，再系统 PATH 里的
rem 3. 服务就绪后自己打开浏览器（--open 由 app.main 在监听之后触发）
rem
rem 2026-11-24：入口从旧演示页 web_server.py 换成 app.main。
rem 旧前端（web/）与旧服务端已删除，指回去只会报找不到文件。
rem ============================================================
setlocal
title 旅游 AI 助手 - 网页演示
chcp 65001 >nul

cd /d "%~dp0"

if not exist "app\main.py" (
  echo [错误] 本文件旁边没有 app\main.py。
  echo        请把它放在项目根目录（和 app 文件夹同一层）再双击。
  echo.
  pause
  exit /b 1
)

set "PY=C:\Users\Hi\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
if not exist "%PY%" (
  set "PY="
  for /f "delims=" %%I in ('where python 2^>nul') do if not defined PY set "PY=%%I"
)

if not defined PY (
  echo [错误] 没找到 Python。请装 Python 3.10+ 并在安装时勾选 Add to PATH。
  echo.
  pause
  exit /b 1
)

rem 依赖自检：缺一个服务都起不来（app 侧还要 fastapi + uvicorn）。
rem 不做自动 pip install —— 静默改环境比报错更难查。
"%PY%" -c "import requests, dotenv, rich, fastapi, uvicorn" 1>nul 2>nul
if errorlevel 1 (
  echo [缺少依赖] 先把下面这条命令跑一遍，再双击本文件：
  echo.
  echo   "%PY%" -m pip install -r requirements.txt
  echo.
  pause
  exit /b 1
)

rem ------------------------------------------------------------
rem 端口已经有人在听：多半是上一次双击的窗口还开着。
rem **旧进程用的是旧代码**，请求会落到它身上 —— 表现就是"我明明改了却没生效"。
rem （2026-11-02 真踩过：两个实例都能绑同一个端口，回答一直出自旧的那个。）
rem ------------------------------------------------------------
"%PY%" -c "import socket,sys;s=socket.socket();s.settimeout(0.6);sys.exit(0 if s.connect_ex(('127.0.0.1',8001))==0 else 1)" 1>nul 2>nul
if errorlevel 1 goto run
echo [提示] 8001 上已经有一个演示服务在跑（大概是上次没关的窗口）。
echo        它用的是**启动时那份代码**，刚改过的改动在它身上看不到。
echo        重启会丢掉那个页面里的对话记录，所以让你自己定。
echo.
set "ANS="
set /p "ANS=  输入 R 重启（关掉旧实例），直接回车=只打开现有页面： "
if /i not "%ANS%"=="R" goto openonly
echo 正在关闭旧实例……
for /f "tokens=5" %%P in ('netstat -ano ^| findstr ":8001" ^| findstr "LISTENING"') do taskkill /f /pid %%P >nul 2>&1
rem taskkill 是异步的：进程退了，socket 还要一会儿才释放。这里轮询到端口真空出来
rem 为止（最多约 10 秒），而不是拍一个固定 sleep —— 快机器上少等，慢机器上不误报。
set "WAIT=0"
:waitport
"%PY%" -c "import socket,sys;s=socket.socket();s.settimeout(0.4);sys.exit(0 if s.connect_ex(('127.0.0.1',8001))==0 else 1)" 1>nul 2>nul
if errorlevel 1 goto run
set /a WAIT+=1
if %WAIT% GEQ 20 goto stillbusy
ping -n 2 127.0.0.1 >nul
goto waitport

:stillbusy
echo [提示] 端口 10 秒内没释放，直接启动；如果下面报"端口被占用"，手动关掉那个窗口再来。
echo.

:run
echo 解释器 : %PY%
echo 地址   : http://127.0.0.1:8001  （服务就绪后自动打开浏览器）
echo 模型   : 读 .env 里的真模型；关闭本窗口即停止服务
echo.

rem --open 由 app.main 在**端口监听之后**才开浏览器。
rem 不要在这里 start 浏览器 —— 会先弹一个"无法连接"。
"%PY%" -m app.main --port 8001 --open
set "RC=%ERRORLEVEL%"

echo.
if not "%RC%"=="0" (
  echo 服务退出，代码 %RC%。两个常见原因：
  echo   1. 8001 端口被占用 —— 换端口：  "%PY%" -m app.main --port 8002 --open
  echo   2. .env 里 DEEPSEEK_API_KEY 没填 —— 服务能起，但对话会报配置缺失
  echo.
)
echo 按任意键关闭本窗口。
pause >nul
exit /b 0

:openonly
start "" "http://127.0.0.1:8001"
echo 已打开现有服务。**它用的是它启动时的代码**；要跑最新代码请重新双击并在提示里选 R。
echo.
echo 按任意键关闭本窗口。
pause >nul
exit /b 0
