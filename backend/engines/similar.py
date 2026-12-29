"""相似曲线：当天异动池全池扫描 + 代表股星形分组（纯函数，零第三方依赖）。

设计口径（2026-12-26 确认）：
  1. 归一化收盘只用于「算相似」和分组卡缩略图；主视图是各股自己的真实 K 线，
     由 /api/compare 的 ohlc_raw 提供，本模块不做价格统一化展示。
  2. 锚点对齐：以「最近一天」（异动日 date，或全池最后一根共同交易日）为启动
     比较点，取 ≤ 锚点的最近 window 个交易日组成统一日历，每只按日期映射到
     这条 axis（缺口 None，不插值）。锚点日没有有效收盘的股票直接排除。
     DTW 压缩后最后有效点即锚点日，两端天然锁在同一天。
  3. 方向门槛：由同源前复权收盘的 T vs T-1 判定当天涨跌（缺前收回退异动列表
     chg），只有同涨或同跌的股票之间才能算相似；平盘 / 无方向不参与。
     按方向分桶后再粗筛精算，_group 再加一道方向硬约束。
  4. 两级筛查：先用降采样指纹做全对粗筛，每只只留 Top N 邻居，再对候选对跑
     compare.pair_similarity 的融合打分（与人工比对同一口径）。异动池可能到
     300 只，全对 DTW 会在同步请求里跑几千万格，不能这么干。
  5. 分组是「代表股 + 星形约束」：成员必须和代表股的融合分 ≥ 阈值，避免
     A 像 B、B 像 C 的链式粘连把几十只串成一组；贪心分配、组内不重复。
  6. 形态描述由代表股序列的规则特征生成，不调 LLM、不给涨跌预测。

无 numpy/scipy：全部为纯 Python，输入是上游取好的 screener items 与 chart payload。
"""
from __future__ import annotations

from engines.compare import (DEFAULT_WINDOW, MAX_POINTS, MIN_VALID,
                             CompareParamError, _clip, _normalized,
                             _zscore, pair_similarity, pearson,
                             series_from_chart)

MIN_WINDOW = 20
# 相似曲线回看档位（人工比对 /api/compare 仍是 60/120/250 白名单）：
# 20、40 用于看最近一段的形态，和锚点日方向门槛是同一份前复权 K 线。
SIM_WINDOW_CHOICES = (20, 40, 60, 120, 250)
FLAT_EPS = 0.0             # 严格按涨跌方向：|当日涨跌| ≤ 此值（%）视为平盘
DIRECTIONS = ("up", "down")
DEFAULT_THRESHOLD = 75.0
MIN_THRESHOLD, MAX_THRESHOLD = 40.0, 95.0
DEFAULT_TOP_NEIGHBORS = 6
COARSE_CUT = 0.75
FP_SIZE = 16
MAX_GROUP = 8             # 与比对抽屉一次最多 8 只一致
MAX_GROUPS = 12
MIN_GROUP = 2


def validate_similar_params(window=DEFAULT_WINDOW, threshold=DEFAULT_THRESHOLD,
                            min_group=MIN_GROUP, max_group=MAX_GROUP,
                            max_groups=MAX_GROUPS):
    """校验并归一化参数；非法抛 CompareParamError，路由层统一转 400。"""
    def num(v, label, lo, hi, cast=int):
        try:
            x = cast(v)
        except (TypeError, ValueError) as e:
            raise CompareParamError(f"{label} 必须是数字") from e
        if x < lo or x > hi:
            raise CompareParamError(f"{label} 仅支持 {lo}~{hi}")
        return x
    return (num(window, "window", MIN_WINDOW, MAX_POINTS),
            num(threshold, "threshold", MIN_THRESHOLD, MAX_THRESHOLD, float),
            num(min_group, "min_group", 2, MAX_GROUP),
            num(max_group, "max_group", 2, MAX_GROUP),
            num(max_groups, "max_groups", 1, 50))


def _fingerprint(values, size=FP_SIZE):
    """z-score 后等距重采样，粗筛用短指纹而不是整段 60~250 点。"""
    z, _ = _zscore(values)
    if len(z) < 2:
        return []
    return [z[round(k * (len(z) - 1) / (size - 1))] for k in range(size)]


