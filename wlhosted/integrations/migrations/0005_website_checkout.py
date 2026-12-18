# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("integrations", "0004_billingentitlementstate"),
    ]

    operations = [
        migrations.CreateModel(
            name="CheckoutAudit",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("billing_id", models.PositiveIntegerField(db_index=True)),
                ("service_id", models.PositiveIntegerField()),
                ("customer_id", models.PositiveIntegerField()),
                ("workspace_id", models.UUIDField()),
                ("action", models.CharField(max_length=32)),
                ("reason", models.TextField()),
                ("created", models.DateTimeField(auto_now_add=True)),
            ],
        ),
        migrations.CreateModel(
            name="CheckoutReservation",
            fields=[
                (
                    "billing_id",
                    models.PositiveIntegerField(primary_key=True, serialize=False),
                ),
                ("service_id", models.PositiveIntegerField(unique=True)),
                ("customer_id", models.PositiveIntegerField()),
                ("workspace_id", models.UUIDField()),
                ("created", models.DateTimeField(auto_now_add=True)),
                ("reason", models.TextField()),
                ("first_purchase", models.BooleanField()),
                ("release_id", models.UUIDField(null=True)),
                ("release_snapshot_at", models.DateTimeField(null=True)),
            ],
        ),
        migrations.CreateModel(
            name="HostedSettlement",
            fields=[
                ("payment_id", models.UUIDField(primary_key=True, serialize=False)),
                ("billing_id", models.PositiveIntegerField()),
                ("customer_id", models.PositiveIntegerField()),
                ("created", models.DateTimeField(auto_now_add=True)),
            ],
        ),
        migrations.AddField(
            model_name="billingsyncstate",
            name="association_conflict",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="billingsyncstate",
            name="service_id",
            field=models.PositiveBigIntegerField(db_index=True, null=True),
        ),
    ]
