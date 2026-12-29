"""盘后消息推送：SMTP 邮件（默认 Gmail）+ 飞书/钉钉/企微 Webhook。

发件箱配置只落 DATA_DIR/.secrets/email.json，绝不进 Git、不在页面回显明文；
用户订阅与去重日志走 SQLite（notify_subscriptions / notify_log），按 owner 隔离。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import re
import smtplib
import socket
import time
import urllib.parse
import urllib.request
from datetime import datetime
from email.message import EmailMessage

from data_paths import DATA_DIR

SECRET_FILE = os.path.join(DATA_DIR, ".secrets", "email.json")
DEFAULT_SMTP = {
    "host": "smtp.gmail.com",
    "port": 465,
    "ssl": True,
    "user": "",
    "password": "",
    "from_name": "A股复盘分析平台",
    "base_url": "",
}
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
WEBHOOK_TYPES = ("feishu", "dingtalk", "wecom", "generic")
WEBHOOK_LABELS = {"feishu": "飞书机器人", "dingtalk": "钉钉机器人",
                  "wecom": "企业微信机器人", "generic": "通用 JSON（Bark / Server酱 / n8n）"}
MAIL_STYLES = ("standard", "privacy")
MAIL_STYLE_LABELS = {"standard": "标准版 · 今日买点速览", "privacy": "隐私版 · 今日礼物"}
# 隐私版礼物小图标：96x96 PNG，发送时以 CID 内嵌，页面预览时走 data URI（零外链请求）
GIFT_ICON_B64 = ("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")
GIFT_ICON_DATA_URI = "data:image/png;base64," + GIFT_ICON_B64
SAMPLE_ROWS = [
    {"code": "sh603232", "name": "格尔软件", "chg": 10.01,
     "framework": {
         "conclusion": {"base_framework": "hybrid", "score": 0.425,
                        "hype_reason": "题材+情绪驱动", "hype_tags": ["AI/大模型影子股", "算力"]},
         "trace": {"hype_evidence": {
             "tag": "涨停", "keywords": ["抗量子密码", "AI安全", "量子科技"],
             "content": "公司原因：1、据格尔软件官微，公司抗量子密码方案整合国产后量子算法并兼容国际标准，已应用于银河证券项目；2、三季报显示公司陆续发布AI大模型应用安全护栏等AI安全产品。",
             "profit_quality_flag": None, "company_denial": False}}},
     "risk": {"risk_level": "mid"}, "input": {"chip_structure": {"structure": "阶梯式"}}},
    {"code": "sz002439", "name": "启明星辰", "chg": 9.98,
     "framework": {
         "conclusion": {"base_framework": "hybrid", "score": 0.425,
                        "hype_reason": "题材+情绪驱动", "hype_tags": ["AI/大模型影子股"]},
         "trace": {"hype_evidence": {
             "tag": "涨停", "keywords": ["网络安全", "AI安全"],
             "content": "行业原因：网络安全防御需求受关注，AI发现漏洞速度超过人工修复速度，带动安全板块走强。",
             "profit_quality_flag": None, "company_denial": False}}},
     "risk": {"risk_level": "mid"}, "input": {"chip_structure": {"structure": "集中式"}}},
    {"code": "sz002014", "name": "永新股份", "chg": 2.42,
     "framework": {
         "conclusion": {"base_framework": "institution", "score": 0.762,
                        "hype_reason": "题材+情绪驱动，业绩成色存疑", "hype_tags": ["业绩驱动"]},
         "trace": {"hype_evidence": {
             "tag": "", "keywords": [], "content": "",
             "profit_quality_flag": "营收降但净利暴增，警惕公允价值/非经常性损益驱动",
             "company_denial": False}}},
     "risk": {"risk_level": "mid"}, "input": {"chip_structure": {"structure": "集中式"}}},
]


def load_smtp() -> dict:
    d = dict(DEFAULT_SMTP)
    try:
        with open(SECRET_FILE, encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            for k in DEFAULT_SMTP:
                if k in raw:
                    d[k] = raw[k]
    except Exception:                                     # noqa: BLE001
        pass
    try:
        d["port"] = int(d["port"])
    except (TypeError, ValueError):
        d["port"] = 465
    d["ssl"] = bool(d["ssl"])
    return d


def save_smtp(payload: dict) -> dict:
    """保存发件箱配置；password 留空表示沿用已存密码，不回显。"""
    cur = load_smtp()
    for k in ("host", "user", "from_name", "base_url"):
        if k in payload:
            cur[k] = str(payload.get(k) or "").strip()
    if "***" in cur["user"]:
        raise ValueError("发件账号不能是掩码，请填写完整邮箱地址")
    if "port" in payload:
        try:
            cur["port"] = int(payload["port"])
        except (TypeError, ValueError):
            raise ValueError("端口必须是数字")
        if not (1 <= cur["port"] <= 65535):
            raise ValueError("端口超出范围")
    if "ssl" in payload:
        cur["ssl"] = bool(payload["ssl"])
    pwd = re.sub(r"\s+", "", str(payload.get("password") or ""))
    if pwd:
        cur["password"] = pwd
    if cur["host"] and not cur["ssl"] and cur["port"] == 465:
        cur["ssl"] = True
    os.makedirs(os.path.dirname(SECRET_FILE), exist_ok=True)
    tmp = SECRET_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, SECRET_FILE)
    return cur


def mask_smtp() -> dict:
    d = load_smtp()
    user = d["user"]
    return {
        "host": d["host"], "port": d["port"], "ssl": d["ssl"],
        "user": user[:3] + "***" + user[-8:] if len(user) > 11 else ("***" if user else ""),
        "has_password": bool(d["password"]),
        "from_name": d["from_name"], "base_url": d["base_url"],
        "ready": smtp_ready(),
    }


def smtp_ready() -> bool:
    d = load_smtp()
    return bool(d["host"] and d["user"] and d["password"] and d["port"])


def valid_email(value: str) -> bool:
    return bool(EMAIL_RE.match(str(value or "").strip()))


def valid_webhook(url: str) -> bool:
    """只放行 https，且拦截本机/内网地址，避免配置页变成 SSRF 跳板。"""
    try:
        u = urllib.parse.urlparse(str(url or "").strip())
    except ValueError:
        return False
    if u.scheme != "https" or not u.hostname:
        return False
    host = u.hostname.lower()
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local"):
        return False
    try:
        ip = socket.gethostbyname(host)
    except OSError:
        return True                                    # 域名解析失败交给发送时报错
    return not (ip.startswith(("10.", "127.", "169.254.", "192.168."))
                or ip.startswith("172.") and 16 <= int(ip.split(".")[1]) <= 31
                or ip.startswith("0."))


def base_url() -> str:
    d = load_smtp()
    return (os.environ.get("ASTOCK_BASE_URL") or d.get("base_url") or "").strip().rstrip("/")


def detail_url(code: str) -> str:
    return base_url() + "/?focus=" + urllib.parse.quote(code) + "&tab=framework&v=2"


def digest_url(day: str) -> str:
    return base_url() + "/static/digest.html?date=" + urllib.parse.quote(day)


def profile_url() -> str:
    return base_url() + "/static/profile.html"


def send_email(to: str, subject: str, html_body: str, text_body: str = "") -> None:
    if not smtp_ready():
        raise RuntimeError("尚未配置发件邮箱服务（SMTP）")
    cfg = load_smtp()
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"{cfg['from_name']} <{cfg['user']}>" if cfg["from_name"] else cfg["user"]
    msg["To"] = to
    msg.set_content(text_body or html.unescape(re.sub(r"<[^>]+>", " ", html_body)))
    inline_gift = GIFT_ICON_DATA_URI in html_body
    if inline_gift:
        html_body = html_body.replace(GIFT_ICON_DATA_URI, "cid:gift-icon")
    msg.add_alternative(html_body, subtype="html")
    if inline_gift:
        html_part = next((p for p in msg.walk() if p.get_content_type() == "text/html"), None)
        if html_part is not None:
            html_part.add_related(base64.b64decode(GIFT_ICON_B64), maintype="image",
                                  subtype="png", cid="<gift-icon>", filename="gift.png")
    if cfg["ssl"] or cfg["port"] == 465:
        with smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=20) as s:
            s.login(cfg["user"], cfg["password"])
            s.send_message(msg)
    else:
        with smtplib.SMTP(cfg["host"], cfg["port"], timeout=20) as s:
            s.starttls()
            s.login(cfg["user"], cfg["password"])
            s.send_message(msg)


def _e(v) -> str:
    return html.escape(str(v if v is not None else ""), quote=True)


def _chg_html(v) -> str:
    try:
        n = float(v)
    except (TypeError, ValueError):
        return '<span style="color:#64748b">—</span>'
    color = "#d93025" if n >= 0 else "#0f9d58"          # A股习惯：涨红跌绿
    sign = "+" if n > 0 else ""
    return f'<span style="color:{color};font-weight:700">{sign}{n:.2f}%</span>'


def _clean_hype(text: str) -> str:
    """清洗异动解读原文：去免责声明、压换行，优先取公司原因段。"""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    s = re.sub(r"[（(]免责声明[：:][^）)]*[）)]", "", s).strip()
    m = re.search(r"公司原因[：:]\s*(.*)", s)
    if m and m.group(1).strip():
        return m.group(1).strip()
    m = re.search(r"行业原因[：:]\s*(.*)", s)
    if m and m.group(1).strip():
        return m.group(1).strip()
    return s


def _summary(row: dict) -> str:
    """买点评测概述：主要展示「③ 上涨理由」内容（异动解读原文 / 题材 / 成色判定）。"""
    fr = row.get("framework") or {}
    c = fr.get("conclusion") or {}
    tr = fr.get("trace") or {}
    ev = tr.get("hype_evidence") or row.get("hype_evidence") or (row.get("input") or {}).get("hype_evidence") or {}

    tag = str(ev.get("tag") or "").strip()
    kws = [str(x).strip() for x in (ev.get("keywords") or []) if str(x).strip()]
    tags = [str(x).strip() for x in (c.get("hype_tags") or []) if str(x).strip()]
    reason = str(c.get("hype_reason") or "").strip()
    lead_items = ([tag] if tag else []) + (kws[:2] or tags[:2])
    lead = " / ".join(x for x in lead_items if x)
    body = _clean_hype(ev.get("content"))
    if not body:
        body = "、".join(kws[:3]) or "/".join(tags[:2]) or reason
    body = body[:140] + ("…" if len(body) > 140 else "")
    parts = []
    if lead:
        parts.append(f"【{lead}】")
    parts.append(body)
    if reason and reason not in body:
        parts.append(f"（{reason}）")
    if ev.get("profit_quality_flag"):
        parts.append("⚠利润质量存疑")
    if ev.get("company_denial"):
        parts.append("⚠公司自降温")
    out = " ".join(parts).strip()
    if out:
        return out

    # 老 trace 或缺失上涨理由时，退回框架得分 / 风险 / 筹码摘要
    risk = row.get("risk") or {}
    inp = row.get("input") or {}
    fallback = []
    if c.get("base_framework"):
        fallback.append(str(c["base_framework"]))
    score = c.get("score")
    if score is not None:
        try:
            fallback.append(f"得分 {float(score):.3f}")
        except (TypeError, ValueError):
            pass
    rmap = {"high": "高", "mid": "中", "low": "低"}
    rl = rmap.get(str(risk.get("risk_level") or "").lower())
    if rl:
        fallback.append(f"风险{rl}")
    cs = (inp.get("chip_structure") or {}).get("structure")
    if cs and cs != "—":
        fallback.append(str(cs))
    if not fallback and row.get("summary"):
        return str(row["summary"])
    return " · ".join(fallback) if fallback else "评测概述待生成，点击查看详情"


def render_daily(day: str, rows: list[dict], style: str = "standard",
                 preview: bool = False) -> tuple[str, str, str]:
    """返回 (主题, HTML, 纯文本)。rows 为当日买点股，每项含 code/name/chg/评测字段。

    style=standard 为完整版；style=privacy 为隐私版（所有股票相关信息以 * 遮蔽，
    仅保留一个「点击查看」按钮跳转到系统内今日速览页）。
    """
    if style not in MAIL_STYLES:
        raise ValueError("不支持的邮件模板")
    if style == "privacy":
        return render_privacy(day, rows, preview=preview)
    n = len(rows)
    title = f"【A股复盘】{day[5:]} 共 {n} 只个股出现买点" if n else f"【A股复盘】{day[5:]} 今日无买点"
    up = [r.get("chg") for r in rows]
    nums = []
    for v in up:
        try:
            nums.append(float(v))
        except (TypeError, ValueError):
            pass
    avg_chg = f"{sum(nums)/len(nums):+.2f}%" if nums else "—"
    max_chg = f"{max(nums):+.2f}%" if nums else "—"

    banner = (
        '<tr><td style="background-color:#12326b;background-image:linear-gradient(135deg,#0f2552 0%,#1d4ed8 60%,#4f46e5 100%);'
        'padding:28px 32px 26px;color:#ffffff">'
        '<div style="font-size:11px;letter-spacing:1.6px;color:#a8c6ff;font-weight:600">A股复盘分析平台 · 盘后自动简报</div>'
        '<div style="font-size:28px;line-height:1.3;font-weight:750;margin:10px 0 6px;color:#ffffff">'
        + ("今日买点速览" if n else "今日无买点") + '</div>'
        '<div style="font-size:13px;color:#dbe8ff">' + _e(day) + ' · ' +
        (f'共 <b style="color:#ffffff;font-size:18px">{n}</b> 只个股出现买点' if n else 'EOD 扫描未发现新买点，明日继续跟踪') +
        (' · 版式预览（示意数据）' if preview else '') +
        '</div></td></tr>'
    )
    stats = (
        '<tr><td style="padding:18px 32px 4px">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:separate;border-spacing:8px 0">'
        '<tr>'
        '<td width="33%" style="background:#f4f7fd;border:1px solid #e3eaf8;border-radius:10px;padding:12px 14px">'
        '<div style="font-size:11px;color:#64748b">今日买点</div>'
        f'<div style="font-size:20px;font-weight:750;color:#1d4ed8;margin-top:3px">{n} 只</div></td>'
        '<td width="33%" style="background:#f4f7fd;border:1px solid #e3eaf8;border-radius:10px;padding:12px 14px">'
        '<div style="font-size:11px;color:#64748b">平均涨幅</div>'
        f'<div style="font-size:20px;font-weight:750;color:#d93025;margin-top:3px">{avg_chg}</div></td>'
        '<td width="33%" style="background:#f4f7fd;border:1px solid #e3eaf8;border-radius:10px;padding:12px 14px">'
        '<div style="font-size:11px;color:#64748b">最大涨幅</div>'
        f'<div style="font-size:20px;font-weight:750;color:#d93025;margin-top:3px">{max_chg}</div></td>'
        '</tr></table></td></tr>'
    )
    if n:
        trs = []
        for i, r in enumerate(rows):
            code, name = _e(r.get("code")), _e(r.get("name") or r.get("code"))
            bg = "#ffffff" if i % 2 == 0 else "#fbfcff"
            btn = (f'<a href="{_e(detail_url(r.get("code")))}" style="display:inline-block;'
                   'background-color:#2563eb;background-image:linear-gradient(135deg,#2563eb,#4f46e5);'
                   'color:#ffffff!important;text-decoration:none;padding:8px 14px;border-radius:8px;'
                   'font-size:12px;font-weight:650;white-space:nowrap">查看详情 →</a>')
            trs.append(
                f'<tr style="background:{bg}">'
                f'<td style="padding:14px 12px;border-bottom:1px solid #eef1f7">'
                f'<div style="font-size:13px;font-weight:700;color:#0f172a">{name}</div>'
                f'<div style="font-size:11px;color:#64748b;font-family:monospace;margin-top:2px">{code}</div></td>'
                f'<td style="padding:14px 10px;border-bottom:1px solid #eef1f7;font-size:13px;white-space:nowrap">'
                f'{_chg_html(r.get("chg"))}</td>'
                f'<td style="padding:14px 10px;border-bottom:1px solid #eef1f7;font-size:12px;'
                f'line-height:1.6;color:#334155">{_e(_summary(r))}</td>'
                f'<td style="padding:14px 12px;border-bottom:1px solid #eef1f7;text-align:right">{btn}</td>'
                '</tr>'
            )
        body = (
            '<tr><td style="padding:20px 32px 6px;font-size:13px;color:#334155;line-height:1.7">'
            f'今天（{_e(day)}）EOD 扫描共 <b style="color:#1d4ed8">{n}</b> 只个股出现买点，'
            '以下为上涨理由与评测概述。点击「查看详情」可直接回到系统查看完整评测、阶段成本与风险分析。'
            '</td></tr>'
            '<tr><td style="padding:10px 24px 18px">'
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;'
            'border:1px solid #e2e8f0;border-radius:10px;overflow:hidden">'
            '<tr style="background:#eaf0fb">'
            '<th align="left" style="padding:11px 12px;font-size:11px;color:#1e3a6d;font-weight:700">股票</th>'
            '<th align="left" style="padding:11px 10px;font-size:11px;color:#1e3a6d;font-weight:700">今日涨幅</th>'
            '<th align="left" style="padding:11px 10px;font-size:11px;color:#1e3a6d;font-weight:700">上涨理由 / 评测概述</th>'
            '<th align="right" style="padding:11px 12px;font-size:11px;color:#1e3a6d;font-weight:700">操作</th>'
            '</tr>' + "".join(trs) + '</table></td></tr>'
        )
    else:
        body = (
            '<tr><td style="padding:26px 32px 8px">'
            '<div style="background:#f8fafc;border:1px dashed #cbd5e1;border-radius:12px;'
            'padding:26px 20px;text-align:center">'
            '<div style="font-size:15px;font-weight:700;color:#334155">今日暂无新买点</div>'
            '<div style="font-size:12px;color:#64748b;margin:8px 0 16px">保持关注，明日 EOD 完成后继续为你推送</div>'
            f'<a href="{_e(base_url() or "/")}" style="display:inline-block;background-color:#2563eb;'
            'color:#ffffff!important;text-decoration:none;padding:9px 18px;border-radius:8px;'
            'font-size:12px;font-weight:650">回到系统 →</a>'
            '</div></td></tr>'
        )
    footer = (
        '<tr><td style="background:#f7f9fc;border-top:1px solid #e8edf5;padding:18px 32px;'
        'font-size:11px;color:#64748b;line-height:1.8">'
        '本邮件由 A股复盘分析平台盘后自动生成 · 以上为数据分析，<b style="color:#334155">不构成买卖建议</b>'
        '<div style="margin-top:8px">'
        f'<a href="{_e(profile_url())}" style="color:#2563eb;text-decoration:none;font-weight:600">'
        '管理个人信息 / 关闭邮件推送</a></div></td></tr>'
    )
    html_body = (
        '<!doctype html><html lang="zh-CN"><body style="margin:0;padding:0;background:#eef2f9;'
        'font-family:Segoe UI,Microsoft YaHei,Arial,sans-serif">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#eef2f9;padding:24px 12px">'
        '<tr><td align="center"><table role="presentation" width="640" cellpadding="0" cellspacing="0" '
        'style="width:100%;max-width:640px;background:#ffffff;border-radius:16px;overflow:hidden;'
        'box-shadow:0 10px 30px rgba(15,30,60,.08);border-collapse:separate">'
        + banner + stats + body + footer + '</table></td></tr></table></body></html>'
    )
    lines = [title, "", f"日期：{day}", f"今日共 {n} 只个股出现买点。", ""]
    for r in rows:
        try:
            chg = f"{float(r.get('chg')):+.2f}%"
        except (TypeError, ValueError):
            chg = "—"
        lines.append(f"· {r.get('name') or r.get('code')}（{r.get('code')}）  今日 {chg}")
        lines.append(f"  上涨理由 / 评测概述：{_summary(r)}")
        lines.append(f"  查看详情：{detail_url(r.get('code'))}")
    if not rows:
        lines.append("EOD 扫描未发现新买点，明日继续跟踪。")
    lines += ["", "以上为数据分析，不构成买卖建议。", f"管理推送设置：{profile_url()}"]
    return title, html_body, "\n".join(lines)


def render_privacy(day: str, rows: list[dict], preview: bool = False) -> tuple[str, str, str]:
    """隐私版：主题与正文不含任何股票信息，全部用 * 遮蔽，点击按钮在落地页看真实内容。

    行数固定为 3 行，避免通过行数反推当日买点数量；行内不放个股链接。
    """
    title = "今日礼物"
    note = " · 版式预览（示意数据）" if preview else ""
    banner = (
        '<tr><td style="background-color:#1e293b;background-image:linear-gradient(135deg,#0f172a 0%,#334155 55%,#475569 100%);'
        'padding:28px 32px 26px;color:#ffffff">'
        '<table role="presentation" cellpadding="0" cellspacing="0" style="border-collapse:collapse">'
        '<tr><td width="56" valign="middle" style="padding-right:12px">'
        f'<img src="{GIFT_ICON_DATA_URI}" width="44" height="44" alt="" style="display:block;border:0">'
        '</td><td valign="middle">'
        '<div style="font-size:11px;letter-spacing:1.6px;color:#cbd5e1;font-weight:600">个人通知 · 隐私版</div>'
        '<div style="font-size:28px;line-height:1.3;font-weight:750;margin:6px 0;color:#ffffff">'
        '今日礼物</div>'
        '<div style="font-size:13px;color:#e2e8f0">' + _e(day) +
        ' · 今日有 <b style="color:#ffffff;font-size:18px">*</b> 条新内容待查阅' + note +
        '</div></td></tr></table></td></tr>'
    )
    stats = (
        '<tr><td style="padding:18px 32px 4px">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:separate;border-spacing:8px 0">'
        '<tr>'
        '<td width="33%" style="background:#f4f6fa;border:1px solid #e2e8f0;border-radius:10px;padding:12px 14px">'
        '<div style="font-size:11px;color:#64748b">更新条数</div>'
        '<div style="font-size:20px;font-weight:750;color:#334155;margin-top:3px">*</div></td>'
        '<td width="33%" style="background:#f4f6fa;border:1px solid #e2e8f0;border-radius:10px;padding:12px 14px">'
        '<div style="font-size:11px;color:#64748b">内容摘要</div>'
        '<div style="font-size:20px;font-weight:750;color:#334155;margin-top:3px">****</div></td>'
        '<td width="33%" style="background:#f4f6fa;border:1px solid #e2e8f0;border-radius:10px;padding:12px 14px">'
        '<div style="font-size:11px;color:#64748b">查阅状态</div>'
        '<div style="font-size:20px;font-weight:750;color:#334155;margin-top:3px">待查看</div></td>'
        '</tr></table></td></tr>'
    )
    trs = []
    for i in range(3):
        bg = "#ffffff" if i % 2 == 0 else "#fbfcfe"
        trs.append(
            f'<tr style="background:{bg}">'
            f'<td style="padding:14px 12px;border-bottom:1px solid #eef1f7">'
            '<div style="font-size:13px;font-weight:700;color:#334155">******</div>'
            '<div style="font-size:11px;color:#94a3b8;font-family:monospace;margin-top:2px">*******</div></td>'
            '<td style="padding:14px 10px;border-bottom:1px solid #eef1f7;font-size:13px;color:#94a3b8">*</td>'
            '<td style="padding:14px 10px;border-bottom:1px solid #eef1f7;font-size:12px;color:#94a3b8">****************</td>'
            '<td style="padding:14px 12px;border-bottom:1px solid #eef1f7;text-align:right">'
            '<span style="display:inline-block;background:#eef2f7;color:#94a3b8;padding:6px 12px;'
            'border-radius:8px;font-size:12px;font-weight:650">***</span></td>'
            '</tr>'
        )
    url = _e(digest_url(day))
    body = (
        '<tr><td style="padding:20px 32px 6px;font-size:13px;color:#334155;line-height:1.7">'
        '为方便在公共场合查阅，这份「今日礼物」已将相关内容用 <b>*</b> 遮蔽。点击下方按钮，即可在本页查看完整内容。'
        '</td></tr>'
        '<tr><td style="padding:10px 24px 18px">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;'
        'border:1px solid #e2e8f0;border-radius:10px;overflow:hidden">'
        '<tr style="background:#eef2f7">'
        '<th align="left" style="padding:11px 12px;font-size:11px;color:#475569;font-weight:700">条目</th>'
        '<th align="left" style="padding:11px 10px;font-size:11px;color:#475569;font-weight:700">变动</th>'
        '<th align="left" style="padding:11px 10px;font-size:11px;color:#475569;font-weight:700">摘要</th>'
        '<th align="right" style="padding:11px 12px;font-size:11px;color:#475569;font-weight:700">操作</th>'
        '</tr>' + "".join(trs) + '</table></td></tr>'
        '<tr><td align="center" style="padding:6px 32px 22px">'
        f'<a href="{url}" style="display:inline-block;background-color:#334155;'
        'background-image:linear-gradient(135deg,#334155,#475569);'
        'color:#ffffff!important;text-decoration:none;padding:12px 30px;border-radius:10px;'
        'font-size:14px;font-weight:700;letter-spacing:.4px">点击查看今日详情 →</a>'
        '</td></tr>'
    )
    footer = (
        '<tr><td style="background:#f7f9fc;border-top:1px solid #e8edf5;padding:18px 32px;'
        'font-size:11px;color:#64748b;line-height:1.8">'
        '本邮件由系统自动生成，仅为个人查阅提醒'
        '<div style="margin-top:8px">'
        f'<a href="{_e(profile_url())}" style="color:#475569;text-decoration:none;font-weight:600">'
        '管理个人信息 / 关闭邮件推送</a></div></td></tr>'
    )
    html_body = (
        '<!doctype html><html lang="zh-CN"><body style="margin:0;padding:0;background:#eef2f9;'
        'font-family:Segoe UI,Microsoft YaHei,Arial,sans-serif">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#eef2f9;padding:24px 12px">'
        '<tr><td align="center"><table role="presentation" width="640" cellpadding="0" cellspacing="0" '
        'style="width:100%;max-width:640px;background:#ffffff;border-radius:16px;overflow:hidden;'
        'box-shadow:0 10px 30px rgba(15,30,60,.08);border-collapse:separate">'
        + banner + stats + body + footer + '</table></td></tr></table></body></html>'
    )
    text_body = "\n".join([
        title, "", f"日期：{day}", "今日有 * 条新内容待查阅。",
        "为方便在公共场合查阅，这份「今日礼物」已将相关内容用 * 遮蔽。",
        f"点击查看今日详情：{digest_url(day)}", "",
        f"管理个人信息 / 关闭邮件推送：{profile_url()}",
    ])
    return title, html_body, text_body


def gen_feishu_sign(timestamp: int, secret: str) -> str:
    """飞书自定义机器人「签名校验」：HmacSHA256 后 Base64。

    官方口径：把 ``timestamp + "\\n" + 秘钥`` 作为 HMAC 的 key，对空串签名，
    timestamp 为秒级且距当前不超过 1 小时；请求体带 timestamp / sign 字段。
    """
    string_to_sign = f"{int(timestamp)}\n{secret}"
    code = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    return base64.b64encode(code).decode("utf-8")


def send_webhook(url: str, wtype: str, day: str, rows: list[dict], secret: str = "") -> None:
    """向用户自建机器人推送盘后简报；失败直接抛异常由调用方记录。

    secret 仅飞书开启「签名校验」时需要；钉钉 / 企微 / 通用 JSON 忽略。
    正文用加粗 + 链接的列表式 markdown，不用表格：飞书卡片、钉钉与企微的
    markdown 子集都不保证渲染表格，竖线原文会糊成一片。
    """
    n = len(rows)
    title = f"A股复盘 {day[5:]} · 今日买点 {n} 只" if n else f"A股复盘 {day[5:]} · 今日无买点"
    md = [f"**{title}**", ""]
    if n:
        for r in rows:
            try:
                chg = f"{float(r.get('chg')):+.2f}%"
            except (TypeError, ValueError):
                chg = "—"
            name = r.get("name") or r.get("code")
            md.append(f"**{name}（{r.get('code')}） · {chg}**")
            md.append(f"{_summary(r)}　[查看详情]({detail_url(r.get('code'))})")
            md.append("")
    else:
        md += ["EOD 扫描未发现新买点，明日继续跟踪。", ""]
    md.append(f"[管理推送设置]({profile_url()}) · 以上为数据分析，不构成买卖建议")
    text = "\n".join(md)
    kind = wtype if wtype in WEBHOOK_TYPES else "feishu"
    if kind == "feishu":
        payload = {"msg_type": "interactive", "card": {
            "config": {"wide_screen_mode": True},
            "header": {"title": {"tag": "plain_text", "content": title}, "template": "blue"},
            "elements": [{"tag": "markdown", "content": text}],
        }}
        sec = str(secret or "").strip()
        if sec:
            ts = int(time.time())
            payload["timestamp"] = str(ts)
            payload["sign"] = gen_feishu_sign(ts, sec)
    elif kind in ("dingtalk", "wecom"):
        payload = {"msgtype": "markdown", "markdown": {"title": title, "text": text}}
    else:
        payload = {"title": title, "text": text, "date": day, "count": n,
                   "items": [{"code": r.get("code"), "name": r.get("name"),
                              "chg": r.get("chg"), "summary": _summary(r),
                              "url": detail_url(r.get("code"))} for r in rows]}
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        if resp.status >= 300:
            raise RuntimeError(f"HTTP {resp.status}")
        raw = resp.read()
    # 飞书 / 钉钉 / 企微都是「HTTP 200 + body 里的错误码」，只看状态码会把
    # 关键词未命中、签名不匹配、IP 不在白名单、参数错误全部误判为发送成功。
    # 通用 JSON（Bark / Server酱 / n8n）返回体格式各家不同，仍只判 HTTP 状态。
    if kind != "generic":
        try:
            body = json.loads((raw or b"").decode("utf-8", "ignore") or "{}")
        except (ValueError, AttributeError):
            body = {}
        if isinstance(body, dict):
            for key in ("code", "errcode", "StatusCode"):
                v = body.get(key)
                if v is None:
                    continue
                try:
                    iv = int(v)
                except (TypeError, ValueError):
                    continue
                if iv != 0:
                    msg = body.get("msg") or body.get("errmsg") or body.get("StatusMessage") or ""
                    raise RuntimeError(f"{key}={iv} {msg}".strip())
                break


def send_test_email(to: str, style: str = "standard") -> None:
    """用正式模板发一封版式预览（示意数据），同时验证发件通道。"""
    title, html_body, text_body = render_daily(
        datetime.now().strftime("%Y-%m-%d"), SAMPLE_ROWS, style=style, preview=True)
    send_email(to, title, html_body, text_body)
