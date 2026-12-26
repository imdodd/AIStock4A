"""界面风格配置：每个用户自己的浅色 / 深色，落在 owner_kv 的 ui_theme 命名空间。

为什么要单独一层：老版本写在 data/ui.json，是全局一份；A 切深色，B 和没登录的
访客都跟着变，等于把展示偏好串号了。这里与 focus_config（关注数量档位）走同一套
owner_kv：DB 档按请求 owner 自动隔离，files 档沿用 portfolio/ 台账（单机本来就一个
用户）。多用户模式下匿名请求不读 default 域——那个域属于超管的个人数据。

匿名 / 未登录一律 DEFAULT=light，且不写入服务端；AUTH_MODE=single 没有多用户概念，
操作者即本机所有者，可正常切换并持久。

兼容：升级前若存在旧的 data/ui.json，登录用户尚未设置个人主题时，把它当作该账号
的初始偏好读出来，避免升级后风格突变；旧文件只读不写，也不影响匿名默认亮色。
"""
from __future__ import annotations

import json
import os

import owner_kv
from data_paths import DATA_DIR

NS = "ui_theme"
KEY = "theme"
CHOICES = ("dark", "light")
DEFAULT = "light"
LEGACY_FILE = os.path.join(DATA_DIR, "ui.json")


def _user(request=None):
    return getattr(getattr(request, "state", None), "user", None)


def _anonymous(request=None) -> bool:
    from admin_guard import auth_mode
    return auth_mode(request) == "multi" and not _user(request)


def _legacy_theme() -> str | None:
    try:
        d = json.load(open(LEGACY_FILE, encoding="utf-8"))
        t = str(d.get(KEY) or "").strip().lower()
        return t if t in CHOICES else None
    except Exception:
        return None


def get_theme(request=None) -> str:
    """当前请求的界面风格；匿名（multi 档）与非法值一律回落浅色。"""
    if _anonymous(request):
        return DEFAULT
    d = owner_kv.kv_get(NS, {})
    v = d.get(KEY) if isinstance(d, dict) else None
    if isinstance(v, str) and v.strip().lower() in CHOICES:
        return v.strip().lower()
    return _legacy_theme() or DEFAULT


def set_theme(theme: str, request=None) -> str:
    t = str(theme or "").strip().lower()
    if t not in CHOICES:
        raise ValueError(f"theme 必须是 {' / '.join(CHOICES)} 之一")
    if _anonymous(request):
        raise PermissionError("请先登录再设置个人界面风格")
    d = owner_kv.kv_get(NS, {})
    if not isinstance(d, dict):
        d = {}
    d[KEY] = t
    owner_kv.kv_set(NS, d)
    return t


def describe(request=None) -> dict:
    anon = _anonymous(request)
    return {"theme": get_theme(request), "choices": list(CHOICES),
            "default": DEFAULT, "anonymous": anon,
            "scope": "anonymous" if anon else "owner"}


__all__ = ["NS", "KEY", "CHOICES", "DEFAULT", "LEGACY_FILE",
           "get_theme", "set_theme", "describe"]
