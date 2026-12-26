"""认证与用户管理路由 + 请求级 owner 注入中间件。

挂载方式（与 config_api / scheduler 一致，可选、失败不影响主服务）：
    import auth_api
    auth_api.mount(app)

宽松/强制两档 + 精准防护：
  AUTH_REQUIRED=0（默认）：无 token 落到 owner=default，现有前端与影子差分照常用；
                          带 token 则注入对应 owner。
  AUTH_REQUIRED=1：/api/* 除白名单外一律要求有效 access token，否则 401。
  AUTH_WRITE_GUARD=1（默认，独立于上面两档）：即使宽松档，所有会改动持仓/盈亏的
                    写接口（POST/PUT/PATCH/DELETE /api/holdings*）仍必须登录，否则 401；
                    GET 与所有行情接口不受影响。用 AUTH_WRITE_GUARD=0 可关闭该保护。

owner 只从 token 解析，请求体/查询参数里的 owner 一律忽略 —— 这是隔离的红线。
"""
from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, Body, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse

import auth
from auth import (AuthConfig, AuthError, UserStore, current_owner, current_user,
                  decode_token, make_token)

HERE = os.path.dirname(os.path.abspath(__file__))

# 未登录也允许的路由：登录本身、健康检查、静态页、运维快照、文档。
_PUBLIC_EXACT = {
    "/api/auth/login", "/api/auth/register", "/api/auth/mode", "/api/auth/refresh",
    "/api/health", "/api/upstream/status", "/",
    "/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc",
}
_PUBLIC_PREFIX = ("/static",)

router = APIRouter(prefix="/api/auth", tags=["auth"])

_cfg: AuthConfig | None = None
_store: UserStore | None = None


def _ctx() -> tuple[AuthConfig, UserStore]:
    global _cfg, _store
    if _cfg is None or _store is None:
        raise RuntimeError("auth_api 未挂载")
    return _cfg, _store


def _store_from_request(request: Request) -> UserStore:
    """优先复用服务挂载时的 store；测试里可直接注入 app.state.user_store。"""
    injected = getattr(request.app.state, "user_store", None)
    return injected or _ctx()[1]


def _bearer(request: Request) -> str | None:
    h = request.headers.get("authorization") or ""
    if h.lower().startswith("bearer "):
        return h[7:].strip()
    return None


def _ver_ok(user: dict, claims: dict) -> bool:
    """token 版本是否仍有效。注意 ver=0 是合法的初始值，不能用 `or` 兜底。"""
    try:
        cur = int(user.get("token_ver") if user.get("token_ver") is not None else 0)
        seen = int(claims.get("ver") if claims.get("ver") is not None else -1)
        return cur == seen
    except (TypeError, ValueError):
        return False


# 写持仓/盈亏数据的接口前缀：这些会真正改动个人资产，宽松档下也要拦。
# 读接口（GET）与所有行情/关注/擒龙接口不受影响，保持匿名可读。
_WRITE_GUARD_PREFIX = "/api/holdings"
_WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def needs_write_auth(method: str, path: str) -> bool:
    """是否属于「会改动持仓」的写接口（精准防护判定，供中间件与自检复用）。"""
    return method.upper() in _WRITE_METHODS and (
        path == _WRITE_GUARD_PREFIX or path.startswith(_WRITE_GUARD_PREFIX + "/"))


def _user_from_token(token: str | None, cfg: AuthConfig,
                     store: UserStore) -> dict | None:
    if not token:
        return None
    try:
        payload = decode_token(token, cfg, expect_typ="access")
    except AuthError:
        return None
    user = store.get(payload.get("sub") or "")
    if not user or user.get("disabled"):
        return None
    if not _ver_ok(user, payload):
        return None                       # 已改密/禁用/改角色，旧 token 吊销
    # token 里的 owner 只作参考，真实归属以库里的用户为准，防篡改。
    return user


