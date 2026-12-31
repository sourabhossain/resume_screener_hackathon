"""
Base settings for Resume Screening System.
Common settings shared across all environments.
"""
from pathlib import Path
import os

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent.parent


# Application definition

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.humanize',

    # Third-party apps
    'rest_framework',
    'drf_spectacular',
    'turnstile',
    
    # Local apps
    'apps.core',
    'apps.interviews',
    'apps.employee_form',
    'apps.hr_verification',
    'apps.candidate_mapping',
    'apps.reference_checks',
    'apps.sei_assessment',
    'apps.candidate_portal',
    'apps.offer_letters',
    'apps.rbac',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    # Serves collected static files directly from the app process so gunicorn
    # works with DEBUG=False without needing nginx in front for static.
    'whitenoise.middleware.WhiteNoiseMiddleware',
    # After WhiteNoise, which serves its own pre-compressed static files.
    'config.middleware.TextGZipMiddleware',
    # Attach a per-request correlation ID (X-Request-ID header) so web and
    # Celery logs can be linked. Must come early so all downstream middleware
    # and views can read request.request_id.
    'config.middleware.RequestCorrelationMiddleware',
    # Emit CSP on every response, including error pages.
    'config.middleware.ContentSecurityPolicyMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.locale.LocaleMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'apps.rbac.permissions.PermContextMiddleware',
]

ROOT_URLCONF = 'config.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'


# Database
# https://docs.djangoproject.com/en/5.2/ref/settings/#databases

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.mysql',
        'NAME': os.environ.get('DB_NAME'),
        'USER': os.environ.get('DB_USER'),
        'PASSWORD': os.environ.get('DB_PASSWORD'),
        'HOST': os.environ.get('DB_HOST'),
        'PORT': os.environ.get('DB_PORT'),
        # Reuse a DB connection across requests instead of opening a fresh
        # TCP+auth handshake every time. Under load this removes thousands of
        # connection setups/sec. Keep it below the DB server's per-client idle
        # timeout (MySQL wait_timeout). Override with DB_CONN_MAX_AGE if needed.
        'CONN_MAX_AGE': int(os.environ.get('DB_CONN_MAX_AGE', '60')),
        'CONN_HEALTH_CHECKS': True,
        'OPTIONS': {
            'charset': 'utf8mb4',
            'init_command': "SET sql_mode='STRICT_TRANS_TABLES'",
            # Encrypt the connection when the database is on another host:
            # candidate records must not cross the network in the clear.
            **({'ssl': {'ca': os.environ['DB_SSL_CA']}} if os.environ.get('DB_SSL_CA') else {}),
        },
    }
}


# Password validation
# https://docs.djangoproject.com/en/5.2/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]


# Internationalization

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Asia/Dhaka'
USE_I18N = True
USE_TZ = True

LANGUAGES = [
    ('en', 'English'),
    ('bn', 'বাংলা'),
]
LOCALE_PATHS = [BASE_DIR / 'locale']


# Static files (CSS, JavaScript, Images)

STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'staticfiles'

# WhiteNoise: compress collected static files. Plain (non-manifest) storage so
# a missing/unreferenced asset never hard-fails a request under DEBUG=False.
STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'whitenoise.storage.CompressedStaticFilesStorage'},
}

# The container healthcheck and any other internal prober reach /health/ over
# plain HTTP inside the docker network, without the proxy's X-Forwarded-Proto.
# With SECURE_SSL_REDIRECT on (prod) Django would 301 them to https, which
# gunicorn does not speak -- the probe then hangs on a TLS handshake and the
# container reports unhealthy while serving traffic perfectly well. The endpoint
# returns only liveness, so exempting it discloses nothing.
# Declared here, not in prod.py, so dev and prod cannot drift.
SECURE_REDIRECT_EXEMPT = [r'^health/?$']

# Media files (User uploads)
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'


# Default primary key field type

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'


# Authentication settings

LOGIN_URL = 'login'
LOGIN_REDIRECT_URL = 'core:dashboard'
LOGOUT_REDIRECT_URL = 'login'


# Logging Configuration

