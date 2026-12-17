"""Build a compact, question-ranked catalog from the connected database."""
import re
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass

from app.db import get_connection


def words(text):
    tokens = re.findall(r"[a-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", text).lower())
    return {t[:-3] + "y" if t.endswith("ies") else t.removesuffix("s") for t in tokens}


# Search vocabulary only. Table and column names always come from SQL Server.
RELATED = (
    "revenue sales orders total amount income money turnover sold",
    "products items goods merchandise",
    "stock inventory quantity warehouse",
    "employees staff workers personnel hires",
    "customers buyers clients",
    "vendors suppliers purchasing purchases",
    "year month quarter date",
    "name person",
    "region territory country geography",
)


@dataclass
class Catalog:
    columns: dict
    links: list

    def describe(self, question, expanded=False):
        terms = words(question)
        related = set()
        for group in RELATED:
            synonyms = words(group)
            if terms & synonyms:
                related.update(synonyms)

        def score(table):
            schema, name = table.split(".", 1)
            fields = words(" ".join(self.columns[table]))
            def overlap(tokens):
                return 3 * len(tokens & terms) + len(tokens & related)
            return (5 * overlap(words(name)) + overlap(words(schema))
                    + 2 * overlap(fields))

        ranked = sorted(self.columns, key=lambda t: (-score(t), t))
        # Pull connecting tables forward, even when their names aren't in the question.
        neighbors = defaultdict(set)
        for a, _, b, _ in self.links:
            neighbors[a].add(b)
            neighbors[b].add(a)
        anchors = {t for t in ranked[:6] if score(t)}
        bridges = {t for t in ranked if len(neighbors[t] & anchors) >= 2}
        ranked.sort(key=lambda t: 0 if t in anchors else 1 if t in bridges else 2)

        remaining = 24000 if expanded else 11500
        selected = set()
        lines = []
        for table in ranked:
            line = table + "(" + ",".join(self.columns[table]) + ")"
            if len(line) + 1 <= remaining:
                lines.append(line)
                selected.add(table)
                remaining -= len(line) + 1
        for a, x, b, y in self.links:
            if a in selected and b in selected:
                lines.append(f"{a}.{x} = {b}.{y}")
        return "\n".join(lines)


def load_schema():
    columns = defaultdict(dict)
    with closing(get_connection()) as conn, closing(conn.cursor()) as cur:
        cur.execute("""
            SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, DATA_TYPE
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA NOT IN ('sys','INFORMATION_SCHEMA')
              AND TABLE_NAME NOT IN ('QueryHistory','sysdiagrams')
            ORDER BY TABLE_SCHEMA, TABLE_NAME, ORDINAL_POSITION
        """)
        for schema, table, column, dtype in cur.fetchall():
            columns[f"{schema}.{table}"][column] = dtype
        cur.execute("""
            SELECT OBJECT_SCHEMA_NAME(parent_object_id), OBJECT_NAME(parent_object_id),
                   COL_NAME(parent_object_id, parent_column_id),
                   OBJECT_SCHEMA_NAME(referenced_object_id), OBJECT_NAME(referenced_object_id),
                   COL_NAME(referenced_object_id, referenced_column_id)
            FROM sys.foreign_key_columns ORDER BY constraint_object_id, constraint_column_id
        """)
        links = [(f"{s}.{t}", x, f"{r}.{u}", y) for s,t,x,r,u,y in cur.fetchall()]
    return Catalog(dict(columns), links)
