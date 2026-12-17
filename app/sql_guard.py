"""Validate a single read-only T-SQL query against the live catalog."""
import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope


class InvalidQuery(ValueError):
    pass


def guard_sql(sql, catalog):
    try:
        statements = sqlglot.parse(sql, read="tsql")
        if len(statements) != 1 or not isinstance(statements[0], (exp.Select, exp.SetOperation)):
            raise InvalidQuery("Expected one SELECT statement.")
        tree = statements[0]
        if tree.find(exp.DDL, exp.DML, exp.Into, exp.Command, exp.Lock, exp.NextValueFor,
                     exp.QueryOption, exp.WithTableHint, exp.Parameter):
            raise InvalidQuery("Only read-only queries without hints are supported.")
        schema = {}
        for full, fields in catalog.columns.items():
            owner, table = full.lower().split(".", 1)
            schema.setdefault(owner, {})[table] = {c.lower(): "UNKNOWN" for c in fields}
        physical = []
        for scope in traverse_scope(tree):
            for _, source in scope.selected_sources.values():
                if isinstance(source, exp.Table):
                    if (source.catalog or not isinstance(source.this, exp.Identifier)
                            or source.name.lower() not in schema.get(source.db.lower(), {})):
                        raise InvalidQuery(f"Use a listed schema-qualified table: {source.name}")
                    physical.append(source)
        if not physical or len(physical) > 16:
            raise InvalidQuery("Read from a listed table. Do not return a literal message.")
        if not any(isinstance(node, (exp.Column, exp.Star, exp.AggFunc, exp.Exists))
                   for projection in tree.selects for node in projection.walk()):
            raise InvalidQuery("Select a real column or aggregate.")
        qualify(tree.copy(), dialect="tsql", schema=schema, infer_schema=False,
                validate_qualify_columns=True, quote_identifiers=False)
        # Execute the parsed statement, never trailing or unparsed model text.
        return tree.sql(dialect="tsql", comments=False) + ";"
    except SqlglotError as exc:
        raise InvalidQuery(str(exc)[:300]) from exc
