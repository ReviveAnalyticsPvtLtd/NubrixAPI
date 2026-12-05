"""A dashboard refresh reads a stored MySQL table whatever its name (ISS-022)."""

import pandas as pd
import pytest

from api.services import dashboardService as dashboardModule


@pytest.mark.parametrize("table, expected", [
    ("orders", "orders"),
    ("order", "`order`"),
    ("my table", "`my table`"),
    ("sales-2024", "`sales-2024`"),
    # a name can never add SQL: the whole field stays one identifier
    ("`order` WHERE 1=0 -- ", "```order`` WHERE 1=0 -- `"),
])
def test_pullDataQuotesTheStoredTableName(monkeypatch, table, expected):
    sent = []

    def readSql(query, engine, **kwargs):
        sent.append(query if isinstance(query, str) else str(query.compile(dialect=engine.dialect)))
        return pd.DataFrame({"id": [1]})

    monkeypatch.setattr(dashboardModule.pd, "read_sql", readSql)

    frame = dashboardModule.DashboardService._pullData({
        "type": "MySQL/PostgreSQL", "user": "u", "password": "p", "host": "db.example.com", "port": 3306,
        "db": "shop", "table": table,
    })

    assert frame.to_dict("records") == [{"id": 1}]
    assert sent == [f"SELECT * \nFROM {expected}"]
