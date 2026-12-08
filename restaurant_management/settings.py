"""
Django settings for restaurant_management project.
Production-ready, highly secure configuration.
"""

import os
import secrets as _secrets
import sys
from pathlib import Path
from dotenv import load_dotenv
import dj_database_url

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# Load environment variables from .env file (override=True ensures .env values take precedence over stale shell variables)
load_dotenv(BASE_DIR / '.env', override=True)

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.environ.get("SECRET_KEY") or os.environ.get("DJANGO_SECRET_KEY", "")

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = (os.environ.get("DEBUG") or os.environ.get("DJANGO_DEBUG", "False")).lower() in ("true", "1", "yes")

_management_cmd = sys.argv[1] if len(sys.argv) > 1 else ""
if not SECRET_KEY or SECRET_KEY.startswith("django-insecure-"):
    if not DEBUG and _management_cmd not in ("collectstatic", "makemigrations", "check", "test"):
        _secret_file = BASE_DIR / "logs" / ".instance_secret_key"
        try:
            _secret_file.parent.mkdir(parents=True, exist_ok=True)
            if _secret_file.exists():
                SECRET_KEY = _secret_file.read_text(encoding="utf-8").strip()
            if not SECRET_KEY:
                SECRET_KEY = _secrets.token_urlsafe(64)
                _secret_file.write_text(SECRET_KEY, encoding="utf-8")
                try:
                    os.chmod(_secret_file, 0o600)
                except Exception:
                    pass
            print(
                "[SECURITY NOTICE] SECRET_KEY / DJANGO_SECRET_KEY env var is not set; "
                "using auto-generated per-instance secret key. Set DJANGO_SECRET_KEY in your environment for multi-instance persistence.",
                file=sys.stderr,
            )
        except Exception:
            SECRET_KEY = _secrets.token_urlsafe(64)
    else:
        SECRET_KEY = _secrets.token_urlsafe(48) if not DEBUG else "django-insecure-local-dev-only-change-in-env"

# Hosts Configuration
ALLOWED_HOSTS = ["localhost", "127.0.0.1"]

render_hostname = os.environ.get("RENDER_EXTERNAL_HOSTNAME")
if render_hostname:
    ALLOWED_HOSTS.append(render_hostname)

# Support additional hosts configured via environment variable
extra_hosts = os.environ.get("DJANGO_ALLOWED_HOSTS")
if extra_hosts:
    if extra_hosts == "*":
        ALLOWED_HOSTS = ["*"]
    else:
        for host in extra_hosts.split(","):
            host = host.strip()
            if host and host not in ALLOWED_HOSTS:
                ALLOWED_HOSTS.append(host)


# Application definition

INSTALLED_APPS = [
    # Custom Core Apps with command overrides (ensures 0.0.0.0 runserver takes precedence)
    'accounts.apps.AccountsConfig',
    'daphne',

    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    # Channels
    'channels',

    # Custom Core Apps
    'superadmin.apps.SuperadminConfig',
    'menu.apps.MenuConfig',
    'tables.apps.TablesConfig',
    'orders.apps.OrdersConfig',
    'billing.apps.BillingConfig',
    'kitchen.apps.KitchenConfig',
    'parcel.apps.ParcelConfig',
    'dashboard.apps.DashboardConfig',
]

import importlib.util

ASGI_APPLICATION = 'restaurant_management.asgi.application'

_REDIS_URL = os.getenv('REDIS_URL') or os.getenv('CACHE_URL')
if _REDIS_URL and importlib.util.find_spec('channels_redis') is not None:
    CHANNEL_LAYERS = {
        'default': {
            'BACKEND': 'channels_redis.core.RedisChannelLayer',
            'CONFIG': {'hosts': [_REDIS_URL]},
        }
    }
else:
    CHANNEL_LAYERS = {
        'default': {
            'BACKEND': 'channels.layers.InMemoryChannelLayer',
        },
    }

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'accounts.middleware.TenantContextMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'restaurant_management.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'restaurant_management.context_processors.restaurant_context',
            ],
        },
    },
]

WSGI_APPLICATION = 'restaurant_management.wsgi.application'


# Backup Directory (Strictly outside public MEDIA_ROOT to prevent unauthorized downloads)
BACKUP_DIR = BASE_DIR / 'backups'
BACKUP_DIR.mkdir(parents=True, exist_ok=True)

