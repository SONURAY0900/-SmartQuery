"""Offline contract tests. SQL completions are fixtures, results come from SQLite."""
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import sqlglot
from fastapi.testclient import TestClient

try:
    import pymssql
except ImportError:
    # Offline-only test hosts may lack the FreeTDS native extension.
    sys.modules["pymssql"] = SimpleNamespace(Error=type("DatabaseError", (Exception,), {}))

from app import main, orchestrator as pipeline
from app.agents import generator, explainer
from app.schema_loader import Catalog
from app.sql_guard import InvalidQuery, guard_sql

TABLES = {
    "Production.Product": ("ProductID,Name,ListPrice,Color", [(1,"Bike",100,"Red"),(2,"Bell",10,"Black"),(3,"Lock",40,"Black")]),
    "Sales.SalesOrderDetail": ("SalesOrderID,ProductID,LineTotal,OrderQty", [(1,1,100,1),(1,2,10,1),(2,1,80,1),(2,2,20,2),(3,1,60,1)]),
    "Sales.SalesOrderHeader": ("SalesOrderID,CustomerID,TotalDue,OrderDate,SalesPersonID", [(1,1,110,"2023-12-01",7),(2,2,100,"2024-01-01",8),(3,1,60,"2024-02-01",7)]),
    "Sales.Customer": ("CustomerID,PersonID", [(1,1),(2,2),(3,3)]),
    "Person.Person": ("BusinessEntityID,FirstName", [(1,"Ava"),(2,"Raj"),(3,"Ben"),(7,"Jo"),(8,"Mo")]),
    "HumanResources.Employee": ("BusinessEntityID,JobTitle,HireDate", [(7,"Manager","2019-01-01"),(8,"Clerk","2021-04-01")]),
    "HumanResources.Department": ("DepartmentID,Name", [(1,"Sales"),(2,"Finance")]),
    "HumanResources.EmployeeDepartmentHistory": ("DepartmentID,BusinessEntityID,EndDate", [(1,7,None),(1,8,None),(2,7,"2023-04-01")]),
    "Production.ProductInventory": ("ProductID,LocationID,Quantity", [(1,1,2),(1,2,3),(2,1,30)]),
    "Purchasing.Vendor": ("BusinessEntityID,Name", [(1,"Acme"),(2,"Zen")]),
    "Purchasing.PurchaseOrderHeader": ("VendorID,TotalDue", [(1,50),(2,70),(2,30)]),
}
CAT = Catalog({t:dict.fromkeys(cols.split(","),"UNKNOWN") for t,(cols,_) in TABLES.items()},
              [("Production.Product","ProductID","Sales.SalesOrderDetail","ProductID")])
CASES = [line.split("|") for line in Path(__file__).with_name("questions.txt").read_text().splitlines()]
assert len({q for q,_,_ in CASES}) == len(CASES) == 50
client = TestClient(main.app)


@pytest.fixture
def api(monkeypatch):
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.create_function("YEAR", 1, lambda date: int(date[:4]))
    db.create_function("MONTH", 1, lambda date: int(date[5:7]))
    db.row_factory = sqlite3.Row
    for owner in {t.split(".")[0] for t in TABLES}:
        db.execute(f"ATTACH ':memory:' AS {owner}")
    for table,(cols,rows) in TABLES.items():
        db.execute(f"CREATE TABLE {table} ({cols})")
        db.executemany(f"INSERT INTO {table} VALUES ({','.join('?' for _ in rows[0])})", rows)

    def execute(sql):
        query = sqlglot.transpile(sql, read="tsql", write="sqlite")[0]
        return [dict(row) for row in db.execute(query)]

    monkeypatch.setattr(pipeline, "execute_sql", execute)
    monkeypatch.setattr(pipeline, "load_schema", lambda: CAT)
    monkeypatch.setattr(main, "save_history", Mock())
    monkeypatch.setattr(generator, "call_llm", Mock())
    monkeypatch.setattr(explainer, "call_llm", Mock(return_value="1. **Read** the data."))
    yield generator.call_llm
    db.close()


def ask(question):
    return client.post("/ask", json={"userquery": question})


@pytest.mark.parametrize("question,completion,expected", CASES, ids=[q for q,_,_ in CASES])
def test_questions(api, question, completion, expected):
    api.return_value = "SELECT " + completion
    response = ask(question)
    assert response.status_code == 200, response.text
    prompt = api.call_args.args[1]
    assert question in prompt
    for table in TABLES:
        if table+" " in completion+" ":
            assert table+"(" in prompt
    result = response.json()
    assert result["explanation"] == ["Read the data."]
    def fmt(value):
        return f"{value:g}" if isinstance(value,float) else str(value)
    assert ";".join(",".join(map(fmt, row.values())) for row in result["data"]) == expected
    assert main.save_history.call_args.args[3] == "success"