LOGS_DIR = BASE_DIR / 'logs'
LOGS_DIR.mkdir(exist_ok=True)

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '{levelname} {asctime} {module} {message}',
            'style': '{',
        },
        'simple': {
            'format': '{levelname} {message}',
            'style': '{',
        },
    },
    'handlers': {
        'file': {
            'level': 'INFO',
            # One file per calendar day in TIME_ZONE: logs/app_YYYY-MM-DD.log.
            '()': 'config.logging_handlers.DateNamedFileHandler',
            'logs_dir': LOGS_DIR,
            'prefix': 'app',
            'backup_count': 30,
            'encoding': 'utf-8',
            'formatter': 'verbose',
        },
        'console': {
            'level': 'DEBUG',
            'class': 'logging.StreamHandler',
            'formatter': 'simple',
        },
    },
    'root': {
        'handlers': ['console'],
        'level': 'INFO',
    },
    'loggers': {
        'django': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': False,
        },
        'apps.core': {
            'handlers': ['console', 'file'],
            'level': 'DEBUG',
            'propagate': False,
        },
        'apps.interviews': {
            'handlers': ['console', 'file'],
            'level': 'DEBUG',
            'propagate': False,
        },
        # The candidate-facing apps log sends, failures and submissions; they
        # belong in the same kept file as the rest.
        **{name: {'handlers': ['console', 'file'], 'level': 'INFO', 'propagate': False}
           for name in ('apps.employee_form', 'apps.hr_verification', 'apps.candidate_mapping',
                        'apps.reference_checks', 'apps.sei_assessment', 'config')},
    },
}


# Django REST Framework Configuration

REST_FRAMEWORK = {
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'rest_framework.authentication.SessionAuthentication',
    ],
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 10,
    'DEFAULT_SCHEMA_CLASS': 'drf_spectacular.openapi.AutoSchema',
}


# DRF Spectacular Configuration (OpenAPI/Swagger)
SPECTACULAR_SETTINGS = {
    'TITLE': 'Career API',
    'DESCRIPTION': 'AI-powered resume screening API',
    'VERSION': '1.0.0',
    'SERVE_INCLUDE_SCHEMA': False,
    'COMPONENT_SPLIT_REQUEST': True,
    'CAMELIZE_NAMES': False,
    'TAGS': [
        {'name': 'Jobs', 'description': 'Job management'},
        {'name': 'Resumes', 'description': 'Resume screening'},
    ],
    'SWAGGER_UI_SETTINGS': {
        'deepLinking': True,
        'persistAuthorization': True,
        'filter': True,
        'docExpansion': 'list',
        'tagsSorter': 'alpha',
        'operationsSorter': 'alpha',
        'displayOperationId': True,
    },
}


# Celery Configuration
CELERY_BROKER_URL = os.environ.get('CELERY_BROKER_URL', 'redis://localhost:6379/0')
CELERY_RESULT_BACKEND = os.environ.get('CELERY_RESULT_BACKEND', 'redis://localhost:6379/0')
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
# Beat's crontabs read in local time, so "00:05" is just after midnight in Dhaka.
CELERY_TIMEZONE = 'Asia/Dhaka'


# Cache — shared Redis (separate DB index from the Celery broker) so that
# rate limiting and the LLM response cache are consistent across all web/worker
# processes. A per-process LocMemCache would let attackers bypass rate limits
# by spreading requests across workers. (tests override this with LocMemCache)
_REDIS_CACHE_BASE = os.environ.get('CELERY_BROKER_URL', 'redis://localhost:6379/0').rsplit('/', 1)[0]
CACHES = {
    'default': {
        # Resilient subclass: degrades (no-op) instead of 500-ing if Redis is down.
        'BACKEND': 'config.cache_backends.ResilientRedisCache',
        'LOCATION': os.environ.get('CACHE_URL', f'{_REDIS_CACHE_BASE}/1'),
        'OPTIONS': {
            # Bound the Redis connection pool so a request/concurrency spike
            # (every request hits Redis for rate-limit + LLM cache) can't open
            # an unbounded number of sockets to Redis.
            'pool_class': 'redis.connection.BlockingConnectionPool',
            'max_connections': int(os.environ.get('REDIS_MAX_CONNECTIONS', '50')),
            # Bound per-connection I/O time so is_available() and all other
            # Redis calls don't hold a gunicorn worker for the OS TCP timeout
            # (~20-30 s) during a network-partition outage.
            'socket_connect_timeout': 1,
            'socket_timeout': 1,
        },
    }
}

# Availability over strictness: if Redis (the rate-limit store) is briefly
# unreachable, let requests through instead of 500-ing. Without this a Redis
# blip takes down login / careers-apply / API writes entirely. The trade-off is
# that rate limiting is disabled only for the duration of a Redis outage.
RATELIMIT_FAIL_OPEN = True