# Database
# Supports PostgreSQL in cloud deployments via DATABASE_URL or POSTGRES_* environment variables, with SQLite fallback
DATABASE_URL = os.getenv('DATABASE_URL')
if DATABASE_URL:
    db_config = dj_database_url.config(
        default=DATABASE_URL,
        conn_max_age=int(os.getenv('DB_CONN_MAX_AGE', '600')),
        conn_health_checks=True,
    )
    db_config.setdefault('OPTIONS', {})
    if 'postgresql' in db_config.get('ENGINE', ''):
        db_config['OPTIONS'].setdefault('connect_timeout', int(os.getenv('DB_CONNECT_TIMEOUT', '10')))
        if os.getenv('DB_SSL_REQUIRE', 'True').lower() in ('true', '1') and 'sslmode' not in db_config['OPTIONS']:
            db_config['OPTIONS']['sslmode'] = 'require'
    DATABASES = {'default': db_config}
elif os.getenv('POSTGRES_DB'):
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': os.getenv('POSTGRES_DB', 'rms_db'),
            'USER': os.getenv('POSTGRES_USER', 'rms_user'),
            'PASSWORD': os.getenv('POSTGRES_PASSWORD', ''),
            'HOST': os.getenv('POSTGRES_HOST', 'localhost'),
            'PORT': os.getenv('POSTGRES_PORT', '5432'),
            'CONN_MAX_AGE': int(os.getenv('DB_CONN_MAX_AGE', '600')),
            'CONN_HEALTH_CHECKS': True,
            'OPTIONS': {
                'connect_timeout': int(os.getenv('DB_CONNECT_TIMEOUT', '10')),
            }
        }
    }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
            'CONN_MAX_AGE': 0,
        }
    }


# Caching Configuration
# Supports Redis in production/cloud if REDIS_URL or CACHE_URL is set, otherwise high-performance LocMemCache
REDIS_URL = os.getenv('REDIS_URL') or os.getenv('CACHE_URL')
if REDIS_URL:
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.redis.RedisCache',
            'LOCATION': REDIS_URL,
            'KEY_PREFIX': 'growwpark',
            'TIMEOUT': 300,
        }
    }
else:
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
            'LOCATION': 'growwpark-locmem',
            'TIMEOUT': 300,
            'OPTIONS': {
                'MAX_ENTRIES': 2000,
                'CULL_FREQUENCY': 3,
            }
        }
    }


# Custom User Model
AUTH_USER_MODEL = 'accounts.User'


# Password validation
# https://docs.djangoproject.com/en/6.1/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
        'OPTIONS': {
            'min_length': 8,
        }
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
    {
        'NAME': 'accounts.validators.EnhancedSecurityPasswordValidator',
        'OPTIONS': {
            'min_length': 8,
        }
    },
]

AUTHENTICATION_BACKENDS = [
    'accounts.backends.MultiCredentialBackend',
]


# Internationalization
# https://docs.djangoproject.com/en/6.1/topics/i18n/

LANGUAGE_CODE = 'en-us'

TIME_ZONE = 'UTC'

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/6.1/howto/static-files/

STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATIC_ROOT.mkdir(parents=True, exist_ok=True)

# Static files storage with WhiteNoise for production compression and caching
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}
WHITENOISE_MANIFEST_STRICT = False

# Media files (User uploaded images like food items, receipts)
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

# Authentication URLs
LOGIN_URL = 'accounts:login'
LOGIN_REDIRECT_URL = 'dashboard:index'
LOGOUT_REDIRECT_URL = 'accounts:login'

# Restaurant Configurations
RESTAURANT_NAME = os.getenv('RESTAURANT_NAME', 'The Grand Bistro')
RESTAURANT_CURRENCY = os.getenv('RESTAURANT_CURRENCY', '$')
RESTAURANT_TAX_RATE = float(os.getenv('RESTAURANT_TAX_RATE', '0.0825'))
RESTAURANT_SERVICE_CHARGE_RATE = float(os.getenv('RESTAURANT_SERVICE_CHARGE_RATE', '0.05'))

# Silenced system checks
# auth.W004: User.username is intentionally non-unique across restaurants and handled by MultiCredentialBackend
SILENCED_SYSTEM_CHECKS = ['auth.W004']

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'


