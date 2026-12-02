"""Implementations package.

Each subpackage is a self-contained monitor-notify application: it
declares sources, adapters, evaluators, and (optionally) discovery
modules. main.py loads exactly one implementation per process, named by
the IMPLEMENTATION environment variable.

The `_template_watchlist` and `_template_stream` subpackages are
reference implementations intended to be copied and modified. Their
leading underscore keeps them out of any discovery logic; they are
loaded by name like any other.
"""