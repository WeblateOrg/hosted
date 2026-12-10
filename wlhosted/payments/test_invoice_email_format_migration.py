# Copyright © Michal Čihař <michal@weblate.org>
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from django.db import connections
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from wlhosted.payments.models import Customer


class InvoiceEmailFormatMigrationTest(TransactionTestCase):
    databases = {"default", "payments_db"}

    def test_existing_shared_column_and_legacy_inserts(self) -> None:
        connection = connections["payments_db"]
        previous = ("payments", "0040_payment_decimal_amount")
        target = ("payments", "0041_customer_invoice_email_format")
        executor = MigrationExecutor(connection)
        self.addCleanup(lambda: MigrationExecutor(connection).migrate([target]))
        customer = Customer.objects.create(user_id=1, invoice_email_format="xml")

        executor.migrate([previous])
        old_customer = executor.loader.project_state([previous]).apps.get_model(
            "payments", "Customer"
        )
        inserted = old_customer.objects.using("payments_db").create(user_id=2)

        MigrationExecutor(connection).migrate([target])
        customer.refresh_from_db()
        self.assertEqual(customer.invoice_email_format, "xml")
        self.assertEqual(
            Customer.objects.get(pk=inserted.pk).invoice_email_format, "both"
        )
