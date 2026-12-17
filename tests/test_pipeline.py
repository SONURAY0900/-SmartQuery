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
from app.agents import generator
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
    assert result["explanation"][0].startswith("Read ")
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


def test_optional_explanation(api, monkeypatch):
    api.return_value = "SELECT Name FROM Production.Product"
    monkeypatch.setattr(pipeline, "explain_sql", Mock(side_effect=TimeoutError()))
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


def test_auto_alias_count(api):
    api.return_value = "SELECT COUNT(*) FROM Sales.Customer"
    result = ask("How many customers?").json()
    assert result["data"] == [{"Count": 3}]
    assert " AS " in result["sql"]


def test_duplicate_alias(api):
    api.return_value = "SELECT MIN(ListPrice) AS Price, MAX(ListPrice) AS Price FROM Production.Product"
    result = ask("price range").json()
    assert list(result["data"][0].values()) == [10, 100]


def test_unknown_field_note(api):
    api.return_value = "UNAVAILABLE Sorry, I couldn't find a warranty column. Try asking about prices."
    result = ask("Warranty period for each product?")
    assert result.status_code == 422 and "warranty column" in result.json()["message"]
    assert "AdventureWorks 2016" in result.text and api.call_count == 2


def test_requested_table():
    catalog = Catalog({f"dbo.Item{i}": {f"Field{j}":"int" for j in range(50)}
                       for i in range(100)}, [])
    assert "dbo.Item99(" not in catalog.describe("Items")
    assert "dbo.Item99(" in catalog.describe("Items", True, "dbo.Item99")


def test_unnamed_driver_error(api, monkeypatch):
    error = type("ColumnsWithoutNamesError", (pipeline.pymssql.Error,), {})
    api.return_value = "SELECT COUNT(*) FROM Sales.Customer"
    database = Mock(side_effect=[error([0]), [{"Count": 3}]])
    monkeypatch.setattr(pipeline, "execute_sql", database)
    assert ask("count customers").status_code == 200
    assert database.call_count == 2


def test_non_numeric_driver_error(api, monkeypatch):
    api.return_value = "SELECT COUNT(*) FROM Sales.Customer"
    monkeypatch.setattr(pipeline, "execute_sql", Mock(side_effect=pipeline.pymssql.Error([0])))
    assert ask("count customers").status_code == 503


def test_rank_ignores_unassigned():
    sql = ("SELECT TOP 5 SalesPersonID, SUM(TotalDue) AS Revenue FROM Sales.SalesOrderHeader "
           "GROUP BY SalesPersonID ORDER BY Revenue DESC")
    checked = guard_sql(sql, CAT, "Rank salespeople")
    assert "WHERE" in checked and "IS NULL" in checked
    assert "WHERE" not in guard_sql(sql, CAT, "Rank including unassigned sales")


def test_provider_cooldown(monkeypatch, caplog):
    from app import llm_client as llm
    monkeypatch.setattr(llm, "GROQ_API_KEY", "test")
    monkeypatch.setattr(llm, "_cooldowns", {})
    limited = Mock(status_code=429, headers={"Retry-After": "30"})
    success = Mock(status_code=200)
    success.json.return_value = {"choices": [{"message": {"content": "ok"}}]}
    post = Mock(side_effect=[limited, success, success])
    monkeypatch.setattr(llm.requests, "post", post)
    for _ in range(2):
        assert llm.call_llm("primary", "private prompt") == "ok"
    assert "429" in caplog.text and "private prompt" not in caplog.text
    assert "primary" in llm._cooldowns
    assert post.call_count == 3


def test_both_models_limited(monkeypatch):
    from app import llm_client as llm
    monkeypatch.setattr(llm, "GROQ_API_KEY", "test")
    monkeypatch.setattr(llm, "_cooldowns", {})
    post = Mock(return_value=Mock(status_code=429, headers={"Retry-After":"90"}))
    monkeypatch.setattr(llm.requests, "post", post)
    with pytest.raises(llm.ProviderError) as error:
        llm.call_llm("primary","question")
    assert post.call_count == 2 and error.value.retry_after == 90


def test_provider_bad_key(monkeypatch):
    from app import llm_client as llm
    monkeypatch.setattr(llm, "GROQ_API_KEY", "test")
    monkeypatch.setattr(llm, "_cooldowns", {})
    post = Mock(return_value=Mock(status_code=401, headers={}))
    monkeypatch.setattr(llm.requests, "post", post)
    with pytest.raises(llm.ProviderError) as error:
        llm.call_llm("primary","question")
    assert error.value.status == 401 and post.call_count == 1


def test_incomplete_response_retries_once(monkeypatch):
    from app import llm_client as llm
    monkeypatch.setattr(llm, "GROQ_API_KEY", "test")
    monkeypatch.setattr(llm, "_cooldowns", {})
    partial = Mock(status_code=200)
    partial.json.return_value = {"choices": [{"finish_reason": "length", "message": {"content":"SELECT"}}]}
    full = Mock(status_code=200)
    full.json.return_value = {"choices":[{"message":{"content":"complete"}}]}
    post = Mock(side_effect=[partial, full, partial, partial])
    monkeypatch.setattr(llm.requests, "post", post)
    assert llm.call_llm("primary", "test") == "complete"
    assert post.call_args_list[1].kwargs["json"]["model"] != "primary"
    assert post.call_args_list[1].kwargs["json"]["max_tokens"] > post.call_args_list[0].kwargs["json"]["max_tokens"]
    with pytest.raises(llm.ProviderError):
        llm.call_llm("primary", "test")
    assert post.call_count == 4


@pytest.mark.parametrize("field", ["CarbonFootprintKg", "WarrantyDuration", "RecyclingScore"])
def test_unsupported_relabeling(api, field, monkeypatch):
    api.return_value = f"SELECT ListPrice AS {field} FROM Production.Product"
    execute = Mock()
    monkeypatch.setattr(pipeline, "execute_sql", execute)
    response = ask(f"Which products have a {field}?")
    assert response.status_code == 422 and "AdventureWorks 2016" in response.text
    execute.assert_not_called()


def test_friendly_note_after_invalid_alias(api):
    api.side_effect = ["SELECT ListPrice AS SustainabilityIndex FROM Production.Product",
                       "UNAVAILABLE Sorry, I couldn't find a sustainability index in the product data."]
    response = ask("List sustainability index by product")
    assert response.status_code == 422 and "sustainability index" in response.text


def test_identifier_key_is_valid(api):
    api.return_value = "SELECT BusinessEntityID AS EmployeeKey FROM HumanResources.Employee"
    assert ask("List employees by employee key").status_code == 200


def test_retry_identifies_column_owner(api):
    api.side_effect = ["SELECT JobTitle FROM HumanResources.Department",
                       "SELECT DISTINCT JobTitle FROM HumanResources.Employee"]
    assert ask("List job titles").status_code == 200
    assert "HumanResources.Employee.JobTitle" in api.call_args.args[1]
