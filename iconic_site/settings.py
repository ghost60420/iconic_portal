# iconic_site/settings.py
import os
import json
import hashlib
import sys
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

# ======================
# Core Django settings
# ======================

DEBUG = os.getenv("DJANGO_DEBUG", "0") == "1"
_raw_secret_key = os.getenv("DJANGO_SECRET_KEY", "")
if not _raw_secret_key:
    if DEBUG:
        _raw_secret_key = "change_this_in_env"
    else:
        raise RuntimeError("DJANGO_SECRET_KEY is missing. Set it in .env")
if not DEBUG and (
    _raw_secret_key.startswith("django-insecure-")
    or _raw_secret_key == "change_this_in_env"
    or len(_raw_secret_key) < 32
    or len(set(_raw_secret_key)) < 5
):
    raise RuntimeError("DJANGO_SECRET_KEY is not suitable for production.")
if len(_raw_secret_key) < 50:
    SECRET_KEY = hashlib.sha512(f"iconic-crm-v1:{_raw_secret_key}".encode("utf-8")).hexdigest()
else:
    SECRET_KEY = _raw_secret_key


def _env_bool(name, default=False):
    value = os.getenv(name)
    if value is None:
        return bool(default)
    return value.strip().lower() in {"1", "true", "yes", "on"}


RUNNING_TESTS = "test" in sys.argv
PRODUCTION_SECURITY_ENABLED = _env_bool(
    "DJANGO_PRODUCTION_SECURITY",
    default=not DEBUG and not RUNNING_TESTS,
)
SECURE_SSL_REDIRECT = _env_bool("DJANGO_SECURE_SSL_REDIRECT", PRODUCTION_SECURITY_ENABLED)
SESSION_COOKIE_SECURE = _env_bool("DJANGO_SESSION_COOKIE_SECURE", PRODUCTION_SECURITY_ENABLED)
CSRF_COOKIE_SECURE = _env_bool("DJANGO_CSRF_COOKIE_SECURE", PRODUCTION_SECURITY_ENABLED)
SECURE_HSTS_SECONDS = int(
    os.getenv("DJANGO_SECURE_HSTS_SECONDS", "31536000" if PRODUCTION_SECURITY_ENABLED else "0")
)
SECURE_HSTS_INCLUDE_SUBDOMAINS = _env_bool(
    "DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS",
    PRODUCTION_SECURITY_ENABLED,
)
SECURE_HSTS_PRELOAD = _env_bool("DJANGO_SECURE_HSTS_PRELOAD", PRODUCTION_SECURITY_ENABLED)
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# ======================
# Hosts
# ======================

ALLOWED_HOSTS = [
    "127.0.0.1",
    "localhost",
    "3.84.200.98",
    "femline.ca",
    "www.femline.ca",
]
_extra_hosts = os.getenv("DJANGO_ALLOWED_HOSTS", "")
if _extra_hosts:
    ALLOWED_HOSTS.extend([h.strip() for h in _extra_hosts.split(",") if h.strip()])
    ALLOWED_HOSTS = list(dict.fromkeys(ALLOWED_HOSTS))

CSRF_TRUSTED_ORIGINS = [
    "https://3.84.200.98",
    "https://femline.ca",
    "https://www.femline.ca",
]

# ======================
# Applications
# ======================

INSTALLED_APPS = [
    "jazzmin",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    "crm.apps.CrmConfig",
    "aihub",
    "leadbrain.apps.LeadbrainConfig",
    "marketing.apps.MarketingConfig",
    "whatsapp.apps.WhatsAppConfig",
]

MIDDLEWARE = [
    "crm.middleware.ExceptionLoggingMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "crm.middleware.RestrictedProductionMiddleware",
    "crm.middleware.ReadOnlyRoleMiddleware",
    "crm.middleware.AuditActorMiddleware",
    "crm.middleware_platform.CRMPlatformMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "iconic_site.urls"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "crm.context_processors.operations_header",
                "crm.context_processors.platform_record_tools",
                "marketing.context_processors.marketing_flags",
                "whatsapp.context_processors.whatsapp_flags",
            ],
        },
    },
]

