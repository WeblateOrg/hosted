# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("integrations", "0002_usersyncstate"),
    ]

    operations = [
        migrations.CreateModel(
            name="BillingSyncState",
            fields=[
                (
                    "billing_id",
                    models.PositiveIntegerField(primary_key=True, serialize=False),
                ),
                ("customer_id", models.PositiveIntegerField(null=True)),
                ("acknowledged_at", models.DateTimeField(null=True)),
                ("snapshot_at", models.DateTimeField(null=True)),
                ("payload", models.JSONField(default=dict)),
                ("deleted", models.BooleanField(default=False)),
            ],
        ),
    ]
