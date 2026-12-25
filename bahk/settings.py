"""
Django settings for bahk project.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/topics/settings/

For the full list of settings and their values, see
https://docs.djangoproject.com/en/5.2/ref/settings/
"""
import datetime
import os
import sys
import dj_database_url
import ssl

from pathlib import Path
from decouple import config, Csv
from django.core.exceptions import ImproperlyConfigured
from ssl import CERT_NONE
from redis.backoff import NoBackoff
from redis.retry import Retry

# Sentry SDK for error and performance monitoring
import sentry_sdk
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.integrations.celery import CeleryIntegration
from sentry_sdk.integrations.redis import RedisIntegration
from sentry_sdk.integrations.logging import LoggingIntegration
import logging


import sentry_sdk

# Initialize Sentry SDK
if not (config('CI', default=False, cast=bool) or 'test' in sys.argv):
    sentry_sdk.init(
        dsn=config('SENTRY_DSN', default=os.environ.get("SENTRY_DSN", "")),  # Try both config and environ
        integrations=[
            DjangoIntegration(),
            CeleryIntegration(
                monitor_beat_tasks=True  # Enable Celery beat task monitoring for Sentry Crons
            ),
            RedisIntegration(),
            # Add logging integration to capture logs as Sentry logs
            LoggingIntegration(
                level=logging.INFO,        # Capture info and above
                event_level=logging.ERROR  # Send error and above as events
            ),
        ],
        # Set traces_sample_rate to 1.0 for development, lower in production
        traces_sample_rate=0.2 if config('IS_PRODUCTION', default=False, cast=bool) else 1.0,
        profiles_sample_rate=0.2 if config('IS_PRODUCTION', default=False, cast=bool) else 1.0,
        # If you wish to associate users to errors (assuming you are using
        # django.contrib.auth) you may enable sending PII data
        send_default_pii=True,
        # By default the SDK will try to use the SENTRY_RELEASE
        # environment variable, or infer a git commit
        # SHA as release, however you may want to set
        # something more human-readable.
        release=config('SENTRY_RELEASE', default=os.environ.get("SENTRY_RELEASE", "fastandpray@2.4.0")),
        # Enable performance monitoring
        enable_tracing=True,
        # Only enable Sentry in production or when explicitly configured
        environment=config('SENTRY_ENVIRONMENT', default=os.environ.get("SENTRY_ENVIRONMENT", "development")),
        # Add debug=True to help diagnose issues with Sentry setup
        debug=config('DEBUG', default=False, cast=bool),
        _experiments={
            # Set continuous_profiling_auto_start to True
            # to automatically start the profiler on when
            # possible.
            "continuous_profiling_auto_start": True,
            # Enable Sentry structured logs
            "enable_logs": True,
        },
    )

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# Default church name (used if user is not logged in)
DEFAULT_CHURCH_NAME = "Armenian Apostolic Church"

PARTICIPANT_MAP_PNG_ENABLED = config(
    "PARTICIPANT_MAP_PNG_ENABLED", default=False, cast=bool
)

# Determine if we are running in production
IS_PRODUCTION = config('IS_PRODUCTION', default=False, cast=bool)

# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/4.2/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = config('SECRET_KEY', default=None)
if not SECRET_KEY:
    if IS_PRODUCTION:
        raise ImproperlyConfigured("SECRET_KEY must be configured in production.")
    SECRET_KEY = 'django-insecure-340y5$yaevl3%&50ob@)r@6htxve-6b0161m03j$)4r_%g8djq'

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = config('DEBUG', default=False, cast=bool)

ALLOWED_HOSTS = config('ALLOWED_HOSTS', default='localhost,127.0.0.1', cast=Csv())

# Enable/disable rate limiting on the icon feedback endpoint
ENABLE_FEEDBACK_THROTTLING = config('ENABLE_FEEDBACK_THROTTLING', default=True, cast=bool)


# Application definition

INSTALLED_APPS = [
    'bahk.admin_config.FastAndPrayAdminConfig',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'modeltrans',
    'hub.apps.HubConfig',
    'rest_framework',
    'storages',
    'imagekit',
    'django_celery_beat',
    'anymail',
    'app_management',
    'markdownx',
    'corsheaders',
    'notifications',
    'learning_resources',
    's3_file_field',
    'events',  # User events tracking
    'taggit',
    'adminsortable2',  # Install with: pip install django-admin-sortable2==2.2.1
    'prayers',
    'moderation',
    'icons',
]

MIDDLEWARE = [
    # First so slow-request logs time the whole stack, including the public-API
    # gatekeeping middleware below it (issue #506).
    'bahk.middleware.SlowRequestLoggingMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'bahk.public_api.traffic.PublicApiTrafficMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.locale.LocaleMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'events.middleware.AnalyticsTrackingMiddleware',  # Analytics/session tracking
    'hub.middleware.TimezoneUpdateMiddleware',  # Add timezone update middleware after auth
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'bahk.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [os.path.join(BASE_DIR, 'templates')],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'bahk.context_processors.current_date'
            ],
        },
    },
]

WSGI_APPLICATION = 'bahk.wsgi.application'


