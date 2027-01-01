"""EOD 一键编排：抓数 -> 快照 -> 提醒

用法：
    python -m jobs.eod                 # 完整管道（默认）
    python -m jobs.eod --skip-fetch    # 跳过抓取，只用本地数据重建快照（离线调试用）
    python -m jobs.eod --force-fetch   # 强制重抓全部标的（补历史时用）
    python -m jobs.eod --skip-research # 跳过个股研究档案生成（首次生成较慢）
    python -m jobs.eod --force-members # 强制重算全部行业成分股快照（默认复用当日缓存）

退出码：0 成功 / 1 抓取失败但快照可用 / 2 管道中断
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime

from data_paths import DATA_DIR
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = DATA_DIR
SNAP = os.path.join(DATA, "snapshot")
LOG_DIR = os.path.join(DATA, "logs")
ALERT_FILE = os.path.join(SNAP, "alerts.json")

sys.path.insert(0, HERE)
from config import universe  # noqa: E402


def log(msg, fh=None):
    line = f"[{datetime.now():%H:%M:%S}] {msg}"
    print(line, flush=True)
    if fh:
        fh.write(line + "\n")
        fh.flush()


def run_rc(cmd: list[str], fh, title: str) -> int:
    """执行子任务：实时透传输出，同时写入 EOD 日志，返回真实退出码。

    退出码 3 有特殊含义（由 ①/⑥ 返回）：逐只覆盖率未达 100%，属于「数据未齐、
    等下次重试」而不是异常失败。调用方据此整批停手并返回 3 给调度器。

    以前用 capture_output=True 攒完再一次性打印，⑥ 全量跑 20 分钟时终端看起来
    像卡死（其实子进程正在刷 [n/124]）。现在逐行透传，进度实时可见。
    PYTHONUNBUFFERED=1 保证子进程 print 不攒在管道缓冲里。
    """
    log(f"[RUN] {title}", fh)
    t = time.time()
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    p = subprocess.Popen(
        cmd, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1, env=env,
    )
    tail: list[str] = []
    try:
        assert p.stdout is not None
        for line in p.stdout:
            line = line.rstrip("\r\n")
            tail.append(line)
            if len(tail) > 15:
                tail.pop(0)
            if line.strip():
                print("   " + line, flush=True)
                fh.write("   " + line + "\n")
                fh.flush()
        rc = p.wait()
    except KeyboardInterrupt:
        # Ctrl-C 时一并停掉子进程，别留孤儿在后台继续烧请求
        p.terminate()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
        fh.flush()
        fh.close()
        raise
    if rc != 0:
        for line in tail:
            print("   ! " + line, flush=True)
            fh.write("   ! " + line + "\n")
        fh.flush()
        hint = "（数据未齐，等待重试）" if rc == 3 else ""
        log(f"[FAIL] {title} 失败（exit {rc}{hint}，{time.time() - t:.1f}s）", fh)
        return rc
    log(f"[OK] {title} 完成（{time.time() - t:.1f}s）", fh)
    return 0


def run(cmd: list[str], fh, title: str) -> bool:
    """执行子任务并返回是否成功（0 → True）。需要区分 exit 3 的调用方用 run_rc。"""
    return run_rc(cmd, fh, title) == 0


def build_alerts() -> dict:
    """把自选 + 持仓在近 14 天内触发的信号整理成提醒清单"""
    sig_path = os.path.join(SNAP, "signals.json")
    if not os.path.exists(sig_path):
        return {"generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "items": []}
    signals = json.load(open(sig_path, encoding="utf-8"))

    watch = {c for c, _ in universe.watch_items()}   # 以用户清单为准，前端增删后自动生效
    hold = set(universe.hold_codes())          # 以用户清单为准，前端增删后自动生效
    nms = universe.names()

    # 以全市场最新交易日为基准，回溯 14 个自然日
    latest = max((s["date"] for s in signals), default=None)
    cutoff = None
    if latest:
        from datetime import timedelta
        cutoff = (datetime.strptime(latest, "%Y-%m-%d") - timedelta(days=14)).strftime("%Y-%m-%d")

    items = []
    for s in signals:
        scope = "holding" if s["code"] in hold else ("watchlist" if s["code"] in watch else None)
        if not scope:
            continue
        if cutoff and s["date"] < cutoff:
            continue
        items.append({
            "code": s["code"], "name": s.get("name") or nms.get(s["code"], s["code"]),
            "type": s["type"], "date": s["date"], "sub": s.get("sub"),
            "price": s.get("price"), "pivot": s.get("pivot"), "stop": s.get("stop"),
            "quality": s.get("quality"), "grade": s.get("grade"),
            "scope": scope,
            "text": ("买点 " + (s.get("sub") or "")
                     + f" · 质量{s.get('quality', '-')}分({s.get('grade', '-')})"
                     + (f" · 止损 {s.get('stop')}" if s.get("stop") else ""))
                    if s["type"] == "buy"
                    else "放量跌破 60 日最低收盘（离场信号）",
        })
    items.sort(key=lambda x: (x["date"], -(x.get("quality") or 0)), reverse=True)
    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "base_date": latest,
        "window_days": 14,
        "count": len(items),
        "items": items,
    }


def main(argv=None) -> int:
    argv = argv or []
    skip_fetch = "--skip-fetch" in argv
    force_fetch = "--force-fetch" in argv
    force_members = "--force-members" in argv
    skip_research = "--skip-research" in argv

    os.makedirs(LOG_DIR, exist_ok=True)
    fh = open(os.path.join(LOG_DIR, f"eod-{datetime.now():%Y-%m-%d}.log"), "a", encoding="utf-8")
    t0 = time.time()
    log("=" * 66, fh)
    log("EOD 管道开始", fh)

    # ⓪ 板块骨架自愈：仓库自带静态种子，网络可用时每周从线上申万列表刷新一次
    #    代码/名称；种子缺失或从未在线刷新过则立即重建，保证 ① 抓取能把 124 个
    #    申万二级行业纳入。本步失败不阻断主流程（② 已有缺文件容错）。
    meta_path = os.path.join(DATA, "raw", "sectors_meta.json")
    stamp_path = os.path.join(DATA, "cache", "sectors_meta_refreshed.json")
    stale = (not os.path.exists(meta_path)) or (not os.path.exists(stamp_path))
    if not stale:
        try:
            stale = (datetime.now() - datetime.fromtimestamp(os.path.getmtime(stamp_path))).days >= 7
        except Exception:
            stale = True
    if stale:
        run([sys.executable, "-m", "tools.rebuild_sectors_meta"], fh, "⓪ 重建申万二级板块骨架")
    else:
        log("○ 申万板块骨架 7 天内已刷新，跳过", fh)

    # ⓪′ 板块日K每日增量（东财 BK 轻量抓 + 静态种子全量兜底）：
    #    落后市场最新交易日 1~7 天的板块 → 只抓东财最近 12 根合并（约 124 次小请求、
    #    串行 0.3s 间隔），确保板块 K 线 T+0 更新，阶段切换当天可见；
    #    落后 >7 天或历史不足 → 种子优先全量补齐（零网络），种子未覆盖才抓东财 500 根。
    #    11-25 事故：旧逻辑把「落后 1 天」当「已最新」跳过，导致板块数据停在 11-24、
    #    阶段切换结果不刷新；现在落后 >1 天会打 [WARN]，防悄悄停更。
    #    必须在 ② 快照之前：快照要读补齐后的 klines.json 才能算出板块阶段与图表。
    if skip_fetch:
        log("○ 跳过板块日K补齐（--skip-fetch）", fh)
    else:
        run([sys.executable, "-m", "jobs.fetch_sector_klines"], fh, "⓪′ 补齐板块日K（静态种子优先）")

    fetch_ok = True
    if skip_fetch:
        log("○ 跳过抓取（--skip-fetch）", fh)
    else:
        cmd = [sys.executable, "-m", "jobs.fetch_daily"]
        if force_fetch:
            cmd.append("--force")
        fetch_rc = run_rc(cmd, fh, "① 抓取行情与情绪")
        if fetch_rc == 3:
            # 2027-01-01 逐只覆盖率口径：剔除全天停牌后仍有股票末根停在 T-1，
            # 整批停手（不建快照、不跑 ⑥⑦⑩），给调度器返回 3=数据未齐，等下次重试。
            log("[WAIT] ① 股票池逐只覆盖未达 100%（剔除全天停牌后仍有股票停在 T-1）；"
                "整批停手，等下次 5 分钟重试", fh)
            fh.close()
            return 3
        if fetch_rc != 0:
            # 2026-12-30 事故：15:30 腾讯指数日 K 尚未落定，① 失败后无任何
            # 自动补跑，⑧ 又用旧快照覆盖 T-1 盈亏，T 日整天空白。盘后上游
            # 落定有滞后，等 90s 幂等重抓一次（已最新自动跳过，只补缺口），
            # 仍失败则由 ⑧ 的快照日期守卫兜住，绝不覆盖历史。不新增调度位。
            log("  抓取失败，等待 90s 后延迟重抓一次 …", fh)
            time.sleep(90)
            fetch_rc = run_rc(cmd, fh, "①-retry 抓取行情与情绪（延迟重抓）")
            if fetch_rc == 3:
                log("[WAIT] ①-retry 后逐只覆盖仍未达 100%；整批停手，等下次 5 分钟重试", fh)
                fh.close()
                return 3
        fetch_ok = fetch_rc == 0
        if not fetch_ok:
            log("  抓取仍未成功，继续用本地数据构建快照；⑧ 将校验快照日期，滞后则拒绝记账", fh)

        # ①′ 情绪补抓：① 里东财接口遇熔断时 sentiment.json 会停在前一交易日，
        #     ② 直接把它写进 market.json，前端「市场统计」就悄悄显示昨天的涨跌家数。
        #     --sentiment-only 自带日期校验与有限重试，已是当日则秒退。
        run([sys.executable, "-m", "jobs.fetch_daily", "--sentiment-only"],
            fh, "①′ 市场情绪补抓")

    snap_ok = run([sys.executable, "-m", "jobs.build_snapshot"], fh, "② 构建阶段/关键点快照")
    if not snap_ok:
        log("[FAIL] 快照构建失败，管道中止", fh)
        fh.close()
        return 2

    log("[RUN] ③ 生成提醒清单", fh)
    alerts = build_alerts()
    os.makedirs(SNAP, exist_ok=True)
    json.dump(alerts, open(ALERT_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    log(f"[OK] 提醒 {alerts['count']} 条（基准日 {alerts.get('base_date')}） -> {ALERT_FILE}", fh)
    for a in alerts["items"][:6]:
        log(f"   · {a['name']}({a['code']}) {a['date']} {a['text']}", fh)

    # ④ 全市场「代码->名称」表：全局搜索靠它覆盖新股 / 科创板 / 北交所，
    #    每周刷新一次即可（约 8 秒）；失败不影响 EOD 主流程。
    names_path = os.path.join(SNAP, "stock_names.json")
    stale = True
    if os.path.exists(names_path):
        try:
            stale = (datetime.now() - datetime.fromtimestamp(os.path.getmtime(names_path))).days >= 7
        except Exception:
            stale = True
    if stale:
        run([sys.executable, "-m", "tools.build_stock_names"], fh, "④ 刷新全市场股票名称表")
    else:
        log("○ 股票名称表 7 天内已更新，跳过", fh)

    # ⑤ 行业口径映射表的刷新已拆成独立 job（sector_map_refresh，每周日凌晨 3 点）。
    #    原因：它要抓 496 个东财行业的成分股，是全天最大的单次请求突发（曾达
    #    1000+ 次 clist），和盘后 EOD 挤在同一出口 IP 会直接触发东财限流。
    #    这里只在映射表完全缺失（首次部署 / 文件损坏）时兜底重建一次，保证 ⑥
    #    有输入；正常情况一律跳过，由独立 job 低频错峰维护。
    map_path = os.path.join(SNAP, "flow_sector_map.json")
    if not os.path.exists(map_path):
        log("! 行业口径映射表缺失，EOD 兜底重建（应配置 sector_map_refresh 独立任务）", fh)
        run([sys.executable, "-m", "tools.build_flow_sector_map"], fh, "⑤ 兜底重建行业口径映射表")
    else:
        log("○ 行业口径映射表由独立任务 sector_map_refresh 维护，EOD 跳过", fh)

    # ⑥ 行业成分股阶段快照：成员源已切到东财申万 496 个 BK 的全量成分股
    #    （exact + 三级 parent 反查汇总到 124 个 pt，含科创板/北交所/次新股）。
    #    以前这一步只在手动执行 jobs/fetch_members 或前端首次下钻时生成，
    #    EOD 不刷新，导致板块下钻/行业异动/搜索行业标签长期滞后。
    #    必须在 ⑤ 之后：本步直接读 ⑤ 产出的 flow_sector_map.json / flow_members.json。
    #    全量约 6~10 分钟，单行业失败会保留旧快照，不中断主流程。
    #    默认不加 --force：fetch_members 自带「当日 as_of 已算过就跳过」的断点续跑，
    #    新交易日 as_of 变化会自动重算；只有显式 --force-members 才强刷（补历史/改口径用）。
    #    这样同日重跑（失败重试、手动补跑）只补缺的行业，不会每次都烧 20 分钟。
    members_ok = True
    if skip_fetch:
        log("○ 跳过成分股阶段快照（--skip-fetch）", fh)
    else:
        cmd = [sys.executable, "-m", "jobs.fetch_members", "--all"]
        if force_members:
            cmd.append("--force")
        members_rc = run_rc(cmd, fh, "⑥ 刷新行业成分股阶段快照（东财申万全量）")
        if members_rc == 3:
            # 逐只覆盖未达 100%（剔除全天停牌后仍有成员停在 T-1）：整批停手。
            # 旧结果全部保留（⑥ 未达标行业不会写覆盖达标快照，⑦ 不会跑），
            # 返回 3=数据未齐，交下一次 5 分钟重试或 focus_retry 补跑。
            log("[WAIT] ⑥ 成分股逐只覆盖未达 100%（剔除全天停牌后仍有成员末根停在 T-1）；"
                "整批停手：跳过 ⑦/⑦b/⑧b/⑩ 及后续步骤，保留旧结果，等下次重试", fh)
            fh.close()
            return 3
        members_ok = members_rc == 0
        if not members_ok:
            # 2026-12-30 / 12-31 连续两日事故：15:30 指数当日日K未落定，⑥ 的
            # as_of 锚点停在 T-1，124 行业全部 [cached] 跳过，⑦ 却照常用 T-1
            # 信号写当日关注池，⑩ 按当日过滤后发「今日无买点」。现在 ⑥ 遇
            # 数据未落定会显式失败（exit 2），这里必须连锁跳过依赖 ⑦ 的步骤，
            # 保留旧关注池，交给 focus_retry（16:30/18:30/20:30）自动补跑。
            log("[FAIL] ⑥ 成分股快照未更新到目标交易日（多为 15:30 指数日 K 尚未落定）；"
                "跳过 ⑦ 关注池 / ⑦b 买点评测 / ⑧b 自动交易 / ⑩ 推送，"
                "避免用 T-1 信号装当日壳；由 focus_retry 自动补跑", fh)

    # ⑦ 全市场关注池：把 ⑥ 产出的 5109 只成分股阶段/关键点信号汇总、筛选、
    #    排序成「今天值得关注的股票」，写 focus_pool.json 供 /api/signals 读取。
    #    必须在 ⑥ 之后（本步直接读 members/*.json）。约 7 秒，其中对入选的
    #    80 只补精确信号字段与图表缓存。--skip-fetch 是「只用本地数据重建快照」
    #    的离线调试模式，此时跳过 ⑦，避免用不回填行情的池子覆盖正式关注池。
    #    以前关注页读的是 build_snapshot.py 对 klines.json 里 62 只历史股票
    #    算出的 signals.json，池子自指闭环、永远不新增，已由本步取代。
    focus_ok = False
    if skip_fetch:
        log("○ 跳过全市场关注池汇总（--skip-fetch，不覆盖正式池）", fh)
    elif not members_ok:
        log("○ 跳过全市场关注池汇总（⑥ 未更新到目标交易日，不覆盖正式池）", fh)
    else:
        focus_ok = run([sys.executable, "-m", "jobs.build_focus_pool"], fh,
                       "⑦ 汇总全市场关注池")
        if not focus_ok:
            log("[FAIL] ⑦ 关注池新鲜度守卫拦截或汇总失败；保留旧 focus_pool.json，"
                "由 focus_retry 自动重试", fh)

    # ⑦b 买点评测：紧跟 ⑦ 关注池，对当天出现买点的股票自动跑「定价框架 + 风险」评测。
    #     评测结果落 data/reports/framework_traces/{code}_{date}.json，带评测日期，
    #     同一只股票多天结果按日期倒序留档，供关注页「买点评测」tab 查历史。
    #     单只失败只记日志、不中断 EOD；异动模块的评测由 screener 任务之后单独触发。
    if skip_fetch:
        log("○ 跳过买点评测（--skip-fetch 离线模式）", fh)
    elif not focus_ok:
        log("○ 跳过买点评测（⑦ 关注池未更新，不用 T-1 池跑评测）", fh)
    else:
        run([sys.executable, "-m", "jobs.build_framework_eval", "--source", "focus"],
            fh, "⑦b 买点评测（关注池买点股 · 定价框架+风险）")

    # ⑧ 持仓每日盈亏：读 ② 刚产出的收盘快照，把今天的「当日盈亏 / 累计盈亏」
    #    落一条到 data/portfolio/pnl_daily.json，供持仓页看连续每日盈亏。
    #    一天一条、同日重跑覆盖；不依赖 ⑥⑦，也不需要联网。
    run([sys.executable, "-m", "jobs.snapshot_pnl"], fh, "⑧ 记录持仓每日盈亏快照")

    # ⑧b 自动交易（模拟记账）：读 ⑦ 的关注池 A 档买点按收盘价建仓（分组 MM-DD买点），
    #     再对全部持仓做止损检查（成本 −N% 或 峰值收益率回撤 N 个百分点）。
    #     开关在 data/portfolio/autotrade.json，默认关；关着时 job 秒退。
    #     注意：当天新建仓不在 ② 的 holdings.json 里 → 无当日收盘价 → 止损自动跳过，
    #     符合「当天建仓、次日起盯止损」。
    if skip_fetch:
        log("○ 跳过自动交易（--skip-fetch 离线模式，避免用旧关注池误建仓）", fh)
    elif not focus_ok:
        log("○ 跳过自动交易（⑦ 关注池未更新，避免用旧池建仓/止损）", fh)
    else:
        run([sys.executable, "-m", "jobs.autotrade_daily"], fh, "⑧b 自动交易（建仓+止损）")

    # ⑨ 个股研究档案：持仓全量 + 关注池质量分 Top20 常驻生成六章 md，
    #    其余关注股在页面点开时按需生成；每天巡检已有档案的重大公告指纹，
    #    命中变化即重建（不占日配额）。首次生成较慢（每只要写 2500+ 字），
    #    之后只做增量检查。--skip-research 可跳过这一步单独排查。
    if skip_research:
        log("○ 跳过个股研究档案（--skip-research）", fh)
    else:
        run([sys.executable, "-m", "jobs.build_research"], fh,
            "⑨ 生成 / 巡检个股研究档案")

    # ⑩ 盘后买点推送：取 ⑦ 当日买点 + ⑦b 买点评测，按用户订阅发邮件 / Webhook。
    #     只读取现成结果、按「日期+owner+通道」去重；SMTP 或网络失败只记日志，
    #     不影响 EOD 主流程与退出码。
    if skip_fetch:
        log("○ 跳过盘后消息推送（--skip-fetch 离线模式）", fh)
    elif not focus_ok:
        log("○ 跳过盘后消息推送（⑦ 关注池未更新，不发『今日无买点』）", fh)
    else:
        run([sys.executable, "-m", "jobs.send_daily_notify"], fh,
            "⑩ 盘后买点推送（邮件 / Webhook）")

    # ⑪ 末根收盘价复核：①③⑦ 任一步在盘中跑过，都可能把当日盘中价写进
    #     raw/klines.json 或 charts 缓存，之后因「日期已最新」被增量判断跳过。
    #     用腾讯批量行情拿当日定稿收盘价核对并整段重算偏差股缓存，
    #     保证前/后/不复权三口径末根一致。失败只记日志，不影响 EOD 退出码。
    if skip_fetch:
        log("○ 跳过末根收盘价复核（--skip-fetch 离线模式）", fh)
    else:
        run([sys.executable, "-m", "jobs.verify_close", "--fix"], fh,
            "⑪ 末根收盘价复核")

    # ⑫ 相似曲线分组：在 ⑪ 复核完图表缓存之后跑，遍历当天异动池、把走势相近的
    #     股票按代表股星形分组成 data/similar_curves/<date>.json，供异动页第三视角读。
    #     优先读缓存、缺失的限量补抓，失败只记日志，不影响 EOD 退出码。
    if skip_fetch:
        log("○ 跳过相似曲线分组（--skip-fetch 离线模式）", fh)
    else:
        run([sys.executable, "-m", "jobs.build_similar_curves"], fh,
            "⑫ 相似曲线分组（当天异动池）")

    # ⑬ 公开静态页：只读取现成落盘结果归档/渲染到待发布区；
    #    日快照当天公开，股票永久页由 T+1 16:10 的 site_publish 任务发布（只含 T-1 及更早）。
    #    失败只记日志，不影响 EOD 主流程与退出码。
    run([sys.executable, "-m", "jobs.build_static_site"], fh,
        "⑬ 公开静态页（归档 + 待发布区）")

    # ⑭ 概念/题材数据：东财 t:3 清单 + Top30 活跃概念成分股/日K + 反查索引。
    #    与申万行业完全隔离，只读缓存时零网络；上游熔断时自动跳过，不影响 EOD 退出码。
    #    全量 576 概念由独立命令 `python -m jobs.build_concepts --full` 错峰维护。
    run([sys.executable, "-m", "jobs.build_concepts", "--top", "30"], fh,
        "⑭ 概念/题材清单与活跃概念快照")

    log(f"EOD 管道结束，总耗时 {time.time() - t0:.1f}s", fh)
    fh.close()
    # ⑥ 未落定（exit 2）同样判 EOD 未成功：否则调度器记 ok、catchup 也不再
    # 补跑，且失败通知被吞。退出码 1 让 job_runs 标记 error 并触发告警。
    return 0 if (fetch_ok and members_ok) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
