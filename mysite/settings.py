from pathlib import Path
import os
import sys

BASE_DIR = Path(__file__).resolve().parent.parent

from dotenv import load_dotenv
# .env.local — локальные оверрайды для запуска вне Docker (не в git, не в образе —
# см. .gitignore/.dockerignore). /.dockerenv существует только внутри контейнера,
# поэтому там .env.local игнорируется, даже если примонтирован и даже если
# DJANGO_DB_HOST/DEBUG уже выставлены окружением (например, IDE-плагином EnvFile).
if not os.path.exists('/.dockerenv'):
    load_dotenv(BASE_DIR / '.env.local', override=True)
load_dotenv(BASE_DIR / '.env')

# ── Security ──────────────────────────────────────────────────────────────────
DEV_SECRET_KEY = 'django-local-dev-secret-change-me'
SECRET_KEY = os.getenv('DJANGO_SECRET_KEY', DEV_SECRET_KEY)

DEBUG = os.getenv('DJANGO_DEBUG', 'False').strip().lower() in ('true', '1', 'yes')

# Без настоящего ключа сайт в продакшене не запустится. Ключ из кода виден всем: с ним можно
# подделать вход (в том числе в админку), а PrinceAI — расшифровать сохранённые API-ключи.
if not DEBUG and (SECRET_KEY == DEV_SECRET_KEY or len(SECRET_KEY) < 32):
    from django.core.exceptions import ImproperlyConfigured
    raise ImproperlyConfigured(
        'DJANGO_SECRET_KEY is missing or too short. Put a random key of 50+ characters into .env '
        '(or the server environment), e.g. from: python -c "import secrets; print(secrets.token_urlsafe(50))"'
    )

ALLOWED_HOSTS = [h.strip() for h in os.getenv('DJANGO_ALLOWED_HOSTS', 'localhost').split(';') if h.strip()]

# ── Applications ──────────────────────────────────────────────────────────────
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'src',
    'users',
    'hamsters',
    'game',
    'cms',
    'price',
    'crm',
    'telebot',
    'princeai',
    'mysite',  # только ради модели счётчиков (mysite/ratelimit.py)
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'mysite.middleware.AdminSubdomainMiddleware',
    'mysite.middleware.LoginThrottleMiddleware',
]

ROOT_URLCONF = 'mysite.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'src' / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.template.context_processors.static',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'mysite.wsgi.application'

# ── Database ──────────────────────────────────────────────────────────────────
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': os.getenv('DJANGO_DB_NAME', 'my_website_db'),
        'USER': os.getenv('DJANGO_DB_USER', 'admin'),
        'PASSWORD': os.getenv('DJANGO_DB_PASSWORD', 'secret'),
        'HOST': os.getenv('DJANGO_DB_HOST', 'localhost'),
        'PORT': os.getenv('DJANGO_DB_PORT', '5432'),
    }
}

# ── Auth ──────────────────────────────────────────────────────────────────────
AUTH_USER_MODEL = 'users.User'
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]
LOGIN_URL = '/login/'
LOGIN_REDIRECT_URL = 'profile'
LOGOUT_REDIRECT_URL = 'login'

# ── Internationalisation ──────────────────────────────────────────────────────
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True

# ── Static & Media ────────────────────────────────────────────────────────────
STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'static_collected'
# STATICFILES_STORAGE убран в Django 5.1 — теперь хранилища задаются через STORAGES
STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'whitenoise.storage.CompressedStaticFilesStorage'},
}

MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

# ── CSRF & trusted origins ────────────────────────────────────────────────────
CSRF_TRUSTED_ORIGINS = [
    o.strip()
    for o in os.getenv(
        'DJANGO_CSRF_TRUSTED_ORIGINS',
        'http://localhost:8000;http://127.0.0.1:8000'
    ).split(';')
    if o.strip()
]

SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

# ── Security headers (production only) ───────────────────────────────────────
if not DEBUG:
    SECURE_SSL_REDIRECT = False          # nginx handles HTTPS redirect
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_BROWSER_XSS_FILTER = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    X_FRAME_OPTIONS = 'DENY'
else:
    SECURE_SSL_REDIRECT = False
    SESSION_COOKIE_SECURE = False
    CSRF_COOKIE_SECURE = False

# nginx сам перенаправляет весь http:// на https:// (см. nginx.conf), поэтому Django этого не делает
SILENCED_SYSTEM_CHECKS = ['security.W008']

# ── Cache ─────────────────────────────────────────────────────────────────────
# Кэш в базе — общий для всех процессов gunicorn (кэш в памяти у каждого процесса был бы свой).
# Лимиты сообщений PrinceAI, заказов и попыток входа кэш не использует: см. mysite/ratelimit.py.
# Таблицу создаёт миграция princeai/0007_cache_table (или `manage.py createcachetable`).
CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.db.DatabaseCache',
        'LOCATION': 'django_cache',
        'OPTIONS': {'MAX_ENTRIES': 5000},
    }
}

# ── Brute-force protection ────────────────────────────────────────────────────
# После 10 неудачных входов с одного IP вход с него закрыт на 15 минут (сайт, магазин и админка)
LOGIN_FAILURE_LIMIT = 10
LOGIN_FAILURE_WINDOW = 15 * 60

# ── Misc ──────────────────────────────────────────────────────────────────────
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# ── Logging ───────────────────────────────────────────────────────────────────
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'stream': sys.stdout,
        },
    },
    'root': {'handlers': ['console'], 'level': 'INFO'},
    'loggers': {
        'django':          {'handlers': ['console'], 'level': 'INFO', 'propagate': False},
        'gunicorn.error':  {'handlers': ['console'], 'level': 'INFO', 'propagate': False},
        'gunicorn.access': {'handlers': ['console'], 'level': 'INFO', 'propagate': False},
    },
}