# Database
# https://docs.djangoproject.com/en/5.2/ref/settings/#databases

if config('DATABASE_URL', default=None):
    # Production and staging use the database provided through DATABASE_URL.
    DATABASES = {
        'default': dj_database_url.config(default=config('DATABASE_URL'))
    }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        }
    }

# Helper function to check if Redis URL uses SSL
def is_redis_ssl(url):
    return url.startswith('rediss://')

# Get Redis URL
REDIS_URL = config('REDIS_URL', default='redis://redis:6379/1')

# Cache Configuration
CACHE_OPTIONS = {
    "CLIENT_CLASS": "django_redis.client.DefaultClient",
    "CONNECTION_POOL_CLASS": "redis.BlockingConnectionPool",
    "CONNECTION_POOL_CLASS_KWARGS": {
        "max_connections": 50,
        "timeout": 20,
    },
    "MAX_CONNECTIONS": 1000,
    "PICKLE_VERSION": -1,
}

# Add SSL settings only if using SSL
if is_redis_ssl(REDIS_URL):
    # REDIS_URL = f\"{REDIS_URL}?ssl_cert_reqs=none\" # Removed this line
    # Instead, set SSL options directly in CACHE_OPTIONS
    CACHE_OPTIONS["CONNECTION_POOL_KWARGS"] = CACHE_OPTIONS.get("CONNECTION_POOL_KWARGS", {})
    CACHE_OPTIONS["CONNECTION_POOL_KWARGS"]["ssl_cert_reqs"] = None
    # When disabling cert verification, must also disable hostname check
    CACHE_OPTIONS["CONNECTION_POOL_KWARGS"]["ssl_check_hostname"] = False

    # If Redis server uses a self-signed certificate, uncomment the following line

CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": REDIS_URL,
        "OPTIONS": CACHE_OPTIONS,
        "KEY_PREFIX": "bahk",
        "TIMEOUT": 60 * 15,  # 15 minutes default timeout
    }
}

# Snapshot requests must fail promptly even when the general cache is busy.
CACHES["engagement_snapshot"] = {
    **CACHES["default"],
    "OPTIONS": {
        **CACHE_OPTIONS,
        "CONNECTION_FACTORY": "bahk.cache.EngagementSnapshotConnectionFactory",
        "SOCKET_CONNECT_TIMEOUT": 1,
        "SOCKET_TIMEOUT": 1,
        "CONNECTION_POOL_KWARGS": {
            **CACHE_OPTIONS.get("CONNECTION_POOL_KWARGS", {}),
            "max_connections": CACHE_OPTIONS["CONNECTION_POOL_CLASS_KWARGS"]["max_connections"],
            "timeout": 0.25,
            "retry": Retry(NoBackoff(), 0),
        },
    },
}

# Cache middleware settings
CACHE_MIDDLEWARE_SECONDS = 60 * 15  # 15 minutes
CACHE_MIDDLEWARE_KEY_PREFIX = 'bahk'

# Public v1 is opt-in until its deployment/monitoring gates are verified.
PUBLIC_API_RESOURCES_ENABLED = config('PUBLIC_API_RESOURCES_ENABLED', default=False, cast=bool)
PUBLIC_API_DEPLOYMENT_READY = config('PUBLIC_API_DEPLOYMENT_READY', default=False, cast=bool)
PUBLIC_API_TRAFFIC_ENABLED = True
PUBLIC_API_REDIS_MODE = config('PUBLIC_API_REDIS_MODE', default='dedicated')
if PUBLIC_API_REDIS_MODE not in ('dedicated', 'shared'):
    raise ImproperlyConfigured('PUBLIC_API_REDIS_MODE must be dedicated or shared.')
PUBLIC_API_RESPONSE_CACHE_ENABLED = config('PUBLIC_API_RESPONSE_CACHE_ENABLED', default=False, cast=bool)
if PUBLIC_API_REDIS_MODE == 'shared' and PUBLIC_API_RESPONSE_CACHE_ENABLED:
    raise ImproperlyConfigured('Shared public Redis requires response caching to be disabled.')
PUBLIC_API_REDIS_URL = config('PUBLIC_API_REDIS_URL', default=REDIS_URL if PUBLIC_API_REDIS_MODE == 'shared' else '')
PUBLIC_API_REDIS_PREFIX = config('PUBLIC_API_REDIS_PREFIX', default='bahk:public-api')
PUBLIC_API_TRUSTED_PROXIES = config('PUBLIC_API_TRUSTED_PROXIES', default='', cast=Csv())
PUBLIC_API_RATE_MINUTE = config('PUBLIC_API_RATE_MINUTE', default=60, cast=int)
PUBLIC_API_RATE_HOUR = config('PUBLIC_API_RATE_HOUR', default=1000, cast=int)
PUBLIC_API_CACHE_TTL = 300
PUBLIC_API_CACHE_LEASE_SECONDS = config('PUBLIC_API_CACHE_LEASE_SECONDS', default=30, cast=int)
PUBLIC_API_CACHE_HEARTBEAT_SECONDS = config('PUBLIC_API_CACHE_HEARTBEAT_SECONDS', default=5, cast=float)
PUBLIC_API_CACHE_MAX_ENTRIES = 10000
PUBLIC_API_CACHE_MAX_BYTES = 256 * 1024
PUBLIC_API_MAX_OFFSET = 10000
PUBLIC_API_MAX_RANGE_DAYS = 366
PUBLIC_API_METRICS_TOKEN = config('PUBLIC_API_METRICS_TOKEN', default='')
if not 0 < PUBLIC_API_RATE_MINUTE <= PUBLIC_API_RATE_HOUR:
    raise ImproperlyConfigured('Public API limits require 0 < minute <= hour.')
