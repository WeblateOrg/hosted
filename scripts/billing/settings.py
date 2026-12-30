# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Settings for disposable, migrated integration databases."""

import os
from pathlib import Path

# ruff: noqa: F403, F405 - extend the selected Django test settings
if os.environ["SIDE"] == "website":
    from weblate_web.settings_test import *
else:
    from wlhosted.settings_test import *

root = Path(os.environ["CI_BASE_DIR"])
db = {
    "ENGINE": "django.db.backends.postgresql",
    "HOST": os.environ["PGHOST"],
    "PORT": os.environ.get("PGPORT", "5432"),
    "USER": os.environ["PGUSER"],
    "PASSWORD": os.environ.get("PGPASSWORD", ""),
}
prefix = os.environ["PAIR"]
DATABASES = {"default": dict(db, NAME=prefix + os.environ["SIDE"])}
if os.environ["SIDE"] == "hosted":
    DATABASES["memory_db"] = DATABASES["default"]
    DATABASES["payments_db"] = dict(db, NAME=prefix + "website")
    SITE_DOMAIN = "hosted.weblate.org"
    ENABLE_HTTPS = True
    OFFER_HOSTING = True
    BILLING_POLICY = "wlhosted.integrations.authority"
    BILLING_INACTIVE_RECURRING_DAYS = 180
    PAYMENT_WEBSITE_URL = "http://127.0.0.1:1"
    PAYMENT_REDIRECT_URL = PAYMENT_WEBSITE_URL + "/{language}/payment/{uuid}/"
else:
    MIDDLEWARE = [*MIDDLEWARE, "website.interrupted_release"]
    HOSTED_ENTITLEMENTS_API = "http://127.0.0.1:1/hosted/api/entitlements/"
    HOSTED_USER_SYNC_API = HOSTED_USER_CREATE_API = "http://127.0.0.1:1"
    THEPAY_SERVER = "provider.invalid"
    THEPAY_PROJECT_ID = THEPAY_MERCHANT_ID = "123"
    THEPAY_PASSWORD = os.environ["TEST_SECRET"]
    PAYMENT_FAKTURACE = str(root / "invoices")

TIME_ZONE = "Europe/Prague"
DEBUG = False
ALLOWED_HOSTS = ["127.0.0.1", "testserver", "hosted.weblate.org"]
PAYMENT_SECRET = os.environ["TEST_SECRET"]
EMAIL_BACKEND = "django.core.mail.backends.filebased.EmailBackend"
EMAIL_FILE_PATH = str(root / "mail")
MEDIA_ROOT = str(root / "media")
STATIC_ROOT = str(root / "static")
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
FIO_TOKEN = ""
COMPRESS_ENABLED = False
COMPRESS_OFFLINE = False
