"""
AStock4A 桌面版单文件入口（PyInstaller onefile）。

职责：
  1. frozen 环境下把「数据目录 / .env」重定向到 exe 所在目录（便携版，放哪数据跟到哪）；
  2. 识别 ``exe -m jobs.xxx`` 调用 —— EOD/定时任务的子进程全部走 ``sys.executable -m``，
     打包后 sys.executable 是 exe 本身，必须在这里用 runpy 转发回原模块，否则每日任务全废；
  3. 首次运行铺种子数据 + 联网跑一次完整 EOD 管道（生成管道数据），之后直接启动 Web 服务；
  4. 用 importlib 从打包内的 backend 源码加载 main，保证各模块 __file__ 链正确、
     FRONTEND 指向包内 frontend。

源码模式（未冻结）可直接 ``python packaging/desktop_main.py [-m ...] [--init-data]`` 做自测，
数据写到仓库根 .desktop-data/，不碰真实数据。
"""
from __future__ import annotations

import multiprocessing

multiprocessing.freeze_support()

import importlib
import os
import runpy
import shutil
import sys
import threading
import webbrowser

# Windows 中文控制台默认 GBK，业务日志含 ⓪/⓪/① 等符号会 UnicodeEncodeError 中断管道。
# 强制 UTF-8 输出，并让子进程继承（EOD 的 print 大量使用这类符号）。
os.environ.setdefault("PYTHONIOENCODING", "utf-8")
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

FROZEN = getattr(sys, "frozen", False)
_HERE = os.path.dirname(os.path.abspath(__file__))

if FROZEN:
    BUNDLE = getattr(sys, "_MEIPASS", _HERE)
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    BUNDLE = os.path.dirname(_HERE)          # 仓库根
    APP_DIR = os.environ.get("ASTOCK_DESKTOP_HOME") or os.path.join(BUNDLE, ".desktop-data")

BACKEND = os.path.join(BUNDLE, "backend")
# 前端落地到 exe 旁的 frontend/（PYZ 模块 __file__ 不指向真实目录，需显式目录）
FRONTEND = os.path.join(APP_DIR, "frontend")
SEED = os.path.join(BUNDLE, "seed") if FROZEN else os.path.join(_HERE, "seed")
DATA_DIR = os.path.join(APP_DIR, "data")
ENV_FILE = os.path.join(APP_DIR, ".env")
INIT_MARK = os.path.join(DATA_DIR, ".desktop_initialized")


def log(msg: str) -> None:
    print(f"[AStock4A] {msg}", flush=True)


def bootstrap() -> None:
    """所有子进程继承同一套路径；必须在 import 任何 backend 模块前设置。"""
    os.makedirs(APP_DIR, exist_ok=True)
    os.makedirs(DATA_DIR, exist_ok=True)
    os.environ["ASTOCK_ENV_FILE"] = ENV_FILE
    os.environ["ASTOCK_DATA_DIR"] = DATA_DIR
    os.environ["ASTOCK_DESKTOP"] = "1"
    os.environ["ASTOCK_FRONTEND_DIR"] = FRONTEND
    # db/schema.sql 落地到 exe 旁（import db 时会立即读 SCHEMA_PATH）
    runtime_dir = os.path.join(DATA_DIR, ".runtime")
    os.makedirs(runtime_dir, exist_ok=True)
    schema_path = os.path.join(runtime_dir, "schema.sql")
    try:
        import seed_payload
        schema_b64 = getattr(seed_payload, "SCHEMA_SQL", "")
    except Exception:
        schema_b64 = ""
    import base64 as _b64mod
    if schema_b64 and not os.path.exists(schema_path):
        with open(schema_path, "wb") as f:
            f.write(_b64mod.b64decode(schema_b64))
    if os.path.exists(schema_path):
        os.environ["ASTOCK_SCHEMA_PATH"] = schema_path
    # 源码模式下 seed_payload/desktop_main 在 packaging/；frozen 下 seed_payload 在 PYZ
    if not FROZEN and _HERE not in sys.path:
        sys.path.insert(0, _HERE)


import base64


def _seed_payload() -> dict[str, str]:
    """优先从内嵌模块读种子（base64），避免读 onefile 解压目录里的文件。

    源码模式回退到 packaging/seed_payload.py 或 seed 目录。
    """
    try:
        import seed_payload                      # 打进 PYZ 的模块，读取无文件权限问题
        return seed_payload.PAYLOAD
    except Exception:
        pass
    # 回退：本地 seed 目录（源码模式自测用）
    payload: dict[str, str] = {}
    if os.path.isdir(SEED):
        for root, _dirs, files in os.walk(SEED):
            for fn in files:
                p = os.path.join(root, fn)
                rel = os.path.relpath(p, SEED).replace("\\", "/")
                with open(p, "rb") as f:
                    payload[rel] = base64.b64encode(f.read()).decode("ascii")
    return payload


