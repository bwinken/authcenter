"""Application configuration loaded from .env and apps.yaml."""

import re
from pathlib import Path
from functools import lru_cache
from urllib.parse import quote_plus

import yaml
from dotenv import load_dotenv
import os

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings:
    # MSSQL (IT Master DB - Read Only)
    MSSQL_HOST: str = os.getenv("MSSQL_HOST", "localhost")
    MSSQL_PORT: int = int(os.getenv("MSSQL_PORT", "1433"))
    MSSQL_USER: str = os.getenv("MSSQL_USER", "sa")
    MSSQL_PASSWORD: str = os.getenv("MSSQL_PASSWORD", "")
    MSSQL_DATABASE: str = os.getenv("MSSQL_DATABASE", "it_master")
    MSSQL_DRIVER: str = os.getenv("MSSQL_DRIVER", "ODBC Driver 17 for SQL Server")
    _raw_mssql_table: str = os.getenv("MSSQL_TABLE", "staff")

    @property
    def MSSQL_TABLE(self) -> str:
        table = self._raw_mssql_table
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]{0,127}", table):
            raise ValueError(f"MSSQL_TABLE contains invalid characters: {table!r}")
        return table

    # SQLite (Auth Local DB)
    SQLITE_PATH: str = os.getenv("SQLITE_PATH", str(BASE_DIR / "auth_local.db"))

    # RSA Keys
    PRIVATE_KEY_PATH: str = os.getenv("PRIVATE_KEY_PATH", str(BASE_DIR / "keys" / "private.pem"))
    PUBLIC_KEY_PATH: str = os.getenv("PUBLIC_KEY_PATH", str(BASE_DIR / "keys" / "public.pem"))

    # Teams Webhook
    TEAMS_WEBHOOK_URL: str = os.getenv("TEAMS_WEBHOOK_URL", "")

    # 公司 Email 域名（nt_account → email，如 kane.beh@company.com）
    # 用於 Teams 通知與 OIDC id_token / userinfo 的 email claim
    COMPANY_EMAIL_DOMAIN: str = os.getenv("COMPANY_EMAIL_DOMAIN", "")

    # HTTP Proxy (for outbound requests like Teams Webhook)
    HTTP_PROXY: str = os.getenv("HTTP_PROXY", "")

    # Exchange 寄信（EWS + NTLM）：設定齊全（含 COMPANY_EMAIL_DOMAIN）時，
    # 註冊申請與忘記密碼會自動把連結寄到員工信箱
    EXCHANGE_SERVER: str = os.getenv("EXCHANGE_SERVER", "")
    EXCHANGE_USER: str = os.getenv("EXCHANGE_USER", "")          # DOMAIN\username 或 UPN
    EXCHANGE_PASSWORD: str = os.getenv("EXCHANGE_PASSWORD", "")
    EXCHANGE_EMAIL: str = os.getenv("EXCHANGE_EMAIL", "")        # 寄件信箱

    # Keycloak（上游 OIDC 身分提供者，可選）：設定 KEYCLOAK_ISSUER 與 KEYCLOAK_CLIENT_ID 後，
    # 可在 apps.yaml 以 auth_provider 指定哪些 App 改由 Keycloak 驗證身分
    KEYCLOAK_ISSUER: str = os.getenv("KEYCLOAK_ISSUER", "").strip().rstrip("/")   # https://kc.company.com/realms/<realm>
    KEYCLOAK_CLIENT_ID: str = os.getenv("KEYCLOAK_CLIENT_ID", "").strip()
    KEYCLOAK_CLIENT_SECRET: str = os.getenv("KEYCLOAK_CLIENT_SECRET", "")
    # 用 token 裡的哪個 claim 對應 MSSQL 的 nt_account
    KEYCLOAK_USERNAME_CLAIM: str = os.getenv("KEYCLOAK_USERNAME_CLAIM", "").strip() or "preferred_username"
    # claim 值帶網域（如 kane.beh@company.com）時填入該網域：網域相符才接受，並去掉網域後當作 nt_account
    KEYCLOAK_USERNAME_DOMAIN: str = os.getenv("KEYCLOAK_USERNAME_DOMAIN", "").strip().lstrip("@").lower()
    KEYCLOAK_SCOPE: str = os.getenv("KEYCLOAK_SCOPE", "").strip() or "openid profile email"
    # Keycloak 憑證由內部 CA 簽發時，指向該 CA 的 PEM 檔（會與系統信任的 CA 一併使用）
    KEYCLOAK_CA_BUNDLE: str = os.getenv("KEYCLOAK_CA_BUNDLE", "").strip()
    # 使用者在登入頁看到的名稱（按鈕顯示「使用<名稱>登入」）；使用者不需要知道背後是 Keycloak
    KEYCLOAK_DISPLAY_NAME: str = os.getenv("KEYCLOAK_DISPLAY_NAME", "").strip() or "公司帳號"

    # Server
    AUTH_CENTER_BASE_URL: str = os.getenv("AUTH_CENTER_BASE_URL", "http://localhost:8000")

    # Super Admin
    ADMIN_USERNAME: str = os.getenv("ADMIN_USERNAME", "admin")
    ADMIN_PASSWORD: str = os.getenv("ADMIN_PASSWORD", "")
    SUPER_ADMIN_EMPLOYEES: list[str] = [
        name.strip().lower()
        for name in os.getenv("SUPER_ADMIN_EMPLOYEES", "").split(",")
        if name.strip()
    ]

    @property
    def mssql_url(self) -> str:
        driver = self.MSSQL_DRIVER.replace(" ", "+")
        password = quote_plus(self.MSSQL_PASSWORD)
        return (
            f"mssql+aioodbc://{self.MSSQL_USER}:{password}"
            f"@{self.MSSQL_HOST}:{self.MSSQL_PORT}/{self.MSSQL_DATABASE}"
            f"?driver={driver}"
        )

    @property
    def sqlite_url(self) -> str:
        return f"sqlite+aiosqlite:///{self.SQLITE_PATH}"

    @property
    def private_key(self) -> str:
        return Path(self.PRIVATE_KEY_PATH).read_text()

    @property
    def public_key(self) -> str:
        return Path(self.PUBLIC_KEY_PATH).read_text()


