from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('crm', '0207_finance_document_country_scope')]
    operations = [
        migrations.AddField(model_name='productionorder', name='reference_setup', field=models.JSONField(blank=True, default=dict)),
        migrations.AddField(model_name='productionorderattachment', name='reference_metadata', field=models.JSONField(blank=True, default=dict)),
        migrations.AddField(model_name='productionorderattachment', name='reference_key', field=models.CharField(blank=True, max_length=64, null=True, unique=True)),
    ]
