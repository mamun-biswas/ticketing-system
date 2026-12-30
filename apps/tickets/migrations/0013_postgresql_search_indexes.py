"""Audit LT-08 (26 Dec 2026): search indexes for ticket number, title and description. PostgreSQL only; on SQLite this
migration does nothing.

"Contains" search cannot use a normal index, so PostgreSQL read every ticket (0.3-0.6 s at 100,000 tickets). A trigram
index (extension `pg_trgm`, part of PostgreSQL) can answer it. The expressions are exactly those Django writes for
`icontains` - `UPPER(column::text) LIKE ...` - otherwise PostgreSQL would not use the indexes.

They are created here with SQL and are not in `Ticket.Meta.indexes`, because SQLite cannot create them (documented
exception to "ORM only"). Building them took 8 s and 64 MB at 100,000 tickets; reversible (the extension stays)."""
from django.db import DatabaseError, migrations, transaction

INDEXES = {"ticket_number_search_idx": "number", "ticket_title_search_idx": "title",
           "ticket_description_search_idx": "description"}
HELP = ("The PostgreSQL extension pg_trgm is needed for fast ticket search and could not be enabled ({reason}). Nothing was "
        "changed. Install PostgreSQL's 'contrib' package if it is missing, run  CREATE EXTENSION pg_trgm;  in the "
        "application's database as the postgres superuser, then run  manage.py migrate  again (docs/POSTGRESQL.md).")


def create(apps, schema_editor):
    connection = schema_editor.connection
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'")
        if cursor.fetchone() is None:
            try:
                with transaction.atomic(using=connection.alias):
                    cursor.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
            except DatabaseError as exc:
                raise RuntimeError(HELP.format(reason=str(exc).strip().splitlines()[0])) from exc
    for name, column in INDEXES.items():
        schema_editor.execute(f'CREATE INDEX "{name}" ON "tickets_ticket" USING gin (UPPER("{column}"::text) gin_trgm_ops)')


def remove(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        for name in INDEXES:
            schema_editor.execute(f'DROP INDEX IF EXISTS "{name}"')


class Migration(migrations.Migration):
    dependencies = [("tickets", "0012_ticket_priority_rank")]
    operations = [migrations.RunPython(create, remove)]
