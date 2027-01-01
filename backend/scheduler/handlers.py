"""任务处理器注册表与「工作集」查询。

核心约定（对应方案里的动态任务三分类）：
  ① 工作集变化（新增持仓） → 不新增 job，job 每次触发扫 tracking_plans；
  ② 频率档变化             → 按 cad 分桶，固定 5 个 job；
  ③ 真·自定义 cron         → job_defs + 运行时 add_job。

handler 签名统一为 ``(params: dict, ctx: dict) -> dict``，返回值必须可 JSON 序列化，
会被写进 job_runs.detail。真实取数一律走子进程调用现有 jobs 模块（保留 CLI 手工
入口、不污染主进程的 sys.argv），且默认 dry_run 只记录不执行。
"""
from __future__ import annotations

import glob
import json
import os
import subprocess
import sys
from datetime import datetime
from typing import Callable

import data_paths
HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.abspath(os.path.join(HERE, ".."))
DATA_DIR = data_paths.DATA_DIR

CAD_BUCKETS = ("daily", "twice_weekly", "weekly", "quarterly", "event")


def work_items(cad: str | None = None, data_dir: str | None = None,
               repo=None) -> list[dict]:
    """扫跟踪方案的工作集。优先文件（主链路 STORAGE_READ=files 未切换），
    文件为空时退回 tracking_plans 表，方便后续切读路径后无缝衔接。
    """
    root = data_dir or DATA_DIR
    items: list[dict] = []
    for p in sorted(glob.glob(os.path.join(root, "tracking", "*", "meta.json"))):
        try:
            with open(p, encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, ValueError):
            continue
        freq = meta.get("frequency") or {}
        kind = freq.get("kind") if isinstance(freq, dict) else None
        if cad and kind != cad:
            continue
        items.append({"code": meta.get("code") or os.path.basename(os.path.dirname(p)),
                      "name": meta.get("name"), "cad": kind,
                      "status": meta.get("status") or "active"})
    if items or repo is None:
        return items
    try:
        rows = repo.list_rows("tracking_plans")
    except Exception:
        return items
    for row in rows:
        freq = row.get("frequency") or {}
        kind = freq.get("kind") if isinstance(freq, dict) else None
        if cad and kind != cad:
            continue
        if (row.get("status") or "active") != "active":
            continue
        items.append({"code": row.get("code"), "name": row.get("name"),
                      "cad": kind, "status": "active"})
    return items


def _kill_process_tree(proc: subprocess.Popen) -> None:
    """超时后杀掉整棵进程树——只杀直接子进程会留下继续抓数的孙进程。

    jobs.eod 内部还会用 Popen 派生 fetch_sector_klines / research 等子任务，
    subprocess.run 的 timeout 只 kill 直接子进程，孙进程会变孤儿继续跑几小时，
    持续请求上游把熔断反复续期（2026-12-01 东财再次被掐的真因）。
    这里创建独立进程组 + 平台原生树杀：Windows 用 taskkill /T /F，
    POSIX 用 killpg，最后兜底 proc.kill()。
    """
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=15)
        else:
            import signal
            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:                          # noqa: BLE001  平台差异兜底
        try:
            proc.kill()
        except Exception:                      # noqa: BLE001
            pass


def _subprocess(module: str, args: list[str], ctx: dict) -> dict:
    """真实执行：另起独立进程组跑现有 CLI，超时连孙进程一起杀。"""
    cmd = [sys.executable, "-m", module, *args]
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    timeout = int(ctx.get("timeout", 900))
    # CREATE_NEW_PROCESS_GROUP(Windows) / start_new_session(POSIX)：
    # 让整条子进程链自成一组，超时才能一次性清干净，不给孤儿留活口。
    popen_kw: dict = {}
    if os.name == "nt":
        popen_kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kw["start_new_session"] = True
    try:
        p = subprocess.Popen(cmd, cwd=BACKEND, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True,
                             encoding="utf-8", errors="replace", env=env,
                             **popen_kw)
    except Exception as e:                     # 解释器/路径异常，不许打断调度线程
        return {"command": " ".join(cmd), "error": f"{type(e).__name__}: {e}"}
    try:
        out, err = p.communicate(timeout=timeout)
        return {"command": " ".join(cmd), "returncode": p.returncode,
                "stdout_tail": (out or "")[-800:],
                "stderr_tail": (err or "")[-400:]}
    except subprocess.TimeoutExpired:
        _kill_process_tree(p)
        try:
            out, err = p.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            out, err = "", ""
        return {"command": " ".join(cmd),
                "error": f"TimeoutExpired: 超过 {timeout}s，已杀进程树（含孙进程）",
                "returncode": p.returncode if p.returncode is not None else -9,
                "stdout_tail": (out or "")[-800:],
                "stderr_tail": (err or "")[-400:],
                "timeout": True, "tree_killed": True}
    except Exception as e:                     # noqa: BLE001
        _kill_process_tree(p)
        return {"command": " ".join(cmd), "error": f"{type(e).__name__}: {e}"}


def _guard(ctx: dict, label: str, extra: dict | None = None) -> dict | None:
    if not ctx.get("dry_run", True):
        return None
    return {"dry_run": True, "would_run": label, **(extra or {})}


