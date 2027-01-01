"""EOD 门口探测与 5 分钟重试状态（15:30 起探测指数日 K 是否落定）。

背景（2026-12-28 / 12-30 / 12-31 三次实证）：
  15:30 收盘时，指数（沪深 300）当日日 K 的落定时间在 15:45~16:22 之间漂移，
  而个股与情绪通常更早。旧链路在 15:30 直接开跑 EOD：指数末根仍是 T-1，
  于是 ① 判最新交易日=T-1、⑥ 全部 [cached] 跳过、⑦ 用 T-1 信号装当日壳、
  ⑩ 发「今日无买点」。

现在的时序：
  1. 进门先探测指数日 K 末根，未到交易日历目标日 → 本次 EOD 不开跑（waiting），
     调度 cron ``*/5 15-20 * * 1-5`` 每 5 分钟重试一次；
  2. 指数末根 == 目标交易日 → 才允许跑完整 EOD；
  3. 超过截止时刻（默认 20:30）仍未落定／仍未完成，或完整 EOD 异常失败到上限
     （默认 3 次）→ 记录 error / exhausted 并告警一次，不再空转；
     其中「逐只覆盖率未达标」（①/⑥ 返回 3）不算异常失败：回 waiting 等下次
     5 分钟重试，不消耗失败次数，也不触发重复告警；
  4. 下游依赖 EOD 产物的任务（擒龙盘后、资金雷达等）以本状态为闸门，
     EOD 未完成时同样 waiting，避免读到 T-1 快照。

状态落在 ``DATA_DIR/logs/eod_gate.json``，按 trade_date 每天重置。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, time as dtime

import data_paths
from . import calendar as cal

DEFAULT_START = "15:30"
DEFAULT_DEADLINE = "20:30"
DEFAULT_MAX_RUNS = 3
LOCK_NAME = "eod.lock"


def _logs_dir() -> str:
    return os.path.join(data_paths.DATA_DIR, "logs")


def state_path() -> str:
    return os.path.join(_logs_dir(), "eod_gate.json")


def _now() -> datetime:
    """当前东八区时间（测试可 monkeypatch）。"""
    return datetime.now(cal.CN_TZ)


def parse_hhmm(text: str, default: str = DEFAULT_START) -> dtime:
    raw = str(text or "").strip() or default
    try:
        h, m = raw.split(":", 1)
        return dtime(int(h), int(m))
    except (TypeError, ValueError):
        h, m = default.split(":", 1)
        return dtime(int(h), int(m))


def window(params: dict | None = None) -> tuple[dtime, dtime, int]:
    """返回 (起始时刻, 截止时刻, 完整 EOD 最大重试次数)。"""
    p = params or {}
    start = parse_hhmm(p.get("start") or os.environ.get("EOD_GATE_START") or DEFAULT_START,
                       DEFAULT_START)
    deadline = parse_hhmm(
        p.get("deadline") or os.environ.get("EOD_GATE_DEADLINE") or DEFAULT_DEADLINE,
        DEFAULT_DEADLINE)
    try:
        max_runs = int(p.get("max_runs") or os.environ.get("EOD_GATE_MAX_RUNS")
                       or DEFAULT_MAX_RUNS)
    except (TypeError, ValueError):
        max_runs = DEFAULT_MAX_RUNS
    return start, deadline, max(1, max_runs)


# ------------------------------------------------------------------ 状态读写
def load_state() -> dict:
    try:
        with open(state_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    p = state_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def reset_state(day: str, deadline: str = DEFAULT_DEADLINE) -> dict:
    return {
        "trade_date": day, "status": "waiting", "attempts": 0, "runs": 0, "fail_runs": 0,
        "first_probe_at": _now().isoformat(timespec="seconds"),
        "last_probe_at": None, "last_index_date": None, "index_ready_at": None,
        "last_error": None, "alerted_at": None, "finished_at": None,
        "deadline": deadline, "last_coverage": None,
    }


def is_done(day: str | None = None) -> bool:
    """当日完整 EOD 是否已成功跑完（下游任务据此对齐时序）。"""
    day = (day or cal.expected_eod_date().isoformat())[:10]
    st = load_state()
    return st.get("trade_date") == day and st.get("status") == "done"


def is_pending(day: str | None = None) -> bool:
    """EOD 是否处于「门口等待 / 即将执行 / 正在执行」的未落定态。"""
    day = (day or cal.expected_eod_date().isoformat())[:10]
    st = load_state()
    return st.get("trade_date") == day and st.get("status") in (
        "waiting", "ready", "running")


# ------------------------------------------------------------------ 告警
def send_alert(text: str) -> None:
    """记录并输出告警：stdout 的 [ALERT] + logs/eod_alerts.log；可选邮件。

    邮件仅在 ``EOD_ALERT_EMAIL`` 配置了收件人且 SMTP 就绪时发送，永不抛出。
    """
    ts = _now().isoformat(timespec="seconds")
    print(f"[ALERT] {text}", flush=True)
    try:
        os.makedirs(_logs_dir(), exist_ok=True)
        with open(os.path.join(_logs_dir(), "eod_alerts.log"), "a", encoding="utf-8") as f:
            f.write(f"{ts} {text}\n")
    except OSError:
        pass
    to = (os.environ.get("EOD_ALERT_EMAIL") or "").strip()
    if to:
        try:
            import mailer
            if mailer.smtp_ready():
                html = f"<p>{text}</p><p>时间：{ts}</p>"
                mailer.send_email(to, "【AStock4A 告警】EOD 数据未落定", html, text)
        except Exception as e:                   # noqa: BLE001 告警失败不影响主流程
            print(f"[ALERT] 邮件告警发送失败：{type(e).__name__}: {e}", flush=True)


def _alert_once(st: dict, msg: str) -> None:
    if st.get("alerted_at"):
        return
    st["alerted_at"] = _now().isoformat(timespec="seconds")
    st["alert_text"] = msg
    send_alert(msg)


# ------------------------------------------------------------------ 指数探测
def probe_index_eod(target: str | None = None, codes: list[str] | None = None,
                    fetch=None) -> dict:
    """实时探测指数当日日 K 是否落定。

    只查行情源（腾讯 ``fetch_kline``，为空/落后时其内部自动切新浪择优），
    绝不读本地 klines.json —— 本地文件可能还停在 T-1。
    以沪深 300 末根为准（⑥ 成分股快照的基准锚点就是它）。
    """
    from config import universe
    from datasource.tencent import TencentSource
    target = target or cal.expected_eod_date().isoformat()
    codes = list(codes or universe.INDEX_META)
    got: dict[str, str] = {}
    err = None
    try:
        fetcher = fetch or (lambda cs: TencentSource().fetch_kline(cs, limit=5))
        bars_map = fetcher(codes) or {}
        for c in codes:
            arr = bars_map.get(c) or []
            if arr:
                got[c] = str(arr[-1].get("date") or "")
    except Exception as e:                       # noqa: BLE001
        err = f"{type(e).__name__}: {e}"
    dates = [v for v in got.values() if v]
    last = max(dates) if dates else None
    anchor = got.get("sh000300") or last
    return {
        "target": target, "ready": bool(anchor and anchor >= target),
        "last_date": anchor, "codes": got, "error": err,
        "checked_at": _now().isoformat(timespec="seconds"),
    }


# ------------------------------------------------------------------ 门口判定
def _st_for(target: str, deadline: dtime | None = None) -> dict:
    st = load_state()
    if st.get("trade_date") != target:
        st = reset_state(target, (deadline or parse_hhmm(DEFAULT_DEADLINE)).strftime("%H:%M"))
    return st


def evaluate(params: dict | None, target: str, *, now: datetime | None = None,
             manual: bool = False, probe: dict | None = None) -> dict:
    """EOD 门口判定并更新状态，返回三选一：

      {"proceed": True, ...}                    允许跑完整 EOD（计入一次 runs）
      {"waiting": True, "reason": ...}          本次跳过，等下个 5 分钟时段重试
      {"error": "...", "exhausted": True, ...}  超时/超上限，告警并停止
    """
    p = params or {}
    n = now or _now()
    start_t, deadline_t, max_runs = window(p)
    deadline_txt = deadline_t.strftime("%H:%M")
    st = _st_for(target, deadline_t)

    if not manual and n.time() < start_t:
        return {"waiting": True, "reason": "before_window", "target": target,
                "start": start_t.strftime("%H:%M")}

    # 已达上限（超时或连续失败）后不再自动空转；manual 重新触发不受限
    if not manual and st.get("status") == "exhausted":
        msg = st.get("last_error") or f"EOD {target} 当日已停止自动重试"
        return {"error": msg, "exhausted": True, "target": target,
                "attempts": st.get("attempts"), "runs": st.get("runs"),
                "deadline": deadline_txt}

    info = probe or probe_index_eod(target)
    ts = n.isoformat(timespec="seconds")
    st["attempts"] = int(st.get("attempts") or 0) + 1
    st["last_probe_at"] = ts
    st["last_index_date"] = info.get("last_date")

    if not info.get("ready"):
        if not manual and n.time() >= deadline_t and st.get("status") != "done":
            msg = (f"EOD 门口探测超过上限：目标交易日 {target} 的指数日 K 仍未落定"
                   f"（末根 {info.get('last_date') or '无'}，已探测 {st['attempts']} 次，"
                   f"截止 {deadline_txt}）")
            _alert_once(st, msg)
            st["status"] = "exhausted"
            st["last_error"] = msg
            save_state(st)
            return {"error": msg, "exhausted": True, "target": target,
                    "last_index_date": info.get("last_date"),
                    "attempts": st["attempts"], "deadline": deadline_txt}
        st["status"] = "waiting"
        save_state(st)
        return {"waiting": True, "reason": "index_kline_not_ready", "target": target,
                "last_index_date": info.get("last_date"),
                "attempts": st["attempts"], "deadline": deadline_txt,
                "probe_error": info.get("error")}

    # 指数已落定但窗口已过（20:30 之后）：不再发起新一次完整 EOD。
    # 覆盖未齐（①/⑥ exit 3）的等待也要有硬截止，否则会无限重试且永不告警。
    if not manual and n.time() >= deadline_t and st.get("status") != "done":
        msg = (f"EOD 窗口已过：目标交易日 {target} 截止 {deadline_txt} 仍未完成"
               f"（指数末根 {info.get('last_date') or '无'}，已放行 {st.get('runs')} 次，"
               f"失败 {st.get('fail_runs', 0)} 次）")
        _alert_once(st, msg)
        st["status"] = "exhausted"
        st["last_error"] = msg
        save_state(st)
        return {"error": msg, "exhausted": True, "target": target,
                "last_index_date": info.get("last_date"),
                "attempts": st["attempts"], "runs": st.get("runs"),
                "deadline": deadline_txt}

    st["index_ready_at"] = st.get("index_ready_at") or ts
    st["runs"] = int(st.get("runs") or 0) + 1
    st["status"] = "ready"
    st["last_error"] = None
    save_state(st)
    return {"proceed": True, "target": target,
            "index_last_date": info.get("last_date"),
            "runs": st["runs"], "attempts": st["attempts"]}


# ------------------------------------------------------------------ 执行态登记
def mark_running(target: str) -> None:
    st = _st_for(target)
    st["status"] = "running"
    st["run_started_at"] = _now().isoformat(timespec="seconds")
    save_state(st)


def mark_done(target: str, detail: dict | None = None) -> None:
    st = _st_for(target)
    st["status"] = "done"
    st["finished_at"] = _now().isoformat(timespec="seconds")
    st["last_error"] = None
    if detail:
        st["last_returncode"] = detail.get("returncode")
    save_state(st)


def mark_error(target: str, detail: dict | None = None) -> None:
    st = _st_for(target)
    st["status"] = "error"
    st["finished_at"] = _now().isoformat(timespec="seconds")
    st["fail_runs"] = int(st.get("fail_runs") or 0) + 1
    detail = detail or {}
    reason = detail.get("error") or f"returncode={detail.get('returncode')}"
    st["last_error"] = str(reason)[:400]
    st["last_returncode"] = detail.get("returncode")
    save_state(st)


def mark_waiting(target: str, detail: dict | None = None) -> None:
    """完整 EOD 因「数据未齐（逐只覆盖未达标，exit 3）」提前结束：回 waiting 等下次重试。

    不计入失败次数（不触发 after_run_error 的 max_runs 上限），不清 alerted_at；
    仅记录 last_coverage 供 /api/jobs/status 查看。20:30 硬截止由 evaluate() 兜底。
    """
    st = _st_for(target)
    st["status"] = "waiting"
    st["last_error"] = None
    detail = detail or {}
    if detail.get("coverage") is not None:
        st["last_coverage"] = detail.get("coverage")
    st["last_returncode"] = detail.get("returncode")
    save_state(st)


def after_run_error(target: str, params: dict | None = None) -> dict:
    """完整 EOD 异常失败后：达到最大失败次数则告警并标记 exhausted，停止自动重跑。

    只统计真正的失败（mark_error），「数据未齐等待」（mark_waiting）不计数，
    避免 15:30 起个别股票晚几分钟更新就把 3 次失败额度耗光。
    """
    st = _st_for(target)
    _, _, max_runs = window(params)
    fails = int(st.get("fail_runs") or 0)
    if fails >= max_runs:
        msg = (f"EOD {target} 完整管道已失败 {fails} 次（上限 {max_runs}），"
               f"停止自动重试：{st.get('last_error')}")
        _alert_once(st, msg)
        st["status"] = "exhausted"
        st["last_error"] = msg
        save_state(st)
    return st


# ------------------------------------------------------------------ 防重入锁
def acquire_lock(name: str = LOCK_NAME) -> str | None:
    """进程级互斥锁（EOD 与 focus_retry 共用）；成功返回锁文件路径，失败 None。"""
    from .state import _pid_alive
    d = _logs_dir()
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, name)
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return path
        except FileExistsError:
            try:
                old = int(open(path, encoding="utf-8").read().strip() or 0)
            except (OSError, ValueError):
                old = 0
            if old and _pid_alive(old):
                return None
            try:
                os.remove(path)                  # 残留死锁：接管
            except OSError:
                return None
    return None


def release_lock(path: str | None) -> None:
    if not path:
        return
    try:
        os.remove(path)
    except OSError:
        pass


__all__ = [
    "DEFAULT_START", "DEFAULT_DEADLINE", "DEFAULT_MAX_RUNS", "LOCK_NAME",
    "state_path", "load_state", "save_state", "reset_state", "is_done", "is_pending",
    "parse_hhmm", "window", "probe_index_eod", "evaluate", "mark_running",
    "mark_done", "mark_error", "mark_waiting", "after_run_error",
    "acquire_lock", "release_lock", "send_alert", "_now",
]
