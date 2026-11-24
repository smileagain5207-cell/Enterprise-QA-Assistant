"""密码哈希、JWT、鉴权依赖。"""

from __future__ import annotations

import datetime as dt
import uuid

import asyncpg
import bcrypt
import jwt
from fastapi import Depends, HTTPException, Request, status

from .config import settings

ALGORITHM = "HS256"


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except ValueError:
        return False


def create_access_token(user_id: str, role: str, token_version: int = 0) -> str:
    now = dt.datetime.now(dt.UTC)
    payload = {
        "sub": str(user_id),
        "role": role,
        "ver": int(token_version),
        "iat": int(now.timestamp()),
        "exp": int((now + dt.timedelta(minutes=settings.access_token_expire_minutes)).timestamp()),
    }
    return jwt.encode(payload, settings.secret_key, algorithm=ALGORITHM)


def decode_token(token: str) -> dict:
    try:
        return jwt.decode(token, settings.secret_key, algorithms=[ALGORITHM])
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "登录已过期，请重新登录") from exc
    except jwt.PyJWTError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "无效的登录凭证") from exc


def _extract_token(request: Request) -> str:
    """取登录凭证：优先 Authorization 头，其次 httpOnly Cookie。

    为什么不接受 `?token=`：token 会进 Nginx access log、浏览器历史、Referer，等同泄露。
    为什么还保留 Bearer：脚本/CI/验证脚本/第三方集成用 Bearer 最方便，
    放在前面保证“显式指定的凭证优先”，不会和浏览器 Cookie 互相干扰。
    为什么推荐 Cookie：httpOnly 后 JS 读不到，XSS 偷不走（localStorage 一偷一个准）。
    """
    header = request.headers.get("Authorization", "")
    if header.lower().startswith("bearer "):
        token = header[7:].strip()
        if token:
            return token

    if settings.auth_cookie_enabled:
        cookie = request.cookies.get(settings.auth_cookie_name)
        if cookie:
            return cookie

    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "缺少登录凭证")


def set_auth_cookie(response, token: str) -> None:
    """下发 httpOnly Cookie。

    samesite=lax：前端与 API 同站不同端口属于 same-site，Lax 下仍会带上；
    同时能挡住大部分 CSRF（跨站 POST 不会自动带 Cookie）。
    """
    if not settings.auth_cookie_enabled:
        return
    response.set_cookie(
        key=settings.auth_cookie_name,
        value=token,
        max_age=settings.access_token_expire_minutes * 60,
        httponly=True,
        samesite="lax",
        secure=settings.auth_cookie_secure,
        path="/",
    )


def clear_auth_cookie(response) -> None:
    if not settings.auth_cookie_enabled:
        return
    response.delete_cookie(settings.auth_cookie_name, path="/")


async def get_current_user(request: Request) -> dict:
    token = _extract_token(request)
    payload = decode_token(token)
    pool: asyncpg.Pool = request.app.state.pool
    row = await pool.fetchrow(
        "SELECT id, email, display_name, role, is_active, department, token_version FROM users WHERE id = $1",
        uuid.UUID(payload["sub"]),
    )
    if row is None or not row["is_active"]:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "用户不存在或已被停用")
    # token 版本不匹配 → 已被改密/登出/管理员强制失效
    if int(payload.get("ver", 0)) != int(row["token_version"] or 0):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "登录已失效，请重新登录")
    return dict(row)


async def require_admin(user: dict = Depends(get_current_user)) -> dict:
    if user["role"] != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "需要管理员权限")
    return user