def _downstream_eod_gate(params: dict, ctx: dict,
                         default_not_before: str) -> dict | None:
    """下游任务时序对齐：当日 EOD 未完成时返回 waiting，由调度 5 分钟后重试。

    EOD 现在在门口等指数日 K 落定（可能晚到 16:30+），下游固定时刻任务
    若照常开跑就会读到 T-1 快照。这里让依赖 EOD 产物的任务在 EOD 未完成
    前返回 waiting（不写业务数据、不算失败），EOD 完成后下个 5 分钟时段
    自动补跑；EOD 完成（或非交易日/离线）后返回 None 正常执行。
    """
    if ctx.get("dry_run", True):
        return None
    from scheduler import eod_gate
    now = eod_gate._now()
    not_before = str(params.get("not_before") or default_not_before)
    if now.time() < eod_gate.parse_hhmm(not_before):
        return {"waiting": True, "reason": "before_window", "not_before": not_before}
    day = str(ctx.get("trade_date") or "")[:10] or \
        eod_gate.cal.expected_eod_date().isoformat()
    if eod_gate.is_done(day):
        return None
    st = eod_gate.load_state()
    return {"waiting": True, "reason": "eod_not_done", "target": day,
            "eod_gate": {k: st.get(k) for k in
                         ("status", "attempts", "runs", "deadline",
                          "last_probe_at", "last_index_date") if k in st}}


def h_noop(params: dict, ctx: dict) -> dict:
    return _guard(ctx, "noop") or {"ok": True, "echo": params}


def _pregen_enabled(params: dict) -> bool:
    """PREGEN_ON_EOD：EOD 成功后是否接着产出 pregen。params 可单独覆盖。"""
    if "pregen" in params:
        return bool(params["pregen"])
    v = (os.environ.get("PREGEN_ON_EOD") or "1").strip().lower()
    return v not in ("0", "false", "no", "off")


def pregen_chain(params: dict, ctx: dict) -> dict:
    """接线：把「digest → producer → 契约校验 → pregen」串成盘后一步。

    只读已产出的 ``data/cases/{交易日}/digest.json``；缺失时才调用现成的
    ``tools.pregen export``（绿区代码一行不改）。整条链路是**尽力而为**：
    任何一步失败只写进 detail，绝不把已经成功的 EOD 判成 error，也不抛异常
    打断调度线程。影子期 dry_run 默认开，本函数根本不会被调用。
    """
    # params.date 可显式指定补跑的历史交易日（自定义 job_defs 用）；
    # 未指定时沿用调度上下文里的 trade_date。
    day = str(params.get("date") or ctx.get("trade_date") or "")[:10]
    if not day:
        return {"ok": False, "reason": "上下文缺少 trade_date"}
    digest = os.path.join(DATA_DIR, "cases", day, "digest.json")
    steps: list[dict] = []
    if not os.path.isfile(digest):
        r = _subprocess("tools.pregen", ["export"], ctx)
        steps.append({"step": "export_digest", **r})
        if r.get("returncode") != 0:
            return {"ok": False, "reason": f"{day} 无 digest.json 且导出失败",
                    "steps": steps}
        if not os.path.isfile(digest):
            return {"ok": False, "reason": "export 只产出当日 digest，与本次交易日不一致",
                    "steps": steps}
    producer = str(params.get("producer") or os.environ.get("PRODUCER") or "llm_direct")
    limit = params.get("limit")
    args = ["--apply", "--date", day, "--producer", producer, "--json"]
    if limit:
        args += ["--limit", str(limit)]
    r = _subprocess("jobs.build_cases", args, ctx)
    steps.append({"step": "build_cases_apply", **r})
    return {"ok": r.get("returncode") == 0, "date": day, "producer": producer,
            "digest": digest, "steps": steps,
            "stdout_tail": (r.get("stdout_tail") or "")[-400:]}


def _run_eod_job(args: list[str], params: dict, ctx: dict) -> dict:
    """真正执行完整 EOD 子进程，并在成功后搭车做 ETF 快照 / pregen。"""
    # 全管道（抓数 + 快照 + 成分股 + 关注池 + 研究档案）正常 8~20 分钟，
    # 首次或成分股缓存失效时更久；沿用 900 秒会把正在干活的子进程杀掉。
    result = _subprocess("jobs.eod", args, {**ctx, "timeout": int(
        params.get("timeout") or ctx.get("timeout") or 2700)})
    if result.get("returncode") == 0:
        # 国家队宽基 ETF 份额快照：搭 EOD 这班车，不新增调度、不新增时间点。
        # 一次 clist 请求覆盖 8 只（份额 = 总市值 ÷ 收盘价），成本是每天 1 次。
        # 失败必须吞掉——单张卡没数据不该让整条 EOD 管道算失败。
        try:
            from datasource import etfwatch
            st = etfwatch.capture()
            last = max(st.get("days") or {"": {}})
            result["etf_national"] = {
                "date": last or None,
                "rows": len(((st.get("days") or {}).get(last) or {}).get("rows") or []),
            }
        except Exception as e:                # noqa: BLE001
            result["etf_national"] = {"ok": False,
                                      "reason": f"{type(e).__name__}: {e}"[:140]}
    if result.get("returncode") == 0 and _pregen_enabled(params):
        try:
            result["pregen"] = pregen_chain(params, ctx)
        except Exception as e:                # noqa: BLE001 产出失败不许拖垮 EOD
            result["pregen"] = {"ok": False, "reason": f"{type(e).__name__}: {e}"}
    return result


