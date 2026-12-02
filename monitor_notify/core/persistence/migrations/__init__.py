"""Schema migrations for both backends.

Each backend has one file per migration version. The migration runner
in postgres.py / sqlite.py loads these files in order and applies any
whose version is not yet recorded in the schema_migrations table.

Files follow the naming convention:

    {backend}_{version:03d}_{slug}.sql

A migration file may contain multiple SQL statements. Postgres applies
them via cursor.execute() (which supports multi-statement strings when
no parameters are used); SQLite via conn.executescript().
"""