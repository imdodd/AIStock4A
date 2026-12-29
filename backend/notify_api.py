"""盘后消息推送接口：管理员配发件箱，用户在个人信息维护收件邮箱 / Webhook。"""
from __future__ import annotations

import sqlite3
from datetime import datetime

from fastapi import APIRouter, Body, HTTPException, Request

import mailer
from admin_guard import auth_mode, is_admin, require_admin
from auth import current_owner, current_user

router = APIRouter(prefix="/api/notify", tags=["notify"])


def _conn():
    from db.conn import connect
    return connect()


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _check_admin(request: Request) -> None:
    require_admin(request, "邮箱服务配置仅超级管理员可操作")


def _require_login(request: Request | None) -> None:
    """个人订阅数据：多用户模式必须有效登录，匿名不得落到 owner=default。

    超管的 owner 固定为 default，宽松档下若允许匿名读写 /api/notify/profile*，
    等于把超管的收件邮箱与推送开关暴露给所有人并被改写。单机模式无登录概念，放行。
    """
    if auth_mode(request) != "multi":
        return
    user = getattr(getattr(request, "state", None), "user", None) if request else None
    if not user:
        raise HTTPException(401, "请先登录后再管理个人推送设置")


def _row(owner: str) -> dict:
    try:
        with _conn() as c:
            r = c.execute("SELECT * FROM notify_subscriptions WHERE owner=?", (owner,)).fetchone()
            return dict(r) if r else {}
    except sqlite3.Error:
        return {}


def _upsert(owner: str, **fields) -> None:
    cur = _row(owner)
    cur.update(fields)
    cur["owner"] = owner
    cur.setdefault("email", "")
    cur.setdefault("email_on", 0)
    cur.setdefault("email_verified", 0)
    cur.setdefault("webhook", "")
    cur.setdefault("webhook_type", "feishu")
    cur.setdefault("webhook_secret", "")
    cur.setdefault("webhook_on", 0)
    cur.setdefault("webhook_verified", 0)
    cur.setdefault("mail_style", "standard")
    if cur["mail_style"] not in mailer.MAIL_STYLES:
        cur["mail_style"] = "standard"
    cur.setdefault("verified_at", None)
    cur["updated_at"] = _now()
    with _conn() as c:
        c.execute(
            "INSERT INTO notify_subscriptions(owner,email,email_on,email_verified,webhook,webhook_type,"
            "webhook_secret,webhook_on,webhook_verified,mail_style,verified_at,updated_at) "
            "VALUES(:owner,:email,:email_on,:email_verified,:webhook,:webhook_type,"
            ":webhook_secret,:webhook_on,:webhook_verified,:mail_style,:verified_at,:updated_at) "
            "ON CONFLICT(owner) DO UPDATE SET email=excluded.email, email_on=excluded.email_on, "
            "email_verified=excluded.email_verified, webhook=excluded.webhook, "
            "webhook_type=excluded.webhook_type, webhook_secret=excluded.webhook_secret, "
            "webhook_on=excluded.webhook_on, "
            "webhook_verified=excluded.webhook_verified, mail_style=excluded.mail_style, "
            "verified_at=excluded.verified_at, updated_at=excluded.updated_at",
            cur,
        )


def _mask(s: str, keep: int = 4) -> str:
    s = str(s or "")
    if not s:
        return ""
    return s[:keep] + "***" + s[-4:] if len(s) > keep + 4 else "***"


def view_profile(owner: str, admin: bool = False) -> dict:
    r = _row(owner)
    email = r.get("email") or ""
    webhook = r.get("webhook") or ""
    secret = r.get("webhook_secret") or ""
    wtype = r.get("webhook_type") or "feishu"
    d = {
        "email": _mask(email, 3), "has_email": bool(email),
        "email_on": bool(r.get("email_on")), "email_verified": bool(r.get("email_verified")),
        "webhook": _mask(webhook, 8), "has_webhook": bool(webhook),
        "webhook_type": wtype, "webhook_secret": _mask(secret, 4),
        "has_webhook_secret": bool(secret), "webhook_on": bool(r.get("webhook_on")),
        "webhook_verified": bool(r.get("webhook_verified")),
        "webhook_types": [{"value": k, "label": mailer.WEBHOOK_LABELS[k]} for k in mailer.WEBHOOK_TYPES],
        "mail_style": r.get("mail_style") if r.get("mail_style") in mailer.MAIL_STYLES else "standard",
        "mail_styles": [{"value": k, "label": mailer.MAIL_STYLE_LABELS[k]} for k in mailer.MAIL_STYLES],
        "verified_at": r.get("verified_at"),
    }
    # 发件箱服务状态与系统访问地址属于管理员信息，普通用户不下发。
    if admin:
        d["smtp_ready"] = mailer.smtp_ready()
        d["base_url"] = mailer.base_url()
    return d