def h_eod(params: dict, ctx: dict) -> dict:
    g = _guard(ctx, "jobs.eod", {"items": len(work_items(repo=ctx.get("repo")))})
    if g:
        return g                              # dry-run 分录保持原样，验收断言不受影响
    args = list(params.get("args") or [])
    if params.get("skip_fetch") and "--skip-fetch" not in args:
        # 显式要求跳过抓取时（离线重建快照）才加；默认必须是完整管道。
        # 以前无参数时强制 --skip-fetch，导致调度器每天「准时」跑完却一条新
        # 行情都没抓，页面永远停在昨天——这是最隐蔽的假成功。
        args.append("--skip-fetch")
    if "--skip-fetch" in args or params.get("skip_gate"):
        # 离线重建不碰行情源，无需门口探测与状态机。
        return _run_eod_job(args, params, ctx)

    # 门口探测：15:30 起每 5 分钟（eod_close cron）探测一次沪深300 当日日 K，
    # 未落定则本次跳过（waiting，不记成功/失败、不触发失败告警），直到
    # 末根 == 交易日历目标日才跑完整 EOD；超过截止时刻或重试上限则告警停手。
    from scheduler import eod_gate
    day = str(ctx.get("trade_date") or "")[:10] \
        or eod_gate.cal.expected_eod_date().isoformat()
    decision = eod_gate.evaluate(params, day, manual=bool(ctx.get("manual")))
    if decision.get("waiting"):
        return decision
    if decision.get("error"):
        return decision

    # 与 focus_retry 共用一把文件锁：EOD 运行期间不让补跑链并发重入 ⑥。
    lock = eod_gate.acquire_lock()
    if lock is None:
        return {"waiting": True, "reason": "eod_lock_busy", "target": day}
    try:
        eod_gate.mark_running(day)
        result = _run_eod_job(args, params, ctx)
        rc = result.get("returncode")
        if isinstance(rc, int) and rc == 0 and not result.get("error"):
            eod_gate.mark_done(day, result)
        elif rc == 3 and not result.get("error"):
            # 逐只覆盖未达 100%（①/⑥ 返回 3）：EOD 内部已整批停手、旧结果保留；
            # 这里回 waiting 等下次 5 分钟重试，不计失败次数也不告警。
            try:
                from jobs import coverage as _cov
                pc, mc = _cov.load_pool(), _cov.load_market()
                cov_brief = {}
                if pc:
                    cov_brief["pool"] = {k: pc.get(k) for k in (
                        "date", "ok", "ratio", "eligible", "on_target", "suspended_count",
                        "skipped_count", "suspend_ok")}
                    cov_brief["pool"]["missing"] = (pc.get("missing") or [])[:20]
                    if pc.get("skipped"):
                        cov_brief["pool"]["skipped"] = (pc.get("skipped") or [])[:20]
                if mc:
                    cov_brief["market"] = {k: mc.get(k) for k in (
                        "date", "ok", "ratio", "stocks_eligible", "stocks_on_target",
                        "stocks_missing_count", "stocks_skipped_count",
                        "sectors_missing", "suspend_ok")}
                    if isinstance(cov_brief["market"].get("sectors_missing"), list):
                        cov_brief["market"]["sectors_missing"] = \
                            cov_brief["market"]["sectors_missing"][:20]
                if cov_brief:
                    result["coverage"] = cov_brief
            except Exception:                # noqa: BLE001 状态摘要失败不影响主流程
                pass
            eod_gate.mark_waiting(day, result)
            result["waiting"] = True
            result["reason"] = "coverage_not_ready"
        else:
            eod_gate.mark_error(day, result)
            eod_gate.after_run_error(day, params)
        result["target"] = day
        return result
    finally:
        eod_gate.release_lock(lock)


def h_sector_kline_retry(params: dict, ctx: dict) -> dict:
    """板块日 K 延迟补跑：捡回 EOD 15:30 因临时网络故障漏掉的增量。

    背景：板块 K 线先问东财 BK 源、失败再退腾讯成分股。EOD 时段上游偶发
    DNS/SSL 断连会让它整批 0 成功，klines.json 被原子写保护原地不动，数据
    就卡住一两天。这里在盘后晚些时候（18:30）再跑一次增量补齐——此时网络
    多半已恢复，且脚本本身幂等（已最新的板块跳过），不会重复抓。
    """
    g = _guard(ctx, "jobs.fetch_sector_klines")
    if g:
        return g
    args = list(params.get("args") or [])
    result = _subprocess("jobs.fetch_sector_klines", args,
                         {**ctx, "timeout": int(params.get("timeout") or 900)})
    # 数据层变更后必须重建下游：18:30 补数若真写进 klines.json，页面阶段仍
    # 停在 15:30 的快照，用户看到「今天没有板块变化」而重算却有——这是
    # 2026-12-07 实证的假象。零增量（上游还没出数）时无需重建。
    tail = (result.get("stdout_tail") or "")
    wrote = ("本次补齐" in tail) or ("写入" in tail and "klines.json 未改动" not in tail)
    if result.get("returncode") == 0 and wrote:
        # 下游时序对齐：EOD 门口还在等指数 / 正在跑时不要并发重建快照，
        # 板块 K 线已落盘，由 EOD 稍后的 ② build_snapshot 统一读取。
        from scheduler import eod_gate
        _day = str(ctx.get("trade_date") or "")[:10] or \
            eod_gate.cal.expected_eod_date().isoformat()
        if eod_gate.is_pending(_day):
            result["snapshot"] = {"skipped": "eod_gate_pending",
                                  "reason": "EOD 尚未落定，快照由 EOD 统一重建"}
        else:
            try:
                result["snapshot"] = _subprocess("jobs.build_snapshot", [],
                                                 {**ctx, "timeout": 600})
            except Exception as e:            # noqa: BLE001 补数成功不许被快照拖垮
                result["snapshot"] = {"ok": False, "reason": f"{type(e).__name__}: {e}"[:140]}
    return result


def h_sector_map(params: dict, ctx: dict) -> dict:
    """行业口径映射表刷新：从 EOD 拆出的独立低频任务。

    原在 EOD ⑤ 每周触发，一次抓 496 个东财行业成分股（1000+ 次 clist 请求），
    和盘后抓数挤在同一出口 IP 必撞限流。改到周日凌晨单独跑，脚本内部带成员
    快照增量复用（TTL 内不重抓），实际请求降到几十次。
    """
    g = _guard(ctx, "tools.build_flow_sector_map")
    if g:
        return g
    args = ["--force"] if params.get("force") else []
    return _subprocess("tools.build_flow_sector_map", args,
                       {**ctx, "timeout": int(params.get("timeout") or 1800)})


