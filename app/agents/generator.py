from app.config import MODELS
from app.llm_client import call_llm
from app.prompt import PROMPT_TEMPLATE


def generate_sql(question, schema, previous="", feedback=""):
    prompt = PROMPT_TEMPLATE.format(schema=schema, userquery=question)
    if feedback:
        prompt += f"""
Previous attempt: {previous}
Correction: {feedback}
Reconsider the original question using the refreshed schema. Return only SQL
or one of the allowed status labels. Never manufacture a result.
"""
    return call_llm(MODELS["generator"], prompt).strip()
