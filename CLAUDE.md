# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Start dev server (auto-reload)
fastapi dev app/main.py

# Start production server
fastapi run app/main.py

# Generate RSA key pair (first-time setup)
python generate_keys.py

# Run example AI App
fastapi dev example_app/main.py --port 8001

# CLI tools
python scripts/manage_permissions.py grant <user> <app_id> --level 2
python scripts/manage_permissions.py revoke <user> <app_id>
python scripts/manage_permissions.py list [--user <user>] [--app <app_id>]
python scripts/generate_register_link.py <employee_name>
python scripts/reset_password.py <employee_name> [--password <new_pw>]
python scripts/backup_sqlite.py [--db <path>] [--output <dir|file>] [--keep N]   # online backup, safe while running

# Preflight check (verify deployment environment)
python scripts/preflight_check.py
python scripts/preflight_check.py --test-user <employee_name>
python scripts/preflight_check.py --test-mail <address>   # send a real test mail via Exchange
```

No test suite exists yet.

## Architecture

### Dual Database Pattern

MSSQL (IT Master DB) is **read-only** — queries employee records (`nt_account`, `org_id`, `extension`) via raw SQL through `get_mssql_session`. SQLite (Auth Local DB) is **read-write** — stores accounts, auth codes, permissions, admin config via SQLAlchemy async ORM through `get_sqlite_session`. Tables are created in-code during `lifespan` startup (not via migrations).

### App Registry

Apps are registered in `config/apps.yaml` (not in DB). `load_registered_apps()` caches by file mtime and hot-reloads on change. `save_registered_apps()` writes back to YAML (used by admin CRUD). Each app has: `app_id`, bcrypt-hashed `client_secret`, `redirect_uri`, `name`, optional `allowed_orgs`, optional `default_level` (org default permission 1–2), optional `org_levels` (per-org level 0–3 overriding `default_level`, see Permission Model), optional `token_expire_hours` (JWT validity, default 12), optional `auth_provider` (`local` default / `keycloak` / `both` — see Keycloak Login), optional `app_url` (home page URL for Dashboard "前往" button — required for OAuth2 proxy apps since `/auth/login` redirect lacks the `state` param that OAuth2 proxy needs for CSRF validation).

### Authentication Flow

`POST /auth/login` → verify staff (MSSQL) → check account (SQLite) → bcrypt password → check app access rules → generate one-time auth code (5min TTL) → 303 redirect with `?code=xxx`. App backend then calls `POST /auth/token` with `code + client_secret` → gets RS256 JWT (12h).

### OIDC Provider

Standard OIDC endpoints in `app/oidc/` for OAuth2 proxy integration. Discovery at `/.well-known/openid-configuration`, JWKS at `/.well-known/jwks.json`, authorize at `/oidc/authorize`, token at `/oidc/token` (returns `access_token` + `id_token`), userinfo at `/oidc/userinfo`. All JWTs (access_token + id_token) use `AUTH_CENTER_BASE_URL` as `iss` and include `kid` header for JWKS key matching. Auth codes store `nonce` for OIDC replay protection. Supports `client_secret_post` and `client_secret_basic`. Token lifetime controlled by per-app `token_expire_hours`; OAuth2 proxy deployments should set `OAUTH2_PROXY_COOKIE_REFRESH` (e.g. `1h`) so the proxy periodically checks the id_token `exp` claim — when the JWT expires, re-authentication is forced without needing to manually sync `cookie-expire`.

### Keycloak Login (optional upstream IdP)

When `KEYCLOAK_ISSUER` + `KEYCLOAK_CLIENT_ID` are set, apps with `auth_provider: keycloak|both` in `apps.yaml` authenticate via Keycloak (`app/keycloak/`). AuthCenter is the relying party: Keycloak only replaces the password step — `verify_staff` (MSSQL), `check_app_access`, auth code and JWT issuance are unchanged, so apps need no changes. Flow: `/auth/login` or `/oidc/authorize` → `GET /auth/keycloak/start` (one-time row in `keycloak_login_states` + `kc_login` browser-binding cookie, PKCE) → Keycloak → `GET /auth/keycloak/callback` (verify id_token via JWKS, map `KEYCLOAK_USERNAME_CLAIM` [+ `KEYCLOAK_USERNAME_DOMAIN`] → `nt_account`) → auth code → app. `login_options()` in `app/keycloak/routes.py` is the single source for what a login page offers; both login POST handlers must keep rejecting local passwords when `allow_local` is false. `keycloak`-only apps fail closed (Keycloak unconfigured/unreachable or unknown `auth_provider` value = no login). Keycloak users need no `user_accounts` row; Dashboard / change-password / Admin still use local passwords.

### Permission Model (Per-User-Per-App Level)

Each user must have an explicit entry in `user_app_permissions` to access an app. No permission entry = access denied (403). The `level` integer maps to scopes automatically: 0→`[]`(denied), 1→`[read]`, 2→`[read,write]`, 3→`[read,write,admin]`. Level 0 explicitly denies access even if organization default would allow it. **Personal permission overrides org restriction**: if a user has an explicit `user_app_permissions` entry, access is determined solely by that level — `allowed_orgs` is NOT checked. Organization-based filtering via `allowed_orgs` only applies when there is no personal permission entry (fallback to org default). `default_level` only supports Level 1 and 2. **Per-org levels**: `org_levels: {org_id: 0–3}` overrides `default_level` for orgs listed in `allowed_orgs` (ignored otherwise); apps without `org_levels` behave exactly as before. The App 管理 page shows three org fields (Read / Read + Write / Admin) and posts `orgs_read` / `orgs_write` / `orgs_admin` (+ `orgs_none` for legacy level-less orgs); `_build_org_access()` in `app/admin/routes.py` turns them into `allowed_orgs` (union) + `default_level` (lowest level, capped at 2) + `org_levels` (the rest), so a rollback to code that ignores `org_levels` can only downgrade. The form also posts legacy `allowed_orgs` / `default_level` for an old process still running during deploy. Org level 3 only yields the `admin` scope — it never creates `app_admins` rows.

### Level 3 ↔ App Admin Auto-Sync

Granting Level 3 permission automatically assigns the user as App Admin (`auto_assigned=1`). Downgrading or revoking removes the auto-assigned entry but preserves manually assigned App Admin status. Deleting a user (`service.delete_user`) removes everything: account, all permissions, all `app_admins` rows (manual included) and pending tokens. Manual entries can also be removed by a Super Admin on the App Admin list page (`POST /admin/admins/remove`). 會員管理 (`list_users`) lists account-less people who still have permission / app-admin rows (`has_account=False`) so leftovers of resigned staff can be purged. The `app_admins` table has an `auto_assigned` BOOLEAN column to distinguish.

### Auto Mail (Exchange EWS)

When `EXCHANGE_SERVER`/`EXCHANGE_USER`/`EXCHANGE_PASSWORD`/`EXCHANGE_EMAIL` and `COMPANY_EMAIL_DOMAIN` are all set, `POST /auth/request-register` and `POST /auth/forgot-password` email a one-time link to `<nt_account>@<COMPANY_EMAIL_DOMAIN>` (`app/mail/links.py`) and post the delivery result (never the link) to the Teams webhook. Otherwise they fall back to the original "notify admin" Teams cards. `app/mail/exchange.py` wraps sync exchangelib (NTLM) in `asyncio.to_thread` and imports it lazily so a missing package can't break login. Per-employee 5-minute in-memory cooldown (`service.mail_cooldown_remaining`). On send failure the undelivered token is deleted so the admin can generate one manually.

`registration_tokens.purpose` separates `request` tokens (embedded in the not-registered page, anyone who types an employee name gets one — only valid for `/auth/request-register`) from `register` tokens (emailed / admin / CLI links — the only ones `/auth/register` accepts). Always pass `purpose=` to `consume_registration_token`.

### Two-Tier Admin

Super Admin supports two login methods: (1) `.env` fixed credentials (`ADMIN_USERNAME`/`ADMIN_PASSWORD`), verified with `hmac.compare_digest`; (2) employees listed in `SUPER_ADMIN_EMPLOYEES` env var (comma-separated), who authenticate with their normal password. App Admin is an employee assigned via `app_admins` table (manually or auto-assigned from Level 3) — authenticates with their normal password, then checked against the table. App Admin can edit their app's settings (per-org levels, token_expire_hours) but cannot create/delete apps. Both get a separate `admin_token` cookie (JWT with `aud="auth-center-admin"`, 2h TTL). Admin routes use `_verify_admin_cookie()` and `_require_super()` guards.

### Key Patterns

- **Rate limiting**: In-memory sliding window in `service.py` (per-IP, 10 attempts / 5 min)
- **Timing-attack prevention**: Dummy `bcrypt.verify` on unknown users; `hmac.compare_digest` for admin
- **Auth code consumption**: Atomic `DELETE ... RETURNING` to prevent double-spend
- **Background cleanup**: Hourly asyncio task in lifespan clears expired tokens
- **App access logging**: `app_access_log` table records each token exchange (user, app, IP, timestamp)
- **Templates**: Jinja2 initialized in `main.py`, passed to routers via `init_templates()`; `mail_enabled()` is a template global. Email templates live in `app/templates/email/`
- **Logging**: loguru formats with `{}` placeholders — `%s` is NOT substituted (some older log calls still use `%s`)
- **Schema changes**: production runs on a live SQLite DB with no migration tool — only additive changes in `lifespan` (`CREATE TABLE IF NOT EXISTS`, guarded `ALTER TABLE ADD COLUMN`), and old code must still start against the new schema (rollback)
- **Templates during deploy**: the old process may render new templates (Jinja auto-reload) — guard new context vars / globals with `is defined`
- **SQLite backups**: use `scripts/backup_sqlite.py` (Online Backup API); never `cp` the live `.db` (WAL data would be missing). Restore requires deleting stale `-wal`/`-shm`

## Conventions

- Language: Code in English, UI/docstrings/comments in Traditional Chinese
- All routes return Jinja2 HTML (no SPA) except `POST /auth/token` and OIDC endpoints which return JSON
- Admin routes are in `app/admin/routes.py`, user auth routes in `app/auth/routes.py`, OIDC routes in `app/oidc/routes.py`
- RSA keys in `keys/` directory (gitignored), paths configured via `.env`
- `passlib[bcrypt]` requires `bcrypt==4.0.1` (pinned — bcrypt 5.x breaks passlib)
