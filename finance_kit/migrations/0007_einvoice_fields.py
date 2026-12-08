from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("finance_kit", "0006_ledgerentry_import_batch"),
    ]

    operations = [
        migrations.AddField(
            model_name="financesettings",
            name="org_street",
            field=models.CharField(blank=True, default="", max_length=160),
        ),
        migrations.AddField(
            model_name="financesettings",
            name="org_postcode",
            field=models.CharField(blank=True, default="", max_length=16),
        ),
        migrations.AddField(
            model_name="financesettings",
            name="org_city",
            field=models.CharField(blank=True, default="", max_length=80),
        ),
        migrations.AddField(
            model_name="financesettings",
            name="org_country",
            field=models.CharField(blank=True, default="DE", max_length=4),
        ),
        migrations.AddField(
            model_name="financesettings",
            name="org_email",
            field=models.EmailField(blank=True, default="", max_length=254),
        ),
        migrations.AddField(
            model_name="financesettings",
            name="vat_id",
            field=models.CharField(blank=True, default="", max_length=40),
        ),
        migrations.AddField(
            model_name="financesettings",
            name="iban",
            field=models.CharField(blank=True, default="", max_length=40),
        ),
        migrations.AddField(
            model_name="financesettings",
            name="bic",
            field=models.CharField(blank=True, default="", max_length=16),
        ),
        migrations.AddField(
            model_name="businessdocument",
            name="recipient_email",
            field=models.EmailField(blank=True, default="", max_length=254),
        ),
        migrations.AddField(
            model_name="businessdocument",
            name="buyer_reference",
            field=models.CharField(blank=True, default="", max_length=80),
        ),
    ]
