import logging
import re

import pymssql

from app.agents.explainer import explain_sql
from app.agents.generator import generate_sql
from app.db import execute_sql
from app.schema_loader import load_schema
from app.sql_guard import guard_sql, InvalidQuery

logger = logging.getLogger(__name__)


class QuestionError(Exception):
    def __init__(self, message, status=422):
        super().__init__(message)
        self.status = status


# Only retry correctable SQL errors, never login, network or permission failures.
SQL_FEEDBACK = {
    102: "Correct SQL Server syntax.",
    156: "Check reserved words and T-SQL syntax.",
    207: "Check column names against the schema.",
    208: "Check schema and table names.",
    209: "Qualify ambiguous column names.",
    245: "Check data types and conversions.",
    4104: "Check table aliases and joins.",
    8120: "Group every non-aggregated expression.",
    8134: "Protect divisors with NULLIF.",
}


def orchestrate(question):
    catalog = load_schema()
    if not catalog.columns:
        raise QuestionError("No data tables are visible. Check database permissions.", 503)
    previous = feedback = ""
    for attempt in range(2):
        schema = catalog.describe(question, expanded=bool(attempt))
        try:
            previous = generate_sql(question, schema, previous, feedback)
        except Exception as exc:
            logger.warning("SQL generation failed (%s)", type(exc).__name__)
            raise QuestionError("The AI service is unavailable. Please retry shortly.", 503) from exc

        candidate = re.sub(r"^```(?:tsql|sql)?\s*|\s*```$", "", previous, flags=re.I).strip()
        label = candidate.rstrip(";").strip().upper()
        if label == "OFF_TOPIC":
            raise QuestionError("Ask a question about the AdventureWorks data.")
        if label == "CLARIFY":
            raise QuestionError("Please specify what to measure, for which records and time period.")
        if label == "UNAVAILABLE":
            feedback = "Look for related tables, alternative column names and join paths."
            if attempt:
                raise QuestionError("I couldn't find the data needed for this question. Try naming the metric and subject.")
            continue
        try:
            sql = guard_sql(candidate, catalog)
            data = execute_sql(sql)
            break
        except InvalidQuery as exc:
            feedback = str(exc)
        except pymssql.Error as exc:
            code = exc.args[0] if exc.args else None
            if code not in SQL_FEEDBACK:
                raise
            feedback = SQL_FEEDBACK[code]
        logger.info("Query attempt %d rejected: %s", attempt + 1, feedback[:180])
    else:
        raise QuestionError("I couldn't produce a valid read-only query. Please clarify the metric or filters.")

    try:
        steps = explain_sql(sql)
    except Exception:
        logger.warning("Explanation unavailable")
        steps = []
    return {"sql": sql, "data": data, "explanation": steps}
