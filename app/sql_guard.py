"""Validate a single read-only T-SQL query against the live catalog."""
import re
import sqlglot
from sqlglot import exp
from app.schema_loader import words, RELATED
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope


class InvalidQuery(ValueError):
    pass


class UnsupportedField(InvalidQuery):
    pass


def check_field_aliases(tree, question, catalog):
    """Reject an invented property copied from the question onto an unrelated column."""
    requested = words(question)
    names = words(" ".join(t + " " + " ".join(cols) for t, cols in catalog.columns.items()))
    for item in tree.selects:
        if not item.alias:
            continue
        source = item.unalias()
        if not isinstance(source, exp.Column):
            continue
        tokens = words(source.name)
        alias = words(item.alias)
        if "id" in tokens and "key" in alias:
            # "Employee key" is a legitimate label for the employee's ID.
            tokens.add("key")
        if tokens & alias:
            continue
        for group in RELATED:
            terms = words(group)
            if tokens & terms:
                tokens.update(terms)
        unsupported = (requested & alias) - names - tokens
        if unsupported and not re.search(r"\b(alias|rename|label)\b", question, re.I):
            raise UnsupportedField(
                f"Do not relabel {source.name} as {item.alias}. "
                "Return UNAVAILABLE with a friendly note if the requested field is absent."
            )


def name_results(tree):
    # Dictionary cursors require distinct column names.
    used = set()
    for index, item in enumerate(list(tree.selects), 1):
        if item.is_star:
            continue
        name = item.alias or (item.name if isinstance(item, exp.Column) else "")
        if not name or name.casefold() in used:
            base = name or (item.key.title() if isinstance(item, exp.AggFunc) else "Value")
            name = base
            suffix = index
            while name.casefold() in used:
                name = f"{base}_{suffix}"
                suffix += 1
            item.replace(exp.alias_(item.unalias().copy(), name, quoted=True))
        used.add(name.casefold())


def exclude_unassigned(tree, question):
    if re.search(r"\b(unassigned|missing|null|unknown|unallocated|without|unattributed)\b",
                 question, re.I):
        return
    for select in tree.find_all(exp.Select):
        group = select.args.get("group")
        if not group or not select.args.get("order") or not select.args.get("limit"):
            continue
        for key in group.expressions:
            if isinstance(key, exp.Column) and key.name.lower().endswith("id"):
                select.where(key.copy().is_(exp.Null()).not_(), copy=False)


def guard_sql(sql, catalog, question=""):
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
        exclude_unassigned(tree, question)
        check_field_aliases(tree, question, catalog)
        name_results(tree)
        qualify(tree.copy(), dialect="tsql", schema=schema, infer_schema=False,
                validate_qualify_columns=True, quote_identifiers=False)
        # Execute the parsed statement, never trailing or unparsed model text.
        return tree.sql(dialect="tsql", comments=False) + ";"
    except SqlglotError as exc:
        detail = str(exc)[:300]
        missing = re.search(r"(?i)(?:unknown column: |column [\x27\x22])(?:\w+\.)?(\w+)", detail)
        if missing:
            field = missing[1].casefold()
            matches = [f"{t}.{c}" for t, cols in catalog.columns.items()
                       for c in cols if c.casefold() == field]
            if matches:
                detail += ". Use only these catalog matches with valid aliases: " + ", ".join(matches[:8])
        raise InvalidQuery(detail) from exc
