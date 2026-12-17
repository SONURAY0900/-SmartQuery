from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

import os
import json
import logging

from app.orchestrator import QuestionError, orchestrate
import pymssql
from app.db import check_database, get_connection


# ============================================================
# LOGGING
# ============================================================

logger = logging.getLogger(__name__)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)


# ============================================================
# FASTAPI APP
# ============================================================

app = FastAPI(
    title="SmartQuery AI",
    version="1.0.0"
)


# ============================================================
# CORS
# ============================================================

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ============================================================
# JINJA2 TEMPLATE CONFIGURATION
# ============================================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

TEMPLATE_DIR = os.path.join(
    BASE_DIR,
    "templates"
)

templates = Jinja2Templates(
    directory=TEMPLATE_DIR
)


# ============================================================
# HISTORY DATABASE FUNCTIONS
# ============================================================

def save_history(
    query: str,
    sql: str,
    row_count: int,
    status: str,
    data: list = None
):
    """
    Save query execution history into SQL Server.
    """

    conn = None
    cursor = None

    try:
        conn = get_connection()
        cursor = conn.cursor()

        result_data = json.dumps(
            data or [],
            default=str
        )

        # pyodbc uses ? placeholders, not %s
        cursor.execute(
            """
            INSERT INTO dbo.QueryHistory
            (
                UserQuery,
                GeneratedSQL,
                TotalRows,
                Status,
                ResultData
            )
            VALUES (%s, %s, %s, %s, %s)
            """,
            (
                query,
                sql,
                row_count,
                status,
                result_data
            )
        )

        conn.commit()

    except Exception:
        logger.exception(
            "Failed to save history to database"
        )

    finally:
        if cursor:
            try:
                cursor.close()
            except Exception:
                pass

        if conn:
            try:
                conn.close()
            except Exception:
                pass


def load_history():
    """
    Load latest 100 query history records.
    """

    conn = None
    cursor = None

    try:
        conn = get_connection()
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT TOP 100
                Id,
                Timestamp,
                UserQuery,
                GeneratedSQL,
                TotalRows,
                Status,
                ResultData
            FROM dbo.QueryHistory
            ORDER BY Timestamp DESC
            """
        )

        rows = cursor.fetchall()

        entries = []

        for row in rows:

            # Safely parse stored JSON
            try:
                data = (
                    json.loads(row[6])
                    if row[6]
                    else []
                )
            except Exception:
                data = []

            entries.append(
                {
                    "id": row[0],

                    "timestamp": (
                        row[1].strftime(
                            "%Y-%m-%d %H:%M:%S"
                        )
                        if row[1]
                        else ""
                    ),

                    "query": row[2] or "",

                    "sql": row[3] or "",

                    "row_count": row[4] or 0,

                    "status": row[5] or "",

                    "data": data
                }
            )

        return entries

    except Exception:

        logger.exception(
            "Failed to load history from database"
        )

        raise

    finally:

        if cursor:
            try:
                cursor.close()
            except Exception:
                pass

        if conn:
            try:
                conn.close()
            except Exception:
                pass


def clear_history_db():
    """
    Delete all query history.
    """

    conn = None
    cursor = None

    try:

        conn = get_connection()
        cursor = conn.cursor()

        cursor.execute(
            """
            DELETE FROM dbo.QueryHistory
            """
        )

        conn.commit()

    except Exception:

        logger.exception(
            "Failed to clear history from database"
        )

        raise

    finally:

        if cursor:
            try:
                cursor.close()
            except Exception:
                pass

        if conn:
            try:
                conn.close()
            except Exception:
                pass


# ============================================================
# REQUEST MODEL
# ============================================================

class QueryRequest(BaseModel):
    userquery: str


# ============================================================
# HOME PAGE
# ============================================================

@app.get(
    "/",
    response_class=HTMLResponse
)
def home(request: Request):

    return templates.TemplateResponse(
        request,
        "index.html"
    )


# ============================================================
# ABOUT PAGE
# ============================================================

@app.get(
    "/about",
    response_class=HTMLResponse
)
def about(request: Request):

    return templates.TemplateResponse(
        request,
        "about.html"
    )


# ============================================================
# HISTORY PAGE
# ============================================================

@app.get(
    "/history",
    response_class=HTMLResponse
)
def history_page(request: Request):

    return templates.TemplateResponse(
        request,
        "history.html"
    )


# ============================================================
# HISTORY API
# ============================================================

@app.get("/api/history")
def get_history():

    try:

        entries = load_history()

        return {
            "status": "success",
            "entries": entries
        }

    except Exception:

        logger.exception(
            "Failed to get history"
        )

        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "message": "Could not load history."
            }
        )


# ============================================================
# CLEAR HISTORY API
# ============================================================

@app.delete("/api/history")
def clear_history():

    try:

        clear_history_db()

        return {
            "status": "cleared"
        }

    except Exception:

        logger.exception(
            "Failed to clear history"
        )

        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "message": "Could not clear history."
            }
        )


# ============================================================
# ASK ENDPOINT
# ============================================================

@app.get("/api/health")
def health():
    try:
        connected = check_database()
    except Exception:
        connected = False
    return JSONResponse({"connected": connected, "revision": os.getenv("RENDER_GIT_COMMIT", "")[:12]}, status_code=200 if connected else 503,
                        headers={"Cache-Control": "no-store"})


@app.post("/ask")
def ask(req: QueryRequest):
    question = req.userquery.strip()
    if not question:
        return JSONResponse({"status": "error", "message": "Please enter a query."}, 400)
    try:
        result = orchestrate(question)
    except QuestionError as exc:
        message, status = str(exc), exc.status
    except pymssql.Error as exc:
        logger.exception("Database failure in /ask")
        code = exc.args[0] if exc.args else None
        if code == 18456:
            message = "Database login failed. The administrator should check the credentials."
        elif code in (20002, 20009, 20003):
            message = "The database is unavailable or timed out. Please retry shortly."
        else:
            message = "The database could not complete this query. Check the filters or retry."
        return JSONResponse({"status": "error", "message": message}, 503)
    except Exception:
        logger.exception("Unexpected failure in /ask")
        message, status = "Query processing failed. Please retry or report this question.", 500
    else:
        data = result["data"]
        save_history(question, result["sql"], len(data), "success", data)
        return {"status": "success", **result}

    save_history(question, "", 0, "error")
    return JSONResponse({"status": "error", "message": message}, status)


@app.get("/favicon.ico")
async def favicon():

    return Response(
        status_code=204
    )