def _shape_label(close_idx, vol):
    """代表股序列 → 规则形态短语，只描述已发生的形状。"""
    vals = [v for v in close_idx if v is not None]
    if len(vals) < 5:
        return "样本不足"
    n = len(vals)
    chg = vals[-1] / vals[0] - 1 if vals[0] else 0.0
    peak, dd = vals[0], 0.0
    for v in vals:
        peak = max(peak, v)
        dd = max(dd, (peak - v) / peak if peak else 0.0)
    q = max(1, n // 4)
    early = sum(vals[:q]) / q
    late = sum(vals[-q:]) / q
    tail = late / early - 1 if early else 0.0
    hot = [v for v in (vol or []) if v is not None]
    burst = sum(1 for v in hot if v > 1.5) / len(hot) if hot else 0.0
    amp = "放量" if burst > 0.25 else ("缩量" if burst < 0.06 else "")
    if abs(chg) < 0.04 and dd < 0.15:
        return amp + "窄幅横盘整理"
    if chg > 0.08 and tail > 0:
        return amp + "持续上行"
    if chg > 0.08:
        return amp + "冲高后回吐"
    if chg < -0.08 and tail < 0:
        return amp + "持续下行"
    if chg < -0.08:
        return amp + "探底后修复"
    if dd > 0.15 and tail > 0.02:
        return amp + "回踩后再上行"
    return amp + "区间震荡"


def _anchor_change(s, anchor):
    """锚点日相对上一个有效收盘的涨跌（%）；缺锚点 K 线 / 前收返回 None。"""
    dates, close = s["dates"], s["close"]
    i = len(dates) - 1
    while i >= 0 and anchor and dates[i] > anchor:
        i -= 1
    if i < 0 or (anchor and dates[i] != anchor):
        return None
    c = close[i]
    if c is None or c <= 0:
        return None
    prev = next((close[j] for j in range(i - 1, -1, -1)
                 if close[j] is not None and close[j] > 0), None)
    return (c / prev - 1.0) * 100.0 if prev else None


def _axis_dates(series_list, window, anchor):
    """统一交易日历：≤ 锚点日的并集日期，取最近 window 个交易日。"""
    dates = sorted({d for s in series_list for d in s["dates"]})
    if anchor:
        dates = [d for d in dates if d <= anchor]
    return dates[-window:]


def _on_axis(s, axis):
    """把单只序列按日期搬到统一日历，缺口 None（不插值）。"""
    pos = {d: i for i, d in enumerate(axis)}
    keys = ("close", "open", "low", "high", "volume", "turnover", "vol_ratio")
    out = {k: [None] * len(axis) for k in keys}
    out["dates"] = list(axis)
    out["code"], out["name"] = s["code"], s["name"]
    for i, d in enumerate(s["dates"]):
        j = pos.get(d)
        if j is None:
            continue
        for k in keys:
            out[k][j] = s[k][i]
    return out


def _prepared(pool, charts, window, anchor=None):
    """池子 → 锚点对齐、带方向标签的有效序列与排除名单。不插值、不越锚点。"""
    raw, excluded = {}, []
    for row in pool or []:
        if not isinstance(row, dict):
            continue
        code = str(row.get("code") or "").strip().lower()
        if not code:
            continue
        payload = (charts or {}).get(code)
        if not payload:
            excluded.append({"code": code, "name": row.get("name") or code,
                             "reason": "暂无图表缓存"})
            continue
        raw[code] = (row, series_from_chart(payload))
    axis = _axis_dates([s for _, s in raw.values()], window, anchor)
    anchor_used = anchor or (axis[-1] if axis else None)
    if not axis or (anchor and axis[-1] != anchor):
        for code, (row, _) in raw.items():
            excluded.append({"code": code, "name": row.get("name") or code,
                             "reason": "锚点日无K线"})
        return {}, excluded, 0, axis
    prepared, flat = {}, 0
    need = max(10, int(window * 0.7))
    for code, (row, s) in raw.items():
        name = row.get("name") or s["name"] or code
        hit = lambda reason: excluded.append({"code": code, "name": name,
                                             "reason": reason})
        m = _on_axis(s, axis)
        if anchor_used and m["close"][-1] is None:
            hit("锚点日无K线")
            continue
        chg = _anchor_change(s, anchor_used)
        if chg is None:
            v = row.get("chg")
            try:
                chg = float(v) if v is not None else None
            except (TypeError, ValueError):
                chg = None
        if chg is None:
            hit("锚点日无明确方向")
            continue
        direction = "up" if chg > FLAT_EPS else ("down" if chg < -FLAT_EPS else "flat")
        if direction == "flat":
            flat += 1
            hit("锚点日平盘")
            continue
        valid = sum(1 for v in m["close"] if v is not None)
        if valid < need:
            hit(f"有效交易日不足（{valid}/{window}）")
            continue
        m["close_idx"] = _normalized(m["close"])
        m["valid"] = valid
        m["fp"] = _fingerprint(m["close_idx"])
        m["vol"] = m["vol_ratio"]
        m["info"] = {k: row.get(k) for k in ("name", "tag", "stage", "sub", "chg",
                                             "vol_ratio", "price", "industry")}
        m["direction"] = direction
        m["anchor_chg"] = round(chg, 2)
        m["anchor_vol_ratio"] = m["vol_ratio"][-1] if m["vol_ratio"][-1] is not None \
            else row.get("vol_ratio")
        prepared[code] = m
    return prepared, excluded, flat, axis


def _candidates(prepared, top_neighbors=DEFAULT_TOP_NEIGHBORS):
    """粗筛：全对指纹相关 + 每只 Top N 邻居，返回候选对与粗筛对数。"""
    codes = sorted(prepared)
    coarse = []
    for i, a in enumerate(codes):
        fa = prepared[a]["fp"]
        if not fa:
            continue
        for b in codes[i + 1:]:
            fb = prepared[b]["fp"]
            if not fb:
                continue
            r = pearson(fa, fb)
            coarse.append((a, b, r))
    nearest = {c: [] for c in codes}
    for a, b, r in coarse:
        nearest[a].append((r, b))
        nearest[b].append((r, a))
    keep = set()
    for c, arr in nearest.items():
        for r, other in sorted(arr, key=lambda x: (-x[0], x[1]))[:top_neighbors]:
            if r >= COARSE_CUT * 0.5:
                keep.add(tuple(sorted((c, other))))
    for a, b, r in coarse:
        if r >= COARSE_CUT:
            keep.add(tuple(sorted((a, b))))
    return sorted(keep), len(coarse)


def _score_pairs(prepared, candidates):
    out = []
    for a, b in candidates:
        sa, sb = prepared[a], prepared[b]
        valid = min(sa["valid"], sb["valid"])
        out.append(pair_similarity(
            sa["close_idx"], sb["close_idx"], sa["vol"], sb["vol"], vol="ma20",
            a_code=a, b_code=b, valid=valid,
            # 20/40 日短窗口的实际有效点少于 30，按有效点下调门槛；
            # 60 日以上仍是 compare.MIN_VALID=30，与人工比对同一口径。
            min_valid=min(MIN_VALID, valid)))
    out.sort(key=lambda x: (x["score"] is not None, x["score"] or 0), reverse=True)
    return out


def _group(prepared, pairs, threshold, min_group, max_group, max_groups):
    """代表股星形分组：成员与代表股分数 ≥ 阈值且当天方向一致，组内不重复。

    prepared 可以是 scan_pool 的序列，也可以是落盘 curves（threshold 即时重分组），
    两者都带 direction；旧文件缺字段时按「未知方向」兼容，不做额外限制。
    """
    scores, deg, best = {}, {}, {}
    for p in pairs:
        if p["score"] is None or p["score"] < threshold:
            continue
        a, b = p["a"], p["b"]
        da = (prepared.get(a) or {}).get("direction")
        db = (prepared.get(b) or {}).get("direction")
        if da and db and da != db:
            continue
        key = tuple(sorted((a, b)))
        scores[key] = p["score"]
        for c in key:
            deg[c] = deg.get(c, 0) + 1
            best[c] = max(best.get(c, 0.0), p["score"])
    codes = sorted(prepared)
    used, groups = set(), []
    for rep in sorted(codes, key=lambda c: (-deg.get(c, 0), -best.get(c, 0.0), c)):
        if rep in used or len(groups) >= max_groups:
            continue
        rep_dir = (prepared[rep] or {}).get("direction")
        cand = []
        for c in codes:
            if c == rep or c in used:
                continue
            other_dir = (prepared[c] or {}).get("direction")
            if rep_dir and other_dir and other_dir != rep_dir:
                continue
            sc = scores.get(tuple(sorted((rep, c))))
            if sc is not None:
                cand.append((c, sc))
        cand.sort(key=lambda x: (-x[1], x[0]))
        picked = cand[:max_group - 1]
        if 1 + len(picked) < min_group:
            continue
        member_codes = [rep] + [c for c, _ in picked]
        members = []
        for c in member_codes:
            s = prepared[c]
            info = s["info"] or {}
            members.append({
                "code": c, "name": info.get("name") or s["name"] or c,
                "score": 100.0 if c == rep else round(scores[tuple(sorted((rep, c)))], 1),
                "tag": info.get("tag"), "stage": info.get("stage"),
                "sub": info.get("sub"),
                "chg": info.get("chg"), "vol_ratio": info.get("vol_ratio"),
                "industry": info.get("industry"),
                "direction": s.get("direction"), "anchor_chg": s.get("anchor_chg"),
                "close_idx": s["close_idx"],
            })
        avg = round(sum(m["score"] for m in members if m["code"] != rep)
                    / max(1, len(members) - 1), 1)
        rep_s = prepared[rep]
        groups.append({
            "id": f"G{len(groups) + 1}", "rep": rep,
            "rep_name": members[0]["name"],
            "shape": _shape_label(rep_s["close_idx"], rep_s["vol"]),
            "avg_score": avg, "direction": rep_dir,
            "members": members,
        })
        used.update(member_codes)
    return groups


def scan_pool(pool, charts, window=DEFAULT_WINDOW, threshold=DEFAULT_THRESHOLD,
              min_group=MIN_GROUP, max_group=MAX_GROUP, max_groups=MAX_GROUPS,
              date=None, anchor=None, **extra):
    """主入口：screener items + chart payload → 分组结果（不读写文件、不联网）。"""
    window, threshold, min_group, max_group, max_groups = validate_similar_params(
        window, threshold, min_group, max_group, max_groups)
    anchor = anchor or date
    prepared, excluded, flat, axis = _prepared(pool, charts, window, anchor)
    buckets = {d: {c: s for c, s in prepared.items() if s["direction"] == d}
               for d in DIRECTIONS}
    # 同涨池 / 同跌池分别粗筛精算：pairs 里不可能出现跨方向对，计算量也减半。
    pairs, screened = [], 0
    for bucket in buckets.values():
        if len(bucket) < 2:
            continue
        candidates, n = _candidates(bucket)
        screened += n
        pairs.extend(_score_pairs(bucket, candidates))
    pairs.sort(key=lambda x: (x["score"] is not None, x["score"] or 0), reverse=True)
    groups = _group(prepared, pairs, threshold, min_group, max_group, max_groups)
    return {
        "date": date, "window": window, "threshold": threshold,
        "anchor": axis[-1] if axis else anchor,
        "from": axis[0] if axis else None, "to": axis[-1] if axis else None,
        "universe": len(pool or []), "covered": len(prepared),
        "excluded": excluded,
        "pairs": pairs,
        "groups": groups,
        "curves": {c: {"name": s["name"], "dates": s["dates"],
                       "close_idx": s["close_idx"], "vol": s["vol"],
                       "info": s["info"], "valid": s["valid"],
                       "direction": s["direction"],
                       "anchor_chg": s["anchor_chg"],
                       "anchor_vol_ratio": s["anchor_vol_ratio"]}
                   for c, s in prepared.items()},
        "stats": {
            "screened": screened, "scored": len(pairs),
            "groups": len(groups),
            "grouped": len({m["code"] for g in groups for m in g["members"]}),
            "anchor": axis[-1] if axis else anchor,
            "up": len(buckets["up"]), "down": len(buckets["down"]),
            "flat": flat,
            "up_groups": sum(1 for g in groups if g["direction"] == "up"),
            "down_groups": sum(1 for g in groups if g["direction"] == "down"),
            "window_choices": list(SIM_WINDOW_CHOICES), "min_window": MIN_WINDOW,
        },
    }


__all__ = ["scan_pool", "validate_similar_params", "_fingerprint", "_shape_label",
           "DEFAULT_WINDOW", "DEFAULT_THRESHOLD", "MIN_WINDOW", "FLAT_EPS",
           "SIM_WINDOW_CHOICES", "DIRECTIONS", "MAX_GROUP", "MAX_GROUPS",
           "MIN_GROUP"]
