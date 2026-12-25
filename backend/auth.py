"""认证底座：JWT HS256 + PBKDF2 密码哈希 + 请求级 owner 注入（零新增依赖）。

为什么手写 JWT 而不装 PyJWT：本仓是零新增依赖风格（SQLite 走标准库、不装驱动），
生产环境的 pip / nssm 环境刻意保持最小。HS256 只需 hmac + hashlib + base64，
PBKDF2 密码哈希 hashlib 原生支持，完全符合 RFC 7519，且省掉一次生产装包。

安全口径：
  1) owner 只来自服务端签发的 token，前端传来的 owner 一律不认；
  2) 改密 / 禁用 / 改角色都会让 token_ver +1，旧 token 立即失效（吊销）；
  3) 签名密钥优先读 env JWT_SECRET；缺失时回落到 data/.secrets/jwt_secret
     （已 gitignore，chmod 600）并告警，仅用于影子期，生产必须显式设 env；
  4) 密码只存 PBKDF2 摘要，永不落明文、不进日志、不进快照。

两种使用模式 + 精细开关：
  AUTH_MODE         single（默认，单机版免登录全功能）| multi（多用户，强制登录+开放注册）
  未显式设置 AUTH_MODE 时，若存在任一旧 AUTH_* 变量则自动按 multi 兼容旧部署，
  且全部沿用原默认值，保证线上已有配置零变化。
  AUTH_ENABLED      是否挂载认证接口（默认开；影子差分若要比对路由集合可设 0）
  AUTH_REQUIRED     是否全站强制鉴权（默认 0=宽松，无 token 落 default，保证现有前端可用；
                    生产确认后设 1，未登录请求一律 401）
  AUTH_WRITE_GUARD  精准防护（默认 1）：即使宽松档，改动持仓的写接口也必须登录，
                    避免「免登录浏览」被利用来删改他人持仓；设 0 关闭。
  AUTH_ALLOW_REGISTER 公开注册开关（默认 0；multi 模式显式开启时默认 1）
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from contextvars import ContextVar
from datetime import datetime
from typing import Any

# 请求级上下文：中间件从 token 解析后写入；后台任务/CLI 无上下文时落 default。
current_owner: ContextVar[str] = ContextVar("astock_owner", default="default")
current_user: ContextVar[dict | None] = ContextVar("astock_user", default=None)

PBKDF2_ROUNDS = 200_000


class AuthError(Exception):
    """token 无效 / 过期 / 类型不符 / 用户被禁用，统一异常。"""


# ------------------------------------------------------------------ 密码哈希
def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ROUNDS)
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algo, rounds, salt_hex, hash_hex = encoded.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                 bytes.fromhex(salt_hex), int(rounds))
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


# ------------------------------------------------------------------ 配置
def _flag(name: str, default: bool) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "no", "off")


def _int_env(name: str, default: int) -> int:
    try:
        return int((os.environ.get(name) or "").strip() or default)
    except ValueError:
        return default


def _load_secret() -> str:
    env = (os.environ.get("JWT_SECRET") or "").strip()
    if env:
        return env
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    p = os.path.join(root, "data", ".secrets", "jwt_secret")
    try:
        if os.path.isfile(p):
            with open(p, encoding="ascii") as f:
                value = f.read().strip()
            if value:
                return value
        os.makedirs(os.path.dirname(p), exist_ok=True)
        value = secrets.token_urlsafe(48)
        with open(p, "w", encoding="ascii") as f:
            f.write(value)
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
        print("[auth] 未设 JWT_SECRET，已生成随机密钥到 data/.secrets/jwt_secret"
              "（影子期可用；生产请显式设置 env）", flush=True)
        return value
    except OSError as exc:
        raise RuntimeError("无法准备 JWT 密钥，请设置环境变量 JWT_SECRET") from exc


# 旧版部署只要出现任一认证变量，就认为是有意配置的多用户环境，自动兼容。
_LEGACY_AUTH_KEYS = (
    "AUTH_REQUIRED", "AUTH_WRITE_GUARD", "AUTH_ALLOW_REGISTER",
    "AUTH_ADMIN_PASSWORD", "AUTH_ADMIN_USER",
)


def _explicit_mode() -> str | None:
    raw = (os.environ.get("AUTH_MODE") or "").strip().lower()
    if raw in ("single", "standalone", "local"):
        return "single"
    if raw in ("multi", "multiuser", "multi_user"):
        return "multi"
    return None


class AuthConfig:
    def __init__(self) -> None:
        self.secret = _load_secret()
        self.access_ttl = _int_env("JWT_ACCESS_TTL", 2 * 3600)
        self.refresh_ttl = _int_env("JWT_REFRESH_TTL", 7 * 24 * 3600)
        self.enabled = _flag("AUTH_ENABLED", True)
        self.admin_user = (os.environ.get("AUTH_ADMIN_USER") or "admin").strip() or "admin"
        self.admin_password = os.environ.get("AUTH_ADMIN_PASSWORD") or ""

        explicit = _explicit_mode()
        legacy = any((os.environ.get(k) or "").strip() for k in _LEGACY_AUTH_KEYS)
        self.mode = explicit or ("multi" if legacy else "single")
        if self.mode == "single":
            # 单机版：clone 后零配置，匿名落 owner=default，持仓读写全可用，不弹登录。
            self.required = False
            self.write_guard = False
            self.allow_register = False
        elif explicit == "multi":
            # 显式开启多用户：默认强制登录 + 写保护 + 开放注册，旧变量仍可覆盖。
            self.required = _flag("AUTH_REQUIRED", True)
            self.write_guard = _flag("AUTH_WRITE_GUARD", True)
            self.allow_register = _flag("AUTH_ALLOW_REGISTER", True)
        else:
            # 由旧变量推断的既有部署：完全沿用原默认值，保证升级零行为变化。
            self.required = _flag("AUTH_REQUIRED", False)
            self.write_guard = _flag("AUTH_WRITE_GUARD", True)
            self.allow_register = _flag("AUTH_ALLOW_REGISTER", False)

    def describe(self) -> dict[str, Any]:
        """只回档位，不回密钥值。"""
        return {
            "mode": self.mode,
            "enabled": self.enabled, "required": self.required,
            "write_guard": self.write_guard, "allow_register": self.allow_register,
            "access_ttl": self.access_ttl, "refresh_ttl": self.refresh_ttl,
            "admin_user": self.admin_user,
            "secret_source": "env" if (os.environ.get("JWT_SECRET") or "").strip() else "file",
        }


# ------------------------------------------------------------------ JWT 编解码
def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(txt: str) -> bytes:
    return base64.urlsafe_b64decode(txt + "=" * (-len(txt) % 4))


def make_token(sub: str, role: str, ver: int, owner: str,
               typ: str, ttl: int, cfg: AuthConfig) -> str:
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {"sub": sub, "role": role, "ver": ver, "owner": owner,
               "typ": typ, "iat": now, "exp": now + ttl}
    h = _b64e(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p = _b64e(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = _b64e(hmac.new(cfg.secret.encode("utf-8"), f"{h}.{p}".encode("ascii"),
                         hashlib.sha256).digest())
    return f"{h}.{p}.{sig}"


def decode_token(token: str, cfg: AuthConfig, expect_typ: str = "access") -> dict:
    try:
        h, p, sig = token.split(".")
    except (ValueError, AttributeError):
        raise AuthError("token 格式错误")
    expected = _b64e(hmac.new(cfg.secret.encode("utf-8"), f"{h}.{p}".encode("ascii"),
                              hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        raise AuthError("token 签名无效")
    try:
        payload = json.loads(_b64d(p))
    except Exception:
        raise AuthError("token 负载损坏")
    if float(payload.get("exp", 0)) < time.time():
        raise AuthError("token 已过期")
    if expect_typ and payload.get("typ") != expect_typ:
        raise AuthError("token 类型不符")
    return payload


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ------------------------------------------------------------------ 用户存储
class UserStore:
    """直接操作 users 表。connection 可注入，自检用内存库。"""

    def __init__(self, connection: Any) -> None:
        self.conn = connection
        self._lock = threading.RLock()

    def ensure_admin(self, cfg: AuthConfig) -> bool:
        """首次启动按 env 建超管；已存在或没给初始密码则跳过。返回是否新建。"""
        if not cfg.admin_password:
            return False
        with self._lock:
            if self.conn.execute("SELECT 1 FROM users WHERE username=?",
                                 (cfg.admin_user,)).fetchone():
                return False
            self.conn.execute(
                "INSERT INTO users(username, display_name, password_hash, role, owner, "
                "must_change_pw, created_at) VALUES(?,?,?,?,?,?,?)",
                (cfg.admin_user, "超级管理员", hash_password(cfg.admin_password),
                 "admin", "default", 1, _now()),
            )
            return True

    def get(self, username: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM users WHERE username=?",
                                (username,)).fetchone()
        return dict(row) if row else None

    def list_users(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT id, username, display_name, role, owner, disabled, "
            "must_change_pw, created_at, last_login_at FROM users ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def list_active_owners(self) -> list[str]:
        """所有未禁用用户的 owner（去重），供后台 job 逐个身份执行。"""
        rows = self.conn.execute(
            "SELECT DISTINCT owner FROM users WHERE disabled=0 ORDER BY owner").fetchall()
        return [r["owner"] for r in rows if r["owner"]]

    def create(self, username: str, password: str, role: str = "user",
               owner: str | None = None, display_name: str | None = None) -> dict:
        username = (username or "").strip()
        if not username:
            raise ValueError("用户名不能为空")
        if role not in ("admin", "user"):
            raise ValueError("role 必须是 admin 或 user")
        if not password or len(password) < 8:
            raise ValueError("密码至少 8 位")
        with self._lock:
            if self.get(username):
                raise ValueError(f"用户 {username} 已存在")
            real_owner = owner or username
            self.conn.execute(
                "INSERT INTO users(username, display_name, password_hash, role, owner, "
                "created_at) VALUES(?,?,?,?,?,?)",
                (username, display_name or username, hash_password(password),
                 role, real_owner, _now()),
            )
        return self.get(username)

    def authenticate(self, username: str, password: str) -> dict | None:
        user = self.get((username or "").strip())
        if not user or user.get("disabled"):
            return None
        if not verify_password(password or "", user["password_hash"]):
            return None
        with self._lock:
            self.conn.execute("UPDATE users SET last_login_at=? WHERE username=?",
                              (_now(), user["username"]))
        return self.get(user["username"])

    def _bump(self, username: str, extra_sql: str = "", extra: tuple = ()) -> None:
        with self._lock:
            self.conn.execute(
                f"UPDATE users SET token_ver=token_ver+1{extra_sql} WHERE username=?",
                (*extra, username))

    def set_password(self, username: str, new_password: str) -> None:
        if not new_password or len(new_password) < 8:
            raise ValueError("密码至少 8 位")
        self._bump(username, ", password_hash=?, must_change_pw=0",
                   (hash_password(new_password),))

    def set_role(self, username: str, role: str) -> None:
        if role not in ("admin", "user"):
            raise ValueError("role 必须是 admin 或 user")
        self._bump(username, ", role=?", (role,))

    def set_disabled(self, username: str, disabled: bool) -> None:
        self._bump(username, ", disabled=?", (1 if disabled else 0,))

    def clear_must_change(self, username: str) -> None:
        with self._lock:
            self.conn.execute(
                "UPDATE users SET must_change_pw=0 WHERE username=?", (username,))


__all__ = [
    "AuthError", "AuthConfig", "UserStore", "current_owner", "current_user",
    "hash_password", "verify_password", "make_token", "decode_token",
]