WSGI_APPLICATION = "iconic_site.wsgi.application"

# ======================
# Database
# ======================

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": Path(os.getenv("DJANGO_DB_PATH", BASE_DIR / "db.sqlite3")),
    }
}

# ======================
# Password validation
# ======================

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# ======================
# Internationalization
# ======================

LANGUAGE_CODE = "en-us"
TIME_ZONE = "America/Vancouver"
USE_I18N = True
USE_TZ = True

# ======================
# Static and media
# ======================

STATIC_URL = "/static/"

STATIC_DIR = BASE_DIR / "static"
STATICFILES_DIRS = [STATIC_DIR] if STATIC_DIR.exists() else []

# IMPORTANT: this fixes collectstatic and lets nginx serve /static/
STATIC_ROOT = BASE_DIR / "staticfiles"

MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Financial Core activation is a controlled release step. Schema and preview
# reports may be deployed while production writes and report cutover stay off.
FINANCIAL_CORE_WRITES_ENABLED = os.getenv("FINANCIAL_CORE_WRITES_ENABLED", "1") == "1"
# Prospective tracking is prepared locally; activate only after configuration verification.
FINANCIAL_BANK_TRACKING_ENABLED = os.getenv("FINANCIAL_BANK_TRACKING_ENABLED", "0") == "1"
FINANCIAL_TRANSFER_RECEIPT_TRACKING_ENABLED = os.getenv("FINANCIAL_TRANSFER_RECEIPT_TRACKING_ENABLED", "0") == "1"
FINANCIAL_BANK_OPENINGS_POSTING_ENABLED = os.getenv("FINANCIAL_BANK_OPENINGS_POSTING_ENABLED", "0") == "1"
FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED = os.getenv("FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED", "0") == "1"
FINANCIAL_CORE_REPORTING_ACTIVE = os.getenv("FINANCIAL_CORE_REPORTING_ACTIVE", "1") == "1"

# ======================
# Celery / Redis
# ======================

CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL", "redis://127.0.0.1:6379/1")
CELERY_RESULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND", CELERY_BROKER_URL)
CELERY_TASK_DEFAULT_QUEUE = os.getenv("CELERY_TASK_DEFAULT_QUEUE", "leadbrain")
CELERY_TASK_ALWAYS_EAGER = os.getenv("CELERY_TASK_ALWAYS_EAGER", "0") == "1"
CELERY_TASK_EAGER_PROPAGATES = os.getenv("CELERY_TASK_EAGER_PROPAGATES", "1") == "1"
CELERY_WORKER_PREFETCH_MULTIPLIER = int(os.getenv("CELERY_WORKER_PREFETCH_MULTIPLIER", "1"))
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_REJECT_ON_WORKER_LOST = True
CELERY_TASK_TRACK_STARTED = True
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True
CELERY_TASK_TIME_LIMIT = int(os.getenv("CELERY_TASK_TIME_LIMIT", "1800"))
CELERY_TASK_SOFT_TIME_LIMIT = int(os.getenv("CELERY_TASK_SOFT_TIME_LIMIT", "1500"))
LEADBRAIN_CELERY_FANOUT = int(os.getenv("LEADBRAIN_CELERY_FANOUT", "4"))
LEADBRAIN_PARSE_BATCH_SIZE = int(os.getenv("LEADBRAIN_PARSE_BATCH_SIZE", "500"))
LEADBRAIN_PROCESS_BATCH_SIZE = int(os.getenv("LEADBRAIN_PROCESS_BATCH_SIZE", "20"))
LEADBRAIN_STALE_MINUTES = int(os.getenv("LEADBRAIN_STALE_MINUTES", "10"))

# ======================
# Auth redirects
# ======================
LOGIN_URL = "/accounts/login/"
LOGIN_REDIRECT_URL = "/main-dashboard/"
LOGOUT_REDIRECT_URL = "/accounts/login/"

# ======================
# Role based access constants
# ======================

