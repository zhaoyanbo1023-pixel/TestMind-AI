# -*- coding: utf-8 -*-
"""安全基石模块：Fernet 凭证加解密、脱敏、密码哈希、JWT 签发校验、Webhook Token 与 RBAC/项目隔离。"""

from __future__ import annotations

import base64
import functools
import hashlib
import os
import re
import secrets as _py_secrets
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import jwt
from cryptography.fernet import Fernet, InvalidToken
from flask import g, jsonify, request
from werkzeug.security import check_password_hash, generate_password_hash

_KEY_LOCK = threading.RLock()
_FERNET_CACHE: dict[tuple[str, str], tuple[bytes, Fernet]] = {}

_DEFAULT_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_DEFAULT_DB_PATH = os.path.join(_DEFAULT_BASE_DIR, "data", "testmind.db")


def _current_db_dir() -> str:
    db_path = os.environ.get("TESTMIND_DB_PATH") or _DEFAULT_DB_PATH
    return os.path.dirname(os.path.abspath(db_path))


def _derive_fernet_key(raw_secret: str) -> bytes:
    raw_bytes = raw_secret.strip().encode("utf-8")
    if len(raw_bytes) == 44:
        try:
            decoded = base64.urlsafe_b64decode(raw_bytes)
            if len(decoded) == 32:
                Fernet(raw_bytes)
                return raw_bytes
        except Exception:
            pass
    digest = hashlib.sha256(raw_bytes).digest()
    return base64.urlsafe_b64encode(digest)


def _resolve_fernet() -> tuple[bytes, Fernet]:
    env_key = os.environ.get("TESTMIND_SECRET_KEY", "").strip()
    db_dir = _current_db_dir()
    cache_key = (env_key, db_dir)

    with _KEY_LOCK:
        if env_key:
            cached = _FERNET_CACHE.get(cache_key)
            if cached is not None:
                return cached
            key_bytes = _derive_fernet_key(env_key)
            fernet = Fernet(key_bytes)
            _FERNET_CACHE[cache_key] = (key_bytes, fernet)
            return key_bytes, fernet

        key_file = os.path.join(db_dir, ".secret.key")
        cached = _FERNET_CACHE.get(cache_key)
        if cached is not None and os.path.exists(key_file):
            return cached

        os.makedirs(db_dir, exist_ok=True)
        key_bytes: bytes | None = None
        if os.path.exists(key_file):
            try:
                with open(key_file, "rb") as f:
                    raw = f.read().strip()
                if raw:
                    Fernet(raw)
                    key_bytes = raw
            except Exception:
                key_bytes = None

        if key_bytes is None:
            key_bytes = Fernet.generate_key()
            with open(key_file, "wb") as f:
                f.write(key_bytes)
            try:
                os.chmod(key_file, 0o600)
            except OSError:
                pass

        fernet = Fernet(key_bytes)
        _FERNET_CACHE[cache_key] = (key_bytes, fernet)
        return key_bytes, fernet


def encrypt_secret(raw: str | None) -> str:
    """使用 Fernet 加密敏感字符串；空串返回空串。"""
    if raw is None or str(raw) == "":
        return ""
    _, fernet = _resolve_fernet()
    return fernet.encrypt(str(raw).encode("utf-8")).decode("utf-8")


def decrypt_secret(enc: str | None) -> str:
    """解密 Fernet 密文；密钥不匹配或密文损坏时返回空串，绝不崩溃。"""
    if not enc or not isinstance(enc, str):
        return ""
    _, fernet = _resolve_fernet()
    try:
        return fernet.decrypt(enc.encode("utf-8")).decode("utf-8")
    except (InvalidToken, Exception):
        return ""


def mask_secret(raw: str | None) -> str:
    """按规范脱敏显示凭证：空串 -> ''，<=8 位 -> 首****尾/****，>8 位 -> 前3****后4。"""
    if not raw:
        return ""
    s = str(raw)
    if len(s) <= 8:
        if len(s) >= 4:
            return f"{s[0]}****{s[-1]}"
        return "****"
    return f"{s[:3]}****{s[-4:]}"


