from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("finance_kit", "0005_financesettings_show_npo_spheres_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="ledgerentry",
            name="import_batch",
            field=models.CharField(blank=True, db_index=True, default="", max_length=80),
        ),
    ]
