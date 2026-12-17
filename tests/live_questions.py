"""Opt-in integration check. Run with python -m tests.live_questions from repo root.

Requires configured GROQ_API_KEY and DB_PASSWORD. Uses real API quota and
executes read-only queries. Never calls the history endpoints.
"""
import os
import time
from collections import Counter
from pathlib import Path


def compare(rows):
    # Ignore labels, row ordering and numeric driver types.
    return Counter(tuple(row.values()) for row in rows)


def main():
    if not all(os.getenv(key) for key in ("GROQ_API_KEY", "DB_PASSWORD")):
        raise SystemExit("Set GROQ_API_KEY and DB_PASSWORD for live checks.")
    from app.db import execute_sql
    from app.orchestrator import orchestrate
    from app.schema_loader import load_schema
    from app.sql_guard import guard_sql

    catalog = load_schema()
    failures = 0
    cases = Path(__file__).with_name("questions.txt").read_text().splitlines()
    for i, line in enumerate(cases, 1):
        question, reference, _ = line.split("|")
        try:
            expected = execute_sql(guard_sql("SELECT " + reference, catalog))
            result = orchestrate(question)
            if compare(result["data"]) == compare(expected):
                print(i, "matched", question, flush=True)
            else:
                print(i, "review result shape, values or ties", question, flush=True)
                failures += 1
        except Exception as exc:
            failures += 1
            print(i, type(exc).__name__, question, flush=True)
        if i < len(cases):
            time.sleep(12)
    print(f"{len(cases)-failures}/{len(cases)} matched reference values")
    raise SystemExit(int(bool(failures)))


if __name__ == "__main__":
    main()
