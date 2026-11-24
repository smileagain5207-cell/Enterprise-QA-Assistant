"""认证与用户管理。"""

from __future__ import annotations

import re
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..audit import record as audit_record
from ..config import settings
from ..passwords import password_problem
from ..ratelimit import SlidingWindowLimiter
from ..security import (
    clear_auth_cookie,
    create_access_token,
    get_current_user,
    hash_password,
    require_admin,
    set_auth_cookie,
    verify_password,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# 登录爆破防护：按“IP+邮箱”计数。单进程内存计数（api 只有 1 个 worker）。
_login_limiter = SlidingWindowLimiter(settings.login_max_attempts, settings.login_window_seconds)


def _client_ip(request: Request) -> str:
    """取真实客户端 IP。

    注意：docker-compose 里 uvicorn 带 --proxy-headers，
    所以反向代理场景下 request.client.host 已经是真实 IP。
    """
    return request.client.host if request.client else "unknown"


def _rate_key(request: Request, email: str) -> str:
    return f"{_client_ip(request)}|{email.strip().lower()}"


def _ensure_not_blocked(request: Request, email: str) -> None:
    key = _rate_key(request, email)
    wait = _login_limiter.retry_after(key)
    if wait > 0:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"失败次数过多，请 {wait} 秒后再试",
            headers={"Retry-After": str(wait)},
        )


def _check_password_strength(password: str, email: str = "") -> None:
    problem = password_problem(password, settings.password_min_length, email)
    if problem:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)


class RegisterIn(BaseModel):
    email: str = Field(min_length=3, max_length=200)
    password: str = Field(min_length=8, max_length=128)
    display_name: str = Field(default="", max_length=60)


class LoginIn(BaseModel):
    email: str
    password: str


class UserOut(BaseModel):
    id: uuid.UUID
    email: str
    display_name: str
    role: str
    department: str = "default"


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut


def _user_out(row) -> UserOut:
    return UserOut(
        id=row["id"],
        email=row["email"],
        display_name=row["display_name"] or row["email"].split("@")[0],
        role=row["role"],
        department=row.get("department") or "default",
    )


@router.post("/register", response_model=TokenOut)
async def register(payload: RegisterIn, request: Request) -> TokenOut:
    email = payload.email.strip().lower()
    if not _EMAIL_RE.match(email):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "邮箱格式不正确")

    pool = request.app.state.pool
    user_count = await pool.fetchval("SELECT count(*) FROM users")
    if user_count and not settings.allow_register:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "管理员已关闭自助注册")

    exists = await pool.fetchval("SELECT 1 FROM users WHERE lower(email) = $1", email)
    if exists:
        raise HTTPException(status.HTTP_409_CONFLICT, "该邮箱已注册")

    _check_password_strength(payload.password, email)
    role = "admin" if user_count == 0 else "user"
    row = await pool.fetchrow(
        "INSERT INTO users (email, display_name, password_hash, role) VALUES ($1, $2, $3, $4) "
        "RETURNING id, email, display_name, role, department, token_version",
        email,
        payload.display_name.strip(),
        hash_password(payload.password),
        role,
    )
    await audit_record(
        pool, action="register", request=request,
        actor={"id": row["id"], "email": row["email"]},
        target_type="user", target_id=row["id"], detail={"role": role},
    )
    token = create_access_token(str(row["id"]), row["role"], row.get("token_version") or 0)
    resp = JSONResponse(TokenOut(access_token=token, user=_user_out(row)).model_dump(mode="json"))
    set_auth_cookie(resp, token)
    return resp


@router.post("/login", response_model=TokenOut)
async def login(payload: LoginIn, request: Request) -> TokenOut:
    email = payload.email.strip().lower()
    _ensure_not_blocked(request, email)
    pool = request.app.state.pool
    row = await pool.fetchrow(
        "SELECT id, email, display_name, role, password_hash, is_active, department, token_version "
        "FROM users WHERE lower(email) = $1",
        email,
    )
    if row is None or not verify_password(payload.password, row["password_hash"]):
        _login_limiter.hit(_rate_key(request, email))
        await audit_record(
            pool, action="login_failed", request=request,
            actor={"email": email}, detail={"reason": "bad_credentials"}, ok=False,
        )
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "邮箱或密码错误")
    if not row["is_active"]:
        _login_limiter.hit(_rate_key(request, email))
        await audit_record(
            pool, action="login_failed", request=request,
            actor={"id": row["id"], "email": email}, detail={"reason": "inactive"}, ok=False,
        )
        raise HTTPException(status.HTTP_403_FORBIDDEN, "账号已被停用")

    # 登录成功清空计数，避免正常用户被前几次手误锁住
    _login_limiter.reset(_rate_key(request, email))
    await audit_record(
        pool, action="login", request=request,
        actor={"id": row["id"], "email": row["email"]},
        target_type="user", target_id=row["id"],
    )
    token = create_access_token(str(row["id"]), row["role"], row["token_version"] or 0)
    resp = JSONResponse(TokenOut(access_token=token, user=_user_out(row)).model_dump(mode="json"))
    set_auth_cookie(resp, token)
    return resp


@router.get("/me", response_model=UserOut)
async def me(user: dict = Depends(get_current_user)) -> UserOut:
    return UserOut(
        id=user["id"],
        email=user["email"],
        display_name=user["display_name"] or user["email"],
        role=user["role"],
        department=user.get("department") or "default",
    )


