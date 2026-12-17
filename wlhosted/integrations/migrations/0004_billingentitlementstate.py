# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("integrations", "0003_billingsyncstate"),
    ]

    operations = [
        migrations.CreateModel(
            name="BillingEntitlementState",
            fields=[
                (
                    "billing_id",
                    models.PositiveIntegerField(primary_key=True, serialize=False),
                ),
                ("service_id", models.PositiveBigIntegerField()),
                ("subscription_id", models.PositiveBigIntegerField()),
                ("revision", models.PositiveBigIntegerField()),
                ("payload", models.JSONField()),
                ("applied_at", models.DateTimeField()),
            ],
        ),
    ]