def _issue(user: dict, cfg: AuthConfig) -> dict:
    sub = user["username"]
    ver = int(user.get("token_ver") or 0)
    owner = user.get("owner") or "default"
    role = user.get("role") or "user"
    access = make_token(sub, role, ver, owner, "access", cfg.access_ttl, cfg)
    refresh = make_token(sub, role, ver, owner, "refresh", cfg.refresh_ttl, cfg)
    return {
        "access_token": access,
        "refresh_token": refresh,
        "token_type": "Bearer",
        "expires_in": cfg.access_ttl,
        "must_change_password": bool(user.get("must_change_pw")),
        "user": {"username": sub, "role": role, "owner": owner,
                 "display_name": user.get("display_name") or sub},
    }


def _require_admin(request: Request) -> dict:
    user = getattr(request.state, "user", None)
    if not user or user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="仅超级管理员可执行")
    return user


# ------------------------------------------------------------ 模式查询（公开）
@router.get("/mode")
def auth_mode(request: Request) -> dict:
    """前端据此决定单机/多用户 UI；只回档位，绝不回密钥。"""
    cfg = getattr(request.app.state, "auth_config", None)
    if cfg is None:
        cfg, _ = _ctx()
    return {"mode": cfg.mode, "required": cfg.required,
            "write_guard": cfg.write_guard, "allow_register": cfg.allow_register}


# ------------------------------------------------------------ 登录 / 令牌
@router.post("/login")
def login(payload: dict = Body(...), request: Request = None) -> dict:
    cfg, _ = _ctx()
    store = _store_from_request(request)
    user = store.authenticate(payload.get("username") or "", payload.get("password") or "")
    if not user:
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    return _issue(user, cfg)


