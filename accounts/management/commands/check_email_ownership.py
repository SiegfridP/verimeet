from django.apps import apps
from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, connections, transaction

from accounts.email_schema import TABLE, definitions, schema_problems, validate_ownership_rows


class Command(BaseCommand):
    help = 'Verify ownership DDL and data. Restore missing DDL only during an approved writer freeze.'

    def add_arguments(self, parser):
        parser.add_argument('--database', default=DEFAULT_DB_ALIAS)
        parser.add_argument('--restore-missing', action='store_true')
        parser.add_argument('--confirm-writers-paused', action='store_true')

    def handle(self, *args, **options):
        connection = connections[options['database']]
        try:
            if options['restore_missing']:
                if not options['confirm_writers_paused']:
                    raise CommandError('Explicit writer-freeze confirmation is required.')
                from django.db.migrations.recorder import MigrationRecorder
                if ('accounts', '0012_email_ownership_constraints') not in MigrationRecorder(connection).applied_migrations():
                    raise CommandError('Apply accounts.0012 after approved cleanup before restoring missing DDL.')
                with transaction.atomic(using=connection.alias):
                    with connection.cursor() as cursor:
                        if connection.vendor == 'postgresql':
                            cursor.execute(f'LOCK TABLE {TABLE} IN ACCESS EXCLUSIVE MODE')
                        problems = schema_problems(connection)
                        if any(problem != 'missing' for problem in problems.values()):
                            raise CommandError(f'Incorrect ownership definitions require operator review: {problems}')
                        validate_ownership_rows(apps, connection.alias)
                        expected = definitions(connection.vendor)
                        for name in problems:
                            cursor.execute(expected[name])
                        self.verify(connection)
            else:
                self.verify(connection)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write('Ownership schema and canonical ownership rows verified.')

    @staticmethod
    def verify(connection):
        if problems := schema_problems(connection):
            raise CommandError(f'Ownership schema failed: {problems}. Run check_email_ownership --help.')
        validate_ownership_rows(apps, connection.alias)
