"""Map queries that join a location table with many rows per place (nubrix/components/mapJoins.py). Every query runs in DuckDB."""

import duckdb
import pytest

from nubrix.components.mapJoins import onePointPerPlace


@pytest.fixture
def con():
    """3 customers and 2 payments in SP, 1 customer in RJ; the places repeat (SP zip 1: 3 rows, zip 2: 1 row)."""
    con = duckdb.connect()
    con.execute("CREATE TABLE customers AS SELECT * FROM (VALUES (1, 'SP', 1), (2, 'SP', 1), (3, 'SP', 2), (4, 'RJ', 3)) t(id, state, zip)")
    con.execute("CREATE TABLE payments AS SELECT * FROM (VALUES (1, 10.0), (3, 5.0), (4, 7.0)) t(customer_id, amount)")
    con.execute(
        "CREATE TABLE places AS SELECT * FROM (VALUES (1, 'SP', 'A', -23.0, -46.0), (1, 'SP', 'A', -23.2, -46.2), "
        "(1, 'SP', 'B', -23.4, -46.4), (2, 'SP', 'C', -22.0, -47.0), (3, 'RJ', 'D', -22.9, -43.2), (3, 'RJ', 'D', NULL, NULL)) "
        "t(zip, state, city, lat, lng)"
    )
    con.execute("CREATE TABLE text_places AS SELECT zip, state, lat::VARCHAR AS lat, lng::VARCHAR AS lng FROM places")
    # One row per store, and the regions they belong to.
    con.execute("CREATE TABLE stores AS SELECT * FROM (VALUES (1, 'N', 1.0, 1.0), (2, 'N', 2.0, 2.0), (3, 'S', 3.0, 3.0)) t(id, region, lat, lng)")
    con.execute("CREATE TABLE regions AS SELECT * FROM (VALUES ('N', 'North', 100), ('S', 'South', 50)) t(code, name, people)")
    return con


def _rows(con, sql):
    return {row[0]: row[1:] for row in con.execute(sql).fetchall()}


COUNTS = 'SELECT c."state", COUNT(c."id") AS n, AVG(g."lat") AS latitude, AVG(g."lng") AS longitude FROM "customers" AS c '


@pytest.mark.parametrize(
    "sql",
    [
        COUNTS + 'JOIN "places" AS g ON g."zip" = c."zip" GROUP BY c."state"',
        COUNTS + 'LEFT JOIN "places" AS g ON c."state" = g."state" GROUP BY c."state"',
        COUNTS + 'JOIN "places" AS g ON g."zip" = c."zip" AND g."state" = c."state" WHERE g."lat" IS NOT NULL AND g."lng" IS NOT NULL GROUP BY ALL',
        COUNTS + 'JOIN "places" g ON (g."zip" = c."zip") GROUP BY c."state" HAVING latitude IS NOT NULL ORDER BY n DESC',
        COUNTS + 'JOIN "places" AS g ON g."zip" = c."zip" GROUP BY c."state" HAVING AVG(g."lat") IS NOT NULL',
        'SELECT customers.state, COUNT(customers.id), AVG(places.lat), AVG(places.lng) FROM customers JOIN places ON places.zip = customers.zip GROUP BY 1',
        'SELECT c.state, COUNT(c.id), AVG(TRY_CAST(g.lat AS DOUBLE)), AVG(TRY_CAST(g.lng AS DOUBLE)) FROM text_places g JOIN customers c ON g.zip = c.zip '
        'WHERE TRY_CAST(g.lat AS DOUBLE) IS NOT NULL GROUP BY c.state',
        # The lowest postal code is not a count, though the postal code is the join key.
        'SELECT c.state, COUNT(c.id) + 0 * MIN(c.zip), AVG(g.lat), AVG(g.lng) FROM customers c JOIN places g ON g.zip = c.zip GROUP BY c.state',
        # Inside a CTE, with text before it that is not ASCII.
        "WITH m AS (SELECT c.state, 'São Paulo — ok' AS note, COUNT(c.id) AS n, AVG(g.lat) AS lat, AVG(g.lng) AS lng FROM customers c "
        "JOIN places g ON g.zip = c.zip GROUP BY 1, 2) SELECT state, n, lat, lng FROM m",
    ],
)
def test_joinedPlacesDoNotRepeatWhatIsCounted(con, sql):
    before, after = _rows(con, sql), _rows(con, onePointPerPlace(sql))
    assert before["SP"][0] > 3
    assert (after["SP"][0], after["RJ"][0]) == (3, 1)
    assert after["SP"][1] == pytest.approx(-22.9, abs=0.4) and after["RJ"][1:] == pytest.approx((-22.9, -43.2))


def test_joinedPlacesDoNotRepeatWhatIsSummed(con):
    sql = (
        "SELECT c.state, c.state || ': ' || CAST(SUM(p.amount) AS VARCHAR) AS label, SUM(p.amount) AS total, AVG(g.lat), AVG(g.lng) FROM payments p "
        "JOIN customers c ON c.id = p.customer_id JOIN places g ON g.zip = c.zip GROUP BY c.state"
    )
    assert float(_rows(con, sql)["SP"][1]) == 35.0
    assert float(_rows(con, onePointPerPlace(sql))["SP"][1]) == 15.0