BD_TEAM_GROUP = "BD_TEAM"
CA_TEAM_GROUP = "CA_TEAM"

# Bangladesh team cannot access CA accounting module
CA_ACCOUNTING_GROUP = "CA_ACCOUNTING"

# ======================
# OpenAI settings
# ======================

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4.1-mini")

# ======================
# Marketing feature flags
# ======================

def _flag(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


MARKETING_ENABLED = _flag("MARKETING_ENABLED", default=DEBUG)
MARKETING_SEO_ENABLED = _flag("MARKETING_SEO_ENABLED", default=False)
MARKETING_SOCIAL_ENABLED = _flag("MARKETING_SOCIAL_ENABLED", default=False)
MARKETING_OUTREACH_ENABLED = _flag("MARKETING_OUTREACH_ENABLED", default=False)
MARKETING_ADS_ENABLED = _flag("MARKETING_ADS_ENABLED", default=False)
MARKETING_AI_ENABLED = _flag("MARKETING_AI_ENABLED", default=False)

SITE_BASE_URL = os.getenv("SITE_BASE_URL", "https://femline.ca")

# ======================
# Meta (Facebook/Instagram) OAuth
# ======================

MARKETING_META_APP_ID = os.getenv("META_APP_ID") or os.getenv("MARKETING_META_APP_ID", "")
MARKETING_META_APP_SECRET = os.getenv("META_APP_SECRET") or os.getenv("MARKETING_META_APP_SECRET", "")
MARKETING_META_LOGIN_CONFIG_ID = (
    os.getenv("META_LOGIN_CONFIG_ID")
    or os.getenv("FACEBOOK_LOGIN_FOR_BUSINESS_CONFIG_ID")
    or os.getenv("MARKETING_META_LOGIN_CONFIG_ID", "")
)
MARKETING_META_REDIRECT_URI = os.getenv(
    "META_REDIRECT_URI",
    os.getenv("MARKETING_META_REDIRECT_URI", f"{SITE_BASE_URL}/api/auth/meta/callback/"),
)

_meta_allowed_scopes = {
    "public_profile",
    "pages_show_list",
    "pages_read_engagement",
    "business_management",
    "ads_read",
}


def _meta_scope_list(scopes_raw: str) -> list[str]:
    return [
        scope.strip()
        for scope in scopes_raw.split(",")
        if scope.strip() and scope.strip() in _meta_allowed_scopes
    ]


_meta_scopes_raw = os.getenv(
    "MARKETING_META_SCOPES",
    "pages_show_list,pages_read_engagement,business_management,ads_read",
)
MARKETING_META_SCOPES = _meta_scope_list(_meta_scopes_raw)
_meta_basic_scopes_raw = os.getenv(
    "MARKETING_META_BASIC_SCOPES",
    "public_profile",
)
MARKETING_META_BASIC_SCOPES = _meta_scope_list(_meta_basic_scopes_raw)
_meta_fallback_scopes_raw = os.getenv(
    "MARKETING_META_FALLBACK_SCOPES",
    "pages_show_list,pages_read_engagement,business_management,ads_read",
)
MARKETING_META_FALLBACK_SCOPES = _meta_scope_list(_meta_fallback_scopes_raw)
MARKETING_META_SCOPE_TEST_MODES = {}

# ======================
# Instagram Business OAuth
# ======================

MARKETING_INSTAGRAM_APP_ID = os.getenv("INSTAGRAM_APP_ID") or os.getenv("MARKETING_INSTAGRAM_APP_ID", "")
MARKETING_INSTAGRAM_APP_SECRET = os.getenv("INSTAGRAM_APP_SECRET") or os.getenv("MARKETING_INSTAGRAM_APP_SECRET", "")
MARKETING_INSTAGRAM_LOGIN_CONFIG_ID = (
    os.getenv("INSTAGRAM_LOGIN_CONFIG_ID")
    or os.getenv("MARKETING_INSTAGRAM_LOGIN_CONFIG_ID", "")
)
MARKETING_INSTAGRAM_REDIRECT_URI = os.getenv(
    "INSTAGRAM_REDIRECT_URI",
    os.getenv("MARKETING_INSTAGRAM_REDIRECT_URI", f"{SITE_BASE_URL}/api/auth/instagram/callback/"),
)
MARKETING_INSTAGRAM_SCOPES = [
    "instagram_business_basic",
    "instagram_business_manage_insights",
]

# ======================
# Google Marketing OAuth
# ======================

MARKETING_GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID") or os.getenv("MARKETING_GOOGLE_CLIENT_ID", "")
MARKETING_GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET") or os.getenv("MARKETING_GOOGLE_CLIENT_SECRET", "")
GOOGLE_REQUIRED_REDIRECT_URI = "https://femline.ca/api/auth/google/callback/"
_google_redirect_uri_raw = (
    os.getenv("GOOGLE_REDIRECT_URI")
    or os.getenv("MARKETING_GOOGLE_REDIRECT_URI")
    or GOOGLE_REQUIRED_REDIRECT_URI
).strip()
GOOGLE_REDIRECT_URI_ENV_VALUE = _google_redirect_uri_raw
MARKETING_GOOGLE_REDIRECT_URI = GOOGLE_REQUIRED_REDIRECT_URI
GOOGLE_CLIENT_ID = MARKETING_GOOGLE_CLIENT_ID
GOOGLE_CLIENT_SECRET = MARKETING_GOOGLE_CLIENT_SECRET
GOOGLE_REDIRECT_URI = MARKETING_GOOGLE_REDIRECT_URI
_google_scopes_raw = os.getenv(
    "MARKETING_GOOGLE_SCOPES",
    "openid,email,profile,https://www.googleapis.com/auth/analytics.readonly,https://www.googleapis.com/auth/webmasters.readonly,https://www.googleapis.com/auth/youtube.readonly,https://www.googleapis.com/auth/business.manage",
)
MARKETING_GOOGLE_SCOPES = [scope.strip() for scope in _google_scopes_raw.split(",") if scope.strip()]

# ======================
# LinkedIn Marketing OAuth
# ======================

MARKETING_LINKEDIN_CLIENT_ID = os.getenv("LINKEDIN_CLIENT_ID") or os.getenv("MARKETING_LINKEDIN_CLIENT_ID", "")
MARKETING_LINKEDIN_CLIENT_SECRET = os.getenv("LINKEDIN_CLIENT_SECRET") or os.getenv("MARKETING_LINKEDIN_CLIENT_SECRET", "")
MARKETING_LINKEDIN_REDIRECT_URI = os.getenv(
    "LINKEDIN_REDIRECT_URI",
    os.getenv("MARKETING_LINKEDIN_REDIRECT_URI", f"{SITE_BASE_URL}/api/auth/linkedin/callback/"),
)
MARKETING_LINKEDIN_AUTHORIZE_URL = os.getenv(
    "MARKETING_LINKEDIN_AUTHORIZE_URL",
    "https://www.linkedin.com/oauth/v2/authorization",
)
MARKETING_LINKEDIN_TOKEN_URL = os.getenv(
    "MARKETING_LINKEDIN_TOKEN_URL",
    "https://www.linkedin.com/oauth/v2/accessToken",
)
MARKETING_LINKEDIN_USERINFO_URL = os.getenv(
    "MARKETING_LINKEDIN_USERINFO_URL",
    "https://api.linkedin.com/v2/userinfo",
)
_linkedin_scopes_raw = os.getenv(
    "MARKETING_LINKEDIN_SCOPES",
    "openid,profile,email,r_profile_basicinfo,r_verify,w_member_social,rw_organization_admin,r_organization_social",
)
MARKETING_LINKEDIN_SCOPES = [scope.strip() for scope in _linkedin_scopes_raw.split(",") if scope.strip()]
MARKETING_LINKEDIN_VERSION = os.getenv("MARKETING_LINKEDIN_VERSION", "202606")

# ======================
# TikTok OAuth
# ======================

MARKETING_TIKTOK_CLIENT_KEY = os.getenv("TIKTOK_CLIENT_KEY") or os.getenv("MARKETING_TIKTOK_CLIENT_KEY", "")
MARKETING_TIKTOK_CLIENT_SECRET = os.getenv("TIKTOK_CLIENT_SECRET") or os.getenv("MARKETING_TIKTOK_CLIENT_SECRET", "")
MARKETING_TIKTOK_REDIRECT_URI = os.getenv(
    "TIKTOK_REDIRECT_URI",
    os.getenv("MARKETING_TIKTOK_REDIRECT_URI", f"{SITE_BASE_URL}/api/auth/tiktok/callback/"),
)
MARKETING_TIKTOK_AUTHORIZE_URL = os.getenv(
    "MARKETING_TIKTOK_AUTHORIZE_URL",
    "https://www.tiktok.com/v2/auth/authorize/",
)
MARKETING_TIKTOK_TOKEN_URL = os.getenv(
    "MARKETING_TIKTOK_TOKEN_URL",
    "https://open.tiktokapis.com/v2/oauth/token/",
)
_tiktok_scopes_raw = os.getenv("MARKETING_TIKTOK_SCOPES", "user.info.basic,user.info.profile,user.info.stats,video.list")
MARKETING_TIKTOK_SCOPES = [scope.strip() for scope in _tiktok_scopes_raw.split(",") if scope.strip()]

# ======================
# Email settings (SMTP)
# ======================

EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = os.getenv("EMAIL_HOST", "smtp.gmail.com")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "587"))
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = True
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", EMAIL_HOST_USER)