class ChangePasswordIn(BaseModel):
    old_password: str
    new_password: str = Field(min_length=8, max_length=128)


@router.post("/change-password")
async def change_password(
    payload: ChangePasswordIn, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    """登录用户修改自己的密码（需验证旧密码）。

    改密后 token_version+1：该用户所有旧 token（含当前这个）立即失效，
    返回的新 token 需要前端替换，否则下一次请求就会 401。
    """
    pool = request.app.state.pool
    row = await pool.fetchrow("SELECT password_hash FROM users WHERE id = $1", user["id"])
    if row is None or not verify_password(payload.old_password, row["password_hash"]):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "旧密码不正确")
    _check_password_strength(payload.new_password, user["email"])
    new_row = await pool.fetchrow(
        "UPDATE users SET password_hash = $2, token_version = token_version + 1 "
        "WHERE id = $1 RETURNING id, email, display_name, role, department, token_version",
        user["id"],
        hash_password(payload.new_password),
    )
    token = create_access_token(str(new_row["id"]), new_row["role"], new_row["token_version"])
    await audit_record(
        pool, action="password_change", request=request, actor=user,
        target_type="user", target_id=user["id"],
    )
    body = {
        "ok": True,
        "access_token": token,
        "token_type": "bearer",
        "user": _user_out(new_row).model_dump(mode="json"),
    }
    resp = JSONResponse(body)
    # 改密后旧 Cookie 里的 token 已因 token_version 失效，必须换发新 Cookie
    set_auth_cookie(resp, token)
    return resp


@router.post("/logout")
async def logout(request: Request, user: dict = Depends(get_current_user)) -> dict:
    """登出：token_version+1，该用户所有已发出的 token 立即失效（全设备），并清 Cookie。"""
    await request.app.state.pool.execute(
        "UPDATE users SET token_version = token_version + 1 WHERE id = $1", user["id"]
    )
    await audit_record(
        request.app.state.pool, action="logout", request=request, actor=user,
        target_type="user", target_id=user["id"],
    )
    resp = JSONResponse({"ok": True})
    clear_auth_cookie(resp)
    return resp


# ---------------------------- 管理员 ----------------------------


class UserPatchIn(BaseModel):
    role: str | None = None
    is_active: bool | None = None
    department: str | None = None


class AdminCreateUserIn(BaseModel):
    email: str = Field(min_length=3, max_length=200)
    password: str = Field(min_length=8, max_length=128)
    display_name: str = Field(default="", max_length=60)
    department: str = Field(default="default", max_length=60)
    role: str = "user"


@router.post("/users", status_code=status.HTTP_201_CREATED)
async def admin_create_user(
    payload: AdminCreateUserIn, request: Request, admin: dict = Depends(require_admin)
) -> dict:
    """管理员创建用户（关闭自助注册后，这是新增普通用户的正式入口）。"""
    email = payload.email.strip().lower()
    if not _EMAIL_RE.match(email):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "邮箱格式不正确")
    if payload.role not in ("user", "admin"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "角色只能是 user 或 admin")
    pool = request.app.state.pool
    exists = await pool.fetchval("SELECT 1 FROM users WHERE lower(email) = $1", email)
    if exists:
        raise HTTPException(status.HTTP_409_CONFLICT, "该邮箱已注册")
    _check_password_strength(payload.password, email)
    row = await pool.fetchrow(
        "INSERT INTO users (email, display_name, password_hash, role, department) "
        "VALUES ($1, $2, $3, $4, $5) RETURNING id, email, display_name, role, department",
        email,
        payload.display_name.strip(),
        hash_password(payload.password),
        payload.role,
        payload.department.strip() or "default",
    )
    await audit_record(
        request.app.state.pool, action="user_create", request=request, actor=admin,
        target_type="user", target_id=row["id"],
        detail={"email": email, "role": payload.role, "department": row["department"]},
    )
    return {
        "id": str(row["id"]),
        "email": row["email"],
        "display_name": row["display_name"],
        "role": row["role"],
        "department": row["department"] or "default",
    }


@router.get("/users")
async def list_users(request: Request, admin: dict = Depends(require_admin)) -> list[dict]:
    rows = await request.app.state.pool.fetch(
        "SELECT id, email, display_name, role, is_active, department, created_at FROM users ORDER BY created_at"
    )
    return [
        {
            "id": str(r["id"]),
            "email": r["email"],
            "display_name": r["display_name"],
            "role": r["role"],
            "is_active": r["is_active"],
            "department": r["department"] or "default",
            "created_at": r["created_at"].isoformat(),
        }
        for r in rows
    ]


@router.patch("/users/{user_id}")
async def patch_user(user_id: uuid.UUID, payload: UserPatchIn, request: Request, admin: dict = Depends(require_admin)) -> dict:
    if payload.role is not None and payload.role not in ("user", "admin"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "角色只能是 user 或 admin")
    row = await request.app.state.pool.fetchrow(
        "UPDATE users SET role = COALESCE($2, role), is_active = COALESCE($3, is_active), "
        "department = COALESCE($4, department) "
        "WHERE id = $1 RETURNING id, email, role, is_active, department",
        user_id,
        payload.role,
        payload.is_active,
        payload.department,
    )
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "用户不存在")
    return {
        "id": str(row["id"]),
        "email": row["email"],
        "role": row["role"],
        "is_active": row["is_active"],
        "department": row["department"] or "default",
    }