def test_aCountInItsOwnCteIsNotACountOfTheJoinedRows(con):
    sql = (
        "WITH z AS (SELECT state, zip, COUNT(*) AS n FROM customers GROUP BY 1, 2) "
        "SELECT z.state, SUM(z.n), AVG(g.lat), AVG(g.lng) FROM z JOIN places g ON g.zip = z.zip GROUP BY 1"
    )
    assert _rows(con, sql)["SP"][0] == 7
    assert _rows(con, onePointPerPlace(sql))["SP"][0] == 3


def test_onlyTheTableNameChanges():
    sql = 'SELECT c.state, COUNT(c.id), AVG(g."lat"), AVG(g."lng")  FROM customers c -- by zip\nJOIN "places" AS g ON g."zip" = c."zip" GROUP BY 1'
    grouped = '(SELECT "zip", AVG("lat") AS "lat", AVG("lng") AS "lng" FROM "places" GROUP BY "zip")'
    assert onePointPerPlace(sql) == sql.replace('JOIN "places"', f"JOIN {grouped}")


JOINED = "FROM customers c JOIN places g ON g.zip = c.zip "


@pytest.mark.parametrize(
    "sql",
    [
        # The location table's own rows or columns are what the question asks about.
        "SELECT g.city, COUNT(c.id), AVG(g.lat), AVG(g.lng) " + JOINED + "GROUP BY g.city",
        "SELECT c.state, COUNT(g.city), AVG(g.lat), AVG(g.lng) " + JOINED + "GROUP BY c.state",
        "SELECT c.state, COUNT(c.id), AVG(g.lat), AVG(g.lng) " + JOINED + "WHERE g.city = 'A' GROUP BY c.state",
        "SELECT r.name, COUNT(*), AVG(s.lat), AVG(s.lng) FROM stores s JOIN regions r ON s.region = r.code GROUP BY r.name",
        "SELECT r.name, COUNT(1), AVG(s.lat), AVG(s.lng) FROM stores s JOIN regions r ON s.region = r.code GROUP BY r.name",
        "SELECT r.name, COUNT(r.code), AVG(s.lat), AVG(s.lng) FROM stores s JOIN regions r ON s.region = r.code GROUP BY r.name",
        "SELECT r.name, SUM(CASE WHEN r.code = 'N' THEN 1 ELSE 0 END), AVG(s.lat), AVG(s.lng) FROM stores s JOIN regions r ON s.region = r.code GROUP BY r.name",
        "SELECT r.name, COUNT(r.name), AVG(s.lat), AVG(s.lng) FROM stores s JOIN regions r ON s.region = r.code GROUP BY r.name",
        # An average of anything but the two coordinates changes when it is grouped first.
        "SELECT c.state, AVG(p.amount), AVG(p.amount) FROM customers c JOIN payments p ON p.customer_id = c.id GROUP BY 1",
        "SELECT c.state, COUNT(c.id), AVG(g.lat), AVG(g.lng), AVG(g.zip) " + JOINED + "GROUP BY c.state",
        "SELECT c.state, COUNT(c.id), AVG(g.lat) " + JOINED + "GROUP BY c.state",
        "SELECT c.state, COUNT(c.id), AVG(DISTINCT g.lat), AVG(g.lng) " + JOINED + "GROUP BY c.state",
        "SELECT c.state, COUNT(c.id), AVG(g.lat) FILTER (WHERE c.id > 1), AVG(g.lng) " + JOINED + "GROUP BY c.state",
        "SELECT c.state, COUNT(c.id), AVG(CAST(replace(g.lat, ',', '.') AS DOUBLE)), AVG(CAST(g.lng AS DOUBLE)) FROM customers c JOIN text_places g ON g.zip = c.zip GROUP BY 1",
        # A join it cannot read as equal keys.
        "SELECT c.state, COUNT(c.id), AVG(g.lat), AVG(g.lng) FROM customers c JOIN places g ON g.zip = c.zip OR g.state = c.state GROUP BY 1",
        "SELECT c.state, COUNT(c.id), AVG(g.lat), AVG(g.lng) FROM customers c JOIN places g ON lower(g.state) = lower(c.state) GROUP BY 1",
        "SELECT c.state, COUNT(c.id), AVG(g.lat), AVG(g.lng) FROM customers c JOIN places g ON g.zip >= c.zip GROUP BY 1",
        "SELECT c.state, COUNT(c.id), AVG(g.lat), AVG(g.lng) FROM customers c JOIN places g USING (zip) GROUP BY 1",
        "SELECT c.state, COUNT(c.id), AVG(g.lat), AVG(g.lng) FROM customers c CROSS JOIN places g GROUP BY 1",
        # A name that could belong to either table.
        "SELECT c.state, COUNT(id), AVG(g.lat), AVG(g.lng) " + JOINED + "GROUP BY c.state",
        # Already one row per place, one table, or no SQL.
        "WITH g AS (SELECT zip, AVG(lat) AS lat, AVG(lng) AS lng FROM places GROUP BY zip) SELECT c.state, COUNT(c.id), AVG(g.lat), AVG(g.lng) FROM customers c JOIN g ON g.zip = c.zip GROUP BY 1",
        "SELECT state, AVG(lat), AVG(lng) FROM places GROUP BY state",
        "SELECT FROM WHERE",
        "",
    ],
)
def test_anythingElseIsLeftAsItIs(sql):
    assert onePointPerPlace(sql) == sql