@lru_cache
def get_settings() -> Settings:
    return Settings()


# App 的登入方式（apps.yaml 的 auth_provider）
AUTH_PROVIDER_LOCAL = "local"         # AuthCenter 本地密碼（預設）
AUTH_PROVIDER_KEYCLOAK = "keycloak"   # 只能透過 Keycloak
AUTH_PROVIDER_BOTH = "both"           # 兩者皆可
AUTH_PROVIDERS = (AUTH_PROVIDER_LOCAL, AUTH_PROVIDER_KEYCLOAK, AUTH_PROVIDER_BOTH)


def get_app_auth_provider(app_info: dict) -> str:
    """回傳 App 的登入方式。未設定視為 local；無法辨識的值原樣回傳（呼叫端視為兩種方式都不允許）。"""
    value = str(app_info.get("auth_provider") or AUTH_PROVIDER_LOCAL).strip().lower()
    return value


def get_app_org_levels(app_info: dict) -> dict[str, int]:
    """回傳 App 各組織的個別權限等級（org_id → level 0–3）。

    選填欄位 org_levels：只列出等級與 default_level 不同的組織。
    未設定（舊資料）或格式不對時回傳空 dict，即所有允許組織都沿用 default_level。
    無法辨識的等級視為 0（fail closed）。
    """
    raw = app_info.get("org_levels")
    if not isinstance(raw, dict):
        return {}
    levels: dict[str, int] = {}
    for org, level in raw.items():
        try:
            parsed = int(level)
        except (TypeError, ValueError):
            parsed = 0
        levels[str(org)] = max(0, min(3, parsed))
    return levels


_apps_cache: dict[str, dict] = {}
_apps_mtime: float = 0.0


def load_registered_apps() -> dict[str, dict]:
    """Load registered apps from config/apps.yaml with file mtime caching.

    Re-reads the file only when its modification time changes.
    """
    global _apps_cache, _apps_mtime
    apps_file = BASE_DIR / "config" / "apps.yaml"
    mtime = apps_file.stat().st_mtime
    if mtime != _apps_mtime:
        with open(apps_file, encoding="utf-8") as f:
            data = yaml.safe_load(f)
        _apps_cache = {app["app_id"]: app for app in data.get("apps", [])}
        # 手動編輯 YAML 時 key / 等級可能不是預期型別，載入時整理成 {str: int}
        for app in _apps_cache.values():
            if "org_levels" in app:
                app["org_levels"] = get_app_org_levels(app)
        _apps_mtime = mtime
    return _apps_cache


def save_registered_apps(apps_dict: dict[str, dict]) -> None:
    """Write apps dict back to config/apps.yaml and update cache."""
    global _apps_cache, _apps_mtime
    apps_file = BASE_DIR / "config" / "apps.yaml"
    apps_list = []
    for app_id, info in apps_dict.items():
        entry = {"app_id": app_id}
        for key in ("client_secret", "redirect_uri", "name", "allowed_orgs", "default_level", "org_levels", "token_expire_hours", "app_url", "auth_provider"):
            if key in info:
                entry[key] = info[key]
        apps_list.append(entry)
    with open(apps_file, "w", encoding="utf-8") as f:
        yaml.dump({"apps": apps_list}, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
    _apps_cache = apps_dict
    _apps_mtime = apps_file.stat().st_mtime
