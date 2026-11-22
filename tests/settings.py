"""
Django settings for the django-concurrent-test test suite.

The suite exercises the runner, database cloning and middleware directly, so
it needs a configured Django environment even though most tests mock the
database layer.  Without this module every test that touches ``settings`` or
``connection`` fails with ImproperlyConfigured.

Point pytest at it with DJANGO_SETTINGS_MODULE=tests.settings (wired up in
pyproject.toml).
"""

import os
import tempfile

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

SECRET_KEY = "django-concurrent-test-suite-only-not-a-real-key"

DEBUG = False

ALLOWED_HOSTS = ["*"]

# SQLite keeps the suite self-contained: no server to start in CI, and the
# cloner's SQLite path is the one backend that can be exercised for real here.
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.path.join(tempfile.gettempdir(), "dct_suite.sqlite3"),
        "TEST": {
            "NAME": os.path.join(tempfile.gettempdir(), "dct_suite_test.sqlite3"),
        },
    }
}

INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.auth",
]

MIDDLEWARE = [
    "django_concurrent_test.middleware.ConcurrentSafetyMiddleware",
]

ROOT_URLCONF = "tests.urls"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

USE_TZ = True

# The package refuses to run concurrently unless this is set; the suite tests
# both the enabled and disabled paths and overrides it per test as needed.
CONCURRENT_TEST = {
    "ENABLED": False,
}

LOGGING_CONFIG = None