def h_pregen(params: dict, ctx: dict) -> dict:
    """独立产出任务：供自定义 job_defs 用（不占 7 个固定 job）。"""
    g = _guard(ctx, "pregen_chain", {"date": str(ctx.get("trade_date") or "")[:10]})
    if g:
        return g
    return pregen_chain(params, ctx)


def h_news_round(params: dict, ctx: dict) -> dict:
    g = _guard(ctx, "jobs.fetch_news")
    if g:
        return g
    # 检索档跟着配置页走：默认 none（固定源、零 Key），配了 Key 后自动切 search_api，
    # llm_websearch = LLM 服务端联网搜索直出 patch（对齐生产 WebSearch 方式）。
    provider = str(params.get("provider") or os.environ.get("SEARCH_PROVIDER") or "none")
    if provider.lower() == "llm_websearch":
        # 独立档：检索+判断合一在 news_websearch 内完成，传 --apply 即可，
        # 不走 fetch_news 的 --provider/--judge 参数。其余档位保持原路径字节不变。
        return _subprocess("jobs.news_websearch", ["--apply"], ctx)
    args = list(params.get("args") or ["--provider", provider, "--apply"])
    # 判断层对齐生产：只对确有增量、且标注到板块/个股的新闻落盘。
    # NEWS_JUDGE=0 可显式关掉（回退事实层直抓）；默认开，避免机械抓取跑偏。
    judge_env = (os.environ.get("NEWS_JUDGE") or "").strip().lower()
    judge_on = params.get("judge")
    if judge_on is None:
        judge_on = judge_env not in ("0", "false", "no", "off")
    if judge_on and "--judge" not in args:
        args = args + ["--judge"]
    return _subprocess("jobs.fetch_news", args, ctx)


def h_rumor_collect(params: dict, ctx: dict) -> dict:
    """市场小作文采集：每半小时一轮，落 inbox/rumors 审计副本。

    与 news_round 同档（LLM 联网搜索），但搜的是传闻/段子/未证实消息，
    写独立 inbox，不碰 news 事实层。all_days 与 news 一致——周末也有传闻发酵。
    """
    g = _guard(ctx, "jobs.rumor_collect")
    if g:
        return g
    return _subprocess("jobs.rumor_collect", [],
                       {**ctx, "timeout": int(params.get("timeout") or 240)})


def h_rumor_digest(params: dict, ctx: dict) -> dict:
    """市场小作文早报：读前一日 inbox，去重/分真伪/热度排序，出 md + json。

    早上 8:30 跑，此时当天采集（9:02 起）还没开始，必须整理昨天那一整天的
    轮次；否则会拿到空 inbox 出空报告。可用 params.date 显式覆盖（手工补跑）。
    """
    g = _guard(ctx, "jobs.rumor_digest")
    if g:
        return g
    day = str(params.get("date") or "")
    if not day:
        from datetime import datetime, timedelta, timezone
        day = (datetime.now(timezone(timedelta(hours=8))) - timedelta(days=1)).strftime("%Y-%m-%d")
    return _subprocess("jobs.rumor_digest", ["--date", day],
                       {**ctx, "timeout": int(params.get("timeout") or 180)})


def h_autotrade(params: dict, ctx: dict) -> dict:
    """自动交易（模拟记账）：A 档买点建仓 + 全部持仓止损，按 owner 逐个执行。

    每个用户的配置/持仓/峰值互相隔离，所以必须以其 owner 身份各跑一个子进程。
    未启用认证（或 db 未切）时沿用单用户语义：只跑 default。
    """
    g = _guard(ctx, "jobs.autotrade_daily")
    if g:
        return g
    base = []
    if params.get("date"):
        base += ["--date", str(params["date"])]
    if params.get("dry_run"):
        base.append("--dry-run")
    if params.get("buy_only"):
        base.append("--buy-only")
    if params.get("sell_only"):
        base.append("--sell-only")

    owners = [str(x).strip() for x in (params.get("owners") or []) if str(x).strip()]
    if not owners:
        owners = _autotrade_owners(ctx)
    results = {}
    for owner in owners:
        args = base + ["--owner", owner]
        r = _subprocess("jobs.autotrade_daily", args,
                        {**ctx, "timeout": int(params.get("timeout") or 180)})
        results[owner] = r
    ok = all(r.get("returncode") == 0 and not r.get("error")
             for r in results.values())
    return {"ok": ok, "owners": owners, "results": results}


def _autotrade_owners(ctx: dict) -> list[str]:
    """枚举有资格跑自动交易的用户 owner；失败时回落 default，绝不空跑。"""
    try:
        import auth
        from auth import UserStore
        from db.repository import get_repository
        import os
        if (os.environ.get("STORAGE_READ") or "files").strip().lower() != "db":
            return ["default"]                     # 文件档没有多用户，保持原语义
        store = UserStore(get_repository().connection)
        owners = store.list_active_owners()
        return owners or ["default"]
    except Exception:                              # noqa: BLE001  降级单用户，绝不让 EOD 断掉
        return ["default"]


def h_dragon(params: dict, ctx: dict) -> dict:
    """擒龙任务：按 mode 分盘后（建池+验证）与盘中（腾讯快照验证）。

    mode=daily   跑 jobs.dragon_daily（闸门一建池 + 闸门二验证）。
    mode=intraday 跑 jobs.dragon_intraday --slot {open|mid|close}（零东财请求）。
    盘中任务用交易日过滤（默认 all_days=False），节假日不跑。
    """
    g = _guard(ctx, "dragon", {"mode": params.get("mode")})
    if g:
        return g
    mode = str(params.get("mode") or "daily")
    if mode == "intraday":
        slot = str(params.get("slot") or "open")
        return _subprocess("jobs.dragon_intraday", ["--slot", slot],
                           {**ctx, "timeout": int(params.get("timeout") or 300)})
    # daily：依赖 EOD 当日快照与情绪，EOD 未完成时等（5 分钟轮询重试）。
    hold = _downstream_eod_gate(params, ctx, "15:45")
    if hold:
        return hold
    return _subprocess("jobs.dragon_daily", [],
                       {**ctx, "timeout": int(params.get("timeout") or 600)})


