from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("leeway", "0013_iconfiles"),
    ]

    operations = [
        migrations.DeleteModel(
            name="IconFiles",
        ),
    ]