# ---------------------------------------------------------------- 发件箱 SMTP（管理员 / 本机）
@router.post("/config/state")
def smtp_state(request: Request) -> dict:
    _check_admin(request)
    return {"code": 0, "data": mailer.mask_smtp()}


@router.post("/config/save")
def smtp_save(payload: dict = Body(...), request: Request = None) -> dict:
    _check_admin(request)
    try:
        mailer.save_smtp(payload)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"code": 0, "data": mailer.mask_smtp(), "message": "邮箱服务配置已保存"}


@router.post("/config/test")
def smtp_test(payload: dict = Body(...), request: Request = None) -> dict:
    _check_admin(request)
    to = str(payload.get("to") or "").strip()
    if not mailer.valid_email(to):
        raise HTTPException(400, "请填写有效的收件邮箱")
    style = str(payload.get("style") or "standard")
    if style not in mailer.MAIL_STYLES:
        raise HTTPException(400, "不支持的邮件模板")
    try:
        mailer.send_test_email(to, style=style)
    except Exception as e:                                # noqa: BLE001
        raise HTTPException(400, f"测试邮件发送失败：{type(e).__name__}: {e}")
    return {"code": 0, "message": f"测试邮件已发送至 {to}"}


# ---------------------------------------------------------------- 个人信息（按 owner 隔离）
@router.post("/profile")
def get_profile(request: Request) -> dict:
    _require_login(request)
    return {"code": 0, "data": view_profile(current_owner.get() or "default", is_admin(request))}


@router.post("/profile/save")
def save_profile(payload: dict = Body(...), request: Request = None) -> dict:
    _require_login(request)
    owner = current_owner.get() or "default"
    cur = _row(owner)
    email = str(payload.get("email") or "").strip()
    if email and not mailer.valid_email(email):
        raise HTTPException(400, "邮箱格式不正确")
    webhook = str(payload.get("webhook") or "").strip()
    if webhook and not mailer.valid_webhook(webhook):
        raise HTTPException(400, "Webhook 仅支持 https 公网地址（不支持内网地址）")
    wtype = str(payload.get("webhook_type") or cur.get("webhook_type") or "feishu")
    if wtype not in mailer.WEBHOOK_TYPES:
        raise HTTPException(400, "不支持的 Webhook 平台")
    # 签名秘钥留空 / 提交掩码 = 沿用已存值，避免改 URL 时误把秘钥清掉
    secret_in = str(payload.get("webhook_secret") or "").strip()
    secret = "" if "***" in secret_in else secret_in
    style = str(payload.get("mail_style") or cur.get("mail_style") or "standard")
    if style not in mailer.MAIL_STYLES:
        raise HTTPException(400, "不支持的邮件模板")

    email_on = bool(payload.get("email_on", cur.get("email_on")))
    webhook_on = bool(payload.get("webhook_on", cur.get("webhook_on")))
    # 支持只提交 mail_style / email_on 等局部字段，不覆盖已保存的邮箱与 Webhook
    has_email = "email" in payload
    has_webhook = "webhook" in payload
    # 只有「发送测试成功」才允许开启通道；改邮箱或改 Webhook 后需重新测试
    if has_email and email_on and (not email or not cur.get("email_verified") or email != cur.get("email")):
        raise HTTPException(400, "请先点「发送测试邮件」验证邮箱后再开启")
    if has_webhook and webhook_on and (not webhook or not cur.get("webhook_verified") or webhook != cur.get("webhook")):
        raise HTTPException(400, "请先点「发送测试消息」验证 Webhook 后再开启")
    if secret and webhook_on and secret != (cur.get("webhook_secret") or ""):
        raise HTTPException(400, "请先点「发送测试消息」验证新的签名秘钥后再开启")

    email = email if has_email else (cur.get("email") or "")
    webhook = webhook if has_webhook else (cur.get("webhook") or "")
    secret = secret or (cur.get("webhook_secret") or "")
    email_verified = int(bool(cur.get("email_verified")) and email == cur.get("email")) if has_email else int(bool(cur.get("email_verified")))
    webhook_verified = int(bool(cur.get("webhook_verified")) and webhook == cur.get("webhook")) if has_webhook else int(bool(cur.get("webhook_verified")))
    _upsert(owner, email=email, email_on=int(email_on), webhook=webhook,
            webhook_type=wtype, webhook_secret=secret, webhook_on=int(webhook_on),
            mail_style=style, email_verified=email_verified,
            webhook_verified=webhook_verified)
    return {"code": 0, "data": view_profile(owner, is_admin(request)), "message": "个人信息已保存"}