def h_screener_scan(params: dict, ctx: dict) -> dict:
    """全市场异动快照：盘后扫一次，供资金雷达取当日强势股。

    数据来自腾讯批量快照，零东财请求，可安全排在擒龙之后、雷达之前。
    产物 data/screener/{行情日期}.json。此前没有定时任务、全靠人工点
    /api/screener/scan，导致 15:55 的雷达常拿到 T-1 强势股（12-02 那次
    19:33 生成时当天快照 23:27 才补），现把这一步纳入调度链。
    """
    g = _guard(ctx, "screener.scan")
    if g:
        return g
    return _subprocess("screener", [],
                       {**ctx, "timeout": int(params.get("timeout") or 600)})


def h_framework_eval(params: dict, ctx: dict) -> dict:
    """买点评测：对关注池买点股 + 当日异动非卖点个股自动跑定价框架+风险评测。

    排在 EOD（含 ⑦b 关注买点评测）与异动扫描（15:52）之后。两次触发分工：
      · EOD ⑦b 只跑 --source focus（关注池买点股）；
      · 本任务跑 --source screener（异动个股，排除 sig='sell' 的卖点股），
        全量不截断，补齐异动模块的评测。
    同一只票若两边都命中，后跑的覆盖当天 trace，属预期行为（评测日期相同）。
    评测失败只记 detail，不影响上游任务。
    """
    g = _guard(ctx, "framework_eval")
    if g:
        return g
    source = str(params.get("source") or "screener")
    if source not in ("all", "focus", "screener"):
        source = "screener"
    args = ["--source", source]
    if params.get("date"):
        args += ["--date", str(params["date"])]
    if params.get("limit"):
        args += ["--limit", str(int(params["limit"]))]
    return _subprocess("jobs.build_framework_eval", args,
                       {**ctx, "timeout": int(params.get("timeout") or 1800)})


def h_flow_radar(params: dict, ctx: dict) -> dict:
    """板块资金雷达：按日聚合资金流 / 强势股 / 资讯催化，落盘一张因果表。

    排在 EOD、擒龙、事件巡检与全市场异动扫描之后跑（16:05），此时板块资金
    快照与当日强势股快照都已落定；--offline 仅用于人工重建，定时任务一律
    走三级回落的线上模式。线上模式若发现当天 screener 快照仍缺失，引擎端
    会现场补扫一次（见 engines/flow_radar._strength_index），不让时点错位
    再次产出 T-1 强势股。
    """
    g = _guard(ctx, "flow_radar", {})
    if g:
        return g
    # 下游时序对齐：资金雷达读当日板块快照/资金流，EOD 未完成时等。
    hold = _downstream_eod_gate(params, ctx, "16:05")
    if hold:
        return hold
    args = []
    if params.get("offline"):
        args.append("--offline")
    if params.get("date"):
        args += ["--date", str(params["date"])]
    return _subprocess("jobs.flow_radar", args,
                       {**ctx, "timeout": int(params.get("timeout") or 300)})


def h_tracking_review(params: dict, ctx: dict) -> dict:
    """跟踪期产出：真的去跑 jobs.tracking_review，不再只回报工作集。

    工作集仍然是「每次触发扫 tracking_plans」——新增持仓不需要新 job，
    这也是固定分桶的立身之本。真实取数与模型调用在子进程里做，
    主服务不会被一次慢检索拖住。
    """
    cad = params.get("cad") or "daily"
    only = str(params.get("code") or "").strip().lower()
    owner = str(params.get("owner") or "default").strip() or "default"
    # 后台 job 无 HTTP 上下文：先注入 owner，让 work_items 按该用户读方案。
    import auth
    tok = auth.current_owner.set(owner)
    try:
        # 按方案频率建出来的专属 job 会带 code，只跑这一只；
        # 分桶 job 没有 code，仍按 cad 扫工作集。
        items = work_items(None if only else cad, repo=ctx.get("repo"))
        if only:
            items = [i for i in items if i["code"] == only]
        g = _guard(ctx, "tracking_review", {"cad": cad, "code": only or None,
                                            "owner": owner, "items": len(items),
                                            "codes": [i["code"] for i in items][:20]})
        if g:
            return g
        if not items:
            return {"ok": True, "cad": cad, "items": 0, "owner": owner,
                    "note": f"cad={cad} 下没有启用的跟踪方案"}
        args = ["--code", only] if only else ["--cad", cad]
        if params.get("limit"):
            args += ["--limit", str(int(params["limit"]))]
        if params.get("force"):
            args.append("--force")
        if owner != "default":
            args += ["--owner", owner]
        r = _subprocess("jobs.tracking_review", args, ctx)
    finally:
        auth.current_owner.reset(tok)
    r.update({"cad": cad, "owner": owner, "items": len(items),
              "codes": [i["code"] for i in items][:20]})
    # 子进程 returncode 非 0 但仍有 JSON 汇总时，把汇总摊到 detail 顶层方便排查
    tail = (r.get("stdout_tail") or "").strip().splitlines()
    for line in reversed(tail):
        line = line.strip()
        if line.startswith("{"):
            try:
                r["summary"] = json.loads(line)
            except ValueError:
                pass
            break
    return r


def h_weekly_review(params: dict, ctx: dict) -> dict:
    return h_tracking_review({"cad": "weekly", **params}, ctx)


def h_quarterly_review(params: dict, ctx: dict) -> dict:
    return h_tracking_review({"cad": "quarterly", **params}, ctx)


def h_event_watch(params: dict, ctx: dict) -> dict:
    """event 类不是 cron 能覆盖的，靠 EOD 公告巡检，这里只做兜底记录。"""
    return _guard(ctx, "event_watch", {"note": "事件驱动，由 EOD 公告巡检触发"}) or {"ok": True}


