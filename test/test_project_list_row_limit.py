"""Project, workspace and trigger lists stay complete when the table is larger than one database read."""
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from jose import jwt

import api.commons as commons
from api.commons import UserContext
from api.routers import manager
from api.services.managementService import managementService
from utils.exceptionHandler import CustomException


ROW_LIMIT = 5
OWNER, OTHER, NEWCOMER = "owner-user", "other-user", "newcomer"


class CappedDatabase:
    """Filters, then returns at most ROW_LIMIT rows, as Postgrest does with its row limit."""

    def __init__(self, tables, limit=ROW_LIMIT):
        self.tables, self.limit = tables, limit

    def table(self, name):
        return CappedQuery(self.tables[name], self.limit)


class CappedQuery:
    def __init__(self, rows, limit):
        self.rows, self.cap = rows, limit

    def select(self, columns):
        self.columns = columns
        return self

    def eq(self, column, value):
        # The deployed Projects table has no triggers column; naming it is an error there.
        assert all(column in row for row in self.rows), f"unknown column {column}"
        self.rows = [row for row in self.rows if row[column] == value]
        return self

    def limit(self, count):
        self.cap = min(self.cap, count)
        return self

    def execute(self):
        rows = self.rows[:self.cap]
        if self.columns != "*":
            rows = [{name: row[name] for name in self.columns.split(",")} for row in rows]
        return type("Result", (), {"data": rows})()


def project(projectId, owner, workspaceId):
    return {"projectId": projectId, "projectName": projectId, "projectDescription": None,
            "ownerUserId": owner, "workspaceId": workspaceId, "isTrash": 0, "metadata": {}}


def workspace(workspaceId, owner):
    return {"id": workspaceId, "ownerId": owner, "ownerEmail": None, "workspaceName": workspaceId}


@pytest.fixture
def database(monkeypatch):
    """The owner's rows all sit past the row limit, behind another customer's."""
    tables = {
        "Projects": [project(f"other-{i}", OTHER, "other-ws") for i in range(ROW_LIMIT)] + [
            project("zeta", OWNER, "ws"),
            project("elsewhere", OWNER, "ws-2"),
            # Another customer's project recorded under the owner's workspace is still not the owner's.
            project("intruder", OTHER, "ws"),
            project("alpha", OWNER, "ws"),
        ],
        "Workspaces": [workspace(f"other-ws-{i}", OTHER) for i in range(ROW_LIMIT)] + [
            workspace("ws", OWNER), workspace("a-ws", OWNER),
        ],
    }
    database = CappedDatabase(tables)
    monkeypatch.setattr(managementService, "client", database)
    monkeypatch.setattr(commons, "client", database)
    monkeypatch.setattr(managementService, "_getCanonicalSubscription", lambda userId: {})
    monkeypatch.setenv("SECRET_KEY", "test-secret")
    return database


def get(path, userId=OWNER):
    token = jwt.encode({"userId": userId}, "test-secret", algorithm="HS256")
    app = FastAPI()
    app.include_router(manager.router, prefix="/projects")
    app.dependency_overrides[manager.requireProductAccessToken] = lambda: token
    app.dependency_overrides[manager.requireProductAccess] = lambda: UserContext(
        userId=userId, email="user@test.example", token=token)

    @app.exception_handler(HTTPException)
    async def flat(_, error):
        return JSONResponse(status_code=error.status_code, content=error.detail)

    response = TestClient(app).get(f"/projects/{path}")
    assert response.status_code == 200, response.text
    return response.json()


def test_projects_past_the_row_limit_are_listed_whole_and_in_table_order(database):
    rows = database.tables["Projects"]
    expected = [row for row in rows if row["projectId"] in ("zeta", "alpha")]
    assert get("listProjects/ws") == {"projects": expected}


def test_workspaces_past_the_row_limit_are_listed_whole_and_in_table_order(database):
    assert get("listWorkspaces")["workspaces"] == database.tables["Workspaces"][ROW_LIMIT:]


def test_a_user_with_nothing_gets_empty_lists(database):
    assert get("listProjects/ws", NEWCOMER) == {"projects": []}
    answer = get("listWorkspaces", NEWCOMER)
    assert answer["workspaces"] == []
    assert set(answer["aiExperts"]) == {"subscribedExperts", "allExperts"}


def test_trigger_lists_are_empty_without_a_triggers_column(database):
    assert get("listTriggers/alpha")["triggers"] == []
    assert get("listTriggersUnderUserId")["triggersAssignedToUser"] == []


def test_triggers_past_the_row_limit_are_listed_for_their_owner_only(database):
    for row in database.tables["Projects"]:
        row["triggers"] = f"{row['projectId']}-1, {row['projectId']}-2"
    assert get("listTriggers/alpha")["triggers"] == ["alpha-1", "alpha-2"]
    assert get("listTriggersUnderUserId")["triggersAssignedToUser"] == [
        "zeta-1", "zeta-2", "elsewhere-1", "elsewhere-2", "alpha-1", "alpha-2"]


def test_an_unknown_project_is_still_an_error_in_the_trigger_list(database):
    with pytest.raises(CustomException) as failure:
        managementService.listTriggers("no-such-project")
    assert failure.value.statusCode == 500
