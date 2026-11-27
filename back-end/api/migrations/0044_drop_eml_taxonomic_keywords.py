from django.db import migrations


def drop_taxonomic_keywords(apps, schema_editor):
    """EML taxa are now listed by SetEML; keywords from rank columns are no longer used."""
    Dataset = apps.get_model('api', 'Dataset')
    for dataset in Dataset.objects.filter(eml__has_key='taxonomic_keywords').only('id', 'eml'):
        dataset.eml.pop('taxonomic_keywords')
        Dataset.objects.filter(pk=dataset.pk).update(eml=dataset.eml)


class Migration(migrations.Migration):
    dependencies = [
        ('api', '0043_table_reviewed_taxon_ids'),
    ]

    operations = [
        migrations.RunPython(drop_taxonomic_keywords, migrations.RunPython.noop),
    ]
