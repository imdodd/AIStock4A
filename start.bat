@echo off
setlocal
chcp 65001 >nul
title A股阶段跟踪研究平台

REM ============================================================
REM  一键启动：首次运行自动创建虚拟环境并安装依赖
REM  用法：双击运行，浏览器会自动打开 http://127.0.0.1:8000/
REM  停止：关闭本窗口（或按 Ctrl+C）
REM ============================================================

cd /d "%~dp0"

REM ---- 1. 检查 Python ----
where python >nul 2>nul
if errorlevel 1 (
  echo [错误] 未检测到 Python。请先安装 Python 3.10 或更高版本：
  echo        https://www.python.org/downloads/
  echo        安装时务必勾选 "Add python.exe to PATH"
  echo.
  pause
  exit /b 1
)
for /f "tokens=2" %%i in ('python --version 2^>^&1') do set PYVER=%%i
echo [1/5] Python %PYVER% OK

REM ---- 2. 虚拟环境 ----
if not exist .venv\Scripts\python.exe (
  echo [2/5] 首次运行：创建虚拟环境（约 10 秒）...
  python -m venv .venv
  if errorlevel 1 (
    echo [错误] 创建虚拟环境失败 & pause & exit /b 1
  )
) else (
  echo [2/5] 虚拟环境已存在，跳过
)
set "VPY=%CD%\.venv\Scripts\python.exe"

REM ---- 3. 依赖 ----
if not exist .venv\.deps_installed (
  echo [3/5] 安装依赖（首次约 1-2 分钟，请保持网络畅通）...
  "%VPY%" -m pip install --quiet --upgrade pip
  "%VPY%" -m pip install --quiet -r requirements.txt -r requirements-scheduler.txt
  if errorlevel 1 (
    echo [错误] 依赖安装失败，请检查网络后重试 & pause & exit /b 1
  )
  type nul > .venv\.deps_installed
) else (
  echo [3/5] 依赖已安装，跳过
)

REM ---- 4. 配置文件与样例数据 ----
if not exist .env (
  copy /y .env.example .env >nul
  echo [4/5] 已从 .env.example 生成 .env（默认配置即可运行；想配 AI/检索 Key 请看 README「配置说明」）
) else (
  echo [4/5] .env 已存在，跳过
)
if not exist backend\data\portfolio\holdings.json (
  if not exist backend\data\portfolio mkdir backend\data\portfolio
  copy /y examples\holdings.example.json backend\data\portfolio\holdings.json >nul
  copy /y examples\watchlist.example.json backend\data\portfolio\watchlist.json >nul
  echo        已铺入样例持仓（贵州茅台/中国平安/五粮液，可在界面里删除后填自己的）
)

REM ---- 5. 首次数据初始化（仅首次；失败不阻断服务，页面顶部可一键重试） ----
if not exist backend\data\.eod_initialized (
  if not exist backend\data\snapshot\focus_pool.json (
    echo [5/5] 首次运行：正在生成管道数据（完整 EOD，约 10-20 分钟）...
    echo       期间请勿关闭窗口；完成后会自动打开浏览器。
    pushd backend
    "%VPY%" -m jobs.eod
    popd
    if exist backend\data\snapshot\focus_pool.json (
      if not exist backend\data mkdir backend\data
      type nul > backend\data\.eod_initialized
      echo [5/5] 管道数据已生成完毕
    ) else (
      echo [警告] 管道未生成完整数据，服务仍会启动；页面顶部可点「立即生成数据」重试。
    )
  ) else (
    echo [5/5] 已有历史数据，跳过首次初始化
  )
) else (
  echo [5/5] 已完成初始化，跳过
)

echo.
echo ============================================================
echo   服务启动中... 地址: http://127.0.0.1:8000/
echo.
echo   首次初始化失败时，页面顶部会出现「立即生成数据」按钮
echo   想每天自动更新：在 .env 设 SCHEDULER_ENABLED=1 与 SCHEDULER_DRY_RUN=0
echo   关闭本窗口即停止服务
echo ============================================================
echo.

start "" http://127.0.0.1:8000/
"%VPY%" -m uvicorn main:app --host 127.0.0.1 --port 8000 --app-dir backend
pause
