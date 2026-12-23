"""Google Analytics 脚本配置：默认关闭，仅超管可修改，落盘 DATA_DIR/analytics.json。

只提供 POST 端点（不新增 GET），保持影子差分的 GET 路由集合不变。
"""
from __future__ import annotations

import json
import os
import re
from fastapi import APIRouter, Body, HTTPException, Request

from data_paths import DATA_DIR

router = APIRouter(prefix="/api/analytics", tags=["analytics"])
CONFIG_FILE = os.path.join(DATA_DIR, "analytics.json")
DEFAULT = {"enabled": False, "measurement_id": "", "exclude_admin": True}
_GA4_RE = re.compile(r"^G-[A-Z0-9]{6,}$")
_UA_RE = re.compile(r"^UA-\d{1,10}-\d{1,4}$")


def valid_id(value: str) -> bool:
    s = str(value or "").strip()
    return bool(_GA4_RE.match(s) or _UA_RE.match(s))


def load() -> dict:
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            return {
                "enabled": bool(d.get("enabled", False)),
                "measurement_id": str(d.get("measurement_id") or "").strip(),
                "exclude_admin": bool(d.get("exclude_admin", True)),
            }
    except Exception:                                     # noqa: BLE001
        pass
    return dict(DEFAULT)


def _is_admin(request: Request) -> bool:
    user = getattr(request.state, "user", None)
    return bool(user and user.get("role") == "admin")


def view_config(request: Request) -> dict:
    cfg = load()
    mid = cfg["measurement_id"]
    cfg["valid_id"] = valid_id(mid)
    # 是否实际注入脚本：开启 + ID 合法 + 未命中管理员排除
    cfg["track"] = bool(cfg["enabled"] and cfg["valid_id"]
                        and not (cfg["exclude_admin"] and _is_admin(request)))
    return cfg


def save(payload: dict) -> dict:
    enabled = bool(payload.get("enabled", False))
    mid = str(payload.get("measurement_id") or "").strip()
    exclude_admin = bool(payload.get("exclude_admin", True))
    if enabled and not valid_id(mid):
        raise HTTPException(400, "跟踪代码格式不正确，应为 G-XXXXXXXXXX（GA4）或 UA-XXXXXXXX-X")
    if mid and not valid_id(mid):
        raise HTTPException(400, "跟踪代码格式不正确，留空或填写 G-XXXXXXXXXX / UA-XXXXXXXX-X")
    cfg = {"enabled": enabled, "measurement_id": mid, "exclude_admin": exclude_admin}
    os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_FILE)
    return dict(cfg, valid_id=valid_id(mid))


@router.post("/config")
def get_config(request: Request) -> dict:
    return {"code": 0, "data": view_config(request)}


@router.post("/save")
def save_config(payload: dict = Body(...), request: Request = None) -> dict:
    if not _is_admin(request):
        raise HTTPException(403, "仅超级管理员可修改访问统计配置")
    return {"code": 0, "data": save(payload)}