if not (
    1 <= PUBLIC_API_CACHE_LEASE_SECONDS <= 300
    and 0.1 <= PUBLIC_API_CACHE_HEARTBEAT_SECONDS <= PUBLIC_API_CACHE_LEASE_SECONDS / 3
):
    raise ImproperlyConfigured('Public API cache lease must be 1–300s; heartbeat must be 0.1s–lease/3.')
if PUBLIC_API_RESOURCES_ENABLED and (
    not PUBLIC_API_DEPLOYMENT_READY or not PUBLIC_API_REDIS_URL or len(PUBLIC_API_METRICS_TOKEN) < 32
):
    raise ImproperlyConfigured(
        'Enabling public resources requires PUBLIC_API_DEPLOYMENT_READY, PUBLIC_API_REDIS_URL '
        'and a metrics token of at least 32 characters.'
    )

# Password validation
# https://docs.djangoproject.com/en/5.2/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]


# Internationalization
# https://docs.djangoproject.com/en/5.2/topics/i18n/

LANGUAGE_CODE = 'en'

LANGUAGES = (
    ('en', 'English'),
    ('hy', 'Armenian'),
)

# Configure available languages for modeltrans
MODELTRANS_AVAILABLE_LANGUAGES = ['en', 'hy']

TIME_ZONE = 'America/Los_Angeles'

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
STATIC_URL = '/static/'
STATIC_ROOT = os.path.join(BASE_DIR, 'staticfiles')
STATICFILES_DIRS = [os.path.join(BASE_DIR, 'static')]

# Default primary key field type
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'


CLIENT_TELEMETRY_THROTTLE_DEFAULTS = {
    'screen_view': '120/min',
    'notification_telemetry': '30/min',
}

REST_FRAMEWORK = {
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'rest_framework_simplejwt.authentication.JWTAuthentication',
        'rest_framework.authentication.SessionAuthentication',
    ),
    'PAGE_SIZE': 10,
    # Scoped rates only; no throttle class is enabled globally.
    'DEFAULT_THROTTLE_RATES': {
        'notification_telemetry': config(
            'NOTIFICATION_TELEMETRY_THROTTLE_RATE',
            default=CLIENT_TELEMETRY_THROTTLE_DEFAULTS['notification_telemetry'],
        ),
        'screen_view': config('SCREEN_VIEW_THROTTLE_RATE', default=CLIENT_TELEMETRY_THROTTLE_DEFAULTS['screen_view']),
    },
}

# Analytics settings
ANALYTICS_SESSION_TIMEOUT_MINUTES = int(config('ANALYTICS_SESSION_TIMEOUT_MINUTES', default=30))

# Enable only after init_event_types and init_event_types --check succeed.
NOTIFICATION_TELEMETRY_ENABLED = config("NOTIFICATION_TELEMETRY_ENABLED", default=False, cast=bool)
# Expo receipt ledger, collection and receipt-driven dead-token cleanup; independent
# of telemetry. Turning it off needs no deploy if the receipt path misbehaves.
PUSH_RECEIPTS_ENABLED = config("PUSH_RECEIPTS_ENABLED", default=True, cast=bool)


SIMPLE_JWT = {
    'REFRESH_TOKEN_LIFETIME': datetime.timedelta(
        days=config('JWT_REFRESH_TOKEN_LIFETIME_DAYS', default=30, cast=int)
    )
}