def seed_files(quiet: bool = False) -> None:
    """把干净种子铺到 exe 旁（只在缺失时写，绝不覆盖用户数据）。"""
    payload = _seed_payload()
    if not payload:
        if not quiet:
            log("警告：种子载荷为空，跳过种子铺入")
        return
    for rel, b64 in payload.items():
        # 目标路径：相对 seed 的结构映射到 APP_DIR（desktop.env→APP_DIR/.env，其余→data/…）
        if rel == "desktop.env":
            dst = ENV_FILE
        else:
            dst = os.path.join(DATA_DIR, rel)
        if os.path.exists(dst):
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "wb") as df:
            df.write(base64.b64decode(b64))
    if not quiet:
        log(f"种子已铺入 {len(payload)} 个文件 → {APP_DIR}")

    # 前端静态资源落地到 exe 旁 frontend/（每次都覆盖，保证升级后页面最新）
    try:
        import seed_payload
        fe = getattr(seed_payload, "FRONTEND", {})
    except Exception:
        fe = {}
    if fe:
        os.makedirs(FRONTEND, exist_ok=True)
        for name, b64 in fe.items():
            with open(os.path.join(FRONTEND, name), "wb") as df:
                df.write(base64.b64decode(b64))


def forward_module(module: str, rest: list[str]) -> None:
    """模拟 ``python -m module *rest``：EOD/调度子进程在打包后靠这里复活。"""
    sys.argv = [module, *rest]
    runpy.run_module(module, run_name="__main__", alter_sys=True)


def init_data() -> bool:
    """首次运行联网跑一次完整 EOD；失败也返回，让服务照常起来（可菜单重跑）。"""
    if os.path.exists(INIT_MARK):
        log("数据已初始化，跳过首次生成")
        return True
    log("=" * 60)
    log("首次运行：正在联网生成管道数据（完整 EOD，约 10-20 分钟）…")
    log("期间请勿关闭窗口；生成完成后会自动打开浏览器。")
    log("=" * 60)
    ok = False
    try:
        sys.argv = ["jobs.eod"]
        runpy.run_module("jobs.eod", run_name="__main__", alter_sys=True)
        ok = True                      # runpy 正常返回即视为成功
    except SystemExit as e:
        code = e.code
        ok = code in (0, 1, None)      # 1=抓取失败但快照可用，仍可展示
        log(f"EOD 退出码：{code}")
    except Exception as e:             # noqa: BLE001
        log(f"首次数据生成失败：{type(e).__name__}: {e}")
    if ok:
        with open(INIT_MARK, "w", encoding="ascii") as f:
            f.write("ok")
        log("管道数据已生成完毕 ✓")
    else:
        log("管道数据未完全生成；服务仍会启动，可在页面/命令行重跑 EOD。")
    return ok


def serve() -> None:
    import env_loader
    env_loader.load_env(ENV_FILE)      # 桌面 .env 载入；真实环境变量（路径类）优先
    import uvicorn

    main_mod = importlib.import_module("main")   # 从 BACKEND 源码加载，__file__ 链正确
    host = (os.environ.get("HOST") or "127.0.0.1").strip()
    port = int((os.environ.get("PORT") or "8000").strip())
    url = f"http://{host if host != '0.0.0.0' else '127.0.0.1'}:{port}/"
    log(f"服务启动：{url}")
    threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    uvicorn.run(main_mod.app, host=host, port=port, log_level="info")


def main() -> None:
    bootstrap()
    argv = sys.argv[1:]

    # 子进程调用：exe -m jobs.eod / jobs.tracking_review / tools.xxx ...
    if argv and argv[0] == "-m" and len(argv) >= 2:
        seed_files(quiet=True)         # 子进程幂等补齐种子，静默避免日志噪音
        forward_module(argv[1], argv[2:])
        return

    seed_files()
    if "--diag" in argv:
        # 诊断：验证 backend 源码模块能否从打包环境加载（不启动服务）
        import data_paths as dp
        log(f"diag data_dir={dp.DATA_DIR}")
        m = importlib.import_module("main")
        log(f"diag main loaded, FRONTEND={getattr(m, 'FRONTEND', '?')}")
        log("diag OK")
        return
    if "--init-only" in argv:
        init_data()
        return
    if "--no-init" not in argv:
        init_data()
    serve()


if __name__ == "__main__":
    main()