# ======================
# Email sync config (IMAP)
# ======================

EMAIL_SYNC = {
    "LEAD_INBOX": {
        "label": "lead",
        "imap_host": os.getenv("LEAD_IMAP_HOST", "imap.gmail.com"),
        "imap_port": int(os.getenv("LEAD_IMAP_PORT", "993")),
        "username": os.getenv("LEAD_EMAIL_USER", ""),
        "password": os.getenv("LEAD_EMAIL_PASS", ""),
        "use_ssl": os.getenv("LEAD_IMAP_SSL", "1") == "1",
    },
    "INFO_INBOX": {
        "label": "info",
        "imap_host": os.getenv("INFO_IMAP_HOST", "imap.gmail.com"),
        "imap_port": int(os.getenv("INFO_IMAP_PORT", "993")),
        "username": os.getenv("INFO_EMAIL_USER", ""),
        "password": os.getenv("INFO_EMAIL_PASS", ""),
        "use_ssl": os.getenv("INFO_IMAP_SSL", "1") == "1",
    },
}

EMAIL_SYNC_PASSWORDS = {
    "lead": os.getenv("LEAD_EMAIL_PASS", ""),
    "info": os.getenv("INFO_EMAIL_PASS", ""),
}

# ======================
# Email monitor rules
# ======================