# Sign in with Apple / Google (issue #598; contract in docs/SOCIAL_AUTH.md).
# The master switch defaults OFF: every social endpoint answers 503
# `social_auth_unavailable` and GET /api/auth/social/config/ tells the app to hide
# its buttons. A provider is live only when the master switch, its own switch and
# its audience allowlist are all set.
SOCIAL_AUTH_ENABLED = config('SOCIAL_AUTH_ENABLED', default=False, cast=bool)
SOCIAL_AUTH_APPLE_ENABLED = config('SOCIAL_AUTH_APPLE_ENABLED', default=True, cast=bool)
SOCIAL_AUTH_GOOGLE_ENABLED = config('SOCIAL_AUTH_GOOGLE_ENABLED', default=True, cast=bool)
# Accepted ID-token `aud` values. Apple: the iOS bundle ID. Google: the single web
# OAuth client ID the app requests ID tokens for (decision recorded in #598);
# iOS/Android client IDs are deliberately not accepted.
APPLE_ALLOWED_AUDIENCES = config('APPLE_ALLOWED_AUDIENCES', default='', cast=Csv())
APPLE_NATIVE_AUDIENCES = config('APPLE_NATIVE_AUDIENCES', default='', cast=Csv())
APPLE_WEB_AUDIENCE = config('APPLE_WEB_AUDIENCE', default='')
APPLE_WEB_REDIRECT_URI = config('APPLE_WEB_REDIRECT_URI', default='')
GOOGLE_ALLOWED_AUDIENCES = config('GOOGLE_ALLOWED_AUDIENCES', default='', cast=Csv())
# Sign in with Apple key, used only to exchange the authorization code for a
# refresh token and to revoke it at account deletion. APPLE_PRIVATE_KEY is the
# .p8 PEM (literal "\n" escapes accepted). It is a secret: never log it.
APPLE_TEAM_ID = config('APPLE_TEAM_ID', default='')
APPLE_KEY_ID = config('APPLE_KEY_ID', default='')
APPLE_PRIVATE_KEY = config('APPLE_PRIVATE_KEY', default='')
# Fernet keys (comma separated, newest first) encrypting stored Apple refresh
# tokens. Empty derives one key from SECRET_KEY; set an explicit key before
# rotating SECRET_KEY or stored tokens can no longer be revoked.
SOCIAL_AUTH_TOKEN_ENCRYPTION_KEYS = config('SOCIAL_AUTH_TOKEN_ENCRYPTION_KEYS', default='', cast=Csv())
# Apple always binds the nonce. Google binds it only when the client SDK passes
# one; when this is False a Google token without a nonce claim is accepted (a
# token that carries one must still match).
SOCIAL_AUTH_GOOGLE_REQUIRE_NONCE = config('SOCIAL_AUTH_GOOGLE_REQUIRE_NONCE', default=False, cast=bool)
# Linking/unlinking a sign-in method requires an app sign-in this recent.
SOCIAL_AUTH_REAUTH_MAX_AGE_SECONDS = config('SOCIAL_AUTH_REAUTH_MAX_AGE_SECONDS', default=900, cast=int)
SOCIAL_AUTH_JWT_LEEWAY_SECONDS = config('SOCIAL_AUTH_JWT_LEEWAY_SECONDS', default=60, cast=int)
SOCIAL_AUTH_HTTP_TIMEOUT_SECONDS = config('SOCIAL_AUTH_HTTP_TIMEOUT_SECONDS', default=5, cast=float)
# Sign-in/link/unlink requests: per client IP when anonymous, per user otherwise.
# Read at request time (hub.views.social_auth.SocialAuthThrottle).
SOCIAL_AUTH_THROTTLE_RATE = config('SOCIAL_AUTH_THROTTLE_RATE', default='20/min')

# path to backend for authenticating users by email
AUTHENTICATION_BACKENDS = ["hub.auth.EmailBackend"]

# Redirect to home URL after login (Default redirects to /accounts/profile/)
LOGIN_REDIRECT_URL = '/hub/web/'

# File Upload Settings
FILE_UPLOAD_MAX_MEMORY_SIZE = 5242880  # 5MB - Django default
DATA_UPLOAD_MAX_MEMORY_SIZE = 5242880  # 5MB - Django default

# AWS S3 settings
if IS_PRODUCTION:
    # Configure AWS S3
    AWS_ACCESS_KEY_ID = config('AWS_ACCESS_KEY_ID')
    AWS_SECRET_ACCESS_KEY = config('AWS_SECRET_ACCESS_KEY')
    AWS_STORAGE_BUCKET_NAME = config('AWS_STORAGE_BUCKET_NAME')
    AWS_S3_REGION_NAME = config('AWS_S3_REGION_NAME', 'us-west-2')
    AWS_S3_CUSTOM_DOMAIN = f'{AWS_STORAGE_BUCKET_NAME}.s3.amazonaws.com'
    AWS_S3_ENDPOINT_URL = f'https://s3.{AWS_S3_REGION_NAME}.amazonaws.com'

    # Storage configuration
    MEDIA_URL = f'https://{AWS_S3_CUSTOM_DOMAIN}/media/'
    STORAGES = {
        'default': {
            'BACKEND': 'storages.backends.s3.S3Storage',
        },
        'staticfiles': {
            'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage',
        },
    }

    # S3 configuration
    AWS_DEFAULT_ACL = None  # Don't set ACL
    AWS_S3_SIGNATURE_VERSION = 's3v4'
    AWS_S3_MAX_MEMORY_SIZE = 20971520000  # Match the max upload size
    AWS_S3_OBJECT_PARAMETERS = {
        'CacheControl': 'max-age=2592000',  # 30 days
    }

    # S3FileField Configuration
    S3FF_UPLOAD_PREFIX = 'uploads'

    # CORS Settings
    AWS_S3_CORS_RULES = [
        {
            'AllowedHeaders': [
                '*'  # Allow all headers required for multipart uploads
            ],
            'AllowedMethods': ['GET', 'POST', 'PUT', 'DELETE', 'HEAD'],
            'AllowedOrigins': ['*'],  # For development. In production, specify your domain
            'ExposeHeaders': ['ETag'],
            'MaxAgeSeconds': 3000
        }
    ]
