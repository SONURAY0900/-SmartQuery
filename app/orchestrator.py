import logging
import re

import pymssql

from app.agents.explainer import explain_sql
from app.agents.generator import generate_sql
from app.db import execute_sql
from app.llm_client import ProviderError
from app.schema_loader import load_schema
from app.sql_guard import guard_sql, InvalidQuery, UnsupportedField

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
    previous = feedback = requested = ""
    for attempt in range(2):
        schema = catalog.describe(question, expanded=bool(attempt), requested=requested)
        try:
            previous = generate_sql(question, schema, previous, feedback)
        except ProviderError as exc:
            logger.warning("Generation unavailable: provider status=%s", exc.status)
            if exc.status == 429:
                raise QuestionError(
                    f"The AI service is busy. Please try again in {max(1, exc.retry_after)} seconds.",
                    429) from exc
            raise QuestionError("The AI service is temporarily unavailable. Please try again shortly.", 503) from exc
        except Exception as exc:
            logger.warning("SQL generation failed (%s)", type(exc).__name__)
            raise QuestionError("The AI service is unavailable. Please retry shortly.", 503) from exc

        candidate = re.sub(r"^```(?:tsql|sql)?\s*|\s*```$", "", previous, flags=re.I).strip()
        label = candidate.rstrip(";").strip().upper()
        if label == "OFF_TOPIC":
            raise QuestionError("Ask a question about the AdventureWorks data.")
        if label == "CLARIFY":
            raise QuestionError("Please specify what to measure, for which records and time period.")
        if re.match(r"^(UNAVAILABLE|NEED)\b", label):
            requested = candidate.partition(" ")[2][:350]
            feedback = "Look for related tables, alternative column names and join paths."
            if attempt:
                note = re.sub(r"^UNAVAILABLE[:\s-]*", "", candidate, flags=re.I).strip()
                if (label.startswith("UNAVAILABLE") and note and len(note) <= 260
                        and not re.search(r"\bSELECT\b|[<>]", note, re.I)):
                    raise QuestionError("I checked AdventureWorks 2016. " + note)
                raise QuestionError("Sorry, I couldn't find a matching table or column in AdventureWorks 2016. Try asking about a related field.")
            continue
        try:
            sql = guard_sql(candidate, catalog, question)
            data = execute_sql(sql)
            break
        except UnsupportedField as exc:
            if attempt:
                raise QuestionError("Sorry, I couldn't find a matching field in AdventureWorks 2016. Could you try a related property?") from exc
            feedback = str(exc)
        except InvalidQuery as exc:
            feedback = str(exc)
            requested = feedback
        except pymssql.Error as exc:
            code = exc.args[0] if exc.args else None
            if type(exc).__name__ == "ColumnsWithoutNamesError":
                feedback = "Assign a unique AS alias to every result column."
                continue
            if not isinstance(code, int) or code not in SQL_FEEDBACK:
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