# Rate limits key on the visitor, not the proxy in front: see config/client_ip.py.
CLIENT_IP_HEADER = os.environ.get('CLIENT_IP_HEADER', '')
RATELIMIT_IP_META_KEY = 'config.client_ip.client_ip'

# A signed-in session lasts a working day, not Django's default two weeks: HR
# accounts open NID scans and police verification, and candidates verify on
# shared computers.
SESSION_COOKIE_AGE = int(os.environ.get('SESSION_COOKIE_AGE', 60 * 60 * 10))


# LLM Configuration — supports openai, anthropic, google, openrouter
LLM_PROVIDER = os.environ.get('LLM_PROVIDER', 'openai')
LLM_API_KEY = os.environ.get('LLM_API_KEY', '')
LLM_MODEL = os.environ.get('LLM_MODEL', '')
LLM_BASE_URL = os.environ.get('LLM_BASE_URL', '')
OPENAI_MODEL = 'gpt-5-nano-2025-08-07'


# AI Screening Configuration
AI_SCREENING_CONFIG = {
    'TOP_TIER_THRESHOLD': 80,
    'MID_TIER_THRESHOLD': 60,
    # The resume is cut to this many chars before extraction. Real 2-3 page
    # resumes run 8-11k chars; a tighter cap drops the experience and education
    # at the end and scores long resumes too low.
    'MAX_RESUME_CHARS': 16000,
    # The job description is cut to this length for both job-type detection and
    # matching, so it must hold a long multi-area JD's last requirements too.
    'MAX_JOB_DESC_CHARS': 8000,
    # Detector results below this confidence are flagged for manual review
    # rather than routed to a guessed family.
    'JOB_TYPE_CONFIDENCE_THRESHOLD': 0.4,
}

TALENT_MATCH = {
    'AUTO_ON_ACTIVATE': os.environ.get('TALENT_MATCH_AUTO', 'true').lower() in ('1', 'true', 'yes'),
    'MAX_CANDIDATES': int(os.environ.get('TALENT_MATCH_MAX_CANDIDATES', '15')),
    'MAX_AGE_DAYS': int(os.environ.get('TALENT_MATCH_MAX_AGE_DAYS', '365')),
}

# Per-family final-score weights. Each vector is
# (skill, experience, education, certification, achievement) and MUST sum to 1.0.
# Keys must match apps.core.services.job_families.JOB_FAMILIES.
FAMILY_WEIGHTS = {
    'software_engineering': {'skill': 0.40, 'experience': 0.25, 'education': 0.15, 'certification': 0.10, 'achievement': 0.10},
    'devops_sre':          {'skill': 0.40, 'experience': 0.25, 'education': 0.10, 'certification': 0.15, 'achievement': 0.10},
    'qa_test':             {'skill': 0.40, 'experience': 0.25, 'education': 0.15, 'certification': 0.10, 'achievement': 0.10},
    'data_ai':             {'skill': 0.40, 'experience': 0.25, 'education': 0.15, 'certification': 0.10, 'achievement': 0.10},
    'security':            {'skill': 0.35, 'experience': 0.25, 'education': 0.10, 'certification': 0.20, 'achievement': 0.10},
    'product_management':  {'skill': 0.30, 'experience': 0.25, 'education': 0.15, 'certification': 0.05, 'achievement': 0.25},
    'design_creative':     {'skill': 0.35, 'experience': 0.20, 'education': 0.10, 'certification': 0.05, 'achievement': 0.30},
    'project_management':  {'skill': 0.30, 'experience': 0.30, 'education': 0.10, 'certification': 0.15, 'achievement': 0.15},
    'sales':               {'skill': 0.25, 'experience': 0.25, 'education': 0.05, 'certification': 0.05, 'achievement': 0.40},
    'marketing':           {'skill': 0.30, 'experience': 0.20, 'education': 0.10, 'certification': 0.10, 'achievement': 0.30},
    'customer_success':    {'skill': 0.30, 'experience': 0.25, 'education': 0.10, 'certification': 0.10, 'achievement': 0.25},
    'customer_support':    {'skill': 0.40, 'experience': 0.25, 'education': 0.10, 'certification': 0.10, 'achievement': 0.15},
    'finance_admin':       {'skill': 0.30, 'experience': 0.25, 'education': 0.15, 'certification': 0.20, 'achievement': 0.10},
    'hr_recruitment':      {'skill': 0.35, 'experience': 0.25, 'education': 0.15, 'certification': 0.10, 'achievement': 0.15},
    'legal_compliance':    {'skill': 0.30, 'experience': 0.25, 'education': 0.20, 'certification': 0.15, 'achievement': 0.10},
    'it_internal':         {'skill': 0.40, 'experience': 0.25, 'education': 0.10, 'certification': 0.15, 'achievement': 0.10},
    'operations':          {'skill': 0.35, 'experience': 0.25, 'education': 0.10, 'certification': 0.10, 'achievement': 0.20},
}