else:
    MEDIA_URL = '/media/'
    MEDIA_ROOT = os.path.join(BASE_DIR, 'media')
    STORAGES = {
        'default': {
            'BACKEND': 'django.core.files.storage.FileSystemStorage',
        },
        'staticfiles': {
            'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage',
        },
    }


# Celery Configuration
CELERY_BROKER_URL = config('REDIS_URL', default='redis://redis:6379/0')
CELERY_RESULT_BACKEND = config('REDIS_URL', default='redis://redis:6379/1') # Use a separate DB for results is good practice

# Default transport options
CELERY_BROKER_TRANSPORT_OPTIONS = {}
CELERY_RESULT_BACKEND_TRANSPORT_OPTIONS = {}

# Add SSL settings for Celery only if using SSL
if is_redis_ssl(CELERY_BROKER_URL):
    # Add ssl_cert_reqs=none&ssl_check_hostname=false to the URL itself
    if '?' in CELERY_BROKER_URL:
        CELERY_BROKER_URL = f"{CELERY_BROKER_URL}&ssl_cert_reqs=none&ssl_check_hostname=false"
    else:
        CELERY_BROKER_URL = f"{CELERY_BROKER_URL}?ssl_cert_reqs=none&ssl_check_hostname=false"
    # Explicitly disable hostname check via broker_use_ssl dict
    CELERY_BROKER_USE_SSL = {
        "ssl_cert_reqs": ssl.CERT_NONE,
        "ssl_check_hostname": False,
    }

if is_redis_ssl(CELERY_RESULT_BACKEND):
    # Add ssl_cert_reqs=none&ssl_check_hostname=false to the URL itself
    if '?' in CELERY_RESULT_BACKEND:
        CELERY_RESULT_BACKEND = f"{CELERY_RESULT_BACKEND}&ssl_cert_reqs=none&ssl_check_hostname=false"
    else:
        CELERY_RESULT_BACKEND = f"{CELERY_RESULT_BACKEND}?ssl_cert_reqs=none&ssl_check_hostname=false"
    # Explicitly disable hostname check via backend dict
    CELERY_REDIS_BACKEND_USE_SSL = {
        "ssl_cert_reqs": ssl.CERT_NONE,
        "ssl_check_hostname": False,
    }

# Use Redis for session cache
SESSION_ENGINE = 'django.contrib.sessions.backends.cache'
SESSION_CACHE_ALIAS = 'default'

# Cache middleware settings
CACHE_MIDDLEWARE_ALIAS = 'default'

# Mailgun Configuration
EMAIL_HOST = 'smtp.mailgun.org'
EMAIL_PORT = 587
EMAIL_USE_TLS = True
EMAIL_HOST_USER = 'postmaster@' + config('MAILGUN_DOMAIN')
EMAIL_HOST_PASSWORD = config('MAILGUN_API_KEY')
EMAIL_TEST_ADDRESS = config('EMAIL_TEST_ADDRESS', default='test@test.com')

# Email rate limiting
EMAIL_RATE_LIMIT = config('EMAIL_RATE_LIMIT', default=100, cast=int)  # emails per hour
EMAIL_RATE_LIMIT_WINDOW = 3600 if not DEBUG else 60  # 1 hour in seconds; 1 minute in seconds for debugging
EMAIL_API_DELAY_SECONDS = config('EMAIL_API_DELAY_SECONDS', default=1.0, cast=float)  # delay between individual email API calls

ANYMAIL = {
    "MAILGUN_API_KEY": config('MAILGUN_API_KEY'),
    "MAILGUN_SENDER_DOMAIN": config('MAILGUN_DOMAIN')
}
EMAIL_BACKEND = config('EMAIL_BACKEND', default="anymail.backends.mailgun.EmailBackend")
DEFAULT_FROM_EMAIL = config('DEFAULT_FROM_EMAIL', default='fastandprayhelp@gmail.com')

# OPEN AI SETTINGS
OPENAI_API_KEY = config('OPENAI_API_KEY')
READING_CONTEXT_REGENERATION_THRESHOLD = config('READING_CONTEXT_REGENERATION_THRESHOLD', default=1, cast=int)
FEAST_CONTEXT_REGENERATION_THRESHOLD = config('FEAST_CONTEXT_REGENERATION_THRESHOLD', default=1, cast=int)

# ANTHROPIC SETTINGS
ANTHROPIC_API_KEY = config('ANTHROPIC_API_KEY')

# CLOUDFLARE WORKERS AI SETTINGS
CLOUDFLARE_WORKERSAI_ACCOUNT_ID = config('CLOUDFLARE_WORKERSAI_ACCOUNT_ID', default='')
CLOUDFLARE_WORKERSAI_API_KEY = config('CLOUDFLARE_WORKERSAI_API_KEY', default='')
# Prayer request moderation engine: "llm" (active LLMPrompt, Claude by default) or
# "clef" (Cloudflare's Clef decision model, see prayers/clef_moderation.py).
PRAYER_MODERATION_ENGINE = config('PRAYER_MODERATION_ENGINE', default='llm')
PRAYER_MODERATION_CLEF_MODEL = config('PRAYER_MODERATION_CLEF_MODEL', default='clef')
# Feast icon matching on feast creation: "llm" (the icon match router, unchanged), "clef"
# (the Clef judge decides and writes, see hub/services/icon_clef_judge.py), or "clef_shadow"
# (the LLM matcher writes; Clef runs beside it and logs what it would have written).
FEAST_ICON_MATCH_ENGINE = config('FEAST_ICON_MATCH_ENGINE', default='llm')