EMAIL_MONITOR = {
    "monitor_label": "info",
    "form_subject_contains": [
        "new form entry",
        "contact form",
        "brand development",
        "new form",
        "form entry",
    ],
    "sale_keywords": [
        "quote",
        "pricing",
        "price",
        "cost",
        "moq",
        "sample",
        "order",
        "production",
        "bulk",
        "custom",
        "private label",
        "factory",
        "timeline",
    ],
}

# ======================
# WhatsApp settings (Meta Cloud API)
# ======================

WHATSAPP_PROVIDER = os.getenv("WHATSAPP_PROVIDER", "meta").strip().lower()
WHATSAPP_BASE_URL = os.getenv("WHATSAPP_BASE_URL", "")
WHATSAPP_API_KEY = os.getenv("WHATSAPP_API_KEY", "")
WHATSAPP_SENDER_NUMBER = os.getenv("WHATSAPP_SENDER_NUMBER", "")
WHATSAPP_INFOBIP_WEBHOOK_TOKEN = os.getenv("WHATSAPP_INFOBIP_WEBHOOK_TOKEN", "")
WHATSAPP_INFOBIP_TEMPLATE_LANG = os.getenv("WHATSAPP_INFOBIP_TEMPLATE_LANG", "en")
_wa_templates_raw = os.getenv("WHATSAPP_INFOBIP_TEMPLATES_JSON", "[]")
try:
    WHATSAPP_INFOBIP_TEMPLATES = json.loads(_wa_templates_raw)
