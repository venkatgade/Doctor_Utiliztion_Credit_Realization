from pathlib import Path
from datetime import timedelta
import os


BASE_DIR = Path(__file__).resolve().parent.parent

DEBUG = os.getenv("DEBUG", "False").lower() in ("1", "true", "yes")
SECRET_KEY = os.getenv("SECRET_KEY") or ("doctor-performance-local-secret-key" if DEBUG else None)
if not SECRET_KEY:
    raise RuntimeError("SECRET_KEY environment variable is required when DEBUG=False")
ALLOWED_HOSTS = [h.strip() for h in os.getenv("ALLOWED_HOSTS", "").split(",") if h.strip()] or (["*"] if DEBUG else [])

# Frontend dev servers calling the API cross-origin (e.g. a Vite app on localhost:5175).
# Temporarily wide open (CORS_ALLOW_ALL_ORIGINS defaults true) -- the previous hardcoded
# allowlist only covered :5175, silently blocking every other origin (Vite's actual default
# :5173, any LAN/deployed URL) with no CORS header on preflight, which reads in the browser
# as every single API call failing. Set CORS_ALLOW_ALL_ORIGINS=false once the real frontend
# origin(s) are confirmed and listed in CORS_ALLOWED_ORIGINS, to tighten back down.
CORS_ALLOW_ALL_ORIGINS = os.getenv("CORS_ALLOW_ALL_ORIGINS", "true").lower() in ("1", "true", "yes")
CORS_ALLOWED_ORIGINS = [o.strip() for o in os.getenv("CORS_ALLOWED_ORIGINS", "").split(",") if o.strip()] or [
    "http://localhost:5175",
    "http://127.0.0.1:5175",
]
# django-cors-headers only sends a literal "*" when this is False; with ALLOW_ALL_ORIGINS=True
# and this False, a browser sending a credentialed request (cookies, `credentials: 'include'`,
# axios `withCredentials: true`) hard-rejects the wildcard outright -- the request looks
# identical to a plain CORS failure in devtools even though the header IS present. True makes
# the middleware reflect the exact request Origin instead of "*", which satisfies the browser
# whether or not the frontend actually sends credentials.
CORS_ALLOW_CREDENTIALS = os.getenv("CORS_ALLOW_CREDENTIALS", "true").lower() in ("1", "true", "yes")
# django-cors-headers defaults this to 86400s (24h): once a browser gets a preflight answer for
# an origin+endpoint it reuses it for that long without asking again. While CORS config was
# still being fixed, browsers that hit the API early cached the broken answer and kept failing
# even after the server-side fix -- curl/Postman (no preflight cache) looked fine the whole
# time, which is exactly the confusing split symptom this caused. Kept low while things settle.
CORS_PREFLIGHT_MAX_AGE = int(os.getenv("CORS_PREFLIGHT_MAX_AGE", "60"))

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "doctor_performance",
    "edns_core",
    "edns_metadata",
    "edns_ingestion",
    "edns_canonical",
    "edns_engine",
    "edns_intelligence",
    "edns_agents",
    "edns_api",
    "edns_incremental",
    "corsheaders",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    # Last in the chain, so it sits closest to the view: it caches the finished response for the
    # read API and short-circuits repeat reads before DRF does any work. See
    # edns_api/response_cache.py for what is and is not cached, and why.
    "edns_api.response_cache.EdnsResponseCacheMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

if os.getenv("DB_ENGINE"):
    DATABASES = {
        "default": {
            "ENGINE": os.environ["DB_ENGINE"],
            "NAME": os.environ["DB_NAME"],
            "USER": os.getenv("DB_USER", ""),
            "PASSWORD": os.getenv("DB_PASSWORD", ""),
            "HOST": os.getenv("DB_HOST", "localhost"),
            "PORT": os.getenv("DB_PORT", ""),
            "CONN_MAX_AGE": int(os.getenv("DB_CONN_MAX_AGE", "60")),
        }
    }
elif os.getenv("POSTGRES_DB"):
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.getenv("POSTGRES_DB"),
            "USER": os.getenv("POSTGRES_USER", ""),
            "PASSWORD": os.getenv("POSTGRES_PASSWORD", ""),
            "HOST": os.getenv("POSTGRES_HOST", "localhost"),
            "PORT": os.getenv("POSTGRES_PORT", "5432"),
            "CONN_MAX_AGE": int(os.getenv("POSTGRES_CONN_MAX_AGE", "60")),
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": os.getenv("SQLITE_NAME", str(BASE_DIR / "db.sqlite3")),
        }
    }

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Asia/Kolkata"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "static"
MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