# API.BIBLE SETTINGS
BIBLE_API_KEY = config('BIBLE_API_KEY', default='')
# Number of days after which a reading's text is considered stale and is queued for the
# weekly refresh.  Must stay <= READING_TEXT_MAX_AGE_DAYS, or text expires before the
# refresh task can reach it.  Default: 23 (= 30 - 7, for a weekly refresh).
READING_TEXT_REFRESH_DAYS = config('READING_TEXT_REFRESH_DAYS', default=23, cast=int)
# API.Bible's freshness cap.  Text older than this is never served (it is blanked in the
# API response) and is re-fetched on demand by the readings view, subject to the budgets.
READING_TEXT_MAX_AGE_DAYS = config('READING_TEXT_MAX_AGE_DAYS', default=30, cast=int)
# Per-language freshness caps, applied to PassageText.  A language absent from this map
# never expires: only a licensed source imposes a clock, and locally composed corpora
# (Armenian, from the BibleVerse table) have none.  Registering a language here is what
# subjects it to expiry, blanking at serve time, and the refresh task.
LANGUAGE_TEXT_MAX_AGE_DAYS = {
    'en': READING_TEXT_MAX_AGE_DAYS,  # API.Bible terms: 30 days
}
# Max DISTINCT PASSAGES retrieved per refresh run -- not rows.  Text is stored per passage
# (see hub.models.PassageText), and the lectionary resolves to ~1,124 distinct passages for
# all years combined, so this sits above the whole corpus with headroom and is not expected
# to bind.  Raising it does not increase steady-state spend; the passage count does.
READING_REFRESH_LIMIT = config('READING_REFRESH_LIMIT', default=1500, cast=int)
# Abort a refresh run after this many consecutive English fetch failures.  A failed fetch
# never records text_fetched_at, so without this a quota rejection (429/403) makes every
# reading permanently stale and each weekly run re-burns the whole quota against a wall.
READING_REFRESH_MAX_CONSECUTIVE_FAILURES = config(
    'READING_REFRESH_MAX_CONSECUTIVE_FAILURES', default=10, cast=int
)
# Max on-demand API.Bible calls the public readings view may make per calendar day.  The
# view only spends on passages the refresh task has not already cached, so this covers new
# passages and requests that race the task -- not routine traffic.
READING_FETCH_DAILY_BUDGET = config('READING_FETCH_DAILY_BUDGET', default=25, cast=int)
# Hard ceiling on ALL API.Bible calls per calendar month, across the refresh task and the
# on-demand view path.  Steady-state budget, with text stored per passage:
#   refresh   <=1,124 distinct passages per ~28-day cycle  ~= 1,270/month
#   on-demand 25/day                                        =   750/month
#                                                    total ~= 2,020/month
# against a 5,000/month plan quota.  This is a safety net, not a working limit: reaching it
# means something regressed (most likely passage_key drift splitting the dedup groups), so
# alert on it rather than raising it.  Held at 4,500 for the first post-deploy cycle, which
# includes the one-time corpus warm-up, then dropped to 3,000.
BIBLE_API_MONTHLY_BUDGET = config('BIBLE_API_MONTHLY_BUDGET', default=4500, cast=int)

# Test settings
if 'test' in sys.argv:
    MEDIA_ROOT = os.path.join(BASE_DIR, 'test_media')
    STORAGES['default'] = {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
    }
    EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'

    # Celery settings for testing
    CELERY_TASK_ALWAYS_EAGER = True  # Run tasks synchronously in tests
    CELERY_TASK_EAGER_PROPAGATES = True  # Raise task errors directly in tests

    # Use the same database for tests with a test_ prefix
    if config('DATABASE_URL', default=None):
        db_config = dj_database_url.config(default=config('DATABASE_URL'))
        DATABASES = {
            'default': {
                **db_config,
                'TEST': {
                    'NAME': f"test_{db_config['NAME']}",
                }
            }
        }

# test if is_production and print something to console
if IS_PRODUCTION:
    print("\033[91m" + "="*50)  # Red color
    print("\033[91m🚀 RUNNING IN PRODUCTION ENVIRONMENT")
    print("\033[91m" + "="*50 + "\033[0m")  # Reset color
else:
    print("\033[93m" + "="*50)  # Yellow color
    print("\033[93m🔧 RUNNING IN DEVELOPMENT ENVIRONMENT")
    print("\033[93m" + "="*50 + "\033[0m")  # Reset color