@router.post("/register")
def register(payload: dict = Body(...), request: Request = None) -> dict:
    """公开注册。由 AUTH_MODE / AUTH_ALLOW_REGISTER 决定（单机模式恒关）；
    新用户 role 固定 user、owner=username，不能自选 owner/role，防止越权建超管
    或挂到别人数据下。
    """
    cfg, _ = _ctx()
    if not cfg.allow_register:
        raise HTTPException(status_code=403,
                            detail="注册未开放，如需多用户使用请在 .env 设置 AUTH_MODE=multi")
    store = _store_from_request(request)
    username = (payload.get("username") or "").strip()
    password = payload.get("password") or ""
    if len(username) < 3 or len(username) > 32:
        raise HTTPException(status_code=400, detail="用户名需 3-32 字符")
    if not username.replace("_", "").replace("-", "").isalnum():
        raise HTTPException(status_code=400, detail="用户名只能含字母数字、下划线、连字符")
    try:
        user = store.create(username, password, role="user", owner=username,
                            display_name=payload.get("display_name"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _issue(user, cfg)


@router.post("/refresh")
def refresh(payload: dict = Body(...), request: Request = None) -> dict:
    cfg, _ = _ctx()
    store = _store_from_request(request)
    token = payload.get("refresh_token") or ""
    try:
        claims = decode_token(token, cfg, expect_typ="refresh")
    except AuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
    user = store.get(claims.get("sub") or "")
    if not user or user.get("disabled"):
        raise HTTPException(status_code=401, detail="用户不可用")
    if not _ver_ok(user, claims):
        raise HTTPException(status_code=401, detail="凭据已失效，请重新登录")
    return _issue(user, cfg)


@router.get("/me")
def me(request: Request) -> dict:
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    return {"username": user["username"], "role": user.get("role"),
            "owner": user.get("owner") or "default",
            "display_name": user.get("display_name") or user["username"],
            "must_change_password": bool(user.get("must_change_pw"))}


@router.post("/logout")
def logout(request: Request) -> dict:
    """JWT 无状态，logout 靠前端丢弃 token；这里 bump 版本号强制吊销当前令牌。"""
    user = getattr(request.state, "user", None)
    if user:
        _store_from_request(request)._bump(user["username"])
    return {"ok": True}


@router.post("/change-password")
def change_password(payload: dict = Body(...), request: Request = None) -> dict:
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    old = payload.get("old_password") or ""
    new = payload.get("new_password") or ""
    store = _store_from_request(request)
    fresh = store.authenticate(user["username"], old)
    if not fresh:
        raise HTTPException(status_code=400, detail="原密码错误")
    store.set_password(user["username"], new)
    store.clear_must_change(user["username"])
    return {"ok": True, "note": "密码已更新，请用新 token 重新登录"}


# ------------------------------------------------------------ 用户管理（超管）
@router.get("/users")
def list_users(request: Request) -> dict:
    _require_admin(request)
    return {"items": _store_from_request(request).list_users()}


@router.post("/users")
def create_user(payload: dict = Body(...), request: Request = None) -> dict:
    _require_admin(request)
    store = _store_from_request(request)
    try:
        user = store.create(
            payload.get("username") or "", payload.get("password") or "",
            role=payload.get("role") or "user",
            owner=(payload.get("owner") or "").strip() or None,
            display_name=payload.get("display_name"),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "user": {k: user[k] for k in
                                 ("username", "role", "owner", "display_name")}}


@router.patch("/users/{username}")
def patch_user(username: str, payload: dict = Body(...), request: Request = None) -> dict:
    _require_admin(request)
    store = _store_from_request(request)
    if not store.get(username):
        raise HTTPException(status_code=404, detail="用户不存在")
    if username == "admin" and payload.get("role") == "user":
        raise HTTPException(status_code=400, detail="不能降级超管")
    try:
        if "password" in payload:
            store.set_password(username, payload["password"])
        if "role" in payload:
            store.set_role(username, payload["role"])
        if "disabled" in payload:
            store.set_disabled(username, bool(payload["disabled"]))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True}


# ------------------------------------------------------------ 中间件
def _is_public(path: str) -> bool:
    return path in _PUBLIC_EXACT or any(path.startswith(p) for p in _PUBLIC_PREFIX)


def install(app: FastAPI, cfg: AuthConfig | None = None,
            store: UserStore | None = None) -> tuple[AuthConfig, UserStore]:
    global _cfg, _store
    from db.repository import get_repository
    cfg = cfg or AuthConfig()
    store = store or UserStore(get_repository().connection)
    cfg_ok = store.ensure_admin(cfg)
    if cfg_ok:
        print(f"[auth] 已创建超管 {cfg.admin_user}（首次登录请改密）", flush=True)
    _cfg, _store = cfg, store
    app.state.auth_config = cfg
    app.state.user_store = store

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        token_owner, token_user = "default", None
        token = _bearer(request)
        user = _user_from_token(token, cfg, store)
        if user:
            token_owner = user.get("owner") or "default"
            token_user = user
        # contextvar 设置 → 下游 repository 自动按这个 owner 读写；请求结束重置。
        o_tok = current_owner.set(token_owner)
        u_tok = current_user.set(user)
        request.state.user = user
        try:
            path = request.url.path
            # 全站强制档：所有 /api/*（白名单外）都要登录
            must_auth = cfg.required and path_needs_auth(path) and not user
            # 精准防护（默认开）：宽松档下，改动持仓的写接口仍必须登录。
            # 这样匿名能看行情和持仓（按需登录体验不变），但删/改/加持仓一律拦下。
            if not user and cfg.write_guard and needs_write_auth(request.method, path):
                must_auth = True
            if must_auth:
                return JSONResponse({"detail": "未登录或凭据已失效，请先登录"},
                                    status_code=401)
            # 带了 token 但解析失败（过期/被吊销/签名无效）时，绝不能静默降级成
            # 匿名 owner=default —— 该 owner 恰好是超管的个人数据域，会导致串号。
            # 公开路径（登录/续期等）不受影响，否则 refresh 自己会被 401 挡住。
            if token and not user and path.startswith("/api/") and not _is_public(path):
                return JSONResponse({"detail": "登录凭据已失效，请重新登录或续期"},
                                    status_code=401)
            return await call_next(request)
        finally:
            current_owner.reset(o_tok)
            current_user.reset(u_tok)

    app.include_router(router)
    return cfg, store


def path_needs_auth(path: str) -> bool:
    """强制档下需要鉴权的路径：所有 /api/*，白名单除外；静态页始终放行。"""
    if not path.startswith("/api/"):
        return False
    return not _is_public(path)


def mount(app: FastAPI) -> tuple[AuthConfig, UserStore] | None:
    """按 AUTH_ENABLED 决定是否挂载；失败降级不影响主服务。"""
    cfg = AuthConfig()
    if not cfg.enabled:
        return None
    return install(app, cfg)


__all__ = ["mount", "install", "AuthConfig", "UserStore", "router"]
