from django.db import migrations

from accounts.email_schema import definitions, schema_problems, validate_ownership_rows


def add_constraints(apps, editor):
    try:
        validate_ownership_rows(apps, editor.connection.alias)
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    for sql in definitions(editor.connection.vendor).values():
        editor.execute(sql, params=None)
    if problems := schema_problems(editor.connection):
        raise RuntimeError(f'Ownership schema verification failed: {problems}')


def remove_constraints(apps, editor):
    if editor.connection.vendor == 'postgresql':
        editor.execute('ALTER TABLE account_emailaddress DROP CONSTRAINT verimeet_canonical_email')
    else:
        for event in ('insert', 'update'):
            editor.execute(f'DROP TRIGGER verimeet_email_{event}')
    editor.execute('DROP INDEX verimeet_one_email_per_user')
    editor.execute('DROP INDEX verimeet_unique_email_owner')


class Migration(migrations.Migration):
    dependencies = [('accounts', '0011_email_ownership_state'), ('account', '0009_emailaddress_unique_primary_email')]
    operations = [migrations.RunPython(add_constraints, remove_constraints)]
