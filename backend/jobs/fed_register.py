"""美国联邦公报（Federal Register）检索：中美监管类公告，英文原文交给 LLM 翻译判断。

背景（2026-11-28 用户要求「新闻消息源上增加联邦公报里跟中国和美国大型科技公司
有关的消息检索」）：
    联邦公报是美国行政法规的法定发布渠道，出口管制、实体清单、关税、反垄断、
    制裁这类「有法律效力」的动作都先在这里刊登，比媒体转述早半天到一天。
    对 A 股是硬信息：Entity List 新增、EAR 修订、301 条款调整，都能直接映射到
    半导体、通信、光伏、锂电这些板块。

为什么不用 RSS：
    公报刊载了 search.rss，但订阅词固定、机构与日期条件没法在 URL 里表达，
    噪声只能全量拉回来再筛。改用 v1 JSON API（无需 key）：agencies /
    publication_date / fields 都能精确限定，一次请求就是一次定制检索，
    比 RSS 更省流量也更准。

信噪比实测（2026-11-28，7 天窗，见 fetch 日志口径）：
    * term=China 单独检索 25 条，其中约 80% 是 ITA 的反倾销/反补贴例行公告
      （钢轮、轮胎、铝制容器、胆碱盐…），对 A 股零增量；
    * 限定 BIS/USTR 后只剩 10 条，且条条有信息量：Entity List 新增 7 家、
      先进半导体远程访问规则、301 条款修改、OFAC 多份制裁公告。
    所以按机构分组检索 + 本地关键词过滤，而不是靠 term 全量捞。

OFAC 的特殊处理（重要）：
    「Notice of OFAC Sanctions Action」的正文里，被制裁实体名单是 TIFF 图片
    （实测 raw_text 里只有 [GRAPHIC] [TIFF OMITTED]，全文检索「china」命中 0 次），
    标题和 abstract 又都是模板话。这类文件抓回来等于空壳，LLM 只能靠标题脑补，
    会编出「制裁了某家中国公司」——所以标题命中 _OFAC_SHELL 且摘要无实质内容的一律丢弃。
    OFAC 偶尔有带明确标题的文件（General License、Publication of…），那些照收。

时效：联邦公报只给 publication_date（日期，无时刻）。time 统一补 "12:00" 作为
占位时刻——日期是准的，时刻不是，只用于排序和时效判断，前端看到 12:00 不代表
该文件真的在正午发布。因为公报窗口大于消息板的 NEWS_FRESH_DAYS（默认 1 天），
news_websearch 对来自本模块的条目单独放宽时效（见 _stale_ok）。
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode

from data_paths import DATA_DIR
from jobs import fetch_news

CN_TZ = timezone(timedelta(hours=8))
API = "https://www.federalregister.gov/api/v1/documents.json"

# 只取真正要用的字段：excerpts 与 abstract 内容基本重复（实测是同一段的截断版），不取；
# raw_text_url 只在排查时用，默认不拉（正文动辄几十 KB，8 条就是几 MB）。
FIELDS = [
    "document_number", "title", "abstract", "type", "publication_date",
    "effective_on", "comments_close_on", "action", "citation",
    "html_url", "agencies",
]

# 查询组：每组一次请求。顺序即 prompt 里的呈现顺序（出口管制在前，权重最高）。
GROUPS: list[dict[str, Any]] = [
    {
        "key": "export",
        "name": "Federal Register 联邦公报·出口管制",
        "agencies": ["industry-and-security-bureau",
                     "trade-representative-office-of-united-states"],
        "per_page": 40,
        "keep": "export",
    },
    {
        "key": "tech",
        "name": "Federal Register 联邦公报·科技监管",
        "agencies": ["federal-trade-commission",
                     "antitrust-division",
                     "federal-communications-commission"],
        "per_page": 60,
        "keep": "tech",
    },
    {
        "key": "china",
        "name": "Federal Register 联邦公报·涉华规则",
        "term": "China",
        "per_page": 60,
        "keep": "china",
    },
    {
        "key": "chip",
        "name": "Federal Register 联邦公报·半导体",
        "term": "semiconductor",
        "per_page": 40,
        "keep": "chip",
    },
]

MAX_PER_GROUP = int(os.environ.get("FR_PER_GROUP", "8") or 8)
MAX_TOTAL = int(os.environ.get("FR_MAX_TOTAL", "20") or 20)
DAYS = int(os.environ.get("FR_DAYS", "10") or 10)
# 分数下限：低于它的不进 prompt。实测 11-28 一轮 14 条里，负分那 8 条全是
# 钢轮/轮胎/铝容器/购物车这类反问销例行公告——它们确实「跟中国有关」，
# 但对 A 股没有可操作的传导，留在语料里只会稀释 LLM 的注意力。
MIN_SCORE = int(os.environ.get("FR_MIN_SCORE", "0") or 0)

# 落盘缓存：新闻轮次是「每半小时起一个独立子进程」跑的（scheduler 里
# _subprocess("jobs.news_websearch")），进程内缓存活不过一个轮次，必须落盘。
# 联邦公报是日频发布（美东工作日早上上线，北京时间当天傍晚），半小时抓一次
# 纯属白跑：4 个查询 × 48 轮 = 每天 192 次请求，一次都没新内容。
# 默认 4 小时过期，一天最多 6 轮真抓 = 24 次请求。
CACHE_DIR = os.path.join(DATA_DIR, "raw")
CACHE_TTL = int(os.environ.get("FR_CACHE_TTL", "14400") or 14400)
# 全组失败（断网/被墙）时别每半小时重跑 4 个超时请求，用短 TTL 隔开重试。
# 反过来，成功结果覆盖 4 小时——公报是日频，重抓也没有新内容。
FAIL_TTL = int(os.environ.get("FR_FAIL_TTL", "900") or 900)


def _cache_file(day: str) -> str:
    return os.path.join(CACHE_DIR, f"fed_register_{day}.json")


def _load_cache(path: str, day: str) -> dict | None:
    try:
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict) or d.get("day") != day or not isinstance(d.get("result"), dict):
            return None
        age = time.time() - os.path.getmtime(path)
        if age > (CACHE_TTL if d.get("ok") else FAIL_TTL):
            return None
        return d["result"]
    except Exception:
        return None


def _save_cache(path: str, day: str, result: dict) -> None:
    """成功与失败都落盘，只是 TTL 不同：失败若不留痕，新闻轮每半小时都会再撞一次墙。"""
    ok = bool(result.get("items")) or not result.get("errors")
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"day": day, "ok": ok,
                       "saved_at": datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S"),
                       "result": result}, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass

# ---- 本地过滤正则 ----------------------------------------------------------
# 例行文书：信息收集、隐私法案、咨询委员会、会议议程。占公报大头，对市场零增量。
_ROUTINE = re.compile(
    r"(agency information collection|information collection (being|activities|"
    r"submitted|reviewed|proposed)|paperwork reduction act|privacy act of 1974|"
    r"system of records|binational panels roster|advisory committee|"
    r"sunshine act|deletion of item from|meeting of the|"
    r"self-regulatory organization|proposed rule change)", re.I)

# 反倾销/反补贴例行公告：默认低价值，但落到战略行业就是重磅（光伏双反、锂电、
# 铝型材…），所以带战略词才放行。
# 注意 Preliminary/Final 后面接的是 affirmatiive/negative/results/determination，
# 只写 results|determination 会漏掉占比最高的「Preliminary Affirmative」这一类。
_AD_CVD = re.compile(
    r"(antidumping|countervailing dut|five-year review|administrative review|"
    r"suspended investigation|preliminary (results|determination|affirmative|negative)|"
    r"final (results|determination|affirmative|negative)|partial rescission)", re.I)
_STRATEGIC = re.compile(
    r"(photovoltaic|solar|polysilicon|lithium|battery|cathode|anode|"
    r"semiconductor|integrated circuit|wafer|chip|rare earth|permanent magnet|"
    r"graphite|gallium|germanium|antimony|tungsten|zirconium|"
    r"electric vehicle|ev |wind tower|optical fiber|"
    r"steel|aluminum|tire|glass|fertilizer|"
    r"drone|unmanned aircraft|machine tool|port crane)", re.I)

# 涉华识别
_CN = re.compile(
    r"\b(china|chinese|prc|people's republic of china|hong kong|macau|macao|"
    r"beijing|shanghai|shenzhen|guangzhou|taiwan)\b", re.I)

# 科技监管/巨头相关词：FTC/DOJ/FCC 组的筛选口径
_TECH = re.compile(
    r"(antitrust|competition|merger|acquisition|monopol|"
    r"artificial intelligence|algorithm|machine learning|"
    r"data (privacy|broker|portab)|privacy|consumer protection|"
    r"semiconductor|chip|telecommunication|broadband|spectrum|"
    r"national security|connected vehicle|undersea cable|network security|"
    r"tariff|import|export|sanction|entity list|"
    r"apple|alphabet|google|meta|facebook|amazon|microsoft|nvidia|qualcomm|"
    r"broadcom|micron|intel|amd|tesla|tiktok|bytedance|huawei|zte|tsmc)", re.I)

# OFAC 空壳公告：正文名单是 TIFF 图片，标题/摘要都是模板话，抓了也无法判断涉华。
_OFAC_SHELL = re.compile(r"^notice of ofac sanctions action", re.I)
_ABSTRACT_SHELL = re.compile(r"is publishing the names of one or more persons", re.I)

# ---- 价值排序 ----------------------------------------------------------
# 光靠过滤不够：公报每天都会出一批「对 A 股无感但在规则上算实质」的文件
# （SIM 卡换卡欺诈、美国农村宽带补贴、购物车反倾销），它们会把真正要紧的
# Entity List / 出口管制挤到 prompt 末尾，甚至被 MAX_TOTAL 截掉。
# 所以过滤只负责挡掉纯程序性的，价值高低交给打分：高分进语料，低分靠边。
_HIGH = re.compile(
    r"(entity list|export administration regulations|\bEAR\b|export control|"
    r"advanced comput|advanced semiconductor|semiconductor|integrated circuit|"
    r"artificial intelligence|section 301|tariff|sanction|"
    r"military.end.?user|unverified list|affiliates?\b|de minimis|"
    r"huawei|zte|smic|yangtze memory|changxin|"
    r"connected vehicle|undersea cable|outbound investment|reverse cfius|"
    r"secure and trusted communications|rip and replace)", re.I)
_LOW = re.compile(
    r"(sim.?swap|port.?out|connect america fund|lifeline|e-rate|"
    r"schools and libraries|shopping cart|aluminum container|choline|"
    r"pea protein|balloon|tris\(hydroxymethyl|steel wire strand|"
    r"fisheries|endangered species|wildlife|passport|medicare|"
    r"airworthiness|railroad|motor carrier)", re.I)


def _score(it: dict) -> int:
    """越高越该进 prompt。分数只用于排序取舍，不进前端、不影响任何事实。"""
    blob = f'{it.get("title") or ""} {it.get("summary") or ""}'
    s = 0
    if _HIGH.search(blob):
        s += 10
    if _LOW.search(blob):
        s -= 8
    doc_type = str(it.get("doc_type") or "").lower()
    if doc_type == "rule":
        s += 6                      # 已生效的最终规则，确定性最高
    elif doc_type.startswith("proposed"):
        s += 4                      # 拟议规则，还有评论期变数
    if _AD_CVD.search(str(it.get("title") or "")):
        s -= 6                      # 反倾销例行公告，除非同时命中 _HIGH 的行业词
    if _STRATEGIC.search(blob):
        s += 3
    if _CN.search(blob):
        s += 2
    return s


def _fam_key(it: dict) -> str:
    """同一产品的多份公告（初审/终裁/修订）归为一家：只留最值得看的一条。

    公报里「Disposable Aluminum Containers…」这类同一案子的阶段性公告经常
    连发三条，进 prompt 就是三倍噪声。
    """
    t = re.sub(r"[^a-z0-9 ]", " ", str(it.get("title") or "").lower())
    return " ".join(re.sub(r"\s+", " ", t).split()[:6])


def _txt(v: Any, limit: int = 900) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()[:limit]


def _agencies(row: dict) -> str:
    return "/".join(_txt(a.get("raw_name") or a.get("name"), 60)
                    for a in (row.get("agencies") or []) if isinstance(a, dict))


def _type_cn(t: str) -> str:
    return {"rule": "最终规则", "proposed rule": "拟议规则", "notice": "公告",
            "presidential document": "总统文件"}.get(str(t or "").lower(), str(t or ""))


def _url(group: dict, start: str, end: str) -> str:
    p: list[tuple[str, str]] = [
        ("conditions[publication_date][gte]", start),
        ("conditions[publication_date][lte]", end),
        ("per_page", str(int(group.get("per_page") or 40))),
        ("order", "newest"),
    ]
    for f in FIELDS:
        p.append(("fields[]", f))
    for a in group.get("agencies") or []:
        p.append(("conditions[agencies][]", str(a)))
    if group.get("term"):
        p.append(("conditions[term]", str(group["term"])))
    return API + "?" + urlencode(p)


def _keep(row: dict, kind: str) -> bool:
    """本地过滤：任何一个源都是「先全量拉回、再按市场增量筛」，不指望 API 精确。"""
    title = _txt(row.get("title"), 400)
    abstract = _txt(row.get("abstract"), 900)
    blob = f"{title} {abstract}"
    if not title:
        return False
    if _ROUTINE.search(title):
        return False
    # OFAC 空壳：标题模板 + 摘要模板 → 无可用事实
    if _OFAC_SHELL.search(title) and (not abstract or _ABSTRACT_SHELL.search(abstract)):
        return False
    if kind == "export":
        # BIS/USTR 文件本身很聚焦，只挡例行文书（上面已挡），其余全收
        return True
    if kind == "tech":
        # 早拦掉 FCC 的频谱拍卖/物联网标签这类程序性文件，留下真监管动作
        return bool(_TECH.search(blob))
    if kind == "china":
        if not _CN.search(blob):
            return False
        # 涉华但只是 AD/CVD 例行公告时，只在战略行业放行
        if _AD_CVD.search(title) and not _STRATEGIC.search(title):
            return False
        return True
    if kind == "chip":
        return bool(re.search(r"(semiconductor|chip|integrated circuit|wafer|"
                              r"advanced computing|export|tariff|entity)", blob, re.I))
    return True


def _item(row: dict, group: dict) -> dict:
    pub = _txt(row.get("publication_date"), 20)
    doc_type = _txt(row.get("type"), 40)
    bits = [f"[{_type_cn(doc_type)}]"]
    if row.get("effective_on"):
        bits.append(f"生效 {str(row['effective_on'])[:10]}")
    if row.get("comments_close_on"):
        bits.append(f"评论截止 {str(row['comments_close_on'])[:10]}")
    ag = _agencies(row)
    if ag:
        bits.append(ag[:70])
    head = " · ".join(bits)
    abstract = _txt(row.get("abstract"), 900)
    summary = f"{head}\n{abstract}" if abstract else head
    return {
        "title": _txt(row.get("title"), 300),
        "source": str(group.get("name") or "Federal Register 联邦公报"),
        "url": _txt(row.get("html_url"), 500),
        "time": f"{pub} 12:00",      # 日期准、时刻是占位（见模块注释）
        "summary": summary,
        "fetched_by": "fed_register",
        "doc_number": _txt(row.get("document_number"), 40),
        "doc_type": doc_type,
        "pub_date": pub,
        "effective_on": _txt(row.get("effective_on"), 20),
        "comments_close_on": _txt(row.get("comments_close_on"), 20),
        "agencies": ag,
    }


def fetch(day: str, *, verbose: bool = False, force: bool = False) -> dict:
    """抓全部查询组，返回 {"items": [...], "errors": [...], "groups": {...}}。

    items 结构与 jobs.us_rss 一致，可直接合并进同一份 prompt 语料。
    任何一组失败只记 error，不影响其它组，更不能中断新闻采集。
    force=True 跳过当日缓存（调试或补跑用）。
    """
    cache_p = _cache_file(day)
    if not force:
        cached = _load_cache(cache_p, day)
        if cached is not None:
            if verbose:
                print(f"[fed_register] 命中当日缓存 {cache_p}")
            return cached

    base = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=CN_TZ)
    start = (base - timedelta(days=max(1, DAYS))).strftime("%Y-%m-%d")
    # 公报会预发布未来 1~3 天的正式刊登日（11-28 已能查到 11-30 的文件），
    # 不设上限就会把远期排期文件混进当日新闻，所以卡到今天+3天。
    end = (base + timedelta(days=3)).strftime("%Y-%m-%d")

    items: list[dict] = []
    errors: list[str] = []
    seen: set[str] = set()
    stats: dict[str, int] = {}

    for group in GROUPS:
        name = str(group.get("name") or group.get("key") or "FR")
        try:
            payload = fetch_news._json(_url(group, start, end), timeout=20)
            rows = payload.get("results") if isinstance(payload, dict) else None
        except Exception as e:
            errors.append(f"{name}: {type(e).__name__}: {str(e)[:80]}")
            continue
        if not isinstance(rows, list):
            errors.append(f"{name}: 返回结构异常")
            continue
        count = 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                if not _keep(row, str(group.get("keep") or "")):
                    continue
                it = _item(row, group)
            except Exception:
                continue
            key = it["doc_number"] or it["url"]
            if not it["title"] or not it["url"] or key in seen:
                continue
            seen.add(key)
            items.append(it)
            count += 1
            if count >= MAX_PER_GROUP:
                break
        stats[str(group.get("key") or name)] = count
        if verbose:
            print(f"[fed_register] {name}: raw={len(rows)} kept={count}")

    # 排序分两步（都靠稳定排序）：先日期倒序让同一案子的公告以最新为准，
    # 再按价值分排——否则 11-30 的购物车反倾销会排在 11-25 的 Entity List 前面。
    items.sort(key=lambda x: (x.get("pub_date") or "", x.get("doc_number") or ""),
               reverse=True)
    items.sort(key=lambda x: -_score(x))

    # 同一案子的多份阶段性公告只留一条
    picked: list[dict] = []
    fam: set[str] = set()
    for it in items:
        k = _fam_key(it)
        if k in fam:
            continue
        fam.add(k)
        picked.append(it)

    low = [x for x in picked if _score(x) < MIN_SCORE]
    picked = [x for x in picked if _score(x) >= MIN_SCORE]

    out = {"items": picked[:MAX_TOTAL], "errors": errors, "groups": stats,
           "window": [start, end],
           "dropped_dup": len(items) - len(fam), "dropped_low": len(low)}
    _save_cache(cache_p, day, out)
    return out


def as_prompt_block(items: list[dict]) -> str:
    """把公报条目格式化进 prompt。与 us_rss 分开写：这里要给足「文件性质」的元信息，
    否则 LLM 会把拟议规则当成已生效规则、把公告当成新规，判断方向会反。"""
    if not items:
        return ""
    lines = [
        "以下是本轮从美国联邦公报（Federal Register）检索到的监管文件原文摘要。"
        "这些是**有法律效力的官方文本**，不是媒体报道，比新闻转述更早更准。",
        "逐条判断有无 A 股增量：有增量的翻译成中文收录，无增量的跳过。判断要点：",
        "  · type=最终规则(Rule) → 已生效，按既定事实判断；",
        "  · type=拟议规则(Proposed Rule) → 尚在评论期，看评论截止日，存在变数；",
        "  · type=公告(Notice) → 多为程序性（清单更新、听证、征询），看摘要实质内容；",
        "  · 摘要里如出现具体公司/国家/税率/生效日，属真实信息，可直接引用；",
        "  · 摘要只说「公布一个或多个主体名单」而没有主体名的（OFAC 正文是图片），"
        "禁止推测主体身份，直接跳过；",
        "  · 与 A 股无传导关系（如纯美国内政、渔业、野生动物）一律跳过。",
        "翻译要求：title/summary/impact_note/logic/note 全部中文；summary 里要保留"
        "「刊登日 + 文件性质 + 生效日/评论截止日」这些原始要素；"
        "source 写「Federal Register 联邦公报」；"
        "category 一律写 us_gov（前端「美国政府」筛选标签正是这一类）；"
        "sources[].snippet 逐字保留英文原文，不许翻译。",
    ]
    for i, it in enumerate(items, 1):
        lines.append(
            f'{i}. [{it.get("source")}] 刊登日 {it.get("pub_date")}'
            f' | 类型 {it.get("doc_type")}\n'
            f'   原题: {it.get("title")}\n'
            f'   摘要: {str(it.get("summary") or "")[:700]}\n'
            f'   链接: {it.get("url")}'
        )
    return "\n".join(lines)
