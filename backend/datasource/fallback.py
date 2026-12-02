"""统一多源回落框架（全站唯一实现）

背景
    以前每个业务模块各写一套「try 东财 → except 切腾讯/缓存」：有的不看熔断
    照撞墙、有的把空列表当成功、有的失败后不给上游记账，结果一个接口被掐，
    别的进程还在反复续封。2026-12-03 起所有数据源回落统一走这里。

设计
    Provider 描述一个候选源（名字 + 取数函数 + 可选可用性判断 + 可选有效性判断）。
    first_ok() 按序尝试，跳过熔断中的源，返回第一个有效结果及其来源名；
    全部失败抛 FallbackError（带每个源的失败原因，便于日志定位）。

    业务模块只负责提供「怎么把某源的原始响应转成统一结构」，不再重复写
    循环、异常吞掉、空值判断、熔断前置判断这些控制流。

用法
    rows, src = first_ok("板块资金排行", [
        Provider("eastmoney", _em_rank_safe, available=em_available("push2.eastmoney.com", "clist")),
        Provider("tushare", tushare.sector_ranking),
        Provider("tencent", _tx_rows),
    ])
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from datasource import nethttp


class FallbackError(RuntimeError):
    """全部候选源都失败；errors 保留逐源原因。"""

    def __init__(self, label: str, errors: list[str]):
        self.label = label
        self.errors = errors
        super().__init__(f"{label} 全部数据源失败：{'；'.join(errors) or '无候选源'}")


@dataclass
class Provider:
    name: str
    call: Callable[[], Any]
    available: Callable[[], bool] | None = None   # False → 本轮跳过（如上游熔断中）
    accept: Callable[[Any], bool] | None = None   # 自定义「有效结果」判断

    def usable(self) -> bool:
        if self.available is None:
            return True
        try:
            return bool(self.available())
        except Exception:                          # noqa: BLE001  探测失败不应中断回落
            return False

    def valid(self, value: Any) -> bool:
        if self.accept is not None:
            try:
                return bool(self.accept(value))
            except Exception:                      # noqa: BLE001
                return False
        return value is not None and value not in ({}, [], "", ())


def first_ok(label: str, providers: list[Provider], *,
             errors_out: list[str] | None = None) -> tuple[Any, str]:
    """依次尝试各源，返回 (结果, 来源名)；全失败抛 FallbackError。

    注意：Provider.available 为假只代表「本轮不试」，不算错误；真正调用失败的
    原因会累积到 errors_out，调用方可据此写日志/熔断记账。
    """
    errors: list[str] = []
    for p in providers:
        if not p.usable():
            continue
        try:
            value = p.call()
        except Exception as e:                     # noqa: BLE001  源失败 → 试下一个
            errors.append(f"{p.name}: {type(e).__name__}: {e}")
            continue
        if p.valid(value):
            if errors_out is not None:
                errors_out.extend(errors)
            return value, p.name
        errors.append(f"{p.name}: 返回空数据")
    if errors_out is not None:
        errors_out.extend(errors)
    raise FallbackError(label, errors)


def em_available(host: str, family: str = "") -> Callable[[], bool]:
    """生成「东财某接口族是否在熔断期」的可用性判断（跨进程共享状态）。"""
    def check() -> bool:
        try:
            left, _ = nethttp.blocked_key(host, family)
            return left <= 0
        except Exception:                          # noqa: BLE001
            return True
    return check


def em_trip(host: str, family: str | None, why: str, seconds: float = 600.0) -> None:
    """统一记账：某东财接口族不可用 → 写共享熔断文件，全链路一起静默。"""
    try:
        nethttp.trip(host, why, seconds, family=family)
    except Exception:                              # noqa: BLE001  记账失败不影响取数
        pass


class RateLimiter:
    """简单滑动窗口限流器（线程安全），供有配额的第三方 API 共用。"""

    def __init__(self, max_calls: int = 180, window: float = 60.0):
        self.max_calls = max(1, int(max_calls))
        self.window = float(window)
        self._hits: list[float] = []
        self._lock = threading.Lock()

    def wait(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                self._hits = [t for t in self._hits if now - t < self.window]
                if len(self._hits) < self.max_calls:
                    self._hits.append(now)
                    return
                delay = self.window - (now - self._hits[0]) + 0.01
            time.sleep(max(0.01, min(delay, self.window)))


__all__ = ["FallbackError", "Provider", "first_ok", "em_available", "em_trip", "RateLimiter"]
