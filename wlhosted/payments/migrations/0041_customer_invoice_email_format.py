# Copyright © Michal Čihař <michal@weblate.org>
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db import migrations, models

if TYPE_CHECKING:
    from django.db.backends.base.schema import BaseDatabaseSchemaEditor
    from django.db.migrations.state import StateApps


def ensure_invoice_email_format(
    apps: StateApps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    customer = apps.get_model("payments", "Customer")
    field = customer._meta.get_field("invoice_email_format")
    with schema_editor.connection.cursor() as cursor:
        columns = schema_editor.connection.introspection.get_table_description(
            cursor, customer._meta.db_table
        )
    if not any(column.name == field.column for column in columns):
        schema_editor.add_field(customer, field)


class Migration(migrations.Migration):
    dependencies = [("payments", "0040_payment_decimal_amount")]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddField(
                    model_name="customer",
                    name="invoice_email_format",
                    field=models.CharField(
                        choices=[
                            ("both", "PDF + XML"),
                            ("pdf", "PDF only"),
                            ("xml", "XML only"),
                        ],
                        db_default="both",
                        default="both",
                        max_length=4,
                    ),
                ),
            ],
        ),
        # Website owns the shared schema. Create the column for standalone
        # Hosted databases and leave it intact when rolling Hosted back.
        migrations.RunPython(ensure_invoice_email_format, migrations.RunPython.noop),
    ]