@router.post("/test")
def test_channel(payload: dict = Body(...), request: Request = None) -> dict:
    """测试邮箱或 Webhook；发送成功即自动开启该通道。"""
    _require_login(request)
    owner = current_owner.get() or "default"
    cur = _row(owner)
    kind = str(payload.get("channel") or "email")
    res = {}
    if kind == "email":
        to = str(payload.get("email") or cur.get("email") or "").strip()
        if not mailer.valid_email(to):
            raise HTTPException(400, "请填写有效的收件邮箱")
        style = str(payload.get("mail_style") or cur.get("mail_style") or "standard")
        if style not in mailer.MAIL_STYLES:
            raise HTTPException(400, "不支持的邮件模板")
        try:
            mailer.send_test_email(to, style=style)
        except Exception as e:                            # noqa: BLE001
            raise HTTPException(400, f"测试邮件发送失败：{type(e).__name__}: {e}")
        _upsert(owner, email=to, email_on=1, email_verified=1, mail_style=style, verified_at=_now())
        res["email"] = "测试邮件已发送，邮件推送已自动开启"
    elif kind == "webhook":
        url = str(payload.get("webhook") or cur.get("webhook") or "").strip()
        wtype = str(payload.get("webhook_type") or cur.get("webhook_type") or "feishu")
        if not mailer.valid_webhook(url):
            raise HTTPException(400, "Webhook 仅支持 https 公网地址（不支持内网地址）")
        secret_in = str(payload.get("webhook_secret") or "").strip()
        secret = "" if "***" in secret_in else secret_in
        secret = secret or (cur.get("webhook_secret") or "")
        try:
            mailer.send_webhook(url, wtype, datetime.now().strftime("%Y-%m-%d"), [], secret)
        except Exception as e:                            # noqa: BLE001
            raise HTTPException(400, f"测试消息发送失败：{type(e).__name__}: {e}")
        _upsert(owner, webhook=url, webhook_type=wtype, webhook_secret=secret,
                webhook_on=1, webhook_verified=1, verified_at=_now())
        res["webhook"] = "测试消息已发送，Webhook 推送已自动开启"
    else:
        raise HTTPException(400, "channel 仅支持 email / webhook")
    return {"code": 0, "data": view_profile(owner, is_admin(request)), "message": "；".join(res.values())}


@router.post("/template/preview")
def template_preview(payload: dict = Body(default={})) -> dict:
    """用真实渲染器生成模板预览（示意数据），选择模板时所见即所得。"""
    style = str((payload or {}).get("style") or "standard")
    if style not in mailer.MAIL_STYLES:
        raise HTTPException(400, "不支持的邮件模板")
    day = str((payload or {}).get("date") or datetime.now().strftime("%Y-%m-%d"))[:10]
    subject, html_body, text_body = mailer.render_daily(
        day, mailer.SAMPLE_ROWS, style=style, preview=True)
    return {"code": 0, "data": {"style": style, "subject": subject,
                                "html": html_body, "text": text_body}}


@router.get("/digest")
def daily_digest(day: str = "") -> dict:
    """隐私版邮件「点击查看」的落地页数据：返回当日真实买点与评测概述。"""
    from jobs.send_daily_notify import buy_rows
    d = day[:10] or datetime.now().strftime("%Y-%m-%d")
    rows = buy_rows(d)
    items = [{"code": r.get("code"), "name": r.get("name") or r.get("code"),
              "chg": r.get("chg"), "summary": mailer._summary(r),
              "url": mailer.detail_url(r.get("code"))} for r in rows]
    return {"code": 0, "data": {"day": d, "count": len(items), "items": items,
                                "profile_url": mailer.profile_url()}}