def is_masked_secret(val: str | None) -> bool:
    """判断传入值是否为空或包含脱敏占位符 '****'。"""
    if val is None:
        return True
    s = str(val).strip()
    return s == "" or "****" in s


def redact_text(text: str | None, secrets: list[str] | None = None) -> str:
    """脱敏文本中的显式敏感值、Bearer Token、API Key 与 Webhook Token。"""
    if text is None:
        return ""
    out = str(text)
    if secrets:
        for sec in sorted({str(s) for s in secrets if s}, key=len, reverse=True):
            if sec and sec in out:
                out = out.replace(sec, mask_secret(sec))

    out = re.sub(
        r'(?i)(authorization["\']?\s*[:=]\s*["\']?(?:bearer|basic)\s+)([^\s"\',;}]+)',
        lambda m: m.group(1) + mask_secret(m.group(2)),
        out,
    )
    out = re.sub(
        r'(?i)((?:x-api-key|api[_-]?key)["\']?\s*[:=]\s*["\']?)([^\s"\',;}]{4,})',
        lambda m: m.group(1) + mask_secret(m.group(2)),
        out,
    )
    out = re.sub(
        r"(?i)\b(bearer\s+)([A-Za-z0-9\-._~+/]{8,}=*)",
        lambda m: m.group(1) + mask_secret(m.group(2)),
        out,
    )
    out = re.sub(
        r"\b(sk-[A-Za-z0-9_-]{6,})\b",
        lambda m: mask_secret(m.group(1)),
        out,
    )
    out = re.sub(
        r"\b(tm_wh_[A-Za-z0-9_-]{6,})\b",
        lambda m: mask_secret(m.group(1)),
        out,
    )
    return out


def hash_password(password: str) -> str:
    return generate_password_hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    if not password or not password_hash:
        return False
    try:
        return check_password_hash(password_hash, password)
    except Exception:
        return False


def _get_jwt_secret() -> str:
    env_jwt = os.environ.get("TESTMIND_JWT_SECRET", "").strip()
    if env_jwt:
        return env_jwt
    key_bytes, _ = _resolve_fernet()
    return hashlib.sha256(b"testmind-jwt-signing:" + key_bytes).hexdigest()


def create_access_token(user_row: dict[str, Any] | Any) -> str:
    """为用户签发 HS256 JWT 访问令牌。"""
    ttl_hours = float(os.environ.get("TESTMIND_TOKEN_TTL_HOURS", "24"))
    now = datetime.now(timezone.utc)
    user_id = int(user_row["id"])
    payload = {
        "sub": str(user_id),
        "user_id": user_id,
        "username": str(user_row["username"]),
        "role": str(user_row["role"]),
        "iat": now,
        "exp": now + timedelta(hours=ttl_hours),
    }
    return jwt.encode(payload, _get_jwt_secret(), algorithm="HS256")


def decode_access_token(token: str) -> dict[str, Any] | None:
    """校验并解码 JWT；失败或过期返回 None。"""
    if not token or not isinstance(token, str):
        return None
    try:
        payload = jwt.decode(token.strip(), _get_jwt_secret(), algorithms=["HS256"])
        sub = payload.get("sub")
        user_id = payload.get("user_id", sub)
        if user_id is None:
            return None
        payload["user_id"] = int(user_id)
        return payload
    except Exception:
        return None


def hash_webhook_token(raw_token: str) -> str:
    return hashlib.sha256(str(raw_token).encode("utf-8")).hexdigest()


def generate_webhook_token() -> tuple[str, str, str]:
    """生成高熵 Webhook Token，返回 (raw_token, token_hash, token_prefix)。"""
    raw_token = f"tm_wh_{_py_secrets.token_urlsafe(24)}"
    token_hash = hash_webhook_token(raw_token)
    token_prefix = raw_token[:10]
    return raw_token, token_hash, token_prefix


def extract_bearer_token(allow_query_token: bool = False) -> str:
    auth_header = request.headers.get("Authorization", "")
    if auth_header:
        parts = auth_header.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
    if allow_query_token:
        q_token = request.args.get("token", "").strip()
        if q_token:
            return q_token
    return ""