def h_site_publish(params: dict, ctx: dict) -> dict:
    """T+1 收盘后发布「昨天」的股票历史页，并刷新 robots / sitemap。"""
    g = _guard(ctx, "site_publish", {"note": "T+1 16:10 公开 T 日个股历史页"})
    if g:
        return g
    return _subprocess("jobs.publish_static_site", [], ctx)


def h_focus_retry(params: dict, ctx: dict) -> dict:
    """关注池新鲜度补跑（16:30 / 18:30 / 20:30 各一次，幂等）。

    背景（2026-12-30 / 12-31 连续两日线上事故）：15:30 EOD 时当日指数日 K 常
    尚未落定，⑥ fetch_members 会显式失败（exit 2）并让 EOD 跳过 ⑦，避免用
    T-1 信号装当日壳。本任务在盘后多个时段检查关注池 signals_as_of 是否到达
    交易日历目标日：
      · 已到 → 秒退（零子进程）；
      · 未到 → fetch_daily(增量) → fetch_members --all → build_focus_pool
               → send_daily_notify；任一步未落定即停手，等下一时段再试。
    用 slot 去重（每个时段一次）且 catchup=False，避免重启补跑误触发。
    EOD 门口探测仍在等待/运行（eod_gate 状态 waiting/ready/running）时直接跳过，
    交给 EOD 自己跑完 ①⑥⑦⑩；本任务只做 EOD 失败或超限后的兜底。
    """
    if ctx.get("dry_run", True):
        return {"dry_run": True, "would_run": "focus_retry"}
    from scheduler import calendar as cal
    target = cal.expected_eod_date().isoformat()
    snap = os.path.join(data_paths.DATA_DIR, "snapshot")
    fp = os.path.join(snap, "focus_pool.json")

    def _sig_as_of() -> str:
        try:
            with open(fp, encoding="utf-8") as f:
                return str(((json.load(f) or {}).get("meta") or {}).get("signals_as_of") or "")[:10]
        except (OSError, ValueError):
            return ""

    def _cov_ok() -> tuple[bool, dict]:
        """逐只覆盖是否达标：优先 focus_pool.meta.coverage，其次 members/_coverage.json。

        两者都没有（升级前的旧池 / 测试夹具）时返回 True，退回只看 signals_as_of。
        """
        try:
            with open(fp, encoding="utf-8") as f:
                meta = (json.load(f) or {}).get("meta") or {}
            cov = meta.get("coverage")
            if isinstance(cov, dict) and cov.get("ok") is not None:
                return bool(cov.get("ok")), cov
        except (OSError, ValueError):
            pass
        try:
            with open(os.path.join(snap, "members", "_coverage.json"), encoding="utf-8") as f:
                cov = json.load(f) or {}
            if str(cov.get("date") or "")[:10] == target:
                return bool(cov.get("ok")), cov
        except (OSError, ValueError):
            pass
        return True, {}

    sig = _sig_as_of()
    cov_ok, cov_info = _cov_ok()
    if sig >= target and cov_ok:
        return {"ok": True, "skipped": "fresh", "signals_as_of": sig, "target": target}

    # 与 EOD 门口状态对齐：EOD 还在门口等指数（waiting）或正在运行（running）时
    # 不抢跑，落定后 EOD 自己会跑完 ①⑥⑦⑩。这里只做 EOD 失败/超限后的兜底。
    from scheduler import eod_gate
    st = eod_gate.load_state()
    if str(st.get("trade_date") or "")[:10] == target and st.get("status") in (
            "waiting", "ready", "running"):
        return {"ok": True, "skipped": "eod_gate_pending", "target": target,
                "eod_gate_status": st.get("status")}

    # 与 EOD 共用一把文件锁：上一时段/并发的 ⑥ 全量在限流下可能跑 20+ 分钟，
    # 不能让下一时段或 EOD 与补跑重叠并发。
    lock = eod_gate.acquire_lock()
    if lock is None:
        return {"ok": True, "skipped": "locked", "target": target}

    steps: list[dict] = []
    try:
        r1 = _subprocess("jobs.fetch_daily", [], {**ctx, "timeout": 600})
        steps.append({"step": "fetch_daily", **r1})
        r6 = _subprocess("jobs.fetch_members", ["--all"], {**ctx, "timeout": 2400})
        steps.append({"step": "fetch_members", **r6})
        if r6.get("returncode") != 0:
            return {"ok": False, "waiting": True, "target": target,
                    "signals_as_of": _sig_as_of(),
                    "reason": "成分股快照尚未落定，等下一时段自动重试", "steps": steps}
        r7 = _subprocess("jobs.build_focus_pool", [], {**ctx, "timeout": 600})
        steps.append({"step": "build_focus_pool", **r7})
        if r7.get("returncode") != 0:
            return {"ok": False, "waiting": True, "target": target,
                    "signals_as_of": _sig_as_of(),
                    "reason": "关注池汇总未通过新鲜度守卫", "steps": steps}
        new_sig = _sig_as_of()
        if new_sig < target:
            return {"ok": False, "waiting": True, "target": target, "signals_as_of": new_sig,
                    "reason": "汇总后 signals_as_of 仍未到目标日", "steps": steps}
        cov2_ok, cov2 = _cov_ok()
        if not cov2_ok:
            return {"ok": False, "waiting": True, "target": target, "signals_as_of": new_sig,
                    "reason": "逐只覆盖率未达标（个别股票仍停在 T-1）", "coverage": cov2,
                    "steps": steps}
        r10 = _subprocess("jobs.send_daily_notify", [], {**ctx, "timeout": 300})
        steps.append({"step": "send_daily_notify", **r10})
        ok = r10.get("returncode") == 0
        return {"ok": ok, "target": target, "signals_as_of": new_sig, "steps": steps,
                **({} if ok else {"reason": "盘后推送失败"})}
    finally:
        eod_gate.release_lock(lock)


