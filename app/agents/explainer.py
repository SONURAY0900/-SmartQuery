import re

from app.config import MODELS
from app.llm_client import call_llm


def explain_sql(sql):
    text = call_llm(MODELS["explainer"],
                    "Explain this SQL in short plain-text steps, one per line. "
                    "No Markdown, numbering or SQL code.\n" + sql, optional=True)
    steps = []
    for line in text.splitlines():
        clean = line.replace("**", "").replace("__", "").replace("`", "")
        clean = re.sub(r"^\s*(?:[-\u2022*]|\d+[.)])\s*", "", clean).strip()
        if clean:
            steps.append(clean)
    return steps