def get_current_user(allow_query_token: bool = False) -> dict[str, Any] | None:
    """解析当前请求用户并实时校验数据库 is_active == 1。"""
    cached = getattr(g, "current_user", None)
    if cached is not None:
        return cached

    token = extract_bearer_token(allow_query_token=allow_query_token)
    if not token:
        return None
    payload = decode_access_token(token)
    if not payload:
        return None

    import db

    user = db.get_user_by_id(int(payload["user_id"]))
    if not user or int(user.get("is_active", 0)) != 1:
        return None
    g.current_user = user
    return user


def require_auth(
    fn: Callable[..., Any] | None = None,
    *,
    allow_query_token: bool = False,
) -> Callable[..., Any]:
    """Flask 认证装饰器：未登录、Token 无效或账号已禁用统一返回 401。"""

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            user = get_current_user(allow_query_token=allow_query_token)
            if not user:
                return jsonify({"error": "未登录或登录凭证已失效"}), 401
            return func(*args, **kwargs)

        return wrapper

    if fn is not None:
        return decorator(fn)
    return decorator


def require_admin(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Flask 系统管理员装饰器：未登录返回 401，非 admin 返回 403。"""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        user = get_current_user()
        if not user:
            return jsonify({"error": "未登录或登录凭证已失效"}), 401
        if user.get("role") != "admin":
            return jsonify({"error": "需要系统管理员权限"}), 403
        return fn(*args, **kwargs)

    return wrapper


def get_user_project_role(user: dict[str, Any], project_id: int) -> str | None:
    """按 SPEC 优先级返回用户在项目中的有效角色：admin / member / viewer / None。"""
    if not user:
        return None
    if user.get("role") == "admin":
        return "admin"

    import db

    member = db.get_project_member(project_id, int(user["id"]))
    if not member:
        return None
    if user.get("role") == "viewer":
        return "viewer"
    return str(member.get("role") or "member")


def get_accessible_project_ids(user: dict[str, Any]) -> list[int]:
    """返回当前用户有权限访问的所有项目 ID 列表。"""
    if not user:
        return []
    import db

    if user.get("role") == "admin":
        return [int(p["id"]) for p in db.list_projects()]
    return db.list_user_project_ids(int(user["id"]))


def resolve_project_access(
    project_id: int | str | None = None,
    *,
    write: bool = False,
    project_admin: bool = False,
    user: dict[str, Any] | None = None,
    allow_empty_project: bool = False,
) -> tuple[int | None, str | None, tuple[Any, int] | None]:
    """
    校验当前用户对目标项目的访问与写权限。

    返回 (resolved_project_id, effective_role, error_response_or_None)。
    - 未传 project_id 时自动解析为用户首个有权限的项目（绝不硬编码回退 project_id=1）。
    - 非 admin 且无项目成员资格时返回 403（或 allow_empty_project=True 时返回 (None, None, None)）。
    """
    cur_user = user or get_current_user()
    if not cur_user:
        return None, None, (jsonify({"error": "未登录或登录凭证已失效"}), 401)

    import db

    if project_id is None or str(project_id).strip() == "":
        accessible = get_accessible_project_ids(cur_user)
        if not accessible:
            if allow_empty_project and not write and not project_admin:
                return None, None, None
            return None, None, (jsonify({"error": "当前用户暂无可用项目权限"}), 403)
        pid = accessible[0]
    else:
        try:
            pid = int(project_id)
        except (TypeError, ValueError):
            return None, None, (jsonify({"error": "无效的项目 ID"}), 400)
        if pid <= 0:
            return None, None, (jsonify({"error": "无效的项目 ID"}), 400)

    eff_role = get_user_project_role(cur_user, pid)
    if eff_role is None:
        return None, None, (jsonify({"error": "无权访问该项目"}), 403)

    if not db.get_project(pid):
        return None, None, (jsonify({"error": "项目不存在"}), 404)

    if project_admin and eff_role != "admin":
        return pid, eff_role, (jsonify({"error": "需要项目管理员权限"}), 403)
    if write and eff_role not in ("admin", "member"):
        return pid, eff_role, (jsonify({"error": "只读角色无权执行写操作"}), 403)

    return pid, eff_role, None
