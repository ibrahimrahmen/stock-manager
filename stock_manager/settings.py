import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get('SECRET_KEY', 'django-insecure-change-this-in-production')
DEBUG = os.environ.get('DEBUG', 'False') == 'True'
ALLOWED_HOSTS = ['*']

# Railway terminates SSL at its proxy and forwards the original scheme in
# X-Forwarded-Proto. Trust it so request.is_secure() / build_absolute_uri()
# correctly produce https URLs (needed for OAuth redirect URIs, webhooks, etc.).
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
CSRF_TRUSTED_ORIGINS = [
    'https://web-production-1391c5.up.railway.app',
    'https://app.barats.tn',
    'https://arrowsportwear.barats.tn',
    'https://shop.barats.tn',
]

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'inventory',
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
    'inventory.middleware.RoleAccessMiddleware',
]

ROOT_URLCONF = 'stock_manager.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'inventory.context_processors.user_theme',
            ],
        },
    },
]

WSGI_APPLICATION = 'stock_manager.wsgi.application'

DATABASE_URL = os.environ.get('DATABASE_URL', '')
if DATABASE_URL:
    import dj_database_url
    DATABASES = {'default': dj_database_url.parse(DATABASE_URL)}
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        }
    }

# Shared cache across gunicorn workers. The default (per-process LocMemCache)
# meant cross-worker locks — webhook dedup, the order-confirmation lock — never
# worked, so Meta delivering the same event to two of the 3 workers produced
# DOUBLE bot replies. DatabaseCache uses the existing Postgres, shared by all
# workers. The table is created by migration (inventory 0103).
CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.db.DatabaseCache',
        'LOCATION': 'django_cache_table',
        # The default MAX_ENTRIES (300) was far too small: with hundreds of
        # chats a day, Django kept deleting a third of the entries — reply
        # locks, « already relaunched » marks, luna's outcome notes, photo
        # memory… (owner 2026-12-16: chats with « luna never ran »). Expired
        # entries are still removed first; culling only above 200 000.
        'OPTIONS': {
            'MAX_ENTRIES': 200000,
            'CULL_FREQUENCY': 10,
        },
    }
}

LANGUAGE_CODE = 'fr-fr'
TIME_ZONE = 'Africa/Tunis'
USE_I18N = True
USE_TZ = True

STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_STORAGE = 'whitenoise.storage.CompressedManifestStaticFilesStorage'

MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Email is sent via Resend in inventory/views.py — no Django SMTP backend needed.
# RESEND_API_KEY env var must be set in Railway.
