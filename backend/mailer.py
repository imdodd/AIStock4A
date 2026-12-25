"""盘后消息推送：SMTP 邮件（默认 Gmail）+ 飞书/钉钉/企微 Webhook。

发件箱配置只落 DATA_DIR/.secrets/email.json，绝不进 Git、不在页面回显明文；
用户订阅与去重日志走 SQLite（notify_subscriptions / notify_log），按 owner 隔离。
"""
from __future__ import annotations

import html
import json
import os
import re
import smtplib
import socket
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
    if "port" in payload:
        try:
            cur["port"] = int(payload["port"])
        except (TypeError, ValueError):
            raise ValueError("端口必须是数字")
        if not (1 <= cur["port"] <= 65535):
            raise ValueError("端口超出范围")
    if "ssl" in payload:
        cur["ssl"] = bool(payload["ssl"])
    pwd = str(payload.get("password") or "")
    if pwd:
        cur["password"] = pwd.strip()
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
    return base_url() + "/?focus=" + urllib.parse.quote(code) + "&tab=framework"


def profile_url() -> str:
    return base_url() + "/?tab=profile"


def send_email(to: str, subject: str, html_body: str, text_body: str = "") -> None:
    if not smtp_ready():
        raise RuntimeError("尚未配置发件邮箱服务（SMTP）")
    cfg = load_smtp()
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"{cfg['from_name']} <{cfg['user']}>" if cfg["from_name"] else cfg["user"]
    msg["To"] = to
    msg.set_content(text_body or html.unescape(re.sub(r"<[^>]+>", " ", html_body)))
    msg.add_alternative(html_body, subtype="html")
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


def _summary(row: dict) -> str:
    """从 framework_traces/{code}_{date}.json 拼一句话评测概述。"""
    fr = row.get("framework") or {}
    c = fr.get("conclusion") or {}
    risk = row.get("risk") or {}
    inp = row.get("input") or {}
    parts = []
    if c.get("base_framework"):
        parts.append(str(c["base_framework"]))
    score = c.get("score")
    if score is not None:
        try:
            parts.append(f"得分 {float(score):.3f}")
        except (TypeError, ValueError):
            pass
    rmap = {"high": "高", "mid": "中", "low": "低"}
    rl = rmap.get(str(risk.get("risk_level") or "").lower())
    if rl:
        parts.append(f"风险{rl}")
    cs = (inp.get("chip_structure") or {}).get("structure")
    if cs and cs != "—":
        parts.append(str(cs))
    if not parts and row.get("summary"):
        return str(row["summary"])
    return " · ".join(parts) if parts else "评测概述待生成，点击查看详情"


def render_daily(day: str, rows: list[dict]) -> tuple[str, str, str]:
    """返回 (主题, HTML, 纯文本)。rows 为当日买点股，每项含 code/name/chg/评测字段。"""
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
            '以下为买点评测概述。点击「查看详情」可直接回到系统查看完整评测、阶段成本与风险分析。'
            '</td></tr>'
            '<tr><td style="padding:10px 24px 18px">'
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;'
            'border:1px solid #e2e8f0;border-radius:10px;overflow:hidden">'
            '<tr style="background:#eaf0fb">'
            '<th align="left" style="padding:11px 12px;font-size:11px;color:#1e3a6d;font-weight:700">股票</th>'
            '<th align="left" style="padding:11px 10px;font-size:11px;color:#1e3a6d;font-weight:700">今日涨幅</th>'
            '<th align="left" style="padding:11px 10px;font-size:11px;color:#1e3a6d;font-weight:700">买点评测概述</th>'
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
        lines.append(f"  评测概述：{_summary(r)}")
        lines.append(f"  查看详情：{detail_url(r.get('code'))}")
    if not rows:
        lines.append("EOD 扫描未发现新买点，明日继续跟踪。")
    lines += ["", "以上为数据分析，不构成买卖建议。", f"管理推送设置：{profile_url()}"]
    return title, html_body, "\n".join(lines)


def send_webhook(url: str, wtype: str, day: str, rows: list[dict]) -> None:
    """向用户自建机器人推送盘后简报；失败直接抛异常由调用方记录。"""
    n = len(rows)
    title = f"A股复盘 {day[5:]} · 今日买点 {n} 只" if n else f"A股复盘 {day[5:]} · 今日无买点"
    md = [f"### {title}", ""]
    if n:
        md.append("| 股票 | 今日涨幅 | 买点评测概述 | 详情 |")
        md.append("|---|---|---|---|")
        for r in rows:
            try:
                chg = f"{float(r.get('chg')):+.2f}%"
            except (TypeError, ValueError):
                chg = "—"
            md.append(f"| {r.get('name') or r.get('code')}（{r.get('code')}） | {chg} | "
                      f"{_summary(r)} | [查看详情]({detail_url(r.get('code'))}) |")
    else:
        md.append("EOD 扫描未发现新买点，明日继续跟踪。")
    md += ["", f"[管理推送设置]({profile_url()}) · 以上为数据分析，不构成买卖建议"]
    text = "\n".join(md)
    kind = wtype if wtype in WEBHOOK_TYPES else "feishu"
    if kind == "feishu":
        payload = {"msg_type": "interactive", "card": {
            "header": {"title": {"tag": "plain_text", "content": title}, "template": "blue"},
            "elements": [{"tag": "markdown", "content": text}],
        }}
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


def send_test_email(to: str) -> None:
    title = "【A股复盘分析平台】邮件推送测试"
    html_body = (
        '<div style="font-family:Segoe UI,Microsoft YaHei,sans-serif;max-width:560px;margin:0 auto;'
        'padding:28px;background:#ffffff;border:1px solid #e2e8f0;border-radius:14px;color:#0f172a">'
        '<div style="font-size:20px;font-weight:750;color:#1d4ed8">邮件推送已连通</div>'
        '<p style="font-size:13px;color:#334155;line-height:1.8;margin:12px 0 18px">'
        '每日 EOD 完成后，你会收到当天买点股票的汇总邮件，包含涨跌幅、买点评测概述和直达详情的按钮。'
        '如需关闭，可随时在「个人信息」中关闭邮件推送。</p>'
        '<a href="' + _e(profile_url() or "/") + '" style="display:inline-block;background-color:#2563eb;'
        'color:#ffffff!important;text-decoration:none;padding:9px 18px;border-radius:8px;font-size:12px;font-weight:650">'
        '管理推送设置 →</a></div>'
    )
    send_email(to, title, html_body,
               "邮件推送已连通。每日 EOD 完成后将收到当天买点汇总。以上为系统通知。")