SIMPLE_JWT = {
    # The deployed SPA is making several protected requests in parallel on page load.
    # When a short-lived access token expires, that fan-out produces a burst of 401s and
    # multiple concurrent refresh attempts from the client, which is what the blank-screen
    # symptom maps to in the logs. A longer access token lifetime reduces how often the
    # SPA hits that fragile refresh path without changing the API contract.
    "ACCESS_TOKEN_LIFETIME": timedelta(hours=8),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=14),
    "ROTATE_REFRESH_TOKENS": False,
    "BLACKLIST_AFTER_ROTATION": False,
    "AUTH_HEADER_TYPES": ("Bearer",),
}

REST_FRAMEWORK = {
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PARSER_CLASSES": [
        "rest_framework.parsers.JSONParser",
        "rest_framework.parsers.MultiPartParser",
        "rest_framework.parsers.FormParser",
    ],
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework_simplejwt.authentication.JWTAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
}

# .env's CELERY_BROKER_URL/CELERY_RESULT_BACKEND use shell-style ${REDIS_HOST}/${REDIS_PORT}
# interpolation, which docker-compose's `env_file:` does NOT expand (only the `environment:`
# key gets that substitution) -- so those values arrive here literally unexpanded. Falling back
# to building the URL directly from REDIS_HOST/REDIS_PORT whenever that's detected.
_redis_url = f"redis://{os.getenv('REDIS_HOST', 'localhost')}:{os.getenv('REDIS_PORT', '6379')}/0"
CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL") or _redis_url
if "${" in CELERY_BROKER_URL:
    CELERY_BROKER_URL = _redis_url
CELERY_RESULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND") or CELERY_BROKER_URL
if "${" in CELERY_RESULT_BACKEND:
    CELERY_RESULT_BACKEND = CELERY_BROKER_URL
CELERY_TASK_ALWAYS_EAGER = os.getenv("CELERY_TASK_ALWAYS_EAGER", "False").lower() in ("1", "true", "yes")
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"

# Projection cache. The heavy aggregates (/module2/*, /kpis/{uid}, /drill/*, entity answers,
# /ask/query) take 5-50s to compute from the canonical tables, against a 60s client timeout --
# when one of them loses that race the UI silently falls back to synthetic data. Results are
# deterministic per CalculationRun, so they cache safely keyed by run_id.
#
# This has to be a SHARED cache: gunicorn runs 4 workers, so the process-local default
# (LocMemCache) would make every endpoint cold on 3 of every 4 requests. Redis is already a
# hard dependency for Celery, so reuse it, and fall back to LocMemCache if it is unreachable
# so a dev box without Redis still boots.
_cache_redis_url = f"redis://{os.getenv('REDIS_HOST', 'localhost')}:{os.getenv('REDIS_PORT', '6379')}/1"


def _redis_cache_available(url):
    try:
        import redis  # noqa: PLC0415

        redis.Redis.from_url(url, socket_connect_timeout=1).ping()
        return True
    except Exception:
        return False


if _redis_cache_available(_cache_redis_url):
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": _cache_redis_url,
            "KEY_PREFIX": "edns",
            "TIMEOUT": 900,
        }
    }
else:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "edns-projection-cache",
            "TIMEOUT": 900,
        }
    }

# Whole-response cache for the read API (edns_api/response_cache.py). The dataset is frozen -- a
# completed CalculationRun is immutable and daily generation is disabled -- so for a given run the
# read surface is a pure function of its inputs and can be served from bytes. Every key carries the
# run_id, so a recompute invalidates the surface by key rather than by expiry.
EDNS_RESPONSE_CACHE_ENABLED = os.getenv("EDNS_RESPONSE_CACHE_ENABLED", "true").lower() in ("1", "true", "yes")
EDNS_RESPONSE_CACHE_TTL_SECONDS = int(os.getenv("EDNS_RESPONSE_CACHE_TTL_SECONDS", "86400"))
# How long the "which run is current" lookup is held before re-reading it. Bounds how long a brand
# new run takes to become visible; the dataset does not change, so this only matters after a manual
# recompute.
EDNS_RESPONSE_CACHE_RUNSTAMP_TTL_SECONDS = int(os.getenv("EDNS_RESPONSE_CACHE_RUNSTAMP_TTL_SECONDS", "30"))

# How long a computed projection stays warm. Deliberately long: a CalculationRun is immutable
# once completed, and every cache key carries its run_id, so a recompute invalidates by key
# rather than by expiry.
EDNS_PROJECTION_CACHE_TTL_SECONDS = int(os.getenv("EDNS_PROJECTION_CACHE_TTL_SECONDS", "3600"))
