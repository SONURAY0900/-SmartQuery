"""Describe the actual validated query without a second model call."""
import sqlglot
from sqlglot import exp


def explain_sql(sql):
    tree = sqlglot.parse_one(sql, read="tsql")
    tables = dict.fromkeys(t.sql(dialect="tsql") for t in tree.find_all(exp.Table))
    steps = ["Read " + ", ".join(tables) + "."]
    for kind, phrase in (("where", "Filter rows by"), ("group", "Group by"),
                         ("having", "Keep groups matching"), ("order", "Sort by")):
        clause = tree.args.get(kind)
        if clause:
            items = clause.expressions or [clause.this]
            steps.append(phrase + " " + ", ".join(x.sql(dialect="tsql") for x in items) + ".")
    limit = tree.args.get("limit")
    if limit:
        steps.append("Return the first " + limit.expression.sql(dialect="tsql") + " rows.")
    return steps
