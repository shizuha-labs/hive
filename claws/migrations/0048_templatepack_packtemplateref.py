from django.db import migrations, models
import django.core.validators
import django.db.models.deletion
import uuid

import claws.models


class Migration(migrations.Migration):

    dependencies = [
        ("claws", "0047_claw_org_id"),
    ]

    operations = [
        migrations.CreateModel(
            name="TemplatePack",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("slug", models.SlugField(max_length=80, validators=[django.core.validators.RegexValidator(message="slug must be kebab-case lowercase alphanumeric/hyphen.", regex="^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")])),
                ("version", models.CharField(max_length=32)),
                ("summary", models.CharField(blank=True, default="", max_length=280)),
                ("publisher", models.CharField(max_length=255)),
                ("status", models.CharField(choices=[("draft", "Draft"), ("reviewed", "Reviewed"), ("published", "Published"), ("deprecated", "Deprecated")], db_index=True, default="draft", max_length=16)),
                ("spine_compat", models.JSONField(blank=True, default=claws.models._json_dict_default)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={"ordering": ["slug", "-version"]},
        ),
        migrations.CreateModel(
            name="PackTemplateRef",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("position", models.PositiveIntegerField(default=0)),
                ("pack", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="template_refs", to="claws.templatepack")),
                ("template", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="pack_refs", to="claws.marketplacetemplate")),
            ],
            options={"ordering": ["position"]},
        ),
        migrations.AddConstraint(
            model_name="templatepack",
            constraint=models.UniqueConstraint(fields=("slug", "version"), name="uniq_template_pack_slug_version"),
        ),
        migrations.AddConstraint(
            model_name="packtemplateref",
            constraint=models.UniqueConstraint(fields=("pack", "template"), name="uniq_pack_template_ref"),
        ),
    ]
