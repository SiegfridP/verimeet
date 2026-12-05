from django.db.models import BooleanField, Func


class ValidFrozenRoster(Func):
    """SQL equivalent of validate_frozen_roster for filtering document lists."""

    output_field = BooleanField()
    arity = 2

    def _compile(self, compiler, connection, *, postgres):
        entries, meeting = [compiler.compile(expr) for expr in self.source_expressions]
        from .models import Attendance

        table = connection.ops.quote_name(Attendance._meta.db_table)
        if postgres:
            array_check = "jsonb_typeof(entries) = 'array'"
            array_size = "jsonb_array_length(safe_entries)"
            rows = "jsonb_array_elements(safe_entries) WITH ORDINALITY AS item(value, position)"
            obj = "CASE WHEN jsonb_typeof(value) = 'object' THEN value ELSE '{}'::jsonb END"
            field_count = "(SELECT count(*) FROM jsonb_object_keys(obj))"
            uid, name, role = ("obj->>'user_id'", "obj->>'name'", "obj->>'role'")
            assigned = "(obj->'assigned' = 'true'::jsonb)"
            valid = """
                jsonb_typeof(obj->'user_id') = 'number' AND uid ~ '^[1-9][0-9]*$'
                AND jsonb_typeof(obj->'name') = 'string'
                AND obj->'member' = 'true'::jsonb
                AND jsonb_typeof(obj->'assigned') = 'boolean'
            """
            empty = "'[]'::jsonb"
        else:
            array_check = "json_type(entries) = 'array'"
            array_size = "json_array_length(safe_entries)"
            rows = "json_each(safe_entries) AS item"
            # Reuse json_each's type column so scalar strings never become JSON input.
            obj = "CASE WHEN type = 'object' THEN value ELSE '{}' END"
            field_count = "(SELECT count(*) FROM json_each(obj))"
            uid, name, role = ("obj->'$.user_id'", "obj->>'$.name'", "obj->>'$.role'")
            assigned = "(json_type(obj, '$.assigned') = 'true')"
            valid = """
                json_type(obj, '$.user_id') = 'integer' AND uid <> '0' AND substr(uid, 1, 1) <> '-'
                AND json_type(obj, '$.name') = 'text'
                AND json_type(obj, '$.member') = 'true'
                AND json_type(obj, '$.assigned') IN ('true', 'false')
            """
            empty = "'[]'"
        # Compare decimal identifiers by length and then lexically. This also
        # handles JSON integers that exceed the database's native integer range.
        sql = f"""(
            WITH input AS (SELECT {entries[0]} AS entries, {meeting[0]} AS meeting_id),
            safe AS (
                SELECT meeting_id, CASE WHEN {array_check} THEN entries ELSE {empty} END AS safe_entries
                FROM input
            ),
            objects AS (SELECT {"position" if postgres else "item.key"} AS position,
                               {obj} AS obj FROM safe CROSS JOIN {rows}),
            fields AS (
                SELECT position, obj, {uid} AS uid,
                       {name} AS name, {role} AS role, {assigned} AS assigned
                FROM objects
            ),
            ordered AS (SELECT *, lag(uid) OVER (ORDER BY position) AS previous_uid FROM fields),
            attendance AS (
                SELECT a.user_id, a.status FROM {table} a JOIN safe ON a.meeting_id = safe.meeting_id
            )
            SELECT {array_size} BETWEEN 1 AND 10000
                AND EXISTS (SELECT 1 FROM attendance)
                AND NOT EXISTS (
                    SELECT 1 FROM ordered WHERE NOT COALESCE(
                        {field_count} = 5 AND {valid}
                        AND role IN ('AP', 'O') AND length(name) BETWEEN 1 AND 300
                        AND (position = {1 if postgres else 0} OR length(uid) > length(previous_uid)
                             OR (length(uid) = length(previous_uid) AND uid > previous_uid)), FALSE)
                )
                AND (SELECT count(*) FROM fields WHERE assigned) = (SELECT count(*) FROM attendance)
                AND NOT EXISTS (SELECT 1 FROM attendance WHERE status <> 'Attended')
                AND NOT EXISTS (
                    SELECT CAST(user_id AS text) FROM attendance
                    EXCEPT SELECT uid FROM fields WHERE assigned
                )
            FROM safe
        )"""
        return sql, (*entries[1], *meeting[1])

    def as_sqlite(self, compiler, connection):
        return self._compile(compiler, connection, postgres=False)

    def as_postgresql(self, compiler, connection):
        return self._compile(compiler, connection, postgres=True)