# Email & SMS Delivery Configuration
EMAIL_HOST = os.getenv('EMAIL_HOST', 'smtp.gmail.com')
EMAIL_PORT = int(os.getenv('EMAIL_PORT', '587'))
EMAIL_USE_TLS = os.getenv('EMAIL_USE_TLS', 'True').lower() in ('true', '1', 'yes')
EMAIL_USE_SSL = os.getenv('EMAIL_USE_SSL', 'False').lower() in ('true', '1', 'yes')
EMAIL_HOST_USER = os.getenv('EMAIL_HOST_USER', '').strip()
EMAIL_HOST_PASSWORD = os.getenv('EMAIL_HOST_PASSWORD', '').replace(' ', '').strip()

if EMAIL_HOST_USER and EMAIL_HOST_PASSWORD:
    # When SMTP credentials are present, route mail through SMTP backend unless forced otherwise
    configured_backend = os.getenv('EMAIL_BACKEND', 'django.core.mail.backends.smtp.EmailBackend')
    if configured_backend == 'django.core.mail.backends.console.EmailBackend' and os.getenv('EMAIL_BACKEND_FORCE_CONSOLE', 'False').lower() not in ('true', '1', 'yes'):
        EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'
    else:
        EMAIL_BACKEND = configured_backend
else:
    EMAIL_BACKEND = os.getenv('EMAIL_BACKEND', 'django.core.mail.backends.console.EmailBackend')

DEFAULT_FROM_EMAIL = os.getenv('DEFAULT_FROM_EMAIL', f"The Grand Bistro <{EMAIL_HOST_USER}>" if EMAIL_HOST_USER else 'noreply@restaurantpos.com')

# SMS Provider Integration (Fast2SMS / MSG91 / Twilio)
FAST2SMS_API_KEY = os.getenv('FAST2SMS_API_KEY', '')
FAST2SMS_ROUTE = os.getenv('FAST2SMS_ROUTE', 'q')
FAST2SMS_SENDER_ID = os.getenv('FAST2SMS_SENDER_ID', 'FSTSMS')
FAST2SMS_MESSAGE_ID = os.getenv('FAST2SMS_MESSAGE_ID', '')
MSG91_AUTH_KEY = os.getenv('MSG91_AUTH_KEY', '')
MSG91_TEMPLATE_ID = os.getenv('MSG91_TEMPLATE_ID', '')
MSG91_SENDER_ID = os.getenv('MSG91_SENDER_ID', 'RESTRO')
MSG91_DLT_TE_ID = os.getenv('MSG91_DLT_TE_ID', '')
TWILIO_ACCOUNT_SID = os.getenv('TWILIO_ACCOUNT_SID', '')
TWILIO_AUTH_TOKEN = os.getenv('TWILIO_AUTH_TOKEN', '')
TWILIO_FROM_NUMBER = os.getenv('TWILIO_FROM_NUMBER', '')
SMS_PROVIDER_MOCK = os.getenv('SMS_PROVIDER_MOCK', 'False').lower() in ('true', '1')

# OTP & Password Recovery Configuration
OTP_EXPIRY_SECONDS = int(os.getenv('OTP_EXPIRY_SECONDS', '300'))  # 5 minutes
OTP_RESEND_COOLDOWN_SECONDS = int(os.getenv('OTP_RESEND_COOLDOWN_SECONDS', '60'))  # 60 seconds
OTP_MAX_VERIFY_ATTEMPTS = int(os.getenv('OTP_MAX_VERIFY_ATTEMPTS', '5'))  # 5 attempts
OTP_MAX_RESENDS = int(os.getenv('OTP_MAX_RESENDS', '3'))  # 3 resends per session
OTP_RESET_TOKEN_EXPIRY_SECONDS = int(os.getenv('OTP_RESET_TOKEN_EXPIRY_SECONDS', '600'))  # 10 minutes
OTP_DIGITS_COUNT = int(os.getenv('OTP_DIGITS_COUNT', '6'))


# Security Hardening (X_FRAME_OPTIONS = 'SAMEORIGIN' set below)
SECURE_BROWSER_XSS_FILTER = True
SECURE_CONTENT_TYPE_NOSNIFF = True
CSRF_COOKIE_HTTPONLY = True
SESSION_COOKIE_HTTPONLY = True

# Razorpay Gateway Configuration (Server-Verified Checkout & Webhooks)
RAZORPAY_KEY_ID = os.getenv('RAZORPAY_KEY_ID', '')
RAZORPAY_KEY_SECRET = os.getenv('RAZORPAY_KEY_SECRET', '')
RAZORPAY_WEBHOOK_SECRET = os.getenv('RAZORPAY_WEBHOOK_SECRET', '')

