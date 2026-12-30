"""Category -> handling department mapping for the "New ticket" notification (docs/NEW_TICKET_NOTIFICATION_RECIPIENTS.md).

Creates ONE new table. `Category.handling_departments` is a many-to-many field through that table: it has no column, so
it is added to Django's model state only (SeparateDatabaseAndState) - otherwise SQLite would rebuild the category table
for nothing. No existing table or row changes. Reversible: migrating back to 0009 drops the new table.
"""
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0009_role_audience_data"),
        ("tickets", "0009_status_priority_checks"),
    ]

    operations = [
        migrations.CreateModel(
            name="CategoryHandlingDepartment",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("category", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="handling_links",
                                               to="tickets.category")),
                ("department", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                                                 related_name="handled_category_links", to="accounts.department")),
            ],
            options={
                "constraints": [models.UniqueConstraint(fields=("category", "department"),
                                                        name="uniq_category_handling_department")],
            },
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddField(
                    model_name="category",
                    name="handling_departments",
                    field=models.ManyToManyField(blank=True, related_name="handled_categories",
                                                 through="tickets.CategoryHandlingDepartment", to="accounts.department"),
                ),
            ],
            database_operations=[],
        ),
    ]
