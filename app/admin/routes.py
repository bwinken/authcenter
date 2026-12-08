"""Admin routes for Auth Center management (Super Admin + App Admin)."""

import hmac
import secrets
import time
from itertools import groupby
from urllib.parse import urlencode

import jwt
from fastapi import APIRouter, Cookie, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from passlib.hash import bcrypt
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import (
    AUTH_PROVIDER_LOCAL,
    AUTH_PROVIDERS,
    get_app_auth_provider,
    get_app_org_levels,
    get_settings,
    load_registered_apps,
    save_registered_apps,
)
from app.keycloak.client import is_keycloak_enabled
from app.database import get_sqlite_session, get_mssql_session
from app.auth import service
from loguru import logger
from app.auth.jwt_handler import create_token, verify_token

router = APIRouter(prefix="/admin", tags=["admin"])

VALID_LEVELS = {0: "Denied", 1: "Read", 2: "Read + Write", 3: "Full Admin"}
ADMIN_TOKEN_HOURS = 2


def _get_client_ip(request: Request) -> str:
    """Extract client IP from request, respecting X-Forwarded-For behind reverse proxy."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _get_templates() -> Jinja2Templates:
    from app.auth.routes import templates
    return templates


# ─── Admin Verification ───────────────────────────────────────

def _verify_admin_cookie(admin_token: str | None) -> dict | None:
    """Verify admin JWT cookie. Returns payload with 'role' (super_admin/app_admin) or None."""
    if admin_token is None:
        return None
    try:
        settings = get_settings()
        payload = verify_token(admin_token, settings.public_key, expected_aud="auth-center-admin")
        scopes = payload.get("scopes", [])
        if "super_admin" not in scopes and "app_admin" not in scopes:
            return None
        payload["is_super"] = "super_admin" in scopes
        return payload
    except jwt.PyJWTError:
        return None
    except Exception:
        logger.exception("Unexpected error verifying admin JWT")
        return None


def _require_super(admin: dict | None) -> bool:
    """Check if admin is super admin."""
    return admin is not None and admin.get("is_super", False)


def _forbidden(message: str = "您沒有權限執行此操作。") -> HTMLResponse:
    """回傳 403 Forbidden HTML 回應。"""
    return HTMLResponse(
        content=f"<h1>403 Forbidden</h1><p>{message}</p>",
        status_code=403,
    )


# ─── Audit Log ─────────────────────────────────────────────────

async def _log_action(
    sqlite_session: AsyncSession,
    admin_name: str,
    action: str,
    target: str = "",
    details: str = "",
) -> None:
    """Record an admin action in the audit log."""
    await sqlite_session.execute(
        text(
            "INSERT INTO admin_audit_log (admin_name, action, target, details) "
            "VALUES (:admin, :action, :target, :details)"
        ),
        {"admin": admin_name, "action": action, "target": target, "details": details},
    )
    await sqlite_session.commit()
    logger.info("Audit: %s | %s | %s | %s", admin_name, action, target, details)


# ─── App Admin Helpers ─────────────────────────────────────────

async def _get_admin_apps(sqlite_session: AsyncSession, employee_name: str) -> list[str]:
    """Get list of app_ids this employee is admin for."""
    result = await sqlite_session.execute(
        text("SELECT app_id FROM app_admins WHERE employee_name = :ename"),
        {"ename": service.normalize_employee_name(employee_name)},
    )
    return [row[0] for row in result.fetchall()]


async def _list_app_admins(
    sqlite_session: AsyncSession,
    app_id: str | None = None,
    app_ids: list[str] | None = None,
) -> list[dict]:
    """List app admin assignments, optionally filtered by app_id or app_ids list."""
    if app_id:
        result = await sqlite_session.execute(
            text("SELECT employee_name, app_id, assigned_by, assigned_at, auto_assigned FROM app_admins WHERE app_id = :aid ORDER BY employee_name"),
            {"aid": app_id},
        )
    elif app_ids is not None:
        placeholders = ", ".join(f":a{i}" for i in range(len(app_ids)))
        params = {f"a{i}": aid for i, aid in enumerate(app_ids)}
        result = await sqlite_session.execute(
            text(f"SELECT employee_name, app_id, assigned_by, assigned_at, auto_assigned FROM app_admins WHERE app_id IN ({placeholders}) ORDER BY employee_name, app_id"),
            params,
        )
    else:
        result = await sqlite_session.execute(
            text("SELECT employee_name, app_id, assigned_by, assigned_at, auto_assigned FROM app_admins ORDER BY employee_name, app_id"),
        )
    return [
        {"employee_name": r[0], "app_id": r[1], "assigned_by": r[2], "assigned_at": r[3], "auto_assigned": r[4]}
        for r in result.fetchall()
    ]


async def _fetch_available_orgs(mssql_session: AsyncSession) -> list[str]:
    """從 MSSQL 取得所有不重複的 org_id，供 App 管理頁面選擇。"""
    try:
        table = get_settings().MSSQL_TABLE
        result = await mssql_session.execute(
            text(f"SELECT DISTINCT org_id FROM {table} WHERE org_id IS NOT NULL ORDER BY org_id")
        )
        return [row[0] for row in result.fetchall()]
    except Exception:
        return []


# ─── Shared template context ──────────────────────────────────

def _base_ctx(request: Request, admin: dict, active_nav: str, **kwargs) -> dict:
    """Build base template context for admin pages."""
    ctx = {
        "request": request,
        "admin_name": admin.get("sub", ""),
        "is_super": admin.get("is_super", False),
        "active_nav": active_nav,
        "error": None,
        "success": None,
    }
    ctx.update(kwargs)
    return ctx


# ═══════════════════════════════════════════════════════════════
# LOGIN / LOGOUT
# ═══════════════════════════════════════════════════════════════

@router.get("/login", response_class=HTMLResponse)
async def admin_login_page(request: Request):
    """渲染管理員登入頁面。"""
    templates = _get_templates()
    return templates.TemplateResponse("admin_login.html", {"request": request, "error": None})


@router.post("/login", response_class=HTMLResponse)
async def admin_login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    sqlite_session: AsyncSession = Depends(get_sqlite_session),
    mssql_session: AsyncSession = Depends(get_mssql_session),
):
    """處理管理員登入。

    驗證流程：
    1. 先比對 .env 中的 Super Admin 帳密（hmac.compare_digest 常數時間比對）
    2. 若非 Super Admin，嘗試員工帳密認證
    3. 認證成功後查 app_admins 表確認是否為 App Admin
    4. 簽發 admin JWT（2 小時有效），存入 admin_token cookie
    """
    templates = _get_templates()
    settings = get_settings()
    username = username.strip().lower()

    # Rate limit check
    client_ip = _get_client_ip(request)
    service.record_attempt(client_ip)
    if not service.check_rate_limit(client_ip):
        return templates.TemplateResponse("admin_login.html", {
            "request": request, "error": "登入嘗試過於頻繁，請 5 分鐘後再試。",
        })

    # 1. Check Super Admin (.env)
    if (
        settings.ADMIN_PASSWORD
        and hmac.compare_digest(username, settings.ADMIN_USERNAME)
        and hmac.compare_digest(password, settings.ADMIN_PASSWORD)
    ):
        token = create_token(
            sub=username,
            org_id="",
            scopes=["super_admin"],
            aud="auth-center-admin",
            expire_hours=ADMIN_TOKEN_HOURS,
        )
        await _log_action(sqlite_session, username, "login", target="super_admin")
        response = RedirectResponse("/admin/dashboard", status_code=303)
        response.set_cookie(
            key="admin_token", value=token,
            httponly=True, samesite="lax", max_age=ADMIN_TOKEN_HOURS * 3600,
        )
        return response

    # 2. Try employee authentication (Super Admin employee / App Admin)
    staff, error = await service.authenticate(mssql_session, sqlite_session, username, password)

    if error == "needs_registration":
        return templates.TemplateResponse("admin_login.html", {
            "request": request, "error": "此員工尚未註冊 AuthCenter 帳號，請先完成註冊。",
        })

    if staff is None:
        return templates.TemplateResponse("admin_login.html", {
            "request": request, "error": "帳號或密碼錯誤。",
        })

    # 3. Check if this employee is a designated Super Admin
    if staff.employee_name in settings.SUPER_ADMIN_EMPLOYEES:
        token = create_token(
            sub=staff.employee_name,
            org_id=staff.org_id,
            scopes=["super_admin"],
            aud="auth-center-admin",
            expire_hours=ADMIN_TOKEN_HOURS,
        )
        await _log_action(sqlite_session, staff.employee_name, "login", target="super_admin(employee)")
        response = RedirectResponse("/admin/dashboard", status_code=303)
        response.set_cookie(
            key="admin_token", value=token,
            httponly=True, samesite="lax", max_age=ADMIN_TOKEN_HOURS * 3600,
        )
        return response

    # 4. Check if this employee is an app admin
    admin_apps = await _get_admin_apps(sqlite_session, staff.employee_name)
    if not admin_apps:
        return templates.TemplateResponse("admin_login.html", {
            "request": request, "error": "您沒有管理員權限。",
        })

    token = create_token(
        sub=staff.employee_name,
        org_id=staff.org_id,
        scopes=["app_admin"],
        aud="auth-center-admin",
        expire_hours=ADMIN_TOKEN_HOURS,
    )
    await _log_action(sqlite_session, staff.employee_name, "login", target="app_admin", details=f"apps={admin_apps}")
    response = RedirectResponse("/admin/dashboard", status_code=303)
    response.set_cookie(
        key="admin_token", value=token,
        httponly=True, samesite="lax", max_age=ADMIN_TOKEN_HOURS * 3600,
    )
    return response


@router.get("/logout")
async def admin_logout():
    """管理員登出，清除 admin_token cookie 並重導至登入頁。"""
    response = RedirectResponse("/admin/login", status_code=303)
    response.delete_cookie("admin_token")
    return response


# ═══════════════════════════════════════════════════════════════
# DASHBOARD
# ═══════════════════════════════════════════════════════════════

@router.get("/dashboard", response_class=HTMLResponse)
async def admin_dashboard(
    request: Request,
    admin_token: str | None = Cookie(default=None),
    sqlite_session: AsyncSession = Depends(get_sqlite_session),
    show_link: str = Query(default=""),
):
    """管理後台總覽頁。

    顯示已註冊 App 數量、個人權限記錄數、App Admin 數量等統計資訊。
    Super Admin 看到所有 App，App Admin 只看到自己管理的 App。
    當帶有 show_link 參數時，查詢該員工最新的 registration token 並顯示連結。
    """
    admin = _verify_admin_cookie(admin_token)
    if admin is None:
        return RedirectResponse("/admin/login", status_code=303)

    templates = _get_templates()
    settings = get_settings()
    apps = load_registered_apps()

    # Count permissions
    result = await sqlite_session.execute(text("SELECT COUNT(*) FROM user_app_permissions"))
    perm_count = result.scalar() or 0

    # Count app admins
    result = await sqlite_session.execute(text("SELECT COUNT(*) FROM app_admins"))
    admin_count = result.scalar() or 0

    # For App Admin, filter to their apps
    admin_apps = []
    if not admin.get("is_super"):
        admin_apps = await _get_admin_apps(sqlite_session, admin["sub"])

    # Pending registration requests
    pending = await service.get_pending_registrations(sqlite_session)
    if not admin.get("is_super") and admin_apps:
        pending = [p for p in pending if p["app_id"] in admin_apps]

    ctx = _base_ctx(request, admin, "dashboard",
                    apps=apps, perm_count=perm_count, admin_count=admin_count,
                    admin_apps=admin_apps, pending_registrations=pending)

    # 若有 show_link 參數，查詢該員工最新的 registration token 並顯示連結
    if show_link.strip() and admin.get("is_super"):
        employee_name = show_link.strip().lower()
        result = await sqlite_session.execute(
            text(
                "SELECT token FROM registration_tokens "
                "WHERE employee_name = :ename AND purpose = :purpose AND expires_at > :now "
                "ORDER BY expires_at DESC LIMIT 1"
            ),
            {"ename": employee_name, "purpose": service.TOKEN_PURPOSE_REGISTER, "now": time.time()},
        )
        row = result.fetchone()
        if row:
            link = f"{settings.AUTH_CENTER_BASE_URL}/auth/register?token={row[0]}"
            ctx["register_link_info"] = {"employee_name": employee_name, "link": link}

    return templates.TemplateResponse("admin_dashboard.html", ctx)


@router.post("/generate-register-link")
async def generate_register_link(
    request: Request,
    employee_name: str = Form(...),
    admin_token: str | None = Cookie(default=None),
    sqlite_session: AsyncSession = Depends(get_sqlite_session),
):
    """管理員產生註冊連結（24 小時有效）。

    取代 CLI 工具，讓管理員在 Dashboard 直接產生連結。
    使用 PRG 模式：產生後重導回 Dashboard，避免重新整理頁面時重複產生。
    """
    admin = _verify_admin_cookie(admin_token)
    if admin is None:
        return RedirectResponse("/admin/login", status_code=303)
    if not admin.get("is_super"):
        return _forbidden("僅 Super Admin 可以產生註冊連結。")

    settings = get_settings()
    employee_name = employee_name.strip().lower()

    # Clean up old pending tokens for this employee, then generate new 24-hour token
    await sqlite_session.execute(
        text("DELETE FROM registration_tokens WHERE employee_name = :ename"),
        {"ename": employee_name},
    )
    await sqlite_session.commit()
    token = await service.generate_registration_token(
        sqlite_session, employee_name, app_id="", redirect_uri="",
        ttl=service.REGISTER_LINK_TTL, purpose=service.TOKEN_PURPOSE_REGISTER,
    )
    link = f"{settings.AUTH_CENTER_BASE_URL}/auth/register?token={token}"

    await _log_action(
        sqlite_session, admin["sub"], "generate_register_link",
        target=employee_name, details=f"link={link}",
    )

    # PRG: 重導回 Dashboard，帶上 show_link 參數以顯示產生的連結
    qs = urlencode({"show_link": employee_name})
    return RedirectResponse(f"/admin/dashboard?{qs}", status_code=303)


@router.post("/generate-reset-link")
async def generate_reset_link(
    request: Request,
    employee_name: str = Form(...),
    admin_token: str | None = Cookie(default=None),
    sqlite_session: AsyncSession = Depends(get_sqlite_session),
):
    """管理員產生密碼重設連結（6 小時有效）。

    與註冊連結相同模式：管理員複製連結給使用者，使用者自行設定新密碼。
    使用 PRG 模式：產生後重導回會員管理頁面。
    """
    admin = _verify_admin_cookie(admin_token)
    if admin is None:
        return RedirectResponse("/admin/login", status_code=303)
    if not admin.get("is_super"):
        return _forbidden("僅 Super Admin 可以產生重設連結。")

    settings = get_settings()
    employee_name = employee_name.strip().lower()

    # Verify the employee has an existing account
    has_account = await service.check_account_exists(sqlite_session, employee_name)
    if not has_account:
        qs = urlencode({"err": f"{employee_name} 尚未註冊帳號，無法重設密碼。"})
        return RedirectResponse(f"/admin/users?{qs}", status_code=303)

    # Clean up old reset tokens for this employee
    await sqlite_session.execute(
        text("DELETE FROM password_reset_tokens WHERE employee_name = :ename"),
        {"ename": employee_name},
    )
    await sqlite_session.commit()

    token = await service.generate_password_reset_token(sqlite_session, employee_name)
    link = f"{settings.AUTH_CENTER_BASE_URL}/auth/reset-password?token={token}"

    await _log_action(
        sqlite_session, admin["sub"], "generate_reset_link",
        target=employee_name, details=f"link={link}",
    )

    qs = urlencode({"show_reset_link": employee_name})
    return RedirectResponse(f"/admin/users?{qs}", status_code=303)


@router.post("/deny-registration")
async def deny_registration(
    request: Request,
    employee_name: str = Form(...),
    admin_token: str | None = Cookie(default=None),
    sqlite_session: AsyncSession = Depends(get_sqlite_session),
):
    """管理員拒絕待處理的註冊請求，刪除該員工的 registration tokens。"""
    admin = _verify_admin_cookie(admin_token)
    if admin is None:
        return RedirectResponse("/admin/login", status_code=303)
    if not admin.get("is_super"):
        return _forbidden("僅 Super Admin 可以拒絕註冊請求。")

    employee_name = employee_name.strip().lower()
    await service.deny_pending_registration(sqlite_session, employee_name)

    await _log_action(
        sqlite_session, admin["sub"], "deny_registration",
        target=employee_name, details="registration request denied",
    )

    return RedirectResponse("/admin/dashboard", status_code=303)


# ═══════════════════════════════════════════════════════════════
# APP MANAGEMENT (Super Admin only)
# ═══════════════════════════════════════════════════════════════

@router.get("/apps", response_class=HTMLResponse)
async def apps_page(
    request: Request,
    admin_token: str | None = Cookie(default=None),
    mssql_session: AsyncSession = Depends(get_mssql_session),
    sqlite_session: AsyncSession = Depends(get_sqlite_session),
):
    """App 管理頁面。

    Super Admin 可查看所有 App 並新增/刪除；
    App Admin 僅可查看並編輯自己管理的 App 設定（不可新增/刪除）。
    """
    admin = _verify_admin_cookie(admin_token)
    if admin is None:
        return RedirectResponse("/admin/login", status_code=303)

    templates = _get_templates()
    apps = load_registered_apps()
    available_orgs = await _fetch_available_orgs(mssql_session)

    # App Admin: filter to their managed apps only
    if not admin.get("is_super"):
        admin_app_ids = await _get_admin_apps(sqlite_session, admin["sub"])
        apps = {k: v for k, v in apps.items() if k in admin_app_ids}

    ctx = _base_ctx(request, admin, "apps", apps=apps, new_secret=None, available_orgs=available_orgs)
    return templates.TemplateResponse("admin_apps.html", ctx)


def _split_orgs(raw: str | None) -> list[str]:
    """把逗號分隔的組織代碼字串拆成清單。"""
    return [d.strip() for d in (raw or "").split(",") if d.strip()]


def _build_org_access(orgs_by_level: list[tuple[int, list[str]]]) -> tuple[list[str], int, dict[str, int]]:
    """把「各權限等級的組織清單」轉成 apps.yaml 的 (allowed_orgs, default_level, org_levels)。

    default_level 取所有組織中最低的等級（上限 2），org_levels 只記錄等級與它不同的組織。
    因此舊資料（所有允許組織同一等級）存回去格式不變；退版到不認得 org_levels 的版本時，
    各組織只會降到最低等級，不會被提升。
    同一組織出現在多個清單時以先傳入者為準（呼叫端由低到高傳入）。
    """
    levels: dict[str, int] = {}
    for level, orgs in orgs_by_level:
        for org in orgs:
            levels.setdefault(org, level)
    if not levels:
        return [], 0, {}
    default_level = min(min(levels.values()), 2)
    # 排序：Read → Read+Write → Admin → 未指定（0）；同等級維持原順序
    allowed = sorted(levels, key=lambda org: (levels[org] == 0, levels[org]))
    org_levels = {org: levels[org] for org in allowed if levels[org] != default_level}
    return allowed, default_level, org_levels


@router.post("/apps/update", response_class=HTMLResponse)
async def update_app(
    request: Request,
    app_id: str = Form(...),
    app_name: str = Form(default=""),
    redirect_uri: str = Form(default=""),
    app_url: str = Form(default=""),
    allowed_orgs: str = Form(default=""),
    default_level: int = Form(default=0),
    orgs_read: str | None = Form(default=None),
    orgs_write: str | None = Form(default=None),
    orgs_admin: str | None = Form(default=None),
    orgs_none: str | None = Form(default=None),
    token_expire_hours: int = Form(default=12),
    auth_provider: str = Form(default=""),
    admin_token: str | None = Cookie(default=None),
    sqlite_session: AsyncSession = Depends(get_sqlite_session),
    mssql_session: AsyncSession = Depends(get_mssql_session),
):
    """更新 App 的存取規則（Super Admin 或該 App 的 App Admin）。

    可修改各組織的權限（orgs_read / orgs_write / orgs_admin → allowed_orgs、default_level、org_levels）、
    token_expire_hours、app_url；
    登入方式（auth_provider）僅 Super Admin 可修改。
    變更會寫回 config/apps.yaml 並記錄至 audit log。
    App Admin 僅能修改自己管理的 App，且不能刪除 App。
    """
    admin = _verify_admin_cookie(admin_token)
    if admin is None:
        return RedirectResponse("/admin/login", status_code=303)

    # App Admin 僅能修改自己管理的 App
    if not admin.get("is_super"):
        admin_apps = await _get_admin_apps(sqlite_session, admin["sub"])
        if app_id not in admin_apps:
            return _forbidden("您沒有權限修改此 App 的設定。")

    templates = _get_templates()
    apps = load_registered_apps()
    available_orgs = await _fetch_available_orgs(mssql_session)

    if app_id not in apps:
        ctx = _base_ctx(request, admin, "apps", apps=apps, new_secret=None, available_orgs=available_orgs, error=f"App '{app_id}' 不存在。")
        return templates.TemplateResponse("admin_apps.html", ctx)

    # 登入方式（Super Admin 可修改）：先驗證再動其他欄位，避免改到一半才報錯
    old_provider = get_app_auth_provider(apps[app_id])
    new_provider = auth_provider.strip().lower()
    provider_changing = admin.get("is_super") and new_provider and new_provider != old_provider
    if provider_changing:
        provider_error = ""
        if new_provider not in AUTH_PROVIDERS:
            provider_error = f"不支援的登入方式：{new_provider}"
        elif new_provider != AUTH_PROVIDER_LOCAL and not is_keycloak_enabled():
            provider_error = "尚未設定 Keycloak（KEYCLOAK_ISSUER / KEYCLOAK_CLIENT_ID），無法啟用 Keycloak 登入。"
        if provider_error:
            ctx = _base_ctx(request, admin, "apps", apps=apps, new_secret=None, available_orgs=available_orgs, error=provider_error)
            return templates.TemplateResponse("admin_apps.html", ctx)

    old_org_levels = get_app_org_levels(apps[app_id])
    if orgs_read is not None or orgs_write is not None or orgs_admin is not None:
        # 三欄位表單：Read / Read+Write / Admin 各自的組織清單（orgs_none＝在允許清單內但沒有等級的舊資料）
        orgs, default_level, new_org_levels = _build_org_access([
            (0, _split_orgs(orgs_none)),
            (1, _split_orgs(orgs_read)),
            (2, _split_orgs(orgs_write)),
            (3, _split_orgs(orgs_admin)),
        ])
    else:
        # 舊版表單（部署前開著的頁面、外部腳本）：allowed_orgs + default_level，個別等級保留現有設定
        orgs = _split_orgs(allowed_orgs)
        # default_level 不允許 level 3
        default_level = max(0, min(2, default_level))
        new_org_levels = {org: old_org_levels[org] for org in orgs if org in old_org_levels}

    # Super Admin 可修改 App 名稱
    old_name = apps[app_id].get("name", app_id)
    name_changed = ""
    if admin.get("is_super") and app_name.strip() and app_name.strip() != old_name:
        apps[app_id]["name"] = app_name.strip()
        name_changed = f", name: {old_name}→{app_name.strip()}"

    old_orgs = apps[app_id].get("allowed_orgs", [])
    old_default_level = apps[app_id].get("default_level", 0)
    old_token_hours = apps[app_id].get("token_expire_hours", 12)
    token_expire_hours = max(1, min(720, token_expire_hours))
    apps[app_id]["allowed_orgs"] = orgs
    apps[app_id]["default_level"] = default_level
    apps[app_id]["token_expire_hours"] = token_expire_hours
    org_levels_changed = ""
    if new_org_levels != old_org_levels:
        org_levels_changed = f", org_levels: {old_org_levels}→{new_org_levels}"
    if new_org_levels:
        apps[app_id]["org_levels"] = new_org_levels
    else:
        apps[app_id].pop("org_levels", None)

    # Super Admin 可修改 redirect_uri 和 app_url
    old_redirect_uri = apps[app_id].get("redirect_uri", "")
    redirect_uri_changed = ""
    if admin.get("is_super") and redirect_uri.strip() and redirect_uri.strip() != old_redirect_uri:
        apps[app_id]["redirect_uri"] = redirect_uri.strip()
        redirect_uri_changed = f", redirect_uri: {old_redirect_uri}→{redirect_uri.strip()}"

    # app_url：應用程式首頁網址（Super Admin 可修改）
    old_app_url = apps[app_id].get("app_url", "")
    app_url_changed = ""
    if admin.get("is_super"):
        new_app_url = app_url.strip()
        if new_app_url != old_app_url:
            if new_app_url:
                apps[app_id]["app_url"] = new_app_url
            else:
                apps[app_id].pop("app_url", None)
            app_url_changed = f", app_url: {old_app_url or '(空)'}→{new_app_url or '(空)'}"

    provider_changed = ""
    if provider_changing:
        if new_provider == AUTH_PROVIDER_LOCAL:
            apps[app_id].pop("auth_provider", None)
        else:
            apps[app_id]["auth_provider"] = new_provider
        provider_changed = f", auth_provider: {old_provider}→{new_provider}"

    save_registered_apps(apps)

    await _log_action(
        sqlite_session, admin["sub"], "update_app", target=app_id,
        details=f"allowed_orgs: {old_orgs}→{orgs}, default_level: {old_default_level}→{default_level}{org_levels_changed}, token_expire_hours: {old_token_hours}→{token_expire_hours}{name_changed}{redirect_uri_changed}{app_url_changed}{provider_changed}",

    )

    apps = load_registered_apps()
    ctx = _base_ctx(request, admin, "apps", apps=apps, new_secret=None, available_orgs=available_orgs,
                    success=f"已更新 {apps[app_id].get('name', app_id)} 的存取規則。")
    return templates.TemplateResponse("admin_apps.html", ctx)


@router.post("/apps/create", response_class=HTMLResponse)
async def create_app(
    request: Request,
    new_app_id: str = Form(...),
    new_app_name: str = Form(...),
    new_redirect_uri: str = Form(...),
    admin_token: str | None = Cookie(default=None),
    sqlite_session: AsyncSession = Depends(get_sqlite_session),
    mssql_session: AsyncSession = Depends(get_mssql_session),
):
    """新增 App 到 apps.yaml（僅 Super Admin）。

    自動產生隨機 client_secret 並以 bcrypt 雜湊儲存。
    新增成功後顯示明文 secret 一次（此後無法再次查看）。
    """
    admin = _verify_admin_cookie(admin_token)
    if admin is None:
        return RedirectResponse("/admin/login", status_code=303)
    if not admin.get("is_super"):
        return _forbidden("僅 Super Admin 可以建立 App。")

    templates = _get_templates()
    apps = load_registered_apps()
    available_orgs = await _fetch_available_orgs(mssql_session)

    new_app_id = new_app_id.strip().lower()
    if not new_app_id:
        ctx = _base_ctx(request, admin, "apps", apps=apps, new_secret=None, available_orgs=available_orgs, error="App ID 不可為空。")
        return templates.TemplateResponse("admin_apps.html", ctx)

    if new_app_id in apps:
        ctx = _base_ctx(request, admin, "apps", apps=apps, new_secret=None, available_orgs=available_orgs, error=f"App ID '{new_app_id}' 已存在。")
        return templates.TemplateResponse("admin_apps.html", ctx)

    # Generate client_secret
    plain_secret = secrets.token_urlsafe(32)
    hashed_secret = bcrypt.hash(plain_secret)

    apps[new_app_id] = {
        "app_id": new_app_id,
        "client_secret": hashed_secret,
        "redirect_uri": new_redirect_uri.strip(),
        "name": new_app_name.strip(),
        "allowed_orgs": [],
        "default_level": 0,
        "token_expire_hours": 12,
    }
    save_registered_apps(apps)

    await _log_action(
        sqlite_session, admin["sub"], "create_app", target=new_app_id,
        details=f"name={new_app_name.strip()}, redirect_uri={new_redirect_uri.strip()}",

    )

    apps = load_registered_apps()
    ctx = _base_ctx(request, admin, "apps", apps=apps,
                    new_secret={"app_id": new_app_id, "secret": plain_secret},
                    available_orgs=available_orgs,
                    success=f"已新增 App：{new_app_name.strip()}")
    return templates.TemplateResponse("admin_apps.html", ctx)


@router.post("/apps/delete", response_class=HTMLResponse)
async def delete_app(
    request: Request,
    app_id: str = Form(...),
    admin_token: str | None = Cookie(default=None),
    sqlite_session: AsyncSession = Depends(get_sqlite_session),
    mssql_session: AsyncSession = Depends(get_mssql_session),
):
    """從 apps.yaml 中刪除 App（僅 Super Admin）。

    刪除後該 App 的 OAuth flow 將無法使用。已存在的 per-user 權限不會自動刪除。
    """
    admin = _verify_admin_cookie(admin_token)
    if admin is None:
        return RedirectResponse("/admin/login", status_code=303)
    if not admin.get("is_super"):
        return _forbidden("僅 Super Admin 可以刪除 App。")

    templates = _get_templates()
    apps = load_registered_apps()
    available_orgs = await _fetch_available_orgs(mssql_session)

    if app_id not in apps:
        ctx = _base_ctx(request, admin, "apps", apps=apps, new_secret=None, available_orgs=available_orgs, error=f"App '{app_id}' 不存在。")
        return templates.TemplateResponse("admin_apps.html", ctx)

    app_name = apps[app_id].get("name", app_id)
    del apps[app_id]
    save_registered_apps(apps)

    await _log_action(
        sqlite_session, admin["sub"], "delete_app", target=app_id,
        details=f"name={app_name}",

    )

    apps = load_registered_apps()
    ctx = _base_ctx(request, admin, "apps", apps=apps, new_secret=None, available_orgs=available_orgs,
                    success=f"已刪除 App：{app_name}")
    return templates.TemplateResponse("admin_apps.html", ctx)


# ═══════════════════════════════════════════════════════════════
# PERMISSIONS MANAGEMENT
# ═══════════════════════════════════════════════════════════════

@router.get("/permissions", response_class=HTMLResponse)
async def permissions_page(
    request: Request,
    admin_token: str | None = Cookie(default=None),
    sqlite_session: AsyncSession = Depends(get_sqlite_session),
    user_filter: str = Query(default=""),
    app_filter: str = Query(default=""),
):
    """權限管理頁面。

    顯示使用者的 per-app 個人權限列表，支援依使用者名稱及 App ID 篩選。
    - Super Admin：可查看所有 app 的權限。
    - App Admin：僅顯示自己管理的 app 的權限，下拉選單也僅列出管理的 app。
    """
    admin = _verify_admin_cookie(admin_token)
    if admin is None:
        return RedirectResponse("/admin/login", status_code=303)

    templates = _get_templates()
    user_filter = user_filter.strip()
    app_filter = app_filter.strip()

    # App Admin can only see their apps
    admin_apps = None
    if not admin.get("is_super"):
        admin_apps = await _get_admin_apps(sqlite_session, admin["sub"])
        if app_filter and app_filter not in admin_apps:
            app_filter = ""

    permissions = await service.list_permissions(
        sqlite_session,
        employee_name=user_filter or None,
        app_id=app_filter or None,
    )

    # Filter permissions for App Admin
    if admin_apps is not None:
        permissions = [p for p in permissions if p["app_id"] in admin_apps]

    apps = load_registered_apps()
    # For App Admin, only show their apps in the dropdown
    visible_apps = apps if admin.get("is_super") else {k: v for k, v in apps.items() if k in (admin_apps or [])}

    # Group permissions by app (already sorted by app_id, level DESC)
    grouped_permissions = {
        app_id: list(perms)
        for app_id, perms in groupby(permissions, key=lambda p: p["app_id"])
    }

    ctx = _base_ctx(request, admin, "permissions",
                    permissions=permissions, grouped_permissions=grouped_permissions,
                    apps=visible_apps, valid_levels=VALID_LEVELS,
                    user_filter=user_filter, app_filter=app_filter)
    return templates.TemplateResponse("admin_permissions.html", ctx)


@router.post("/permissions", response_class=HTMLResponse)
async def grant_permission(
    request: Request,
    employee_name: str = Form(...),
    app_id: str = Form(...),
    level: int = Form(...),
    admin_token: str | None = Cookie(default=None),
    sqlite_session: AsyncSession = Depends(get_sqlite_session),
):
    """授予使用者對指定 App 的存取等級。

    接收 employee_name、app_id、level（1-3），驗證 App 存在後寫入資料庫。
    App Admin 僅能授權自己管理的 app，若嘗試授權非管理的 app 會被重導回權限頁面。
    操作完成後記錄 audit log。
    """
    admin = _verify_admin_cookie(admin_token)
    if admin is None:
        return RedirectResponse("/admin/login", status_code=303)

    templates = _get_templates()
    employee_name = service.normalize_employee_name(employee_name)
    admin_name = admin.get("sub", "")

    # App Admin can only manage their apps
    if not admin.get("is_super"):
        admin_apps = await _get_admin_apps(sqlite_session, admin_name)
        if app_id not in admin_apps:
            return _forbidden("您沒有權限管理此 App 的權限。")

    level = max(0, min(3, level))

    apps = load_registered_apps()
    if app_id not in apps:
        err_permissions = await service.list_permissions(sqlite_session)
        err_grouped = {
            aid: list(perms)
            for aid, perms in groupby(err_permissions, key=lambda p: p["app_id"])
        }
        ctx = _base_ctx(request, admin, "permissions",
                        permissions=err_permissions, grouped_permissions=err_grouped,
                        apps=apps, valid_levels=VALID_LEVELS,
                        user_filter="", app_filter="",
                        error=f"App ID '{app_id}' 不存在。")
        return templates.TemplateResponse("admin_permissions.html", ctx)

    await service.set_user_level(sqlite_session, employee_name, app_id, level, admin_name)
    await _log_action(
        sqlite_session, admin_name, "set_user_level", target=f"{employee_name}→{app_id}",
        details=f"level={level}",
    )

    return RedirectResponse("/admin/permissions", status_code=303)


@router.post("/permissions/revoke", response_class=HTMLResponse)
async def revoke_permission(
    request: Request,
    employee_name: str = Form(...),
    app_id: str = Form(...),
    admin_token: str | None = Cookie(default=None),
    sqlite_session: AsyncSession = Depends(get_sqlite_session),
):
    """撤銷使用者對指定 App 的個人權限。

    App Admin 僅能撤銷自己管理的 app 的權限。成功撤銷後記錄 audit log。
    """
    admin = _verify_admin_cookie(admin_token)
    if admin is None:
        return RedirectResponse("/admin/login", status_code=303)

    admin_name = admin.get("sub", "")
    employee_name = service.normalize_employee_name(employee_name)

    # App Admin can only revoke their apps
    if not admin.get("is_super"):
        admin_apps = await _get_admin_apps(sqlite_session, admin_name)
        if app_id not in admin_apps:
            return _forbidden("您沒有權限管理此 App 的權限。")

    deleted = await service.remove_user_permission(sqlite_session, employee_name, app_id)
    if deleted:
        await _log_action(
            sqlite_session, admin_name, "revoke_permission", target=f"{employee_name}→{app_id}",
    
        )

    return RedirectResponse("/admin/permissions", status_code=303)


# ═══════════════════════════════════════════════════════════════
# APP ADMIN MANAGEMENT (Super Admin only)
# ═══════════════════════════════════════════════════════════════

@router.get("/admins", response_class=HTMLResponse)
async def admins_page(
    request: Request,
    msg: str = "",
    err: str = "",
    admin_token: str | None = Cookie(default=None),
    sqlite_session: AsyncSession = Depends(get_sqlite_session),
):
    """App Admin 列表頁面（Super Admin 或 App Admin）。

    App Admin 由權限管理頁面的 Level 3 授權自動同步產生，此頁面不提供指派功能；
    早期手動指派、沒有對應 Level 3 權限的記錄，Super Admin 可在此移除。
    """
    admin = _verify_admin_cookie(admin_token)
    if admin is None:
        return RedirectResponse("/admin/login", status_code=303)

    templates = _get_templates()
    apps = load_registered_apps()

    if admin.get("is_super"):
        app_admins = await _list_app_admins(sqlite_session)
    else:
        admin_app_ids = await _get_admin_apps(sqlite_session, admin["sub"])
        app_admins = await _list_app_admins(sqlite_session, app_ids=admin_app_ids)
        apps = {k: v for k, v in apps.items() if k in admin_app_ids}

    ctx = _base_ctx(request, admin, "admins", app_admins=app_admins, apps=apps,
                    success=msg or None, error=err or None)
    return templates.TemplateResponse("admin_admins.html", ctx)


@router.post("/admins/remove", response_class=HTMLResponse)
async def remove_app_admin(
    request: Request,
    employee_name: str = Form(...),
    app_id: str = Form(...),
    admin_token: str | None = Cookie(default=None),
    sqlite_session: AsyncSession = Depends(get_sqlite_session),
):
    """移除手動指派的 App Admin 記錄（僅 Super Admin）。

    Level 3 自動同步的記錄不在此移除（降級或撤銷權限時會自動消失）；
    手動指派的記錄沒有對應的權限可撤銷，只能從這裡移除。
    """
    admin = _verify_admin_cookie(admin_token)
    if admin is None:
        return RedirectResponse("/admin/login", status_code=303)
    if not admin.get("is_super"):
        return _forbidden("僅 Super Admin 可以移除 App Admin。")

    employee_name = service.normalize_employee_name(employee_name)
    result = await sqlite_session.execute(
        text(
            "DELETE FROM app_admins "
            "WHERE employee_name = :ename AND app_id = :aid AND auto_assigned IS NOT 1"
        ),
        {"ename": employee_name, "aid": app_id},
    )
    await sqlite_session.commit()

    if result.rowcount > 0:
        await _log_action(
            sqlite_session, admin["sub"], "remove_app_admin", target=f"{employee_name}→{app_id}",
        )
        qs = urlencode({"msg": f"已移除 {employee_name} 的 App Admin（{app_id}）。"})
    else:
        qs = urlencode({"err": "找不到可移除的記錄；Level 3 自動同步的 App Admin 請至權限管理調整。"})
    return RedirectResponse(f"/admin/admins?{qs}", status_code=303)


# ═══════════════════════════════════════════════════════════════
# APP ACCESS LOG (使用者存取紀錄)
# ═══════════════════════════════════════════════════════════════


@router.get("/access-log", response_class=HTMLResponse)
async def access_log_page(
    request: Request,
    admin_token: str | None = Cookie(default=None),
    sqlite_session: AsyncSession = Depends(get_sqlite_session),
    page: int = Query(default=1, ge=1),
    app_filter: str = Query(default="", alias="app"),
    user_filter: str = Query(default="", alias="user"),
):
    """App 存取紀錄頁面，顯示使用者透過 App 取得 Token 的歷史。

    - Super Admin：查看所有 App 存取紀錄。
    - App Admin：僅顯示自己管理的 App 相關紀錄。
    支援依 App 及使用者篩選。
    """
    admin = _verify_admin_cookie(admin_token)
    if admin is None:
        return RedirectResponse("/admin/login", status_code=303)

    templates = _get_templates()
    page_size = 50
    offset = (page - 1) * page_size

    # Build query conditions
    conditions = []
    params: dict = {}

    if not admin.get("is_super"):
        admin_apps = await _get_admin_apps(sqlite_session, admin["sub"])
        if not admin_apps:
            admin_apps = ["__none__"]
        placeholders = ", ".join(f":mapp{i}" for i in range(len(admin_apps)))
        for i, app in enumerate(admin_apps):
            params[f"mapp{i}"] = app
        conditions.append(f"app_id IN ({placeholders})")

    if app_filter:
        conditions.append("app_id = :app_filter")
        params["app_filter"] = app_filter

    if user_filter:
        conditions.append("employee_name LIKE :user_filter")
        params["user_filter"] = f"%{user_filter}%"

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    # Count
    result = await sqlite_session.execute(
        text(f"SELECT COUNT(*) FROM app_access_log {where}"), params,
    )
    total = result.scalar() or 0

    # Fetch page
    params["limit"] = page_size
    params["offset"] = offset
    result = await sqlite_session.execute(
        text(f"SELECT id, employee_name, app_id, app_name, ip_address, created_at "
             f"FROM app_access_log {where} ORDER BY created_at DESC LIMIT :limit OFFSET :offset"),
        params,
    )
    logs = [
        {"id": r[0], "employee_name": r[1], "app_id": r[2], "app_name": r[3],
         "ip_address": r[4], "created_at": r[5]}
        for r in result.fetchall()
    ]

    # Stats: total accesses today, unique users today
    result = await sqlite_session.execute(
        text(f"SELECT COUNT(*), COUNT(DISTINCT employee_name) FROM app_access_log "
             f"{'WHERE ' + ' AND '.join(conditions) + ' AND ' if conditions else 'WHERE '}"
             f"date(created_at) = date('now')"),
        {k: v for k, v in params.items() if k not in ("limit", "offset")},
    )
    row = result.fetchone()
    today_count = row[0] if row else 0
    today_users = row[1] if row else 0

    # Get app list for filter dropdown
    if admin.get("is_super"):
        app_result = await sqlite_session.execute(
            text("SELECT DISTINCT app_id, app_name FROM app_access_log ORDER BY app_id"),
        )
    else:
        app_result = await sqlite_session.execute(
            text(f"SELECT DISTINCT app_id, app_name FROM app_access_log WHERE app_id IN ({placeholders}) ORDER BY app_id"),
            {k: v for k, v in params.items() if k.startswith("mapp")},
        )
    app_options = [{"app_id": r[0], "app_name": r[1]} for r in app_result.fetchall()]

    total_pages = max(1, (total + page_size - 1) // page_size)
    ctx = _base_ctx(request, admin, "access_log",
                    logs=logs, page=page, total_pages=total_pages, total=total,
                    today_count=today_count, today_users=today_users,
                    app_options=app_options, app_filter=app_filter, user_filter=user_filter)
    return templates.TemplateResponse("admin_access_log.html", ctx)


# ═══════════════════════════════════════════════════════════════
# AUDIT LOG
# ═══════════════════════════════════════════════════════════════

@router.get("/audit-log", response_class=HTMLResponse)
async def audit_log_page(
    request: Request,
    admin_token: str | None = Cookie(default=None),
    sqlite_session: AsyncSession = Depends(get_sqlite_session),
    page: int = Query(default=1, ge=1),
):
    """操作紀錄頁面，顯示所有管理員操作的 audit log，支援分頁（每頁 50 筆）。

    - Super Admin：查看所有操作紀錄。
    - App Admin：僅顯示與自己或自己管理的 app 相關的紀錄。
    """
    admin = _verify_admin_cookie(admin_token)
    if admin is None:
        return RedirectResponse("/admin/login", status_code=303)

    templates = _get_templates()
    page_size = 50
    offset = (page - 1) * page_size

    # App Admin: filter to their app-related actions
    if admin.get("is_super"):
        result = await sqlite_session.execute(
            text("SELECT COUNT(*) FROM admin_audit_log"),
        )
        total = result.scalar() or 0
        result = await sqlite_session.execute(
            text("SELECT id, admin_name, action, target, details, created_at "
                 "FROM admin_audit_log ORDER BY created_at DESC LIMIT :limit OFFSET :offset"),
            {"limit": page_size, "offset": offset},
        )
    else:
        admin_apps = await _get_admin_apps(sqlite_session, admin["sub"])
        if not admin_apps:
            admin_apps = ["__none__"]
        placeholders = ", ".join(f":app{i}" for i in range(len(admin_apps)))
        params = {f"app{i}": app for i, app in enumerate(admin_apps)}
        params["ename"] = admin["sub"]

        # Show logs where target contains their app_id or their name
        like_conditions = " OR ".join(f"target LIKE :like{i}" for i in range(len(admin_apps)))
        for i, app in enumerate(admin_apps):
            params[f"like{i}"] = f"%{app}%"

        result = await sqlite_session.execute(
            text(f"SELECT COUNT(*) FROM admin_audit_log WHERE admin_name = :ename OR {like_conditions}"),
            params,
        )
        total = result.scalar() or 0
        params["limit"] = page_size
        params["offset"] = offset
        result = await sqlite_session.execute(
            text(f"SELECT id, admin_name, action, target, details, created_at "
                 f"FROM admin_audit_log WHERE admin_name = :ename OR {like_conditions} "
                 f"ORDER BY created_at DESC LIMIT :limit OFFSET :offset"),
            params,
        )

    logs = [
        {"id": r[0], "admin_name": r[1], "action": r[2], "target": r[3],
         "details": r[4], "created_at": r[5]}
        for r in result.fetchall()
    ]

    total_pages = max(1, (total + page_size - 1) // page_size)
    ctx = _base_ctx(request, admin, "audit",
                    logs=logs, page=page, total_pages=total_pages, total=total)
    return templates.TemplateResponse("admin_audit_log.html", ctx)


# ─── User Account Management (Super Admin Only) ──────────────


@router.get("/users", response_class=HTMLResponse)
async def manage_users(
    request: Request,
    search: str = "",
    msg: str = "",
    err: str = "",
    show_reset_link: str = "",
    admin_token: str | None = Cookie(default=None),
    sqlite_session: AsyncSession = Depends(get_sqlite_session),
    mssql_session: AsyncSession = Depends(get_mssql_session),
):
    """已註冊會員管理頁面（僅 Super Admin）。

    列出所有已註冊帳號，依組織代碼分組展開。
    支援以 employee_name 搜尋篩選。
    當帶有 show_reset_link 參數時，顯示該員工的密碼重設連結。
    """
    admin = _verify_admin_cookie(admin_token)
    if admin is None:
        return RedirectResponse("/admin/login", status_code=303)
    if not admin.get("is_super"):
        return _forbidden("僅 Super Admin 可以管理使用者帳號。")

    templates = _get_templates()
    users = await service.list_users(sqlite_session)

    # Filter by search term
    if search.strip():
        term = search.strip().lower()
        users = [u for u in users if term in u["employee_name"]]

    # Batch query MSSQL for org_id
    org_map: dict[str, str] = {}
    if users:
        table = get_settings().MSSQL_TABLE
        names = [u["employee_name"] for u in users]
        # SQLAlchemy doesn't support IN with named params for tuples easily,
        # use a manual approach with individual params
        placeholders = ", ".join(f":n{i}" for i in range(len(names)))
        params = {f"n{i}": name for i, name in enumerate(names)}
        result = await mssql_session.execute(
            text(f"SELECT nt_account, org_id FROM {table} WHERE nt_account IN ({placeholders})"),
            params,
        )
        org_map = {str(r[0]).strip().lower(): r[1] for r in result.fetchall()}

    # Attach org_id and group by org；員工主檔查不到的人（多半已離職）集中在同一組，方便清理
    for u in users:
        u["org_id"] = org_map.get(u["employee_name"], "查無員工資料（可能已離職）")

    # Group by org_id
    org_groups: dict[str, list[dict]] = {}
    for u in users:
        org_groups.setdefault(u["org_id"], []).append(u)
    # Sort orgs alphabetically
    org_groups = dict(sorted(org_groups.items()))

    ctx = _base_ctx(request, admin, "users",
                    org_groups=org_groups,
                    user_count=sum(1 for u in users if u["has_account"]),
                    no_account_count=sum(1 for u in users if not u["has_account"]),
                    org_count=len(org_groups), search=search,
                    reset_password=None,
                    success=msg or None, error=err or None)

    # Show reset link if just generated
    if show_reset_link.strip():
        emp = show_reset_link.strip().lower()
        result = await sqlite_session.execute(
            text(
                "SELECT token FROM password_reset_tokens "
                "WHERE employee_name = :ename AND expires_at > :now "
                "ORDER BY expires_at DESC LIMIT 1"
            ),
            {"ename": emp, "now": time.time()},
        )
        row = result.fetchone()
        if row:
            settings = get_settings()
            link = f"{settings.AUTH_CENTER_BASE_URL}/auth/reset-password?token={row[0]}"
            ctx["reset_link_info"] = {"employee_name": emp, "link": link}

    return templates.TemplateResponse("admin_users.html", ctx)


@router.post("/users/reset-password", response_class=HTMLResponse)
async def reset_user_password(
    request: Request,
    employee_name: str = Form(...),
    admin_token: str | None = Cookie(default=None),
    sqlite_session: AsyncSession = Depends(get_sqlite_session),
    mssql_session: AsyncSession = Depends(get_mssql_session),
):
    """管理員強制重設使用者密碼（僅 Super Admin）。"""
    admin = _verify_admin_cookie(admin_token)
    if admin is None:
        return RedirectResponse("/admin/login", status_code=303)
    if not admin.get("is_super"):
        return _forbidden("僅 Super Admin 可以重設使用者密碼。")

    templates = _get_templates()
    new_password = await service.admin_reset_password(sqlite_session, employee_name)

    await _log_action(
        sqlite_session, admin["sub"], "reset_password", target=employee_name,

    )

    # Re-load users page with password displayed
    users = await service.list_users(sqlite_session)
    table = get_settings().MSSQL_TABLE
    names = [u["employee_name"] for u in users]
    org_map: dict[str, str] = {}
    if names:
        placeholders = ", ".join(f":n{i}" for i in range(len(names)))
        params = {f"n{i}": name for i, name in enumerate(names)}
        result = await mssql_session.execute(
            text(f"SELECT nt_account, org_id FROM {table} WHERE nt_account IN ({placeholders})"),
            params,
        )
        org_map = {r[0]: r[1] for r in result.fetchall()}

    for u in users:
        u["org_id"] = org_map.get(u["employee_name"], "未知")
    org_groups: dict[str, list[dict]] = {}
    for u in users:
        org_groups.setdefault(u["org_id"], []).append(u)
    org_groups = dict(sorted(org_groups.items()))

    ctx = _base_ctx(
        request, admin, "users",
        org_groups=org_groups, user_count=len(users),
        org_count=len(org_groups), search="",
        reset_password={"employee_name": employee_name, "password": new_password},
        success=f"已重設 {employee_name} 的密碼。",
    )
    return templates.TemplateResponse("admin_users.html", ctx)


@router.post("/users/delete", response_class=HTMLResponse)
async def delete_user_account(
    request: Request,
    employee_name: str = Form(...),
    admin_token: str | None = Cookie(default=None),
    sqlite_session: AsyncSession = Depends(get_sqlite_session),
):
    """刪除使用者的帳號、所有權限與 App Admin 記錄（僅 Super Admin）。"""
    admin = _verify_admin_cookie(admin_token)
    if admin is None:
        return RedirectResponse("/admin/login", status_code=303)
    if not admin.get("is_super"):
        return _forbidden("僅 Super Admin 可以刪除使用者帳號。")

    deleted = await service.delete_user(sqlite_session, employee_name)

    if deleted:
        await _log_action(
            sqlite_session, admin["sub"], "delete_user", target=employee_name,
    
        )

    if deleted:
        qs = urlencode({"msg": f"已刪除 {employee_name} 的帳號、權限與 App Admin 記錄。"})
    else:
        qs = urlencode({"err": f"找不到使用者 {employee_name}"})
    return RedirectResponse(f"/admin/users?{qs}", status_code=303)


# ═══════════════════════════════════════════════════════════════
# GUIDE (all admins)
# ═══════════════════════════════════════════════════════════════

@router.get("/guide", response_class=HTMLResponse)
async def guide_page(
    request: Request,
    admin_token: str | None = Cookie(default=None),
):
    """使用指南頁面，說明各項管理功能的操作方式。"""
    admin = _verify_admin_cookie(admin_token)
    if admin is None:
        return RedirectResponse("/admin/login", status_code=303)

    templates = _get_templates()
    settings = get_settings()
    ctx = _base_ctx(request, admin, "guide",
                    auth_center_base_url=settings.AUTH_CENTER_BASE_URL)
    return templates.TemplateResponse("admin_guide.html", ctx)
