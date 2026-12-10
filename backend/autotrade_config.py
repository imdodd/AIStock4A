"""自动交易（模拟记账）配置：本机独立的非密钥配置。

为什么不放 config_api.py：那份是密钥专用白名单（api_key / base_url / 档位），
安全红线是「不回显明文、只 POST」，自动交易是普通业务参数、需要 GET 给前端
回填，混进去会破坏它的职责边界。这里单独一个轻量模块，落在 data/portfolio/
下，和持仓清单同目录，随数据目录走。

三个参数：
    enabled         总开关，默认关（自动建仓/止损两个 job 自己也会再读一次）
    amount_per_stock 每只买入金额，默认 50000，按 100 股整手向下取整
    stop_loss_pct   止损阈值（百分点），默认 8.0：
                     ① 现价 ≤ 成本 × (1 − pct/100)
                     ② 收益率 ≤ 持仓以来最高收益率 − pct（百分点，不是比例）

只服务本机：写入端点在 main.py 里挂 POST，复用 config_api._check_local 同源校验。
"""
from __future__ import annotations

import json
import os
import threading
from typing import Any

from data_paths import DATA_DIR

DIR = os.path.join(DATA_DIR, "portfolio")
PATH = os.path.join(DIR, "autotrade.json")
_lock = threading.RLock()

DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "amount_per_stock": 50000.0,
    "stop_loss_pct": 8.0,
}
FIELDS = tuple(DEFAULTS)


def _atomic_json(obj: dict) -> None:
    os.makedirs(DIR, exist_ok=True)
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, PATH)


def load() -> dict:
    """读入配置并补齐默认值；文件缺失时返回默认（不落盘，避免读操作产生副作用）。"""
    with _lock:
        out = dict(DEFAULTS)
        if not os.path.exists(PATH):
            return out
        try:
            with open(PATH, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                for k in FIELDS:
                    if k in d:
                        out[k] = d[k]
        except Exception:
            pass
        return out


def save(patch: dict) -> dict:
    """白名单写入：只接受三个已知字段，类型/范围校验失败抛 ValueError。"""
    if not isinstance(patch, dict):
        raise ValueError("配置必须是对象")
    cur = load()
    for k, v in patch.items():
        if k not in FIELDS:
            raise ValueError(f"不支持的配置项：{k}")
        if k == "enabled":
            if isinstance(v, bool):
                cur[k] = v
            elif isinstance(v, str) and v.strip().lower() in ("1", "true", "yes", "on", "0", "false", "no", "off"):
                cur[k] = v.strip().lower() in ("1", "true", "yes", "on")
            else:
                raise ValueError("enabled 必须是 true/false")
        elif k == "amount_per_stock":
            try:
                x = float(v)
            except (TypeError, ValueError):
                raise ValueError("amount_per_stock 必须是数字")
            if not (100 <= x <= 10_000_000):
                raise ValueError("amount_per_stock 需在 100 ~ 10,000,000 之间")
            cur[k] = x
        elif k == "stop_loss_pct":
            try:
                x = float(v)
            except (TypeError, ValueError):
                raise ValueError("stop_loss_pct 必须是数字")
            if not (0.5 <= x <= 50):
                raise ValueError("stop_loss_pct 需在 0.5 ~ 50 之间")
            cur[k] = x
    with _lock:
        _atomic_json(cur)
    return cur


def enabled() -> bool:
    return bool(load().get("enabled"))