# handling CORS headers
CORS_ALLOW_ALL_ORIGINS = config('CORS_ORIGIN_ALLOW_ALL', default=False, cast=bool)
CORS_ORIGIN_ALLOW_ALL = CORS_ALLOW_ALL_ORIGINS  # deprecated alias, kept for backward compatibility
CORS_ALLOWED_ORIGINS = config('CORS_ALLOWED_ORIGINS', default='', cast=Csv())
CORS_EXPOSE_HEADERS = ['Retry-After']

# Allow analytics tracking headers for frontend apps
# Can be customized via CORS_ALLOW_HEADERS environment variable
default_cors_headers = [
    'accept',
    'accept-encoding',
    'authorization',
    'content-type',
    'dnt',
    'origin',
    'user-agent',
    'x-csrftoken',
    'x-requested-with',
    # Analytics tracking headers
    'x-app-version',
    'x-platform',
    'x-screen',
    'x-join-source',
]

CORS_ALLOW_HEADERS = config(
    'CORS_ALLOW_HEADERS',
    default=','.join(default_cors_headers),
    cast=Csv()
)

# Frontend URL for password reset, if local development or production
FRONTEND_URL = config('FRONTEND_URL', default='https://fastandpray.app')
APP_URL = config('APP_URL', default='https://web.fastandpray.app')
BACKEND_URL = 'https://api.fastandpray.app'
SITE_URL = config('SITE_URL', default=FRONTEND_URL)  # Default to FRONTEND_URL if not specified

# Receives link-only moderation notices when no active responder holds the
# needed responsibility, so a crisis alert is never silently dropped.
MODERATION_FALLBACK_EMAILS = config(
    'MODERATION_FALLBACK_EMAILS', default='fastandprayhelp@gmail.com', cast=Csv()
)

# Minutes a new prayer request waits for its automated check before a reviewer may
# approve it anyway. Approving earlier could publish a crisis request unchecked.
MODERATION_AUTOMATED_CHECK_GRACE_MINUTES = config(
    'MODERATION_AUTOMATED_CHECK_GRACE_MINUTES', default=15, cast=int
)

# AWS S3 settings
AWS_ACCESS_KEY_ID = config('AWS_ACCESS_KEY_ID', default=None)
AWS_SECRET_ACCESS_KEY = config('AWS_SECRET_ACCESS_KEY', default=None)
AWS_STORAGE_BUCKET_NAME = config('AWS_STORAGE_BUCKET_NAME', default=None)
AWS_S3_REGION_NAME = config('AWS_S3_REGION_NAME', default='us-east-1')
AWS_S3_ENDPOINT_URL = f'https://s3.{AWS_S3_REGION_NAME}.amazonaws.com'

# Define AWS_S3_CUSTOM_DOMAIN if we have the necessary AWS settings
if AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY and AWS_STORAGE_BUCKET_NAME:
    AWS_S3_CUSTOM_DOMAIN = f'{AWS_STORAGE_BUCKET_NAME}.s3.amazonaws.com'
else:
    AWS_S3_CUSTOM_DOMAIN = None

# Handle certificates
def download_certificate(filename):
    """Download certificate from S3 or get from local path"""
    try:
        # If we have AWS credentials, try S3 first
        if AWS_S3_CUSTOM_DOMAIN:
            import boto3
            s3 = boto3.client('s3',
                aws_access_key_id=AWS_ACCESS_KEY_ID,
                aws_secret_access_key=AWS_SECRET_ACCESS_KEY,
                region_name=AWS_S3_REGION_NAME
            )

            # Create certificates directory if it doesn't exist
            cert_dir = os.path.join(BASE_DIR, 'certificates')
            os.makedirs(cert_dir, exist_ok=True)

            # Download the file
            cert_path = os.path.join(cert_dir, filename)
            try:
                s3.download_file(
                    AWS_STORAGE_BUCKET_NAME,
                    f'certificates/{filename}',
                    cert_path
                )
                print(f"Successfully downloaded certificate from S3: {filename}")
                return cert_path
            except Exception as e:
                print(f"Failed to download from S3: {str(e)}")

        # Try local file as fallback
        local_path = os.path.join(BASE_DIR, 'certificates', filename)
        if os.path.exists(local_path):
            print(f"Using local certificate: {filename}")
            return local_path

        print(f"Certificate not found: {filename}")
        return None

    except Exception as e:
        print(f"Error handling certificate {filename}: {str(e)}")
        if not DEBUG:
            raise
        return None

# Push Notifications Settings
EXPO_PUSH_SETTINGS = {
    'EXPO_PUSH_URL': 'https://exp.host/--/api/v2/push/send',
    'DEFAULT_SOUND': 'default',
    'DEFAULT_PRIORITY': 'high',
}

""" # APNS Certificate
apns_cert_filename = config('APNS_CERTIFICATE_FILENAME', default='apns_certificate.pem')
if apns_cert_filename:
    apns_cert_path = download_certificate(apns_cert_filename)
    if apns_cert_path:
        EXPO_PUSH_SETTINGS['APNS_CERTIFICATE'] = apns_cert_path
    else:
        print(f"Warning: Failed to load APNS certificate: {apns_cert_filename}")

# FCM Certificate
fcm_cert_filename = config('FCM_CERTIFICATE_FILENAME', default='fcm_certificate.json')
if fcm_cert_filename:
    fcm_cert_path = download_certificate(fcm_cert_filename)
    if fcm_cert_path:
        EXPO_PUSH_SETTINGS['FCM_CREDENTIALS'] = fcm_cert_path
    else:
        print(f"Warning: Failed to load FCM certificate: {fcm_cert_filename}")
 """

