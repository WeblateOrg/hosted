# Copyright © Michal Čihař <michal@weblate.org>
# SPDX-License-Identifier: GPL-3.0-or-later

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("payments", "0041_customer_invoice_email_format"),
    ]

    operations = [
        migrations.AlterField(
            model_name="payment",
            name="state",
            field=models.IntegerField(
                choices=[
                    (1, "New payment"),
                    (2, "Awaiting payment"),
                    (3, "Payment rejected"),
                    (4, "Payment accepted"),
                    (5, "Payment processed"),
                    (6, "Cancelled"),
                ],
                db_index=True,
                default=1,
            ),
        ),
    ]