except Exception:
    WHATSAPP_INFOBIP_TEMPLATES = []

WA_TOKEN = os.getenv("WA_TOKEN", "")
WA_PHONE_NUMBER_ID = os.getenv("WA_PHONE_NUMBER_ID", "")
WA_VERIFY_TOKEN = os.getenv("WA_VERIFY_TOKEN", "")
WA_APP_SECRET = os.getenv("WA_APP_SECRET", "")
WA_AUTO_REPLY_ENABLED = os.getenv("WA_AUTO_REPLY_ENABLED", "1") == "1"
WA_WEB_GATEWAY_URL = os.getenv("WA_WEB_GATEWAY_URL", "")
WA_WEB_API_KEY = os.getenv("WA_WEB_API_KEY", "")
WA_WEB_INGEST_TOKEN = os.getenv("WA_WEB_INGEST_TOKEN", "")

# ======================
# WhatsApp Web settings (QR login)
# ======================

WHATSAPP_ENABLED = os.getenv("WHATSAPP_ENABLED", "0") == "1"
WHATSAPP_AUTOMATION_ENABLED = os.getenv("WHATSAPP_AUTOMATION_ENABLED", "0") == "1"
WHATSAPP_OUTBOUND_ENABLED = os.getenv("WHATSAPP_OUTBOUND_ENABLED", "0") == "1"

WHATSAPP_PHONE_NUMBER = os.getenv("WHATSAPP_PHONE_NUMBER", "6045006009")
WHATSAPP_SERVICE_URL = os.getenv("WHATSAPP_SERVICE_URL", "http://127.0.0.1:3127")
WHATSAPP_SERVICE_SECRET = os.getenv("WHATSAPP_SERVICE_SECRET", "")
WHATSAPP_WEBHOOK_SECRET = os.getenv("WHATSAPP_WEBHOOK_SECRET", "")
WHATSAPP_SESSION_PATH = os.getenv("WHATSAPP_SESSION_PATH", "/var/lib/iconic_whatsapp")

WHATSAPP_DAILY_LIMIT = int(os.getenv("WHATSAPP_DAILY_LIMIT", "120"))
WHATSAPP_HOURLY_LIMIT = int(os.getenv("WHATSAPP_HOURLY_LIMIT", "20"))
WHATSAPP_CONTACT_DAILY_LIMIT = int(os.getenv("WHATSAPP_CONTACT_DAILY_LIMIT", "3"))

_wa_hours_raw = os.getenv("WHATSAPP_BUSINESS_HOURS_JSON", '{"start":"09:00","end":"17:00"}')
try:
    WHATSAPP_BUSINESS_HOURS_JSON = json.loads(_wa_hours_raw)
except Exception:
    WHATSAPP_BUSINESS_HOURS_JSON = {"start": "09:00", "end": "17:00"}

# ======================
# Invoice settings
# ======================

INVOICE_COMPANY_NAME = os.getenv("INVOICE_COMPANY_NAME", "Iconic Apparel House")
INVOICE_COMPANY_EMAIL = os.getenv("INVOICE_COMPANY_EMAIL", "info@iconicapparelhouse.com")
INVOICE_COMPANY_PHONE = os.getenv("INVOICE_COMPANY_PHONE", "604-500-6009")
INVOICE_COMPANY_WEBSITE = os.getenv("INVOICE_COMPANY_WEBSITE", "iconicapparelhouse.com")
INVOICE_LOGO_PATH = os.getenv("INVOICE_LOGO_PATH", "img/image.png")

INVOICE_ADDRESS_BD = os.getenv("INVOICE_ADDRESS_BD", "")
INVOICE_TAX_LABEL_BD = os.getenv("INVOICE_TAX_LABEL_BD", "VAT / BIN")
INVOICE_TAX_ID_BD = os.getenv("INVOICE_TAX_ID_BD", "")

