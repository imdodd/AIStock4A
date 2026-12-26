"""Google Analytics 脚本配置：默认关闭，仅超管可修改，落盘 DATA_DIR/analytics.json。

只提供 POST 端点（不新增 GET），保持影子差分的 GET 路由集合不变。
"""
from __future__ import annotations

import json
import os
import re
from fastapi import APIRouter, Body, HTTPException, Request

from admin_guard import is_admin, require_admin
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


def view_config(request: Request) -> dict:
    cfg = load()
    mid = cfg["measurement_id"]
    cfg["valid_id"] = valid_id(mid)
    # 是否实际注入脚本：开启 + ID 合法 + 未命中管理员排除
    cfg["track"] = bool(cfg["enabled"] and cfg["valid_id"]
                        and not (cfg["exclude_admin"] and is_admin(request)))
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
    """页面注入用的最小配置；普通用户只拿得到实际要注入的跟踪 ID。"""
    cfg = view_config(request)
    if is_admin(request):
        return {"code": 0, "data": cfg}
    return {"code": 0, "data": {
        "enabled": cfg["track"], "track": cfg["track"],
        "valid_id": cfg["track"],
        "measurement_id": cfg["measurement_id"] if cfg["track"] else "",
    }}


@router.post("/manage")
def manage_config(request: Request) -> dict:
    """管理页读取完整配置，仅超级管理员可访问。"""
    require_admin(request, "仅超级管理员可访问访问统计设置")
    return {"code": 0, "data": view_config(request)}


@router.post("/save")
def save_config(payload: dict = Body(...), request: Request = None) -> dict:
    require_admin(request, "仅超级管理员可修改访问统计配置")
    return {"code": 0, "data": save(payload)}