# HTTPS, Proxy SSL & CSRF Configuration for Render & Production
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

CSRF_TRUSTED_ORIGINS = [
    "http://localhost:8000",
    "http://127.0.0.1:8000",
]

if render_hostname:
    CSRF_TRUSTED_ORIGINS.append(f"https://{render_hostname}")

# Support additional trusted origins via environment variable (no wildcard *.onrender.com default)
csrf_origins_env = os.environ.get("CSRF_TRUSTED_ORIGINS")
if csrf_origins_env:
    for origin in csrf_origins_env.split(","):
        origin = origin.strip()
        if origin and origin not in CSRF_TRUSTED_ORIGINS:
            CSRF_TRUSTED_ORIGINS.append(origin)

NUM_PROXIES = int(os.environ.get("NUM_PROXIES", "1" if render_hostname else "0"))
BACKUP_ENCRYPTION_KEY = os.environ.get("BACKUP_ENCRYPTION_KEY", "")

# Security Headers & Cookie Policies
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = 'Lax'
CSRF_COOKIE_SAMESITE = 'Lax'
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'SAMEORIGIN'
SECURE_REFERRER_POLICY = 'strict-origin-when-cross-origin'

if not DEBUG:
    CSRF_COOKIE_SECURE = True
    SESSION_COOKIE_SECURE = True
    SECURE_SSL_REDIRECT = True
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True

# Structured Logging & Rotating File Handlers with Sensitive Data Masking
LOGS_DIR = BASE_DIR / 'logs'
LOGS_DIR.mkdir(parents=True, exist_ok=True)

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'filters': {
        'mask_sensitive_data': {
            '()': 'restaurant_management.logging_utils.SensitiveDataMaskingFilter',
        },
    },
    'formatters': {
        'verbose': {
            'format': '[{asctime}] {levelname} [{name}:{lineno}] {message}',
            'style': '{',
        },
        'simple': {
            'format': '{levelname} {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'level': 'INFO',
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
            'filters': ['mask_sensitive_data'],
        },
        'app_file': {
            'level': 'INFO',
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': str(LOGS_DIR / 'app.log'),
            'maxBytes': 10 * 1024 * 1024,  # 10 MB
            'backupCount': 5,
            'formatter': 'verbose',
            'encoding': 'utf-8',
            'filters': ['mask_sensitive_data'],
        },
        'security_file': {
            'level': 'WARNING',
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': str(LOGS_DIR / 'security.log'),
            'maxBytes': 10 * 1024 * 1024,  # 10 MB
            'backupCount': 5,
            'formatter': 'verbose',
            'encoding': 'utf-8',
            'filters': ['mask_sensitive_data'],
        },
    },
    'loggers': {
        'django': {
            'handlers': ['console', 'app_file'],
            'level': os.getenv('DJANGO_LOG_LEVEL', 'INFO'),
            'propagate': True,
        },
        'django.request': {
            'handlers': ['console', 'security_file'],
            'level': 'WARNING',
            'propagate': False,
        },
        'django.security': {
            'handlers': ['console', 'security_file'],
            'level': 'WARNING',
            'propagate': False,
        },
        'security': {
            'handlers': ['console', 'security_file'],
            'level': 'INFO',
            'propagate': False,
        },
        'restaurant_management': {
            'handlers': ['console', 'app_file'],
            'level': 'INFO',
            'propagate': False,
        },
        'accounts': {
            'handlers': ['console', 'app_file'],
            'level': 'INFO',
            'propagate': False,
        },
        'billing': {
            'handlers': ['console', 'app_file'],
            'level': 'INFO',
            'propagate': False,
        },
        'orders': {
            'handlers': ['console', 'app_file'],
            'level': 'INFO',
            'propagate': False,
        },
        'tables': {
            'handlers': ['console', 'app_file'],
            'level': 'INFO',
            'propagate': False,
        },
        'menu': {
            'handlers': ['console', 'app_file'],
            'level': 'INFO',
            'propagate': False,
        },
        'kitchen': {
            'handlers': ['console', 'app_file'],
            'level': 'INFO',
            'propagate': False,
        },
        'parcel': {
            'handlers': ['console', 'app_file'],
            'level': 'INFO',
            'propagate': False,
        },
        'superadmin': {
            'handlers': ['console', 'app_file'],
            'level': 'INFO',
            'propagate': False,
        },
    },
}

