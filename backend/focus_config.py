"""关注列表数量档位：每个用户自己选买点 Top 60 / 80 / 100。

为什么要单独一层：focus_pool.json 是全市场共享的每日快照，不能因为某个用户
选了 100 就改掉别人看到的池子，更不能让每日邮件 / 自动交易 / 买点评测跟着
扩到 100 只。这里只存「这个用户要看多少只买点」。

存储走 owner_kv：DB 档按请求 owner 自动隔离，files 档沿用 portfolio/ 台账
（单机版本来就一个用户）。多用户模式下匿名请求不读 default 域 —— 那个域
属于超管的个人数据，读它会把展示偏好也串过去。

生成侧（jobs/build_focus_pool.py）按最大档一次算好并预热图表缓存，
接口按这里的档位裁出前 N 只买点。默认 60，与历史口径完全一致。
"""
from __future__ import annotations

import owner_kv

NS = "focus_view"
KEY = "buy_limit"
DEFAULT = 60
CHOICES = (60, 80, 100)
MAX = CHOICES[-1]


def _user(request=None):
    return getattr(getattr(request, "state", None), "user", None)


def get_limit(request=None) -> int:
    """当前请求的档位；匿名（multi 档）与非法值一律回落默认 60。"""
    from admin_guard import auth_mode
    if auth_mode(request) == "multi" and not _user(request):
        return DEFAULT
    d = owner_kv.kv_get(NS, {})
    v = d.get(KEY, DEFAULT) if isinstance(d, dict) else DEFAULT
    try:
        n = int(v)
    except (TypeError, ValueError):
        return DEFAULT
    return n if n in CHOICES else DEFAULT


def set_limit(value, request=None) -> int:
    from admin_guard import auth_mode
    if auth_mode(request) == "multi" and not _user(request):
        raise PermissionError("请先登录再设置关注数量")
    try:
        n = int(value)
    except (TypeError, ValueError) as e:
        raise ValueError(f"关注数量必须是 {' / '.join(str(c) for c in CHOICES)} 之一") from e
    if n not in CHOICES:
        raise ValueError(f"关注数量必须是 {' / '.join(str(c) for c in CHOICES)} 之一")
    d = owner_kv.kv_get(NS, {})
    if not isinstance(d, dict):
        d = {}
    d[KEY] = n
    owner_kv.kv_set(NS, d)
    return n


def describe(request=None) -> dict:
    return {"buy_limit": get_limit(request), "choices": list(CHOICES),
            "default": DEFAULT, "max": MAX}


__all__ = ["NS", "KEY", "DEFAULT", "CHOICES", "MAX",
           "get_limit", "set_limit", "describe"]
