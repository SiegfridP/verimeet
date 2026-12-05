"""Application-owned DDL for the Allauth ownership table."""
import re

from django.core.exceptions import ValidationError

from .email_normalization import ALLOWED_CHARACTERS, canonical_email


TABLE = 'account_emailaddress'
SQLITE_INDEXES = {
    'verimeet_unique_email_owner': f'CREATE UNIQUE INDEX verimeet_unique_email_owner ON {TABLE} (lower(email))',
    'verimeet_one_email_per_user': f'CREATE UNIQUE INDEX verimeet_one_email_per_user ON {TABLE} (user_id)',
}
ALLOWED = ALLOWED_CHARACTERS.replace("'", "''")
PG_NAME = 'verimeet_canonical_email'
PG_CHECK = (f""" "primary" AND email = lower(email COLLATE "C") AND translate(email, '{ALLOWED}', '') = ''
    AND email LIKE '_%@%_' AND email NOT LIKE '%@%@%' """)
SQLITE_TRIGGERS = {
    f'verimeet_email_{event.lower()}': f"""CREATE TRIGGER verimeet_email_{event.lower()} BEFORE {event} ON {TABLE}
    WHEN NOT NEW."primary" OR NEW.email != lower(NEW.email)
    OR NEW.email GLOB '*[^{ALLOWED}]*' OR instr(NEW.email, char(0)) > 0
    OR NEW.email NOT LIKE '_%@%_' OR NEW.email LIKE '%@%@%' OR length(NEW.email) > 254
    BEGIN SELECT RAISE(ABORT, 'verimeet_canonical_email'); END"""
    for event in ('INSERT', 'UPDATE')
}


def definitions(vendor):
    if vendor == 'sqlite':
        return {**SQLITE_INDEXES, **SQLITE_TRIGGERS}
    if vendor == 'postgresql':
        return {**SQLITE_INDEXES, PG_NAME: f'ALTER TABLE {TABLE} ADD CONSTRAINT {PG_NAME} CHECK ({PG_CHECK})'}
    raise ValueError('Email ownership requires PostgreSQL or SQLite.')


def pg_expression(value):
    """Compare the small SQL grammar used by the ownership catalog definitions."""
    raw = re.findall(r"""'(?:''|[^'])*'|"(?:""|[^"])*"|!~~|~~|::|[\w]+|[^\s]""", value)
    tokens = [token if token.startswith(("'", '"')) else token.lower() for token in raw]
    position = 0
    precedence = {'or': 10, 'and': 20, '=': 30, 'like': 30, 'not like': 30, 'collate': 40, '::': 50}

    def peek(offset=0):
        return tokens[position + offset] if position + offset < len(tokens) else ''

    def consume(expected=None):
        nonlocal position
        token = peek()
        if not token or (expected is not None and token != expected):
            raise ValueError('Unexpected catalog expression')
        position += 1
        return token

    def expression(minimum=0):
        token = consume()
        if token == '(':
            left = expression()
            consume(')')
        elif token == 'not':
            left = ('not', expression(25))
        elif peek() == '(':
            consume('(')
            arguments = [expression()]
            while peek() == ',':
                consume(',')
                arguments.append(expression())
            consume(')')
            left = ('call', token, *arguments)
        else:
            left = ('atom', token)

        while True:
            operator = {'~~': 'like', '!~~': 'not like'}.get(peek(), peek())
            split_not_like = operator == 'not' and peek(1) == 'like'
            if split_not_like:
                operator = 'not like'
            priority = precedence.get(operator, -1)
            if priority < minimum:
                return left
            consume()
            if split_not_like:
                consume('like')
            if operator == '::':
                # The ownership expressions compare varchar columns with text
                # functions and literals. PostgreSQL exposes that coercion.
                consume('text')
                continue
            right = expression(priority + 1)
            if operator in ('and', 'or'):
                left = (operator, *(left[1:] if left[0] == operator else (left,)),
                        *(right[1:] if right[0] == operator else (right,)))
            else:
                left = (operator, left, right)

    try:
        result = expression()
        if position == len(tokens):
            return result
    except ValueError:
        pass
    # An unexpected definition must never normalize to a supported one.
    return ('unsupported', value)


def schema_problems(connection):
    expected = definitions(connection.vendor)
    with connection.cursor() as cursor:
        if connection.vendor == 'sqlite':
            cursor.execute('SELECT name, sql FROM sqlite_master WHERE tbl_name = %s', [TABLE])
            found = dict(cursor.fetchall())
            return {
                name: 'missing' if name not in found else 'incorrect definition'
                for name, sql in expected.items()
                if ' '.join((found.get(name) or '').split()) != ' '.join(sql.split())
            }
        cursor.execute("""
            SELECT c.relname, pg_get_indexdef(i.indexrelid, 1, true),
                   i.indisunique AND i.indisvalid AND i.indisready
                   AND i.indpred IS NULL AND i.indnatts = 1 AND am.amname = 'btree',
                   (i.indclass[0] IN (SELECT oid FROM pg_opclass WHERE opcdefault)
                    AND i.indoption[0] = 0
                    AND i.indcollation[0] = CASE WHEN c.relname = 'verimeet_unique_email_owner'
                        THEN (SELECT attcollation FROM pg_attribute
                              WHERE attrelid = i.indrelid AND attname = 'email') ELSE 0::oid END)
            FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
            JOIN pg_am am ON am.oid = c.relam
            WHERE i.indrelid = to_regclass(%s)
        """, [TABLE])
        indexes = {name: (expr, valid and standard) for name, expr, valid, standard in cursor.fetchall()}
        cursor.execute("""
            SELECT conname, pg_get_expr(conbin, conrelid), convalidated
            FROM pg_constraint WHERE conrelid = to_regclass(%s) AND contype = 'c'
        """, [TABLE])
        checks = {name: (expr, valid) for name, expr, valid in cursor.fetchall()}
    return {
        name: 'missing' if name not in actual else 'incorrect definition'
        for name, expr, actual in (
            ('verimeet_unique_email_owner', 'lower(email)', indexes),
            ('verimeet_one_email_per_user', 'user_id', indexes),
            (PG_NAME, PG_CHECK, checks),
        )
        if name not in actual or not actual[name][1] or pg_expression(actual[name][0]) != pg_expression(expr)
    }


def validate_ownership_rows(apps, alias):
    Address = apps.get_model('account', 'EmailAddress')
    User = apps.get_model('accounts', 'User')
    seen = set()
    owners = set()
    for row in Address.objects.using(alias).select_related('user').iterator():
        try:
            key = canonical_email(row.email)
        except ValidationError:
            key = None
        if (key is None or key != row.email or key in seen or row.user_id in owners
                or not row.primary or row.user.email != row.email):
            raise ValueError('Email ownership preflight failed. Run remediate_email_ownership --dry-run.')
        seen.add(key)
        owners.add(row.user_id)
    if User.objects.using(alias).exclude(email='').exclude(pk__in=owners).exists():
        raise ValueError('Email mirror preflight failed. Run remediate_email_ownership --dry-run.')
