"""
mapJoins.py

A map takes its coordinates from a location table, which often holds many rows per place (every address of a postal
code). The prompts say to average it to one row per place before the join, but the model often joins the raw rows
instead. Every measured row is then repeated once per location row: sums and counts come out many times too large, or
the join is so large that the query runs past its time limit.

`onePointPerPlace` corrects such a query without a model call. It replaces the location table's name, and nothing else,
with the table averaged to one row per join key:

    JOIN "places" AS g ON g."zip" = c."zip"
    JOIN (SELECT "zip", AVG("lat") AS "lat", AVG("lng") AS "lng" FROM "places" GROUP BY "zip") AS g ON g."zip" = c."zip"

It does so only when the SELECT uses the table for nothing but the join's equal keys and AVG of one latitude and one
longitude column, so no other number can depend on its rows. A table that has one row per key already gives the same
result either way. Anything else is left as it is: a COUNT(*), a count or sum of only join keys and grouped columns (it
may count the table's rows on purpose), any other use of the table's columns, or SQL that cannot be read.
"""

__all__ = ["onePointPerPlace"]

import re

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope

_DIALECT = "duckdb"
_LATITUDE = re.compile(r"lat(itude)?$", re.IGNORECASE)
_LONGITUDE = re.compile(r"(lon|long|lng|longitude)$", re.IGNORECASE)


def onePointPerPlace(sql: str) -> str:
    """The query with each location table that would repeat the measured rows averaged to one row per join key; the
    query itself when there is none or anything is unsure."""
    try:
        edits = [edit for scope in traverse_scope(sqlglot.parse_one(sql, read=_DIALECT)) for edit in _edits(scope, sql)]
        for start, end, text in sorted(edits, reverse=True):
            sql = sql[:start] + text + sql[end:]
        return sql
    except Exception:
        # Whatever cannot be read runs as the model wrote it.
        return sql


def _edits(scope: Scope, sql: str) -> list[tuple[int, int, str]]:
    select = scope.expression
    if not isinstance(select, exp.Select) or len(scope.sources) < 2:
        return []
    joins = select.args.get("joins") or []
    if any(join.args.get("using") or join.args.get("method") for join in joins):
        return []
    outputs = set(select.named_selects)
    for column in scope.columns:
        if column.table not in scope.sources and (column.table or column.name not in outputs):
            return []
    grouped = {column.name for column in _groupColumns(select)}
    edits = []
    for name, source in scope.sources.items():
        text = _averaged(scope, name, source, grouped)
        if text is None:
            continue
        meta = source.this.meta
        start, end = meta["start"], meta["end"] + 1
        if sql[start:end].strip('"') == source.name:
            edits.append((start, end, text if source.alias else f"{text} AS {_quoted(source.name)}"))
    return edits


def _averaged(scope: Scope, name: str, source: object, grouped: set[str]) -> str | None:
    """The location table averaged to one row per join key, or None when the SELECT also uses it for something else."""
    if not isinstance(source, exp.Table) or not isinstance(source.this, exp.Identifier):
        return None
    if any(value for key, value in source.args.items() if key not in ("this", "alias")) or source.alias_column_names:
        return None
    keys, otherKeys, coordinates, notNull = [], set(), {}, set()
    for column in scope.columns:
        if column.table != name:
            continue
        value = column.parent if isinstance(column.parent, exp.Cast) else column
        parent = value.parent
        if isinstance(parent, exp.Avg):
            if isinstance(parent.parent, (exp.Filter, exp.Window)) or coordinates.setdefault(column.name, value) != value:
                return None
        elif isinstance(parent, exp.Is) and isinstance(parent.expression, exp.Null) and isinstance(parent.parent, exp.Not):
            notNull.add(column.name)
        elif value is column and (other := _equalKey(column)) is not None:
            keys.append(column.name)
            otherKeys.add(other.name)
        else:
            return None
    names = sorted(coordinates, key=lambda each: not _LATITUDE.search(each))
    if not keys or len(names) != 2 or not (_LATITUDE.search(names[0]) and _LONGITUDE.search(names[1])):
        return None
    if set(names) & set(keys) or not notNull <= {*names, *keys} or _countsJoinedRows(scope, grouped | otherKeys):
        return None
    keyList = ", ".join(_quoted(key) for key in dict.fromkeys(keys))
    averages = ", ".join(f"AVG({_bare(coordinates[each])}) AS {_quoted(each)}" for each in names)
    return f"(SELECT {keyList}, {averages} FROM {_quoted(source.name)} GROUP BY {keyList})"


def _equalKey(column: exp.Column) -> exp.Column | None:
    """The other table's column that a join requires to equal this one, when nothing but AND stands above the pair."""
    pair = column.parent
    if not isinstance(pair, exp.EQ):
        return None
    other = pair.expression if pair.this is column else pair.this
    above = pair.parent
    while isinstance(above, (exp.And, exp.Paren)):
        above = above.parent
    return other if isinstance(above, exp.Join) and isinstance(other, exp.Column) and other.table != column.table else None


def _countsJoinedRows(scope: Scope, keys: set[str]) -> bool:
    """Whether an aggregate may count the location table's own rows: one that reads no column (COUNT(*), SUM(1)), or
    only join keys and grouped columns, which say nothing about how often a row should count."""
    for aggregate in scope.find_all(exp.AggFunc):
        if isinstance(aggregate, (exp.Min, exp.Max, exp.AnyValue)) or isinstance(aggregate.this, exp.Distinct):
            continue
        if all(column.name in keys for column in aggregate.find_all(exp.Column)):
            return True
    return False


def _groupColumns(select: exp.Select) -> list[exp.Column]:
    """The columns a SELECT groups by. GROUP BY ALL, a position and an alias all name a projection without an aggregate."""
    if not select.args.get("group"):
        return []
    plain = [projection for projection in select.selects if not projection.find(exp.AggFunc)]
    return [column for node in [select.args["group"], *plain] for column in node.find_all(exp.Column)]


def _bare(value: exp.Expression) -> str:
    """The column, or its cast, without the table's alias."""
    value = value.copy()
    for column in value.find_all(exp.Column):
        column.set("table", None)
    return value.sql(dialect=_DIALECT)


def _quoted(name: str) -> str:
    return exp.to_identifier(name, quoted=True).sql(dialect=_DIALECT)
