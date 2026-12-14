from decimal import Decimal
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("finance_kit", "0007_einvoice_fields"),
    ]

    operations = [
        migrations.AddField(
            model_name="financesettings",
            name="sepa_creditor_id",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="financesettings",
            name="sepa_remittance_template",
            field=models.CharField(blank=True, default="Mitgliedsbeitrag {year} ({tariff})", max_length=140),
        ),
        migrations.CreateModel(
            name="MembershipTariff",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("slug", models.SlugField(max_length=80, unique=True)),
                ("name", models.CharField(max_length=120)),
                ("annual_amount", models.DecimalField(decimal_places=2, default=Decimal("0.00"), max_digits=10)),
                ("is_family", models.BooleanField(default=False)),
                ("is_active", models.BooleanField(db_index=True, default=True)),
                ("show_in_application", models.BooleanField(default=True)),
                ("sort_order", models.PositiveIntegerField(default=10)),
                ("description", models.CharField(blank=True, default="", max_length=240)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "ordering": ["sort_order", "name", "id"],
            },
        ),
        migrations.AddField(
            model_name="membershipfee",
            name="notes",
            field=models.CharField(blank=True, default="", max_length=240),
        ),
        migrations.AddField(
            model_name="membershipfee",
            name="payment_method",
            field=models.CharField(
                choices=[
                    ("transfer", "Überweisung"),
                    ("sepa", "SEPA-Lastschrift"),
                    ("cash", "Bar"),
                    ("exempt", "Beitragsfrei"),
                ],
                db_index=True,
                default="transfer",
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="membershipfee",
            name="sepa_batch_ref",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="membershipfee",
            name="sepa_exported_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="membershipfee",
            name="tariff_slug",
            field=models.CharField(blank=True, db_index=True, default="", max_length=80),
        ),
    ]
