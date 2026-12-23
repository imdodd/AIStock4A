"""首次安装初始化向导：检测数据是否就绪，支持页面一键跑完整 EOD。

路由只有 POST：影子差分按 GET 路由集合比对，不新增 GET 路由。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from datetime import datetime

from fastapi import APIRouter

from data_paths import DATA_DIR

router = APIRouter(prefix="/api/init", tags=["init"])
HERE = os.path.dirname(os.path.abspath(__file__))
INIT_MARK = os.path.join(DATA_DIR, ".eod_initialized")
LOG_DIR = os.path.join(DATA_DIR, "logs")
LOG_FILE = os.path.join(LOG_DIR, "init-eod.log")

_state = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "returncode": None,
    "last_error": None,
    "pid": None,
}
_lock = threading.Lock()


def mark_initialized() -> None:
    os.makedirs(os.path.dirname(INIT_MARK), exist_ok=True)
    with open(INIT_MARK, "w", encoding="ascii") as f:
        f.write(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))


def is_initialized() -> bool:
    """标记文件优先；老用户没有标记但已有完整数据也算已初始化，避免强制重跑。"""
    if os.path.exists(INIT_MARK):
        return True
    kp = os.path.join(DATA_DIR, "raw", "klines.json")
    fp = os.path.join(DATA_DIR, "snapshot", "focus_pool.json")
    try:
        if os.path.exists(kp) and os.path.getsize(kp) > 1000 and os.path.exists(fp):
            klines = json.load(open(kp, encoding="utf-8"))
            pool = json.load(open(fp, encoding="utf-8"))
            items = pool.get("items") if isinstance(pool, dict) else None
            if len(klines) >= 20 and items:
                return True
    except Exception:                                     # noqa: BLE001
        pass
    return False


def log_tail(limit: int = 8) -> list[str]:
    try:
        with open(LOG_FILE, encoding="utf-8", errors="replace") as f:
            lines = [x.rstrip("\r\n") for x in f if x.strip()]
        return lines[-limit:]
    except Exception:                                     # noqa: BLE001
        return []


def status() -> dict:
    with _lock:
        st = dict(_state)
    return {
        "initialized": is_initialized(),
        "running": st["running"],
        "started_at": st["started_at"],
        "finished_at": st["finished_at"],
        "returncode": st["returncode"],
        "last_error": st["last_error"],
        "log_tail": log_tail(),
    }


def _run_eod() -> None:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    cwd = HERE if os.path.isdir(os.path.join(HERE, "jobs")) else None
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(f"\n===== 页面触发 EOD {datetime.now():%Y-%m-%d %H:%M:%S} =====\n")
            fh.flush()
            proc = subprocess.Popen(
                [sys.executable, "-m", "jobs.eod"],
                cwd=cwd, stdout=fh, stderr=subprocess.STDOUT, env=env,
            )
            with _lock:
                _state["pid"] = proc.pid
            rc = proc.wait()
        with _lock:
            _state["returncode"] = rc
            _state["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            if rc in (0, 1):                              # 1=抓取失败但快照可用
                mark_initialized()
                _state["last_error"] = None
            else:
                _state["last_error"] = f"EOD 退出码 {rc}，详见 {LOG_FILE}"
    except Exception as e:                                # noqa: BLE001
        with _lock:
            _state["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            _state["returncode"] = -1
            _state["last_error"] = f"{type(e).__name__}: {e}"
    finally:
        with _lock:
            _state["running"] = False


def start() -> dict:
    with _lock:
        busy = _state["running"]
        if not busy:
            _state.update({
                "running": True,
                "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "finished_at": None,
                "returncode": None,
                "last_error": None,
                "pid": None,
            })
    if busy:
        return {"started": False, "reason": "running", **status()}
    threading.Thread(target=_run_eod, daemon=True, name="init-eod").start()
    return {"started": True, **status()}


@router.post("/status")
def init_status() -> dict:
    return {"code": 0, "data": status()}


@router.post("/eod")
def init_eod() -> dict:
    return {"code": 0, "data": start()}