# Requests slower than this many seconds are logged at WARNING by
# bahk.middleware.SlowRequestLoggingMiddleware, naming method, path, status and
# duration, so gateway 504s (issue #506) can be attributed to an endpoint.
SLOW_REQUEST_THRESHOLD_SECONDS = config('SLOW_REQUEST_THRESHOLD_SECONDS', default=5.0, cast=float)

# Logging Configuration
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '{levelname} {asctime} {module} {process:d} {thread:d} {message}',
            'style': '{',
        },
        'simple': {
            'format': '{levelname} {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
            'level': 'DEBUG' if DEBUG else 'WARNING',
        },
    },
    'loggers': {
        'bahk.public_api': {
            'handlers': ['console'],
            'level': 'WARNING',
            'propagate': True,
        },
        'bahk.middleware': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': True,
        },
        'django': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': True,
        },
        'celery': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': True,
        },
        # Add a logger for your application code
        'hub': {  # Change this to match your app name
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': True,
        },
        # Add other app-specific loggers as needed
        'app_management': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': True,
        },
        'learning_resources': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': True,
        },
        'notifications': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': True,
        },
    },
}

# S3 File Field Configuration
S3FF_UPLOAD_PREFIX = config('AWS_LOCATION', default='uploads')

# AWS settings
AWS_S3_ACCESS_KEY_ID = config('AWS_ACCESS_KEY_ID', default=None)
AWS_S3_SECRET_ACCESS_KEY = config('AWS_SECRET_ACCESS_KEY', default=None)
AWS_STORAGE_BUCKET_NAME = config('AWS_STORAGE_BUCKET_NAME', default=None)
AWS_S3_REGION_NAME = config('AWS_S3_REGION_NAME', default='us-east-1')
AWS_S3_ENDPOINT_URL = config('AWS_S3_ENDPOINT_URL', default=None)

# AWS Location Service configuration
AWS_LOCATION_PLACE_INDEX = config('AWS_LOCATION_PLACE_INDEX', default='ExamplePlaceIndex')
AWS_LOCATION_API_KEY = config('AWS_LOCATION_SERVICES_KEY', default=None)

# Force version 4 signing for S3
AWS_S3_SIGNATURE_VERSION = 's3v4'
AWS_S3_FILE_OVERWRITE = False

# Best practice is to disable ACLs
AWS_DEFAULT_ACL = None  # Disable ACLs

# Activity Feed Settings
# Set to True to use Celery for async activity feed item creation
# Set to False to use synchronous creation (default)
USE_ASYNC_ACTIVITY_FEED = config('USE_ASYNC_ACTIVITY_FEED', default=False, cast=bool)

# Activity Feed Cleanup Settings
# How often to run cleanup tasks (in seconds)
ACTIVITY_FEED_CLEANUP_INTERVAL = config('ACTIVITY_FEED_CLEANUP_INTERVAL', default=86400, cast=int)  # 24 hours

# Batch size for bulk operations
ACTIVITY_FEED_BATCH_SIZE = config('ACTIVITY_FEED_BATCH_SIZE', default=100, cast=int)

# Enable user account creation tracking
TRACK_USER_ACCOUNT_CREATED = config('TRACK_USER_ACCOUNT_CREATED', default=True, cast=bool)

# Taxonomy is opt-in. No implicit budget, scheduler or provider rollout.
ICON_TAXONOMY_DISPATCH_ENABLED = config('ICON_TAXONOMY_DISPATCH_ENABLED', default=False, cast=bool)
ICON_TAXONOMY_BEAT_ENABLED = config('ICON_TAXONOMY_BEAT_ENABLED', default=False, cast=bool)
ICON_TAXONOMY_RELEASE = config('ICON_TAXONOMY_RELEASE', default='catalogue-v2')
ICON_TAXONOMY_MODEL = config('ICON_TAXONOMY_MODEL', default='gpt-5.6-luna')
ICON_TAXONOMY_BUDGET = config('ICON_TAXONOMY_BUDGET', default='')
ICON_TAXONOMY_MAX_USD_PER_MILLION_TOKENS = config('ICON_TAXONOMY_MAX_USD_PER_MILLION_TOKENS', default=0, cast=float)
ICON_TAXONOMY_TIMEOUT = 60
# Per consumer/church overrides may be supplied in deployment settings.
ICON_MATCH_ROUTER_MODE = config('ICON_MATCH_ROUTER_MODE', default='baseline')
ICON_MATCH_ROUTER_SCOPES = {}
ICON_TAXONOMY_REQUEST_ADAPTER_ENABLED = config('ICON_TAXONOMY_REQUEST_ADAPTER_ENABLED', default=False, cast=bool)