# ── Malware scanning (ClamAV) ──────────────────────────────────────────────
# Uploads are streamed to clamd before storage (apps/core/services/malware_scan).
CLAMAV_ENABLED = os.environ.get('CLAMAV_ENABLED', 'False').lower() in ('1', 'true', 'yes')
CLAMAV_HOST = os.environ.get('CLAMAV_HOST', '127.0.0.1')
CLAMAV_PORT = int(os.environ.get('CLAMAV_PORT', '3310'))
# Under gunicorn's 30s request timeout, so a stuck clamd fails open/closed first.
CLAMAV_TIMEOUT = float(os.environ.get('CLAMAV_TIMEOUT', '15'))
CLAMAV_FAIL_CLOSED = os.environ.get('CLAMAV_FAIL_CLOSED', 'False').lower() in ('1', 'true', 'yes')

# ── Cloudflare Turnstile (CAPTCHA) ────────────────────────────────────────
TURNSTILE_SITEKEY = os.environ.get('TURNSTILE_SITEKEY', '1x00000000000000000000AA')
TURNSTILE_SECRET = os.environ.get('TURNSTILE_SECRET', '1x0000000000000000000000000000000AA')

# ── Email ────────────────────────────────────────────────────────────────
# Every candidate, referee and interviewer email. All values come from the
# environment so no credential is committed. dev.py defaults to the console
# backend: locally nothing is delivered unless EMAIL_BACKEND is set to SMTP.
EMAIL_BACKEND = os.environ.get(
    'EMAIL_BACKEND', 'django.core.mail.backends.smtp.EmailBackend'
)
EMAIL_HOST = os.environ.get('EMAIL_HOST', '')
EMAIL_PORT = int(os.environ.get('EMAIL_PORT', '587'))
EMAIL_HOST_USER = os.environ.get('EMAIL_HOST_USER', '')
EMAIL_HOST_PASSWORD = os.environ.get('EMAIL_HOST_PASSWORD', '')
EMAIL_USE_TLS = os.environ.get('EMAIL_USE_TLS', 'True').lower() in ('1', 'true', 'yes')
EMAIL_USE_SSL = os.environ.get('EMAIL_USE_SSL', 'False').lower() in ('1', 'true', 'yes')
EMAIL_TIMEOUT = int(os.environ.get('EMAIL_TIMEOUT', '20'))
# Defaults to the authenticated mailbox: Microsoft 365 (which hosts
# recruitai.app mail) rejects a From address that differs from the account
# that logged in — "554 5.2.252 SendAsDenied" — unless Send As has been granted.
DEFAULT_FROM_EMAIL = os.environ.get('DEFAULT_FROM_EMAIL') or (
    f'RecruitAI <{EMAIL_HOST_USER}>' if EMAIL_HOST_USER
    else 'RecruitAI <careers@localhost>'
)

# Where a candidate's or referee's reply to any of our emails should land: the
# sending mailbox is often a service account nobody reads.
CAREERS_REPLY_TO = os.environ.get('CAREERS_REPLY_TO', 'careers@recruitai.app')

# Link verification runs a headless browser per CV; by default it waits until
# the candidate is shortlisted (apps/core/services/verification_gate.py).
VERIFY_LINKS_AFTER_SHORTLIST = os.environ.get('VERIFY_LINKS_AFTER_SHORTLIST', 'True').lower() in ('1', 'true', 'yes')

# Absolute base URL used to build candidate-facing links in emails. Emails are
# sent outside a request context, so the host cannot be derived from one.
_app_port = os.environ.get('APP_PORT', '8000')
SITE_BASE_URL = os.environ.get('SITE_BASE_URL', f'http://localhost:{_app_port}')