JOB_HANDLERS: dict[str, Callable[[dict, dict], dict]] = {
    "noop": h_noop,
    "eod": h_eod,
    "sector_kline_retry": h_sector_kline_retry,
    "focus_retry": h_focus_retry,
    "sector_map": h_sector_map,
    "pregen": h_pregen,
    "news_round": h_news_round,
    "rumor_collect": h_rumor_collect,
    "rumor_digest": h_rumor_digest,
    "autotrade": h_autotrade,
    "dragon": h_dragon,
    "screener_scan": h_screener_scan,
    "framework_eval": h_framework_eval,
    "flow_radar": h_flow_radar,
    "tracking_review": h_tracking_review,
    "weekly_review": h_weekly_review,
    "quarterly_review": h_quarterly_review,
    "event_watch": h_event_watch,
    "site_publish": h_site_publish,
}

# 固定 job：数量恒定，新增标的只往表里插一行，不 add_job
FIXED_JOBS: tuple[dict, ...] = (
    # 周字段一律用**标准 crontab 口径**：0/7=周日、1=周一 … 5=周五。
    # 历史上这里按 APScheduler 的 0=Mon 写成 0-4，而 builtin 后端按标准 crontab
    # 解释，结果 builtin 下周五漏跑、周日空跑（已被交易日过滤吞掉，表现为
    # 每周少一天数据且不报错）。现已统一：本文件/接口/文档只用标准口径，
    # APScheduler 后端在 backends.crontab_to_apscheduler 里做一次映射。
    # 15:30 起每 5 分钟「门口探测」一次：先实时查沪深300 当日日 K 末根，
    # 未到交易日历目标日（指数日 K 常晚到 15:45~16:22）就本次跳过，5 分钟后再试；
    # 末根 == 目标日才跑完整 EOD（h_eod 内做状态机：waiting / running / done /
    # error / exhausted），截止 20:30 仍未落定或完整 EOD 连败 3 次 → 告警并停手。
    # dedupe=trade_day：同一交易日只占 job_runs 一行，waiting 状态允许下个时段
    # 重入（try_start 只锁 running/ok），done 后各时段秒退，不产生大量运行记录。
    {"id": "eod_close", "job_type": "eod", "cron": "*/5 15-20 * * 1-5",
     "params": {"start": "15:30", "deadline": "20:30", "max_runs": 3},
     "dedupe": "trade_day",
     "note": "盘后 EOD 管道：15:30 起门口探测指数日K，未落定每5分钟重试，落定后跑全量；20:30 上限并告警"},
    # 板块日 K 延迟补跑：EOD 15:30 的板块 K 线补齐若遇临时 DNS/SSL 故障会整批失败，
    # 脚本原子写保护会让 klines.json 停在旧日。18:30 再跑一次增量补齐，脚本幂等
    # （已最新板块跳过），无需额外网络预算即可自动捡回断档。
    {"id": "sector_kline_retry", "job_type": "sector_kline_retry", "cron": "30 18 * * 1-5",
     "params": {}, "note": "板块日K延迟补跑（18:30）：捡回 EOD 时段因临时网络故障漏掉的增量，幂等"},
    # 关注池新鲜度补跑：15:30 EOD 时当日指数日K常未落定（12-28 直到 16:22 才落定），
    # ⑥ 会显式失败并让 EOD 跳过 ⑦，防止用 T-1 信号装当日壳、⑩ 误发「今日无买点」。
    # 16:30/18:30/20:30 三个时段各检查一次，signals_as_of 已到目标日则秒退；
    # 未到则幂等补跑 fetch_daily → fetch_members --all → build_focus_pool → send_daily_notify。
    # dedupe=slot 让每个时段都能重试（trade_day 只会跑第一次）；catchup=False 避免
    # 白天重启服务时被当成「今天缺跑」立刻拉起 ⑥ 全量。
    {"id": "focus_retry", "job_type": "focus_retry", "cron": "30 16,18,20 * * 1-5",
     "params": {}, "dedupe": "slot", "catchup": False,
     "note": "关注池新鲜度补跑（16:30/18:30/20:30）：15:30 日K未落定时 EOD 跳过 ⑥⑦，这里自动补齐并推送；已最新则秒退"},
    # 行业口径映射表：从 EOD 拆出，周日凌晨 3 点单独跑。原在盘后和抓数一起跑，
    # 496 个行业的成分股翻页是全天最大突发（1000+ 次 clist），是东财限流主因之一。
    # all_days=True 绕开交易日过滤——周日本就不是交易日。
    # catchup=False：这是「周日 3 点」的错峰任务，不能按交易日追补。否则周五
    # 重启服务时，run_catchup 会把它当成「今天缺跑」立刻拉起，在工作日白天
    # 打出 1000+ 次 clist，既撞限流又毫无意义（2026-11-27 07:41 就这么跑过一次）。
    {"id": "sector_map_refresh", "job_type": "sector_map", "cron": "0 3 * * 0",
     "params": {}, "all_days": True, "catchup": False,
     "note": "行业口径映射表（东财BK→本地pt），周日凌晨错峰刷新，增量复用成员快照"},
    # 消息采集不走交易日日历：周末和节假日恰恰是政策、海外市场、公司公告的
    # 高发时段，周一开盘前必须已经在库里。all_days 会绕过 core 的交易日守卫。
    {"id": "news_half_hour", "job_type": "news_round", "cron": "0,30 9-23 * * *",
     "params": {}, "all_days": True,
     "note": "资讯增量，每天（含周末节假日）9:00-23:30 每半小时，覆盖盘后与海外消息"},
    # 市场小作文：与资讯同频但独立通道，搜传闻/段子/未证实消息，写 inbox/rumors，
    # 不碰 news 事实层。周末照跑（传闻常在周末发酵），错峰 +2 分钟避免与资讯撞 LLM 配额。
    {"id": "rumor_half_hour", "job_type": "rumor_collect", "cron": "2,32 9-23 * * *",
     "params": {}, "all_days": True,
     "note": "市场小作文采集，每天（含周末）9:02-23:32 每半小时，错峰 2 分钟避开资讯检索"},
    # 小作文早报：次日早上整理昨日采集，读当天 inbox 去重分真伪出 md+json。
    # 8:30 在盘前，赶在开盘前给到；all_days 保证周末也出（周末消息周一要能用）。
    {"id": "rumor_digest", "job_type": "rumor_digest", "cron": "30 8 * * *",
     "params": {}, "all_days": True, "catchup": False,
     "note": "市场小作文早报，每天 8:30 整理当日 inbox（含周末），去重/分真伪/热度Top3"},
    # 跟踪类不再用固定分桶：每只 active 方案在 tracking_jobs.sync_all() 里
    # 按自己的 frequency.rrule 注册一条 track-<code> 任务。分桶的触发时刻和
    # 方案 label 对不上（方案写周一 08:20，桶却是周五 16:25），留着会重复出期。
    # 15:50 在 EOD（15:30 起，约 8 分钟）之后，确保事件巡检读到当天新快照。
    {"id": "track_event", "job_type": "event_watch", "cron": "50 15 * * 1-5",
     "params": {}, "note": "事件维度兜底巡检（在 EOD 完成后）"},
    # 擒龙：盘后建池+验证排在 EOD（15:30 起约 8 分钟）与事件巡检之后。
    # 盘中三个时点只走腾讯快照，零东财请求；交易日过滤由 core 默认执行。
    # 下游时序对齐：EOD 门口等指数可能晚到 16:30+，本任务不再死钉在 15:45，
    # 改为 15:45 起每 5 分钟轮询（dedupe=trade_day 只占一行），
    # h_dragon 先查 eod_gate.is_done，EOD 未完成返回 waiting，完成后自动补跑。
    # 盘中三个时点（open/mid/close）不受影响，仍走 intraday 分支。
    {"id": "dragon_daily", "job_type": "dragon", "cron": "*/5 15-20 * * 1-5",
     "params": {"mode": "daily", "not_before": "15:45"},
     "note": "擒龙盘后：闸门二验证上一交易日潜龙 + 闸门一建今日潜龙池（等 EOD 完成后跑）"},
    {"id": "dragon_open", "job_type": "dragon", "cron": "35 9 * * 1-5",
     "params": {"mode": "intraday", "slot": "open"},
     "note": "擒龙盘中 09:35：腾讯快照查潜龙开盘晋级/破板（零东财请求）"},
    {"id": "dragon_mid", "job_type": "dragon", "cron": "0 10 * * 1-5",
     "params": {"mode": "intraday", "slot": "mid"},
     "note": "擒龙盘中 10:00：腾讯快照查潜龙晋级/破板（零东财请求）"},
    {"id": "dragon_close", "job_type": "dragon", "cron": "45 14 * * 1-5",
     "params": {"mode": "intraday", "slot": "close"},
     "note": "擒龙盘中 14:45：腾讯快照查潜龙尾盘晋级/破板（零东财请求）"},
    # 全市场异动快照：原来只有人工点 /api/screener/scan 才生成，导致资金雷达
    # 15:55 跑时经常只能回退 T-1 快照（12-02 19:33 生成时当天快照 23:27 才补）。
    # 现排在擒龙 15:45 / 事件巡检 15:50 之后 15:52 跑，纯腾讯快照零东财请求，
    # 耗时约 1~3 分钟，给后面的雷达留足 3 分钟缓冲。
    {"id": "screener_scan", "job_type": "screener_scan", "cron": "52 15 * * 1-5",
     "params": {}, "note": "全市场异动快照（腾讯源）：15:52 产出当日强势股，供 16:05 资金雷达使用"},
    # 买点评测（异动个股）：排在异动扫描 15:52 之后，对当日异动股跑定价框架+风险评测，
    # 落盘 framework_traces/{code}_{date}.json；关注池买点股已由 EOD ⑦b 评测。
    {"id": "framework_eval_anomaly", "job_type": "framework_eval", "cron": "58 15 * * 1-5",
     "params": {"source": "screener"},
     "note": "买点评测（异动模块）：15:58 对当日量能异动个股自动跑评测并留存日期"},
    # 资金雷达挪到 16:05：EOD 15:30、擒龙 15:45、事件巡检 15:50、
    # 异动快照 15:52 之后，确保强势股快照与资金流同日，不再 T-1。
    # 资金雷达 16:05 起每 5 分钟轮询：h_flow_radar 先查 eod_gate.is_done，
    # EOD 未完成返回 waiting，完成后下个 5 分钟时段自动补跑；确保强势股快照与
    # 板块资金流同日，不再 T-1。dedupe=trade_day 只占一行。
    {"id": "flow_radar", "job_type": "flow_radar", "cron": "*/5 15-20 * * 1-5",
     "params": {"not_before": "16:05"},
     "note": "板块资金雷达（16:05 起）：资金流+强势股+资讯催化 → 每日一张因果表（等 EOD 完成后跑）"},
    # 公开静态页发布：T+1 16:10 才把 T 日个股数据追加进股票永久页，
    # 保证公开页面永远是「昨天的」，会员/应用侧领先一个完整交易日。
    {"id": "site_publish", "job_type": "site_publish", "cron": "10 16 * * 1-5",
     "params": {}, "note": "公开静态页发布（16:10）：公开 T-1 及更早个股历史页并刷新 sitemap"},
)

__all__ = ["JOB_HANDLERS", "FIXED_JOBS", "CAD_BUCKETS", "work_items"]