INVOICE_ADDRESS_CA = os.getenv("INVOICE_ADDRESS_CA", "")
INVOICE_TAX_LABEL_CA = os.getenv("INVOICE_TAX_LABEL_CA", "GST / HST")
INVOICE_TAX_ID_CA = os.getenv("INVOICE_TAX_ID_CA", "")

INVOICE_POLICY_BD = os.getenv(
    "INVOICE_POLICY_BD",
    "Please refer to iconicapparelhouse.com for full terms and conditions.",
)
INVOICE_POLICY_CA = os.getenv(
    "INVOICE_POLICY_CA",
    "Please refer to iconicapparelhouse.com for full terms and conditions.",
)

INVOICE_PAYPAL_EMAIL = os.getenv("INVOICE_PAYPAL_EMAIL", "")

INVOICE_BD_BANK_NAME = os.getenv("INVOICE_BD_BANK_NAME", "")
INVOICE_BD_BANK_ACCOUNT_NAME = os.getenv("INVOICE_BD_BANK_ACCOUNT_NAME", "")
INVOICE_BD_BANK_ACCOUNT_NUMBER = os.getenv("INVOICE_BD_BANK_ACCOUNT_NUMBER", "")
INVOICE_BD_BANK_BRANCH = os.getenv("INVOICE_BD_BANK_BRANCH", "")
INVOICE_BD_BANK_ROUTING = os.getenv("INVOICE_BD_BANK_ROUTING", "")
INVOICE_BD_BANK_SWIFT = os.getenv("INVOICE_BD_BANK_SWIFT", "")
INVOICE_BD_PAYMENT_NOTE = os.getenv("INVOICE_BD_PAYMENT_NOTE", "")
INVOICE_BD_PAYPAL_EMAIL = os.getenv("INVOICE_BD_PAYPAL_EMAIL", "")

INVOICE_CA_ETRANSFER_EMAIL = os.getenv("INVOICE_CA_ETRANSFER_EMAIL", "")
INVOICE_CA_ETRANSFER_NAME = os.getenv("INVOICE_CA_ETRANSFER_NAME", "")
INVOICE_CA_ETRANSFER_NOTE = os.getenv("INVOICE_CA_ETRANSFER_NOTE", "")
INVOICE_CA_BANK_NAME = os.getenv("INVOICE_CA_BANK_NAME", "")
INVOICE_CA_BANK_ACCOUNT_NAME = os.getenv("INVOICE_CA_BANK_ACCOUNT_NAME", "")
INVOICE_CA_BANK_ACCOUNT_NUMBER = os.getenv("INVOICE_CA_BANK_ACCOUNT_NUMBER", "")
INVOICE_CA_BANK_INSTITUTION = os.getenv("INVOICE_CA_BANK_INSTITUTION", "")
INVOICE_CA_BANK_TRANSIT = os.getenv("INVOICE_CA_BANK_TRANSIT", "")
INVOICE_CA_BANK_SWIFT = os.getenv("INVOICE_CA_BANK_SWIFT", "")
INVOICE_CA_PAYMENT_NOTE = os.getenv("INVOICE_CA_PAYMENT_NOTE", "")
INVOICE_CA_PAYPAL_EMAIL = os.getenv("INVOICE_CA_PAYPAL_EMAIL", "")

# ======================
# Jazzmin
# ======================

JAZZMIN_SETTINGS = {
    "site_title": "Iconic Admin",
    "site_header": "Iconic CRM Admin",
    "site_brand": "Iconic CRM",
    "welcome_sign": "Welcome to Iconic CRM",
    "show_sidebar": True,
    "navigation_expanded": True,
    "show_ui_builder": True,
    "order_with_respect_to": ["crm", "auth"],
    "icons": {
        "auth.user": "fas fa-user",
        "auth.group": "fas fa-users",
        "crm.accountingentry": "fas fa-money-bill",
        "crm.bdstaff": "fas fa-user-friends",
        "crm.bdstaffmonth": "fas fa-file-invoice",
    },
}
