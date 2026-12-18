#
# Copyright © Michal Čihař <michal@weblate.org>
#
# This file is part of Weblate <https://weblate.org/>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
from __future__ import annotations

import uuid
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Literal, cast

from appconf import AppConf
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models, transaction
from django.utils.translation import get_language, gettext_lazy, pgettext_lazy
from django_countries.fields import CountryField
from vies.models import VATINField
from weblate.utils.requests import fetch_url
from weblate.utils.validators import validate_email

from wlhosted.data import SUPPORTED_LANGUAGES
from wlhosted.payments.validators import validate_vatin

if TYPE_CHECKING:
    from datetime import datetime

    from django_countries.fields import Country


EU_VAT_RATES = {
    "BE": 21,
    "BG": 20,
    "CZ": 21,
    "DK": 25,
    "DE": 19,
    "EE": 20,
    "IE": 23,
    "GR": 24,
    "ES": 21,
    "FR": 20,
    "HR": 25,
    "IT": 22,
    "CY": 19,
    "LV": 21,
    "LT": 21,
    "LU": 17,
    "HU": 27,
    "MT": 18,
    "NL": 21,
    "AT": 20,
    "PL": 23,
    "PT": 23,
    "RO": 19,
    "SI": 22,
    "SK": 20,
    "FI": 24,
    "SE": 25,
}

VAT_RATE = 21
PAYMENT_QUANTUM = Decimal("0.01")


class InvoiceEmailFormat(models.TextChoices):
    BOTH = "both", gettext_lazy("PDF + XML")
    PDF = "pdf", gettext_lazy("PDF only")
    XML = "xml", gettext_lazy("XML only")


class Customer(models.Model):
    vat = VATINField(
        validators=[validate_vatin],
        blank=True,
        null=True,
        default="",
        verbose_name=gettext_lazy("European VAT ID"),
        help_text=gettext_lazy(
            "Please fill in European Union VAT ID, leave blank if not applicable."
        ),
    )
    vat_validated = models.DateTimeField(blank=True, null=True, db_index=True)
    vat_validation_state = models.PositiveSmallIntegerField(
        db_index=True,
        default=0,
    )
    vat_validation_error = models.JSONField(
        default=dict, blank=True, encoder=DjangoJSONEncoder
    )
    tax = models.CharField(
        max_length=200,
        blank=True,
        verbose_name=gettext_lazy("Tax registration"),
        help_text=gettext_lazy(
            "Please fill in your tax registration if it should appear on the invoice."
        ),
    )
    name = models.CharField(
        max_length=200,
        default="",
        verbose_name=gettext_lazy("Company or individual name"),
    )
    address = models.CharField(
        max_length=200,
        default="",
        verbose_name=gettext_lazy("Address"),
    )
    address_2 = models.CharField(
        max_length=200,
        default="",
        verbose_name=gettext_lazy("Additional address information"),
        blank=True,
    )
    city = models.CharField(
        max_length=200,
        default="",
        verbose_name=gettext_lazy("Postcode and city"),
    )
    postcode = models.CharField(
        max_length=20,
        default="",
        verbose_name=gettext_lazy("Postcode"),
    )
    country = CountryField(
        default="",
        verbose_name=gettext_lazy("Country"),
    )
    email = models.EmailField(
        blank=True,
        max_length=190,
        validators=[validate_email],
    )
    contact_point = models.CharField(
        max_length=200,
        blank=True,
    )
    accounting_reference = models.CharField(
        max_length=200,
        blank=True,
    )
    invoice_email_format = models.CharField(
        max_length=4,
        choices=InvoiceEmailFormat,
        default=InvoiceEmailFormat.BOTH,
        db_default="both",
    )
    upcoming_payment_notification_days = models.PositiveIntegerField(
        default=0,
    )
    origin = models.URLField(max_length=300)
    user_id = models.IntegerField()
    end_client = models.CharField(
        max_length=200,
        default="",
        blank=True,
        verbose_name="End client name",
    )
    note = models.TextField(blank=True, verbose_name="Note")
    created = models.DateTimeField(auto_now_add=True)

    zammad_id = models.IntegerField(default=0)

    class Meta:
        verbose_name = "Customer"
        verbose_name_plural = "Customers"

    def __str__(self) -> str:
        if self.name:
            return f"{self.name} ({self.email})"
        return self.email

    @property
    def country_code(self):
        country = cast("Country", self.country)
        if country and country.code:
            return country.code.upper()
        return None

    @property
    def vat_country_code(self):
        if self.vat:
            if hasattr(self.vat, "country_code"):
                return self.vat.country_code.upper()
            return self.vat[:2].upper()
        return None

    def clean(self) -> None:
        if self.vat and self.vat_country_code != self.country_code:
            raise ValidationError(
                {"country": gettext_lazy("The country has to match your VAT code")}
            )

    @property
    def is_eu_enduser(self):
        return self.country_code in EU_VAT_RATES and not self.vat

    @property
    def needs_vat(self):
        return self.vat_country_code == "CZ" or self.is_eu_enduser

    @property
    def vat_rate(self):
        if self.needs_vat:
            return VAT_RATE
        return 0


