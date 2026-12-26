"""统一管理员权限判定：单机模式即所有者，多用户模式严格校验 JWT role。

安全口径
--------
* 绝不按「来源 IP 是 127.0.0.1 / localhost」放行管理接口：线上反向代理转发时
  request.client.host 往往就是本机地址，会导致任何公网用户都能读改全局密钥、
  发件箱 SMTP 与访问统计配置。
* AUTH_MODE=single（或认证未挂载）：没有多用户概念，操作者就是本机所有者，
  允许配置 SMTP / GA / 全局密钥。
* AUTH_MODE=multi（含旧 AUTH_* 变量自动推断的多用户）：必须携带有效 JWT 且
  role == 'admin'，其余一律 403。
"""
from __future__ import annotations

from fastapi import HTTPException, Request

from auth import _explicit_mode, _LEGACY_AUTH_KEYS


def auth_mode(request: Request | None = None) -> str:
    """与 auth.AuthConfig.mode 保持同一套推导，优先取应用启动时挂载的配置。"""
    state = getattr(getattr(request, "app", None), "state", None) if request else None
    cfg = getattr(state, "auth_config", None) if state is not None else None
    if cfg is not None and getattr(cfg, "mode", None):
        return cfg.mode
    import os
    explicit = _explicit_mode()
    if explicit:
        return explicit
    legacy = any((os.environ.get(k) or "").strip() for k in _LEGACY_AUTH_KEYS)
    return "multi" if legacy else "single"


def is_admin(request: Request | None = None) -> bool:
    if auth_mode(request) == "multi":
        user = getattr(getattr(request, "state", None), "user", None)
        return bool(user and user.get("role") == "admin")
    return True


def require_admin(request: Request | None = None, msg: str = "仅超级管理员可操作") -> None:
    if not is_admin(request):
        raise HTTPException(403, msg)
