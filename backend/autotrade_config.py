"""自动交易（模拟记账）配置：本机独立的非密钥配置。

为什么不放 config_api.py：那份是密钥专用白名单（api_key / base_url / 档位），
安全红线是「不回显明文、只 POST」，自动交易是普通业务参数、需要 GET 给前端
回填，混进去会破坏它的职责边界。这里单独一个轻量模块，落在 data/portfolio/
下，和持仓清单同目录，随数据目录走。

参数（非密钥，可回显）：
    enabled         总开关，默认关（自动建仓/止损两个 job 自己也会再读一次）
    auto_amount     单票金额模式，默认 true：true=自动用 总金额÷持仓数 计算；
                     false=用手动填写的 amount_per_stock。自动模式下 amount_per_stock
                     仅作回显快照，实际下单金额由 effective_amount() 统一算出。
    amount_per_stock 每只买入金额（手动模式用），默认 50000，按 100 股整手向下取整
    stop_loss_pct   止损阈值（百分点），默认 8.0：
                     ① 现价 ≤ 成本 × (1 − pct/100)
                     ② 收益率 ≤ 持仓以来最高收益率 − pct（百分点，不是比例）
    peak_trail_min_gain 峰值回撤止盈的启用门槛（百分点），默认 8.0：
                     只有历史峰值收益 > 该值时，条件②才生效；峰值没到门槛前
                     只用条件①成本止损，避免刚买入微涨就按回撤误清。

  资金卡口（方案 B，账户按 100 万）：
    max_positions    最大持仓只数（股票池数量），默认 12
    max_total_amount 最大持仓成本金额（元），默认 600000（60 万，留 40 万现金）
                     自动模式下：单票金额 = max_total_amount / max_positions = 5 万
    cooldown_days    同一只票清仓后多少天内不再建仓，默认 30
    time_stop_days   时间止损：持有满 N 个自然日收益仍低于门槛则出，默认 10
    time_stop_min_gain 时间止损的收益门槛（百分点），默认 3.0

  换仓（满仓时新 A 档与持仓最弱者比较）：
    swap_enabled     是否启用换仓，默认 true
    swap_reminder    提醒开关：true=先出提案等用户确认；false=默认直接换
    swap_max_per_day 每天最多换几只，默认 1（控制换手）

只服务本机：写入端点在 main.py 里挂 POST，配置不含密钥，GET 可回显。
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
    "auto_amount": True,
    "amount_per_stock": 50000.0,
    "stop_loss_pct": 8.0,
    "peak_trail_min_gain": 8.0,
    # 资金卡口（方案 B）
    "max_positions": 12,
    "max_total_amount": 600000.0,
    "cooldown_days": 30,
    "time_stop_days": 10,
    "time_stop_min_gain": 3.0,
    # 换仓
    "swap_enabled": True,
    "swap_reminder": True,
    "swap_max_per_day": 1,
}
FIELDS = tuple(DEFAULTS)

# 数值字段的合法区间；bool 字段在 save 里单独处理
_RANGES: dict[str, tuple[float, float]] = {
    "amount_per_stock": (100, 10_000_000),
    "stop_loss_pct": (0.5, 50),
    "peak_trail_min_gain": (0, 100),
    "max_positions": (1, 500),
    "max_total_amount": (10000, 1_000_000_000),
    "cooldown_days": (0, 365),
    "time_stop_days": (0, 365),
    "time_stop_min_gain": (-50, 100),
    "swap_max_per_day": (0, 50),
}
_BOOL_FIELDS = ("enabled", "auto_amount", "swap_enabled", "swap_reminder")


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
    """白名单写入：只接受 FIELDS 内字段，类型/范围校验失败抛 ValueError。"""
    if not isinstance(patch, dict):
        raise ValueError("配置必须是对象")
    cur = load()
    for k, v in patch.items():
        if k not in FIELDS:
            raise ValueError(f"不支持的配置项：{k}")
        if k in _BOOL_FIELDS:
            if isinstance(v, bool):
                cur[k] = v
            elif isinstance(v, str) and v.strip().lower() in (
                    "1", "true", "yes", "on", "0", "false", "no", "off"):
                cur[k] = v.strip().lower() in ("1", "true", "yes", "on")
            else:
                raise ValueError(f"{k} 必须是 true/false")
        else:
            try:
                x = float(v)
            except (TypeError, ValueError):
                raise ValueError(f"{k} 必须是数字")
            lo, hi = _RANGES.get(k, (-1e18, 1e18))
            if not (lo <= x <= hi):
                raise ValueError(f"{k} 需在 {lo:g} ~ {hi:g} 之间")
            cur[k] = int(x) if k in ("max_positions", "cooldown_days",
                                     "time_stop_days", "swap_max_per_day") else x
    with _lock:
        _atomic_json(cur)
    return cur


def effective_amount_per_stock(cfg: dict | None = None) -> float:
    """当前生效的单票金额（元）——公共计算，建仓/换仓/前端回显共用同一口径。

    自动模式：总金额 ÷ 股票池数量（max_total_amount / max_positions），
              这样用户只需维护总金额和数量，单票永远对齐、不会出现
              「填 20 只但按 5 万只能买 12 只」的错位。
    手动模式：直接用 amount_per_stock。
    """
    c = cfg if cfg is not None else load()
    if bool(c.get("auto_amount", True)):
        try:
            n = int(c.get("max_positions") or 0)
            total = float(c.get("max_total_amount") or 0)
            if n > 0 and total > 0:
                return round(total / n, 2)
        except (TypeError, ValueError):
            pass
    return float(c.get("amount_per_stock") or 0)


def enabled() -> bool:
    return bool(load().get("enabled"))