@pytest.mark.parametrize("sql", [
    "SELECT 'Query cannot be answered with available schema' AS Message;",
    "SELECT 'Error detected' AS Status;", "SELECT Missing FROM Production.Product",
    "SELECT p.Invalid FROM Production.Product p", "SELECT * FROM dbo.QueryHistory",
    "SELECT * INTO temp FROM Production.Product", "DELETE FROM Production.Product",
    "SELECT Name FROM Production.Product; SELECT * FROM Sales.Customer",
    "SELECT * FROM other.Production.Product", "SELECT * FROM sys.tables",
])
def test_reject(sql):
    with pytest.raises(InvalidQuery):
        guard_sql(sql, CAT)


def test_ranking():
    columns = {f"dbo.Table{i}": {f"Field{j}":"int" for j in range(40)} for i in range(200)}
    catalog = Catalog({**columns, **CAT.columns}, CAT.links)
    catalog.columns["Production.Product"] = {**columns["dbo.Table1"], "Name":"text","ProductID":"int"}
    schema = catalog.describe(CASES[0][0])
    assert "Field39,Name,ProductID" in schema and "LineTotal" in schema
    assert "Production.Product.ProductID = Sales.SalesOrderDetail.ProductID" in schema
    assert len(catalog.describe(CASES[0][0], True)) > len(schema)


@pytest.mark.parametrize("failure", ["UNAVAILABLE","SELECT 'Error' AS Message","SELECT Bad FROM Production.Product"])
def test_retry_original(api, failure):
    q, sql, _ = CASES[0]
    api.side_effect = [failure, "SELECT "+sql]
    assert ask(q).status_code == 200
    assert q in api.call_args.args[1] and failure in api.call_args.args[1]


def test_sql_retry(api, monkeypatch):
    api.return_value = "SELECT Name FROM Production.Product"
    database = Mock(side_effect=[pipeline.pymssql.Error(207,"bad column"),[{"Name":"Bike"}]])
    monkeypatch.setattr(pipeline,"execute_sql",database)
    assert ask("list products").json()["data"] == [{"Name":"Bike"}]
    assert "Check column names" in api.call_args.args[1]


@pytest.mark.parametrize("answer",["CLARIFY","OFF_TOPIC","UNAVAILABLE","SELECT 'Error detected' AS Status"])
def test_non_answers(api, answer):
    api.return_value = answer
    assert ask("question").status_code == 422
    assert main.save_history.call_args.args[3] == "error"


def test_optional_explanation(api):
    api.return_value = "SELECT Name FROM Production.Product"
    explainer.call_llm.side_effect = TimeoutError()
    data = ask("List products").json()
    assert data["data"] and data["explanation"] == []


def test_login_failure(api,monkeypatch):
    monkeypatch.setattr(pipeline,"load_schema",Mock(side_effect=pipeline.pymssql.Error(18456,"secret")))
    result = ask("List products")
    assert result.status_code == 503 and "login" in result.text and "secret" not in result.text
    api.assert_not_called()


def test_history(monkeypatch):
    conn = Mock()
    monkeypatch.setattr(main,"get_connection",lambda:conn)
    main.save_history("test","SELECT",0,"success",[])
    query, args = conn.cursor().execute.call_args.args
    assert query.count("%s") == len(args) == 5
    conn.commit.assert_called_once()


def test_health_and_pages(monkeypatch):
    for state in [False,True]:
        monkeypatch.setattr(main,"check_database",lambda:state)
        assert client.get("/api/health").json()["connected"] is state
    for path in ["/","/about","/history"]:
        page = client.get(path)
        assert page.status_code == 200 and "/api/health" in page.text


def test_schema_metadata(monkeypatch):
    from app import schema_loader
    conn = Mock()
    conn.cursor().fetchall.side_effect = [
        [("Production","Product","ProductID","int"),("Sales","SalesOrderDetail","ProductID","int")],
        [("Sales","SalesOrderDetail","ProductID","Production","Product","ProductID")],
    ]
    monkeypatch.setattr(schema_loader, "get_connection", lambda: conn)
    catalog = schema_loader.load_schema()
    assert "Sales.SalesOrderDetail.ProductID = Production.Product.ProductID" in catalog.describe("products")
    conn.close.assert_called_once()


def test_provider_failure(api):
    api.side_effect = TimeoutError("private detail")
    result = ask("products")
    assert result.status_code == 503 and "private detail" not in result.text
    assert main.save_history.call_args.args[3] == "error"


def test_history_failure(monkeypatch):
    monkeypatch.setattr(main,"get_connection",Mock(side_effect=ConnectionError()))
    assert client.get("/api/history").status_code == 500