RECURRENCE_CHOICES = [
    ("y", gettext_lazy("Annual")),
    ("b", gettext_lazy("Biannual")),
    ("q", gettext_lazy("Quarterly")),
    ("m", gettext_lazy("Monthly")),
    ("", gettext_lazy("One-time")),
]


class Payment(models.Model):
    NEW = 1
    PENDING = 2
    REJECTED = 3
    ACCEPTED = 4
    PROCESSED = 5
    CANCELLED = 6

    CURRENCY_EUR = 0
    CURRENCY_BTC = 1
    CURRENCY_USD = 2
    CURRENCY_CZK = 3
    CURRENCY_GBP = 4

    uuid = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    amount = models.DecimalField(decimal_places=2, max_digits=12)
    requested_amount = models.DecimalField(
        blank=True, decimal_places=2, max_digits=12, null=True
    )
    currency = models.IntegerField(
        choices=(
            (CURRENCY_EUR, "EUR"),
            (CURRENCY_BTC, "BTC"),
            (CURRENCY_USD, "USD"),
            (CURRENCY_CZK, "CZK"),
            (CURRENCY_GBP, "GBP"),
        ),
        default=CURRENCY_EUR,
    )
    description = models.TextField()
    recurring = models.CharField(
        choices=RECURRENCE_CHOICES, default="", blank=True, max_length=10
    )
    created = models.DateTimeField(auto_now_add=True)
    state = models.IntegerField(
        choices=[
            (NEW, pgettext_lazy("Payment state", "New payment")),
            (PENDING, pgettext_lazy("Payment state", "Awaiting payment")),
            (REJECTED, pgettext_lazy("Payment state", "Payment rejected")),
            (ACCEPTED, pgettext_lazy("Payment state", "Payment accepted")),
            (PROCESSED, pgettext_lazy("Payment state", "Payment processed")),
            (CANCELLED, pgettext_lazy("Payment state", "Cancelled")),
        ],
        db_index=True,
        default=NEW,
    )
    backend = models.CharField(max_length=100, default="", blank=True)
    # Payment details from the gateway
    details = models.JSONField(default=dict, blank=True, encoder=DjangoJSONEncoder)
    # Payment extra information from the origin
    extra = models.JSONField(default=dict, blank=True, encoder=DjangoJSONEncoder)
    customer = models.ForeignKey(Customer, on_delete=models.deletion.PROTECT)
    repeat = models.ForeignKey(
        "Payment", on_delete=models.deletion.PROTECT, null=True, blank=True
    )
    invoice = models.CharField(max_length=20, blank=True, default="")
    amount_fixed = models.BooleanField(blank=True, default=False)
    start = models.DateField(blank=True, null=True)
    end = models.DateField(blank=True, null=True)
    card_info = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created"]
        verbose_name = "Payment"
        verbose_name_plural = "Payments"

    def __str__(self) -> str:
        return f"payment:{self.pk}"

    @property
    def vat_amount(self) -> Decimal:
        amount = Decimal(self.amount)
        if self.customer.needs_vat and not self.amount_fixed:
            return (
                amount * Decimal(100 + self.customer.vat_rate) / Decimal(100)
            ).quantize(PAYMENT_QUANTUM, rounding=ROUND_HALF_UP)
        return amount

    def get_payment_url(self):
        language = get_language()
        if language not in SUPPORTED_LANGUAGES:
            language = "en"
        return settings.PAYMENT_REDIRECT_URL.format(language=language, uuid=self.uuid)

    @transaction.atomic
    def repeat_payment(
        self,
        skip_previous: bool = False,
        amount: Decimal | int | None = None,
        description: str | None = None,
        *,
        amount_fixed: bool | None = None,
        **kwargs,
    ):
        from wlhosted.integrations.authority import local_target  # noqa: PLC0415
        from wlhosted.integrations.ownership import Owner, ownership  # noqa: PLC0415

        if (
            ownership(self) != Owner.HOSTED
            or not local_target({**self.extra, **kwargs})
            or {"hosted_billing", "hosted_checkout"}.intersection(kwargs)
        ):
            return False
        # Check if backend is still valid
        from wlhosted.payments.backends import get_backend  # noqa: PLC0415

        try:
            get_backend(self.backend)
        except KeyError:
            return False

        if description is None:
            description = self.description

        with transaction.atomic(using="payments_db"):
            current = Payment.objects.select_for_update().get(pk=self.pk)
            if current.extra != self.extra or current.customer_id != self.customer_id:
                return False
            # Check for failed payments
            previous = Payment.objects.filter(repeat=self)
            if not skip_previous and previous.exists():
                failures = previous.filter(state=Payment.REJECTED)
                try:
                    last_good = previous.filter(state=Payment.PROCESSED).order_by(
                        "-created"
                    )[0]
                    failures = failures.filter(created__gt=last_good.created)
                except IndexError:
                    pass
                if failures.count() >= 3:
                    return False

            # Create new payment object
            extra = {}
            extra.update(self.extra)
            extra.update(kwargs)
            return Payment.objects.create(
                amount=self.amount if amount is None else amount,
                backend=self.backend,
                description=description,
                recurring="",
                customer=self.customer,
                amount_fixed=self.amount_fixed
                if amount_fixed is None
                else amount_fixed,
                repeat=self,
                extra=extra,
            )

    def trigger_remotely(self) -> None:
        from wlhosted.integrations.authority import local_target  # noqa: PLC0415
        from wlhosted.integrations.ownership import Owner, ownership  # noqa: PLC0415

        # A committed NEW payment blocks reservation throughout remote initiation.
        with transaction.atomic(), transaction.atomic(using="payments_db"):
            if ownership(self) != Owner.HOSTED or not local_target(self.extra):
                return
            fresh = Payment.objects.select_for_update().get(pk=self.pk)
            if (
                fresh.extra != self.extra
                or fresh.state != Payment.NEW
                or fresh.customer_id != self.customer_id
            ):
                return
        response = fetch_url(
            "POST",
            self.get_payment_url(),
            follow_redirects=False,
            raise_for_status=False,
            data={"method": self.backend, "secret": settings.PAYMENT_SECRET},
            timeout=60,
        )
        # Successful processing redirects to the interactive billing page.
        if response.is_error:
            response.raise_for_status()


class PaymentConf(AppConf):
    DEBUG = False
    SECRET = ""
    FAKTURACE = None
    THEPAY_MERCHANTID = None
    THEPAY_ACCOUNTID = None
    THEPAY_PASSWORD = None
    THEPAY_DATAAPI = None
    FIO_TOKEN = None

    class Meta:
        prefix = "PAYMENT"


def get_period_delta(period: Literal["y", "b", "q", "m"]) -> relativedelta:
    if period == "y":
        return relativedelta(years=1) - relativedelta(days=1)
    if period == "b":
        return relativedelta(months=6) - relativedelta(days=1)
    if period == "q":
        return relativedelta(months=3) - relativedelta(days=1)
    if period == "m":
        return relativedelta(months=1) - relativedelta(days=1)
    raise ValueError(f"Invalid payment period {period!r}!")


def date_format(value: datetime) -> str:
    return value.strftime("%-d %b %Y")
