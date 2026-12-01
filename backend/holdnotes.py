"""个股持仓理由（多版本时间轴）的本地存储。

一份理由 = 一条带时间戳的记录，同一只股票可有多条，按时间排列成时间轴；
每条都能单独编辑、删除。理由单独落在 data/portfolio/holding_notes.json，
不写回 holdings.json —— 后者是成本/数量/金额的唯一真源，不该被文本编辑污染。

兼容：老 holdings.json 里每只票有一个 note 字段（单条备注）。首次读取时
自动把它迁成一条理由（created_at 用 added_at），迁移只做一次，之后以本文件为准。
"""
from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import datetime

from data_paths import DATA_DIR

DIR = os.path.join(DATA_DIR, "portfolio")
PATH = os.path.join(DIR, "holding_notes.json")
_lock = threading.RLock()


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _write(d: dict) -> None:
    os.makedirs(DIR, exist_ok=True)
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, PATH)


def _load() -> dict:
    if not os.path.exists(PATH):
        return {}
    try:
        with open(PATH, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return {}
    return d if isinstance(d, dict) else {}


def _migrate_once(d: dict) -> tuple[dict, bool]:
    """把 holdings.json 里的老 note 迁成一条理由，只在首次执行。"""
    if d.get("_migrated"):
        return d, False
    try:
        from store import load as load_holdings, norm_code
        migrated = 0
        for row in load_holdings():
            code = norm_code(row.get("code") or "")
            text = (row.get("note") or "").strip()
            if not code or not text:
                continue
            items = d.setdefault(code, [])
            if any(i.get("text") == text for i in items):
                continue
            items.append({"id": uuid.uuid4().hex[:12], "text": text,
                          "created_at": row.get("added_at") or _now(),
                          "updated_at": row.get("added_at") or _now()})
            migrated += 1
        d["_migrated"] = True
        _write(d)          # 标记只写一次，避免每次读都重扫 holdings
        return d, bool(migrated)
    except Exception:
        d["_migrated"] = True
        return d, False


def list_notes(code: str) -> list[dict]:
    with _lock:
        d = _load()
        d, _ = _migrate_once(d)
        # append 写入即时间顺序，直接返回；编辑/删除都不改变列表顺序
        return [i for i in (d.get(code) or []) if isinstance(i, dict)]


def add(code: str, text: str) -> list[dict]:
    text = (text or "").strip()
    if not text:
        raise ValueError("持仓理由不能为空")
    with _lock:
        d = _load()
        d, _ = _migrate_once(d)
        now = _now()
        d.setdefault(code, []).append({
            "id": uuid.uuid4().hex[:12], "text": text,
            "created_at": now, "updated_at": now,
        })
        _write(d)
        return list_notes(code)


def update(code: str, note_id: str, text: str) -> list[dict] | None:
    text = (text or "").strip()
    if not text:
        raise ValueError("持仓理由不能为空")
    with _lock:
        d = _load()
        d, _ = _migrate_once(d)
        for item in d.get(code) or []:
            if item.get("id") == note_id:
                item["text"] = text
                item["updated_at"] = _now()
                _write(d)
                return list_notes(code)
    return None


def remove(code: str, note_id: str) -> list[dict] | None:
    with _lock:
        d = _load()
        d, _ = _migrate_once(d)
        before = len(d.get(code) or [])
        d[code] = [i for i in (d.get(code) or []) if i.get("id") != note_id]
        if len(d[code]) == before:
            return None
        if not d[code]:
            d.pop(code, None)
        _write(d)
        return list_notes(code)
