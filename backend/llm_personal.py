"""按用户隔离的个人 LLM 密钥：DATA_DIR/.secrets/users/{owner}.json。

为什么不用 owner_kv：owner_kv 在 files 档是单文件共享，只有 STORAGE_READ=db 才
按 owner 隔离。个人 LLM 密钥属于凭据，必须在任何存储档下都严格按 owner 分文件，
且只由 JWT 解析出的 owner 定位，绝不信任请求里的用户名参数。
"""
from __future__ import annotations

import json
import os
import re

from data_paths import DATA_DIR

FIELDS = ("base_url", "model", "api_key")
_SAFE_OWNER = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def safe_owner(owner: str | None = None) -> str:
    if not owner:
        from auth import current_owner
        owner = current_owner.get() or "default"
    s = str(owner or "default").strip()
    if not _SAFE_OWNER.match(s) or s in (".", ".."):
        return "default"
    return s


def path(owner: str | None = None) -> str:
    return os.path.join(DATA_DIR, ".secrets", "users", safe_owner(owner) + ".json")


def load(owner: str | None = None) -> dict[str, str]:
    try:
        with open(path(owner), encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            return {k: str(d.get(k) or "").strip() for k in FIELDS}
    except Exception:                                     # noqa: BLE001
        pass
    return {k: "" for k in FIELDS}


def save(owner: str | None, patch: dict, clear=()) -> dict[str, str]:
    """写入个人 LLM 配置；api_key 留空表示保持原值，清空走 clear。"""
    from config_api import _check_url
    cur = load(owner)
    clear = set(clear or ())
    for k in FIELDS:
        if k in clear:
            cur[k] = ""
            continue
        if k not in patch:
            continue
        v = str(patch.get(k) or "").strip()
        if k == "api_key" and not v:
            continue
        if k == "base_url" and v:
            _check_url("base_url", v)   # 复用域名白名单，防止把密钥发给任意地址
        cur[k] = v
    p = path(owner)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)
    return cur


def effective(owner: str | None = None) -> dict[str, str] | None:
    """个人密钥三项齐备时返回之，否则由调用方回落系统全局通道。"""
    d = load(owner)
    if d["api_key"] and d["base_url"] and d["model"]:
        return d
    return None
