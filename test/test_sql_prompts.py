"""The SQL chart prompts: they load and format, their worked examples are valid and run, and the chains are wired.

The worked examples are written against an invented retail schema (EXAMPLE_SCHEMAS below). The generator prompt
shows that schema exactly as `groundingText` prints it, and every example must validate, pass `checkSql`, run in
DuckDB over a few invented rows and build a chart the client can read.
"""

import datetime
import hashlib
import json
import os
import re
from decimal import Decimal

import duckdb
import pyarrow as pa
import pytest
import sqlglot
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import PromptTemplate
from langchain_core.runnables import RunnableBinding

from nubrix.components.chartBuilder import buildChart
from nubrix.components.chartContract import contractErrors
from nubrix.components.chartGuards import MAX_NAMED_POINTS, POINT_SERIES_MESSAGE
from nubrix.components.chartRequest import CATEGORY_TYPES, CHART_TYPES, ChartRequest, requiredColumns
from nubrix.components.sqlCheck import checkSql
from nubrix.components.sqlGrounding import groundingText
from nubrix.utils import readYaml

PROMPTS_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "prompts.yaml")

NEW_PROMPTS = {
    "sqlQueryRephraserAgentPrompt": {"metadata", "query", "format_instructions"},
    "parallelSqlQueryRephraserAgentPrompt": {"metadata", "query", "format_instructions"},
    "sqlChartGeneratorPrompt": {"grounding", "question", "plan"},
    "sqlChartRepairPrompt": {"grounding", "question", "plan", "previous_request", "error"},
}
OLD_PROMPTS = ("queryRephraserAgentPrompt", "parallelQueryRephraserAgentPrompt", "codeGeneratorAgentPrompt", "codeDebuggerAgentPrompt")

# sha256 of every prompt that existed before the SQL chart prompts; the old engine must keep reading them unchanged.
OLD_PROMPT_SHA256 = {
    "metadataGeneratorPrompt": "c7b0abac47efff4e4de4d692c89dee8bac9a2b7ad298ec04b77c70dd5196b5a7",
    "queryRephraserAgentPrompt": "652cedc1e0aac6f2e56cdc004759a2289fdbb58e3287e1410b686c90ee0d2c99",
    "parallelQueryRephraserAgentPrompt": "ddfd9a2632702a3489e05ec6e6c3b00796663bf9c606731a873bd7bbd56603f0",
    "codeGeneratorAgentPrompt": "6a671adf30593e5d0e47da104b13bf4604ff7e415df6c3281c41df6aa57e78f4",
    "codeDebuggerAgentPrompt": "492636fcb512ac31ab138c8346175aa99ea734b6a9fa3b03927d7f38f239abff",
    "insightGeneratorAgentPrompt": "842b034c10df6e0031c7eac4912759ed0379f36fd72005cfcf6081f60daf3539",
    "imageToInsightGeneratorPrompt": "c6e225d12b696c18857f968c5fab2496101ab136cee3c58208e2f33bbaa54dd7",
    "pdfTableExtractionPrompt": "cbcf60f9fd77cb72d4ad3b53c45a7fbbc21da36f4e3686f0655c6cc1712f35ce",
    "pdfTableMergePrompt": "33e351b750bc2b94442278e3f37ffb47219d6549a267b3cc0ab0f7f7cc9d3f4d",
    "handwrittenTableExtractionPrompt": "24811a1fe757c600c4f6f816be4e6c797422f7a7d710e772bb926b005297269d",
    "scanPageReviewPrompt": "db3e8eed1a9667726bcd5a5b2dddf8b21a2318486a6bcc3ef74841c691cd556a",
    "domainAwareKpiMappingAgentPrompt": "653f03ff0f3036e55675ca9113c3b0c0c1196c27c407609c0daefa31cf72932e",
    "dashboardNameGeneratorPrompt": "b1a771f36e133c5c323393175134b42b5294d64f30a36664d55fa1c37f578710",
    "transformationAgentPrompt": "2e5c850fecd73c32d387e0c96261a43a2a9196fcfbad2f0dab33170c97485390",
}

# Spec section 6.1, verbatim.
ENCODING_TABLE = """| chartType | encoding (column names from the query result) |
|---|---|
| `bar`, `line`, `area`, `radar` | `x`; `y`: one or more value columns (one dataset each); optional `series`: a column whose values become datasets (long form). `y` with several columns and `series` together is invalid. |
| `histogram` | `x` (bin label), `y` (count). The query computes the bins. |
| `pie`, `doughnut`, `polarArea` | `label`, `value` |
| `scatter` | `x`, `y`, optional `series` |
| `bubble` | `x`, `y`, `r`, optional `series` |
| `card` | `value`; optional `label` text (literal, not a column) |
| `table` | `columns`: ordered list (default: all result columns in query order) |
| `pivot` | `rows`: one or more columns; `columns`: one or more columns; `value`: one column. The query returns long-form, already-aggregated rows. |
| `geoMap` | `lat`, `long`; optional `label`, optional `id` |"""

# ---------------------------------------------------------------------------
# The invented example schema (generic retail tables, no real project).
# ---------------------------------------------------------------------------

EXAMPLE_SCHEMAS = {
    "orders": pa.schema(
        [
            ("order_id", pa.int64()),
            ("customer_id", pa.int64()),
            ("store_id", pa.int64()),
            ("order_date", pa.date32()),
            ("channel", pa.string()),
            ("status", pa.string()),
            ("total_amount", pa.decimal128(12, 2)),
            ("discount_amount", pa.float64()),
        ]
    ),
    "order_items": pa.schema(
        [
            ("order_id", pa.int64()),
            ("product_id", pa.int64()),
            ("quantity", pa.int32()),
            ("unit_price", pa.float64()),
        ]
    ),
    "products": pa.schema(
        [
            ("product_id", pa.int64()),
            ("product_name", pa.string()),
            ("category", pa.string()),
            ("list_price", pa.float64()),
        ]
    ),
    "customers": pa.schema(
        [
            ("customer_id", pa.int64()),
            ("full_name", pa.string()),
            ("segment", pa.string()),
            ("city", pa.string()),
            ("signup_date", pa.date32()),
        ]
    ),
    "stores": pa.schema(
        [
            ("store_id", pa.int64()),
            ("store_name", pa.string()),
            ("region", pa.string()),
            ("latitude", pa.float64()),
            ("longitude", pa.float64()),
            ("floor_area_sqm", pa.float64()),
        ]
    ),
}


def _columns(*pairs):
    return [{"name": name, "type": "object", "description": description} for name, description in pairs]


EXAMPLE_METADATA = {
    "orders": {
        "description": "One row per customer order.",
        "columns": _columns(
            ("order_id", "Unique order number."),
            ("customer_id", "Customer who placed the order."),
            ("store_id", "Store that fulfilled the order."),
            ("order_date", "Date the order was placed."),
            ("channel", "Sales channel."),
            ("status", "Order status."),
            ("total_amount", "Order value after discounts."),
            ("discount_amount", "Discount given on the order."),
        ),
        "sample_row": {
            "order_id": 1001,
            "customer_id": 17,
            "store_id": 3,
            "order_date": "2024-03-15",
            "channel": "Online",
            "status": "Delivered",
            "total_amount": 129.9,
            "discount_amount": 10.0,
        },
    },
    "order_items": {
        "description": "One row per product line on an order.",
        "columns": _columns(
            ("order_id", "Order the line belongs to."),
            ("product_id", "Product sold."),
            ("quantity", "Units sold."),
            ("unit_price", "Price per unit charged."),
        ),
        "sample_row": {"order_id": 1001, "product_id": 42, "quantity": 2, "unit_price": 59.95},
    },
    "products": {
        "description": "Product catalogue.",
        "columns": _columns(
            ("product_id", "Unique product number."),
            ("product_name", "Product name."),
            ("category", "Product category."),
            ("list_price", "Catalogue price."),
        ),
        "sample_row": {"product_id": 42, "product_name": "Desk Lamp", "category": "Home & Garden", "list_price": 59.95},
    },
    "customers": {
        "description": "One row per customer.",
        "columns": _columns(
            ("customer_id", "Unique customer number."),
            ("full_name", "Customer name."),
            ("segment", "Customer segment."),
            ("city", "City of the delivery address."),
            ("signup_date", "Date the customer signed up."),
        ),
        "sample_row": {
            "customer_id": 17,
            "full_name": "Maya Lin",
            "segment": "Consumer",
            "city": "Springfield",
            "signup_date": "2023-11-02",
        },
    },
    "stores": {
        "description": "One row per store.",
        "columns": _columns(
            ("store_id", "Unique store number."),
            ("store_name", "Store name."),
            ("region", "Sales region."),
            ("latitude", "Store latitude in degrees."),
            ("longitude", "Store longitude in degrees."),
            ("floor_area_sqm", "Sales floor area in square metres."),
        ),
        "sample_row": {
            "store_id": 3,
            "store_name": "Riverside",
            "region": "North",
            "latitude": 52.1,
            "longitude": -1.5,
            "floor_area_sqm": 850.0,
        },
    },
}


def _exampleTables() -> dict[str, pa.Table]:
    """Deterministic invented rows: an order every day of 2024 (plus some in 2023), 12 products in 5 categories.

    Dense enough that a LIMIT on a time axis or a long-form query would visibly cut data.
    """
    stores = {
        "store_id": [1, 2, 3],
        "store_name": ["Riverside", "Hilltop", "Harbour"],
        "region": ["North", "South", "North"],
        "latitude": [52.1, 50.8, 53.4],
        "longitude": [-1.5, -0.1, -3.0],
        "floor_area_sqm": [850.0, 1200.0, 640.0],
    }
    customers = {
        "customer_id": [1, 2, 3, 4, 5, 6],
        "full_name": ["Maya Lin", "Tom Reed", "Ana Ruiz", "Li Wei", "Sam Cole", "Ivy Park"],
        "segment": ["Consumer", "Corporate", "Consumer", "Small Business", "Corporate", "Consumer"],
        "city": ["Springfield", "Lakeside", "Springfield", "Hillview", "Lakeside", "Brookfield"],
        "signup_date": [datetime.date(2023, 1, 5) + datetime.timedelta(days=61 * n) for n in range(6)],
    }
    products = {
        "product_id": list(range(1, 13)),
        "product_name": [
            "Desk Lamp", "Headphones", "Garden Hose", "Puzzle", "Smart Speaker", "Football",
            "Novel", "Plant Pot", "Tablet", "Board Game", "Yoga Mat", "Cookbook",
        ],
        "category": [
            "Home & Garden", "Electronics", "Home & Garden", "Toys", "Electronics", "Sports",
            "Books", "Home & Garden", "Electronics", "Toys", "Sports", "Books",
        ],
        "list_price": [59.95, 89.0, 24.5, 15.0, 129.0, 22.0, 12.5, 18.0, 249.0, 35.0, 28.0, 21.0],
    }
    days = [datetime.date(2023, month, day) for month in range(1, 13) for day in (5, 20)]
    days += [datetime.date(2024, 1, 1) + datetime.timedelta(days=n) for n in range(366)]
    orders: dict[str, list] = {name: [] for name in EXAMPLE_SCHEMAS["orders"].names}
    items: dict[str, list] = {name: [] for name in EXAMPLE_SCHEMAS["order_items"].names}
    statuses = ["Delivered", "Shipped", "Cancelled", "Delivered", "Returned"]
    for number, day in enumerate(days):
        lines = [((number * 5) % 12 + 1, number % 3 + 1)]
        if number % 2 == 0:
            lines.append(((number * 7 + 3) % 12 + 1, 1))
        amount = sum(quantity * products["list_price"][product - 1] for product, quantity in lines)
        discount = 5.0 if number % 4 == 0 else 0.0
        orders["order_id"].append(1000 + number)
        orders["customer_id"].append(number % 6 + 1)
        orders["store_id"].append(number % 3 + 1)
        orders["order_date"].append(day)
        orders["channel"].append("In-Store" if number % 3 == 0 else "Online")
        orders["status"].append(statuses[number % 5])
        orders["total_amount"].append(Decimal(f"{amount - discount:.2f}"))
        orders["discount_amount"].append(discount)
        for product, quantity in lines:
            items["order_id"].append(1000 + number)
            items["product_id"].append(product)
            items["quantity"].append(quantity)
            items["unit_price"].append(products["list_price"][product - 1])
    data = {"orders": orders, "order_items": items, "products": products, "customers": customers, "stores": stores}
    return {name: pa.table(data[name], schema=EXAMPLE_SCHEMAS[name]) for name in EXAMPLE_SCHEMAS}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _prompts() -> dict:
    return readYaml(PROMPTS_PATH)


def _formatted(key: str) -> str:
    template = PromptTemplate.from_template(_prompts()[key])
    return template.format(**{name: f"<{name}>" for name in template.input_variables})


def _answers(text: str) -> list[dict]:
    """Every worked-example answer: a line that is a JSON object starting with "chartType"."""
    return [json.loads(line) for line in re.findall(r'^(\{"chartType".*\})\s*$', text, flags=re.MULTILINE)]


def _examples() -> list[ChartRequest]:
    return [ChartRequest.model_validate(answer) for answer in _answers(_formatted("sqlChartGeneratorPrompt"))]


def _example(chartType: str) -> ChartRequest:
    (request,) = [request for request in _examples() if request.chartType == chartType]
    return request


def _query(sql: str, tables: dict[str, pa.Table]) -> list[tuple]:
    connection = duckdb.connect()
    for name, table in tables.items():
        connection.register(name, table)
    return connection.execute(sql).fetchall()


def _hasOuterLimit(sql: str) -> bool:
    """LIMIT on the statement itself (a LIMIT inside a CTE or subquery does not count)."""
    return sqlglot.parse_one(sql, read="duckdb").args.get("limit") is not None


def _runExample(request: ChartRequest, tables: dict[str, pa.Table]) -> dict:
    checked = checkSql(request.sql, EXAMPLE_SCHEMAS)
    connection = duckdb.connect()
    for name, table in tables.items():
        connection.register(name, table)
    result = connection.execute(checked.sql).fetch_arrow_table()
    missing = [name for name in requiredColumns(request) + list(request.encoding.columns or []) if name not in result.column_names]
    assert not missing, f"{request.chartType}: result lacks {missing}; has {result.column_names}"
    assert result.num_rows > 0, f"{request.chartType}: the example returned no rows on the example data"
    chart = buildChart(request, result)
    assert contractErrors(chart) == [], f"{request.chartType}: {contractErrors(chart)}"
    return chart


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key", sorted(NEW_PROMPTS))
def test_promptsExistAndFormat(key):
    text = _prompts().get(key)
    assert isinstance(text, str) and text.strip()

    template = PromptTemplate.from_template(text)

    assert set(template.input_variables) == NEW_PROMPTS[key]
    formatted = template.format(**{name: f"<<{name}>>" for name in template.input_variables})
    for name in template.input_variables:
        assert f"<<{name}>>" in formatted


def test_oldPromptsStay():
    prompts = _prompts()
    for key in OLD_PROMPTS:
        assert isinstance(prompts.get(key), str) and prompts[key].strip()


def test_oldPromptsAreByteForByteUnchanged():
    prompts = _prompts()

    assert set(prompts) == set(OLD_PROMPT_SHA256) | set(NEW_PROMPTS)
    for key, digest in OLD_PROMPT_SHA256.items():
        assert hashlib.sha256(prompts[key].encode("utf-8")).hexdigest() == digest, key


def test_repairPromptSharesTheGeneratorRulesWordForWord():
    prompts = _prompts()
    generator = prompts["sqlChartGeneratorPrompt"]
    repair = prompts["sqlChartRepairPrompt"]

    generatorRules = generator[generator.index("## Output\n") : generator.index("\n## Worked examples\n")]
    repairRules = repair[repair.index("## Output\n") : repair.index("\n## Example\n")]

    assert len(generatorRules) > 5000
    assert repairRules == generatorRules


def test_examplesAreValidChartRequests():
    text = _formatted("sqlChartGeneratorPrompt")
    tables = _exampleTables()

    # The examples' schema is shown exactly as the real tables will be.
    assert groundingText(EXAMPLE_METADATA, EXAMPLE_SCHEMAS) in text

    answers = _answers(text)
    requests = [ChartRequest.model_validate(answer) for answer in answers]
    assert sorted(request.chartType for request in requests) == sorted(CHART_TYPES)
    for request in requests:
        _runExample(request, tables)

    repairAnswers = _answers(_formatted("sqlChartRepairPrompt"))
    assert repairAnswers
    for answer in repairAnswers:
        _runExample(ChartRequest.model_validate(answer), tables)


MONTHS_2024 = [f"2024-{month:02d}" for month in range(1, 13)]
CATEGORY_REVENUE_2024 = (
    'SELECT p."category" AS category, SUM(oi."quantity" * oi."unit_price") AS revenue FROM "order_items" AS oi '
    'JOIN "products" AS p ON p."product_id" = oi."product_id" JOIN "orders" AS o ON o."order_id" = oi."order_id" '
    "WHERE o.\"order_date\" >= DATE '2024-01-01' AND o.\"order_date\" < DATE '2025-01-01' GROUP BY ALL"
)


def test_limitCutsATimeAxisSoNoTimeAxisOrLongFormExampleUsesIt():
    tables = _exampleTables()
    # A size rule applied as LIMIT on a daily axis keeps the first 50 days and drops the rest without an error.
    daily = ChartRequest(
        chartType="line",
        title="Orders per Day",
        sql="SELECT strftime(\"order_date\", '%Y-%m-%d') AS day, COUNT(*) AS order_count FROM \"orders\" "
        "WHERE \"order_date\" >= DATE '2024-01-01' GROUP BY ALL ORDER BY day LIMIT 50",
        encoding={"x": "day", "y": ["order_count"]},
    )
    assert _runExample(daily, tables)["data"]["labels"][-1] == "2024-02-19"

    for request in _examples():
        if request.chartType in ("line", "area", "pivot") or (request.chartType in CATEGORY_TYPES and request.encoding.series):
            assert not _hasOuterLimit(request.sql), request.chartType


def test_histogramsAreNeverCutOnlyWidened():
    tables = _exampleTables()
    orders = tables["orders"]
    # Spread the order values over 0..1000, a quarter of them bunched at 500..560, so narrow bins outnumber
    # the 50-row cut and have uneven counts.
    values = [(i * 37) % 1000 if i % 4 else 500 + i % 60 for i in range(orders.num_rows)]
    spread = pa.array([Decimal(value) + Decimal("0.25") for value in values], pa.decimal128(12, 2))
    tables = {**tables, "orders": orders.set_column(orders.schema.get_field_index("total_amount"), "total_amount", spread)}
    totalOrders = _query('SELECT COUNT(*) FROM "orders" WHERE "total_amount" IS NOT NULL', tables)[0][0]
    narrow = (
        'WITH binned AS (SELECT CAST(floor("total_amount" / 5) AS INTEGER) AS bin FROM "orders" '
        'WHERE "total_amount" IS NOT NULL) SELECT bin, COUNT(*) AS order_count FROM binned GROUP BY bin'
    )
    allBins = _query(narrow + " ORDER BY bin", tables)
    assert len(allBins) > 50
    # The top-50 rule applied to a histogram: by count the bins lose their range order, by bin the upper tail goes.
    byCount = _query(narrow + " ORDER BY order_count DESC, bin LIMIT 50", tables)
    assert [row[0] for row in byCount] != sorted(row[0] for row in byCount)
    byBin = _query(narrow + " ORDER BY bin LIMIT 50", tables)
    assert sum(row[1] for row in byBin) < totalOrders

    # The rule's form: wider bins, every bin kept, in range order.
    histogram = _example("histogram")
    assert not _hasOuterLimit(histogram.sql)
    rows = _query(histogram.sql, tables)
    assert 1 < len(rows) <= 50
    assert sum(row[1] for row in rows) == totalOrders
    lows = [int(row[0].split("-")[0]) for row in rows]
    assert lows == sorted(lows)

    for key in ("sqlChartGeneratorPrompt", "sqlChartRepairPrompt"):
        text = _formatted(key)
        assert "A histogram is never cut: widen the bins so there are at most 50" in text, key
        # The top-50 cut names category axes only, never a time axis or a histogram.
        sizeRule = next(line for line in text.splitlines() if "at most 50 categories" in line)
        assert "histogram" not in sizeRule and "only when x is not a time" in sizeRule, key


def test_topCategoriesOfALongFormChartKeepEveryMonth():
    tables = _exampleTables()
    line = _example("line")
    assert line.encoding.series

    chart = _runExample(line, tables)

    top = [row[0] for row in _query(f"SELECT category FROM ({CATEGORY_REVENUE_2024}) ORDER BY revenue DESC, category LIMIT 3", tables)]
    assert chart["data"]["labels"] == MONTHS_2024
    assert sorted(dataset["label"] for dataset in chart["data"]["datasets"]) == sorted(top)
    assert all(value is not None for dataset in chart["data"]["datasets"] for value in dataset["data"])

    # The old shape: every category, cut to 50 rows. Five categories over twelve months is 60 rows, so the
    # last months lose some or all of their series.
    allCategories = (
        "SELECT strftime(date_trunc('month', o.\"order_date\"), '%Y-%m') AS month, p.\"category\" AS category, "
        'SUM(oi."quantity" * oi."unit_price") AS revenue FROM "order_items" AS oi '
        'JOIN "products" AS p ON p."product_id" = oi."product_id" JOIN "orders" AS o ON o."order_id" = oi."order_id" '
        "WHERE o.\"order_date\" >= DATE '2024-01-01' AND o.\"order_date\" < DATE '2025-01-01' "
        "GROUP BY ALL ORDER BY month, category"
    )
    assert len(_query(allCategories, tables)) == 60
    cut = _runExample(line.model_copy(update={"sql": allCategories + " LIMIT 50"}), tables)
    assert cut["data"]["labels"][-1] != "2024-12" or any(None in dataset["data"] for dataset in cut["data"]["datasets"])


def test_bubbleRadiusIsTheRawMeasure():
    tables = _exampleTables()

    chart = _runExample(_example("bubble"), tables)

    # The client scales r to a bubble size and shows the raw value in the tooltip.
    counts = _query('SELECT s."floor_area_sqm", COUNT(*) FROM "stores" AS s JOIN "orders" AS o ON o."store_id" = s."store_id" GROUP BY ALL', tables)
    points = [point for dataset in chart["data"]["datasets"] for point in dataset["data"]]
    assert sorted((point["x"], point["r"]) for point in points) == sorted(counts)


def test_shareChartsKeepTheWhole():
    tables = _exampleTables()
    total = _query('SELECT SUM("quantity" * "unit_price") FROM "order_items"', tables)[0][0]
    byProduct = (
        'SELECT p."product_name" AS product, SUM(oi."quantity" * oi."unit_price") AS revenue FROM "order_items" AS oi '
        'JOIN "products" AS p ON p."product_id" = oi."product_id" GROUP BY ALL'
    )
    doughnut = _example("doughnut")

    chart = _runExample(doughnut, tables)

    values = chart["data"]["datasets"][0]["data"]
    assert sum(values) == pytest.approx(total, abs=0.05)
    assert len(values) == 10 and chart["data"]["labels"][-1] == "Other"
    assert values[:9] == sorted(values[:9], reverse=True)
    # The old shape: the top 10 slices only. The client's percentages would then be shares of those 10.
    cut = _runExample(doughnut.model_copy(update={"sql": byProduct + " ORDER BY revenue DESC, product LIMIT 10"}), tables)
    assert sum(cut["data"]["datasets"][0]["data"]) < total - 1
    for request in _examples():
        if request.chartType in ("pie", "doughnut", "polarArea"):
            assert not _hasOuterLimit(request.sql), request.chartType


def test_pivotColumnsComeOutInOrderWhenDataIsSparse():
    tables = _exampleTables()
    sparse = _query(
        "SELECT * FROM \"orders\" WHERE NOT (\"store_id\" IN (1, 3) AND \"order_date\" BETWEEN DATE '2024-01-01' AND DATE '2024-03-31')",
        tables,
    )
    names = EXAMPLE_SCHEMAS["orders"].names
    tables["orders"] = pa.table({name: [row[index] for row in sparse] for index, name in enumerate(names)}, schema=EXAMPLE_SCHEMAS["orders"])
    pivot = _example("pivot")

    chart = _runExample(pivot, tables)

    # The backend recovers the column order whichever key the query sorts first.
    assert list(chart["data"]) == ["Q1", "Q2", "Q3", "Q4"]
    rowsFirst = pivot.sql.replace("ORDER BY order_quarter, region", "ORDER BY region, order_quarter")
    assert rowsFirst != pivot.sql
    assert list(_runExample(pivot.model_copy(update={"sql": rowsFirst}), tables)["data"]) == ["Q1", "Q2", "Q3", "Q4"]


def test_tablesReturnEveryMatchingRow():
    tables = _exampleTables()
    table = _example("table")

    chart = _runExample(table, tables)

    assert not _hasOuterLimit(table.sql)
    assert len(chart["data"]) == _query('SELECT COUNT(DISTINCT "customer_id") FROM "orders"', tables)[0][0]
    for key in NEW_PROMPTS:
        assert "100 unless" not in _prompts()[key], key


def _withoutRows(tables: dict[str, pa.Table], name: str, where: str) -> dict[str, pa.Table]:
    connection = duckdb.connect()
    for tableName, table in tables.items():
        connection.register(tableName, table)
    kept = connection.execute(f'SELECT * FROM "{name}" WHERE NOT ({where})').fetch_arrow_table().cast(EXAMPLE_SCHEMAS[name])
    return {**tables, name: kept}


def test_examplesGiveTheSameChartWhateverTheRowOrder():
    tables = _exampleTables()
    reversedTables = {name: table.take(list(range(table.num_rows - 1, -1, -1))) for name, table in tables.items()}
    requests = _examples() + [ChartRequest.model_validate(answer) for answer in _answers(_formatted("sqlChartRepairPrompt"))]

    for request in requests:
        assert _runExample(request, tables) == _runExample(request, reversedTables), request.chartType


def test_missingPeriodsAreFilledWithZero():
    tables = _withoutRows(_exampleTables(), "orders", "month(\"order_date\") = 6 AND year(\"order_date\") = 2024")

    for chartType in ("line", "area"):
        chart = _runExample(_example(chartType), tables)
        assert chart["data"]["labels"] == MONTHS_2024, chartType
        june = MONTHS_2024.index("2024-06")
        for dataset in chart["data"]["datasets"]:
            assert dataset["data"][june] is not None, chartType

    # Without a grid of periods, a month with no orders disappears from the axis.
    plain = ChartRequest(
        chartType="line",
        title="Monthly Revenue",
        sql="SELECT strftime(\"order_date\", '%Y-%m') AS month, SUM(\"total_amount\") AS revenue FROM \"orders\" "
        "WHERE year(\"order_date\") = 2024 GROUP BY ALL ORDER BY month",
        encoding={"x": "month", "y": ["revenue"]},
    )
    assert "2024-06" not in _runExample(plain, tables)["data"]["labels"]


def test_geoMapSkipsUnreadableCoordinates():
    tables = _exampleTables()
    stores = tables["stores"]
    textual = stores.set_column(
        stores.schema.get_field_index("latitude"), "latitude", pa.array(["52.1", "", "53.4"], pa.string())
    )
    geoMap = _example("geoMap")

    chart = _runExample(geoMap, {**tables, "stores": textual})

    assert sorted(point["id"] for point in chart["map"]["data"]["points"]) == ["1", "3"]


@pytest.mark.parametrize("key", ["sqlChartGeneratorPrompt", "sqlChartRepairPrompt"])
def test_chartPromptsNameTheTimestampTypesAndAllowOtherFunctions(key):
    text = _formatted(key)

    assert "TIMESTAMP_S, TIMESTAMP_MS, TIMESTAMP_NS and TIMESTAMP WITH TIME ZONE are ordinary timestamps" in text
    assert "use only the DuckDB functions" not in text
    assert re.search(r"(?<!TRY_)CAST them AS DOUBLE", text) is None


def test_seriesOrderByTotalRunsAndPutsTheBiggestCategoryFirst():
    rule = "aggregate in a CTE, then ORDER BY SUM(m) OVER (PARTITION BY x) DESC, x, series"
    for key in ("sqlChartGeneratorPrompt", "sqlChartRepairPrompt"):
        assert rule in _formatted(key), key

    sql = (
        'WITH t AS (SELECT p."category" AS category, o."channel" AS channel, '
        'SUM(oi."quantity" * oi."unit_price") AS revenue FROM "order_items" AS oi '
        'JOIN "orders" AS o ON o."order_id" = oi."order_id" '
        'JOIN "products" AS p ON p."product_id" = oi."product_id" GROUP BY ALL) '
        "SELECT category, channel, revenue FROM t "
        "ORDER BY SUM(revenue) OVER (PARTITION BY category) DESC, category, channel"
    )
    checkSql(sql, EXAMPLE_SCHEMAS)
    rows = _query(sql, _exampleTables())

    totals: dict[str, float] = {}
    for category, _channel, revenue in rows:
        totals[category] = totals.get(category, 0.0) + float(revenue)
    order = list(dict.fromkeys(category for category, _channel, _revenue in rows))
    assert order == sorted(totals, key=lambda category: (-totals[category], category))
    assert len(order) == 5
    assert order != sorted(order)  # the total order is not the alphabetical one on this data


PINNED_TODAYS = [
    datetime.date(*day)
    for day in (
        (2024, 2, 29),  # leap day
        (2024, 3, 1),
        (2024, 3, 31),
        (2024, 4, 1),  # quarter start
        (2024, 5, 15),  # a Wednesday
        (2024, 5, 19),  # a Sunday
        (2024, 5, 20),  # a Monday
        (2024, 12, 31),
        (2025, 1, 1),
        (2023, 1, 1),  # a Sunday whose week starts in 2022
        (2024, 1, 1),  # a Monday
        (2025, 3, 1),
    )
]
PERIOD_COLUMN_TYPES = ("DATE", "TIMESTAMP", "TIMESTAMP_NS", "TIMESTAMPTZ")
PERIOD_UNITS = {"week": (1, "WEEK"), "month": (1, "MONTH"), "quarter": (3, "MONTH"), "year": (1, "YEAR")}
RELATIVE_PHRASES = (
    [f"last {days} days" for days in (1, 7, 30, 90)]
    + [f"this {unit}" for unit in PERIOD_UNITS]
    + [f"last {unit}" for unit in PERIOD_UNITS]
    + [f"last 3 {unit}s" for unit in PERIOD_UNITS]
)


def _periodRule(phrase: str) -> str:
    """The SQL condition the prompt's rule line gives for a relative-period phrase (the same in both chart prompts)."""
    lines = []
    for key in ("sqlChartGeneratorPrompt", "sqlChartRepairPrompt"):
        match = re.search(r'^\s*- "' + re.escape(phrase) + r'"[^\n]*?\): (.+)$', _formatted(key), flags=re.MULTILINE)
        assert match, (key, phrase)
        lines.append(match.group(1).strip())
    assert lines[0] == lines[1], phrase
    return lines[0]


def _periodCondition(phrase: str) -> str:
    """The condition for a phrase, derived from the rule lines the way the rule says (week, quarter = 3 months, year)."""
    words = phrase.split()
    if words[-1] == "days":
        # The rule's 30 days start 29 days before today.
        return _periodRule("last 30 days").replace("CURRENT_DATE - 29", f"CURRENT_DATE - {int(words[1]) - 1}")
    unit = words[-1].removesuffix("s")
    count = int(words[1]) if len(words) == 3 else 1
    rule = {"this": "this month", "last": "last month" if count == 1 and len(words) == 2 else "last 6 months"}[words[0]]
    multiple, name = PERIOD_UNITS[unit]
    condition = _periodRule(rule).replace("'month'", f"'{unit}'")
    return re.sub(r"INTERVAL \d+ MONTH", f"INTERVAL {count * multiple} {name}", condition)


def _periodBounds(phrase: str, today: datetime.date) -> tuple[datetime.date, datetime.date]:
    """First and last day of a phrase's period, from the Python calendar (weeks start on Monday)."""

    def start(day: datetime.date, unit: str) -> datetime.date:
        if unit == "week":
            return day - datetime.timedelta(days=day.weekday())
        months = {"month": 1, "quarter": 3, "year": 12}[unit]
        return datetime.date(day.year, (day.month - 1) // months * months + 1, 1)

    def back(first: datetime.date, unit: str, count: int) -> datetime.date:
        if unit == "week":
            return first - datetime.timedelta(weeks=count)
        index = first.year * 12 + first.month - 1 - {"month": 1, "quarter": 3, "year": 12}[unit] * count
        return datetime.date(index // 12, index % 12 + 1, 1)

    words = phrase.split()
    if words[-1] == "days":
        return today - datetime.timedelta(days=int(words[1]) - 1), today
    unit = words[-1].removesuffix("s")
    if words[0] == "this":
        return start(today, unit), today
    count = int(words[1]) if len(words) == 3 else 1
    current = start(today, unit)
    return back(current, unit, count), current - datetime.timedelta(days=1)


@pytest.fixture(scope="module")
def periodRows():
    """Every day 2019-2026 at 00:00 and 23:30, as DATE, TIMESTAMP, TIMESTAMP_NS and TIMESTAMPTZ (UTC session)."""
    connection = duckdb.connect()
    connection.execute("SET TimeZone = 'UTC'")
    connection.execute(
        "CREATE TABLE period_rows AS SELECT CAST(g AS DATE) AS d, CAST(g AS DATE) AS c_date, "
        "CAST(g + o AS TIMESTAMP) AS c_timestamp, CAST(g + o AS TIMESTAMP_NS) AS c_timestamp_ns, "
        "CAST(CAST(g + o AS TIMESTAMP) AS TIMESTAMPTZ) AS c_timestamptz "
        "FROM generate_series(TIMESTAMP '2019-01-01', TIMESTAMP '2026-12-31', INTERVAL 1 DAY) AS t(g) "
        "CROSS JOIN (VALUES (INTERVAL 0 MINUTE), (INTERVAL 1410 MINUTE)) AS v(o)"
    )
    yield connection
    connection.close()


@pytest.mark.parametrize("phrase", RELATIVE_PHRASES)
def test_relativePeriodsCountBackFromToday(phrase, periodRows):
    condition = _periodCondition(phrase)
    # Today comes from the database at run time, so a refreshed chart moves forward.
    assert "CURRENT_DATE" in condition
    assert re.search(r"DATE '\d", condition) is None
    # A half-open range on the raw column, so the filter can reach the scan.
    assert "CAST(" not in condition
    onOrders = condition.replace('"col"', '"order_date"')
    checkSql(f'SELECT COUNT(*) AS order_count FROM "orders" WHERE {onOrders}', EXAMPLE_SCHEMAS)

    for today in PINNED_TODAYS:
        first, last = _periodBounds(phrase, today)
        span = (last - first).days + 1
        pinned = condition.replace("CURRENT_DATE", f"DATE '{today.isoformat()}'")
        for columnType in PERIOD_COLUMN_TYPES:
            where = pinned.replace('"col"', "c_" + columnType.lower())
            row = periodRows.execute(f"SELECT MIN(d), MAX(d), COUNT(DISTINCT d), COUNT(*) FROM period_rows WHERE {where}").fetchone()
            assert row == (first, last, span, 2 * span), (phrase, today, columnType)


def test_relativePeriodRangesMatchTheCastFormOnTimestampTzUnderUtc():
    connection = duckdb.connect()
    connection.execute("SET TimeZone = 'UTC'")
    connection.execute(
        'CREATE TABLE tz_rows AS SELECT CAST(g + o AS TIMESTAMPTZ) AS "col" '
        "FROM generate_series(CAST(CURRENT_DATE - 1500 AS TIMESTAMP), CAST(CURRENT_DATE + 10 AS TIMESTAMP), INTERVAL 1 DAY) AS t(g) "
        "CROSS JOIN (VALUES (INTERVAL 0 MINUTE), (INTERVAL 1410 MINUTE)) AS v(o)"
    )
    for phrase in RELATIVE_PHRASES:
        condition = _periodCondition(phrase)
        castForm = condition.replace('"col"', 'CAST("col" AS DATE)').replace("< CURRENT_DATE + 1", "<= CURRENT_DATE")
        ranged = connection.execute(f'SELECT "col" FROM tz_rows WHERE {condition} ORDER BY 1').fetchall()
        cast = connection.execute(f'SELECT "col" FROM tz_rows WHERE {castForm} ORDER BY 1').fetchall()
        assert ranged and ranged == cast, phrase
    connection.close()


def test_soFarAndToDateApplyToEveryUnit():
    rule = next(
        line for line in _formatted("sqlChartGeneratorPrompt").splitlines() if line.strip().startswith('- "this month"')
    )
    for words in ('"year to date"', '"this week so far"', "any unit"):
        assert words in rule, words


@pytest.mark.parametrize("key", sorted(NEW_PROMPTS))
def test_noPromptAnchorsPeriodsOnTheData(key):
    text = _prompts()[key]

    assert "latest date" not in text and "latest 'order_date'" not in text
    assert "count back from today" in text


@pytest.mark.parametrize("key", ["sqlChartGeneratorPrompt", "sqlChartRepairPrompt"])
def test_relativePeriodTitlesNameThePeriodNotDates(key):
    text = _formatted(key)

    assert "Weeks start on Monday" in text
    assert "never the computed dates" in text


@pytest.mark.parametrize("key", ["sqlChartGeneratorPrompt", "sqlChartRepairPrompt"])
def test_chartPromptsCarryTheEncodingTable(key):
    assert ENCODING_TABLE in _formatted(key)


def _exampleSql() -> list[str]:
    repair = [ChartRequest.model_validate(answer) for answer in _answers(_formatted("sqlChartRepairPrompt"))]
    return [request.sql for request in _examples() + repair[-1:]]


def test_examplesQuoteEverySchemaTableAndColumn():
    columns = {name: set(schema.names) for name, schema in EXAMPLE_SCHEMAS.items()}

    for sql in _exampleSql():
        tree = sqlglot.parse_one(sql, read="duckdb")
        aliases: dict[str, str] = {}
        for table in tree.find_all(sqlglot.exp.Table):
            if table.name in columns:
                assert table.this.quoted, (table.name, sql)
                aliases[table.alias_or_name] = table.name
        for column in tree.find_all(sqlglot.exp.Column):
            if column.table in aliases:
                assert column.name in columns[aliases[column.table]], (column.sql(), sql)
                assert column.this.quoted, (column.sql(), sql)


def test_examplesNeverUsePivotAndReadOnlyTheirTables():
    for sql in _exampleSql():
        tree = sqlglot.parse_one(sql, read="duckdb")
        assert not list(tree.find_all(sqlglot.exp.Pivot)), sql
        checkSql(sql, EXAMPLE_SCHEMAS)


def test_examplesMatchTypedTextWhateverItsCase():
    tables = _exampleTables()
    products = tables["products"]
    index = products.schema.get_field_index("category")
    shouting = products.set_column(
        index, "category", pa.array([value.upper() for value in products.column("category").to_pylist()], pa.string())
    )

    bar = _example("bar")
    chart = _runExample(bar, tables)

    assert chart["data"]["labels"]
    assert _runExample(bar, {**tables, "products": shouting}) == chart


@pytest.mark.parametrize("key", sorted(NEW_PROMPTS))
def test_sqlPromptsMentionNoPython(key):
    text = _prompts()[key].lower()

    for word in ("fetch_data", "polars", "pandas", "print(", "final_df", "python"):
        assert word not in text, word


@pytest.mark.parametrize("key", ["sqlQueryRephraserAgentPrompt", "parallelSqlQueryRephraserAgentPrompt"])
def test_sqlRephrasersNameEveryChartType(key):
    text = _prompts()[key]

    for chartType in CHART_TYPES:
        assert f"`{chartType}`" in text, chartType


@pytest.mark.parametrize("key", ["sqlQueryRephraserAgentPrompt", "parallelSqlQueryRephraserAgentPrompt"])
def test_sqlRephrasersAddOtherToANamedSliceCountOnlyWhenAsked(key):
    text = _prompts()[key]

    assert (
        "When the user names how many slices to show, plan only those; add 'Other' only when the user asks for the rest "
        "(\"the top 5, then the rest as Other\")."
    ) in text


def test_rephraserTakesAPromptKey(monkeypatch):
    from nubrix.components import queryRephraser

    prompts = _prompts()
    reply = '{"rephrasedOutput": "Bar chart of revenue by category.", "doubt": null}'
    monkeypatch.setattr(queryRephraser, "getGenaiLlm", lambda *args, **kwargs: FakeListChatModel(responses=[reply]))
    cases = (
        (queryRephraser.QueryRephaser, "queryRephraserAgentPrompt", "sqlQueryRephraserAgentPrompt"),
        (queryRephraser.ParallelQueryRephaser, "parallelQueryRephraserAgentPrompt", "parallelSqlQueryRephraserAgentPrompt"),
    )
    for rephraserClass, defaultKey, sqlKey in cases:
        assert rephraserClass().getQueryRephraserChain().first.template == prompts[defaultKey]
        assert rephraserClass(promptKey=sqlKey).getQueryRephraserChain().first.template == prompts[sqlKey]

    sqlChain = queryRephraser.QueryRephaser(promptKey="sqlQueryRephraserAgentPrompt").getQueryRephraserChain()
    assert sqlChain.invoke({"metadata": "{}", "query": "revenue by category"}) == {
        "rephrasedOutput": "Bar chart of revenue by category.",
        "doubt": None,
    }
    parallelChain = queryRephraser.ParallelQueryRephaser(promptKey="parallelSqlQueryRephraserAgentPrompt").getQueryRephraserChain()
    assert parallelChain.invoke({"metadata": "{}", "query": "revenue by category"}) == {
        "rephrasedOutput": "Bar chart of revenue by category."
    }


def test_jsonOutputSetsTheResponseMimeType(monkeypatch):
    from langchain_google_genai import ChatGoogleGenerativeAI

    from nubrix.components import llmChainFactory

    llm = ChatGoogleGenerativeAI(model="gemini-3.5-flash-lite", api_key="test-key")
    monkeypatch.setattr(llmChainFactory, "getGenaiLlm", lambda *args, **kwargs: llm)
    sent = {}

    def generateContent(**request):
        sent.update(request)
        raise RuntimeError("stop before the network")

    monkeypatch.setattr(llm.client.models, "generate_content", generateContent)

    chain = llmChainFactory.buildLlmChain("SQLCHARTGENERATOR", "sqlChartGeneratorPrompt", jsonOutput=True)
    bindings = [step for step in chain.steps if isinstance(step, RunnableBinding)]
    assert [binding.kwargs for binding in bindings] == [{"response_mime_type": "application/json"}]
    assert isinstance(chain.steps[-1], StrOutputParser)
    with pytest.raises(Exception):
        chain.invoke({"grounding": "g", "question": "q", "plan": "p"})
    assert sent["config"].response_mime_type == "application/json"
    # The cached model instance is not changed for other chains.
    assert llm.response_mime_type is None

    plain = llmChainFactory.buildLlmChain("SQLCHARTREPAIR", "sqlChartRepairPrompt")
    assert not [step for step in plain.steps if isinstance(step, RunnableBinding)]
    sent.clear()
    with pytest.raises(Exception):
        plain.invoke({"grounding": "g", "question": "q", "plan": "p", "previous_request": "r", "error": "e"})
    assert sent["config"].response_mime_type is None


def test_jsonOutputChainReturnsText(monkeypatch):
    from nubrix.components import llmChainFactory

    reply = '{"chartType": "card", "title": "t", "sql": "SELECT 1 AS n", "encoding": {"value": "n"}}'
    monkeypatch.setattr(llmChainFactory, "getGenaiLlm", lambda *args, **kwargs: FakeListChatModel(responses=[reply]))

    chain = llmChainFactory.buildLlmChain("SQLCHARTGENERATOR", "sqlChartGeneratorPrompt", jsonOutput=True)

    assert chain.invoke({"grounding": "g", "question": "q", "plan": "p"}) == reply


def test_sqlChartSectionsUseFlashLite():
    from nubrix.utils import getConfig

    config = getConfig(os.path.join(os.path.dirname(PROMPTS_PATH), "config.ini"))
    for section in ("SQLCHARTGENERATOR", "SQLCHARTREPAIR"):
        assert config.get(section, "model") == "gemini-3.5-flash-lite"


# ---------------------------------------------------------------------------
# Rules added after the private evaluation (fix round 2)
# ---------------------------------------------------------------------------

CHART_PROMPT_KEYS = ["sqlChartGeneratorPrompt", "sqlChartRepairPrompt"]

# One key sentence per rule; the generator and the repair prompt both carry it (the shared sections are word for word).
EVALUATION_RULE_SENTENCES = {
    "numberLabelsStayNumbers": "Never CAST a number to VARCHAR for a label (an x value, a slice label, a pivot row or column).",
    "tableMeasuresStayNumbers": "In a table, keep counts, amounts and other measures numeric.",
    "tableYearsAndCodesAreText": (
        'A year, an id or a code in a table is text, because the client shows a number cell with thousands separators '
        '(the year 2016 as "2,016"): CAST it AS VARCHAR under a new name that no ORDER BY or GROUP BY uses for the '
        'source column, such as CAST(o."order_id" AS VARCHAR) AS order_ref. When you sort by that column, ORDER BY the '
        "source column, never by its text; with GROUP BY ALL, ORDER BY an aggregate of the source column, such as "
        'MIN(year(o."order_date")).'
    ),
    "wholeDoublesAreIntegers": 'CAST a DOUBLE that holds whole numbers AS BIGINT, so "3" does not show as "3.0".',
    "noAliasOfASortedSourceColumn": "Never alias a computed column with the name of a source column that ORDER BY or GROUP BY also uses",
    "seriesGroupsPoints": 'With more than 10 points, never give every row its own series value: when each row is its own point (one point per product or per month), leave "series" out.',
    "smallChartsMayNameEachPoint": "With at most 10 points you may give each point its own series value to name it in the legend (4 regions, one point each); it is never required.",
    "mapLabelIsWhatTheUserAsks": '"labelled with the postal code" means the code alone',
    "joinOnAKeyThatIsUniqueOnOneSide": "join on a key that identifies one row on at least one side.",
    "aggregateTheManySideFirst": "first aggregate it to one row per key in a CTE, then join the CTE.",
    "averageOverWhatTheQuestionNames": (
        '"Average review score", "average item price" or "average freight per order item" averages the review or item '
        "rows themselves, also when they are grouped by state or status."
    ),
    "perOrderTotalsBeforeAveraging": '"Average payment value per order" or "average order value" totals each order once, then averages those totals.',
    "carrySumAndCountThroughTheCte": "put SUM(x) AS x_sum and COUNT(x) AS x_count in the CTE instead of AVG(x), and divide at the end with SUM(x_sum) / NULLIF(SUM(x_count), 0)",
    "namedSliceCount": "keep that many named slices and put 'Other' after them: rn <= N OR n <= N + 1.",
    "namedSliceCountAlone": (
        "When it names how many and not the rest (\"the 6 categories with the most items\"), show only those N slices: "
        "ORDER BY the measure DESC, then the label, LIMIT N, with no 'Other' slice."
    ),
    "measureWhatTheQuestionNames": "aggregates that table by region, not only the rows that also match another table.",
    "countEveryEntity": "LEFT JOIN a table some of them lack (orders with no payment), so they still count.",
    "fixedLabelOrder": "DuckDB 1.3 refuses ORDER BY CASE <alias> ... together with GROUP BY ALL",
    "fixedLabelOrderForms": 'Use GROUP BY 1 (the label\'s position in SELECT) with that ORDER BY CASE, or keep GROUP BY ALL and ORDER BY an aggregate of the source column, such as ORDER BY MIN(hour("ts")), which needs no extra output column.',
    "noSourceColumnInSelect": "Never add the column a label is computed from to SELECT: that splits each label into many rows.",
    "calendarDayComparison": 'compare CAST("a" AS DATE) with CAST("b" AS DATE), not the timestamps',
}


@pytest.mark.parametrize("key", CHART_PROMPT_KEYS)
@pytest.mark.parametrize("rule", sorted(EVALUATION_RULE_SENTENCES))
def test_evaluationRulesAreInBothChartPrompts(key, rule):
    assert EVALUATION_RULE_SENTENCES[rule] in _formatted(key)


@pytest.mark.parametrize("key", CHART_PROMPT_KEYS)
def test_theLabelRuleAgreesWithTheEngineGuardAndLeavesTableCellsToTheirOwnRule(key):
    text = _formatted(key)
    rule = next(line for line in text.splitlines() if line.startswith("- Keep a numeric label"))

    # The engine sends a bare number-to-text cast of a label back for repair, ids included, and keeps the row order.
    assert "table cell" not in rule
    assert "when it is an id" not in rule
    assert "sorts it as a number" not in rule
    assert "keeps the query's row order" in rule
    assert "Never CAST a number to VARCHAR for a label or a table cell." not in text


@pytest.mark.parametrize("key", CHART_PROMPT_KEYS)
def test_theScatterSeriesRuleAgreesWithTheEngineGuard(key):
    """The engine keeps a series per point up to MAX_NAMED_POINTS points and sends more back for repair."""
    rule = next(line for line in _formatted(key).splitlines() if line.startswith('- scatter and bubble "series"'))

    assert f"With at most {MAX_NAMED_POINTS} points you may give each point its own series value" in rule
    assert f"With more than {MAX_NAMED_POINTS} points, never give every row its own series value" in rule
    assert "Never give every row its own series value." not in rule
    # The repair message names the same limit and never invites dropping rows to get under it.
    assert f"There are more than {MAX_NAMED_POINTS} points" in POINT_SERIES_MESSAGE
    assert f"Leave `series` out and keep every row: never drop rows to get down to {MAX_NAMED_POINTS} points." in POINT_SERIES_MESSAGE


@pytest.mark.parametrize("key", CHART_PROMPT_KEYS)
def test_theTableRuleNeverAsksToSortByTheCastColumn(key):
    rule = next(line for line in _formatted(key).splitlines() if line.startswith("- In a table, keep counts"))

    assert "and sort by the source column" not in rule
    assert "When you sort by that column, ORDER BY the source column" in rule


def test_repairBinderBulletNamesTheLabelOrderForms():
    repair = _formatted("sqlChartRepairPrompt")
    bullet = next(line for line in repair.splitlines() if line.startswith("- Binder errors"))

    assert "GROUP BY 1" in bullet and 'ORDER BY an aggregate such as MIN(hour("ts"))' in bullet and "never add the column the label is computed from" in bullet


def test_textLabelsBuiltFromPartsStayAllowed():
    text = _formatted("sqlChartGeneratorPrompt")

    assert "'Q' || CAST(quarter(\"col\") AS VARCHAR)" in text
    assert "A text label is right only when it joins parts into one string" in text


def test_scatterExampleStillGroupsProductsByCategory():
    request = _example("scatter")

    assert request.encoding.series == "category"


def test_sqlRephraserAsksWhichMeasureWhenNoneIsNamed():
    text = _prompts()["sqlQueryRephraserAgentPrompt"]
    gate = '| The question names or implies no measure and no subject to list or map (a table, records, places) ("How are we doing?", "Show me something interesting", "Give me an overview") | YES → Ask which measure and which period |'

    assert gate in text
    assert "| The question asks to show a table, list records or map places, with no measure | NO → Execute" in text
    assert "#### Example 6: No Measure Named" in text
    assert "**User Query:** \"How are we doing?\"" in text
    assert "When in doubt about whether to doubt → EXECUTE" in text
    assert "NO → Pick the more likely one and execute" in text


def test_parallelRephraserIsUnchangedByTheMeasureRule():
    assert "No Measure Named" not in _prompts()["parallelSqlQueryRephraserAgentPrompt"]


# DuckDB facts the rules rely on, pinned on the version the backend runs.

HOUR_EVENTS = [
    (datetime.datetime(2024, 1, 1, 3), 1),
    (datetime.datetime(2024, 1, 1, 9), 2),
    (datetime.datetime(2024, 1, 1, 14), 3),
    (datetime.datetime(2024, 1, 1, 21), 4),
    (datetime.datetime(2024, 1, 2, 22), 5),
]
PART_OF_DAY = """CASE WHEN hour("ts") < 6 THEN 'night' WHEN hour("ts") < 12 THEN 'morning' WHEN hour("ts") < 18 THEN 'afternoon' ELSE 'evening' END"""
PART_ORDER = "CASE part WHEN 'night' THEN 1 WHEN 'morning' THEN 2 WHEN 'afternoon' THEN 3 ELSE 4 END"


def _eventsConnection() -> duckdb.DuckDBPyConnection:
    connection = duckdb.connect()
    connection.register("events", pa.table({"ts": pa.array([row[0] for row in HOUR_EVENTS], pa.timestamp("us")), "id": [row[1] for row in HOUR_EVENTS]}))
    return connection


def test_duckdbVersionIsThePinnedOne():
    assert duckdb.__version__ == "1.3.2"


def test_groupByAllWithOrderByCaseOnAnAliasIsABinderError():
    sql = f'SELECT {PART_OF_DAY} AS part, COUNT(*) AS n FROM events GROUP BY ALL ORDER BY {PART_ORDER}'

    with pytest.raises(duckdb.BinderException, match="must appear in the GROUP BY clause"):
        _eventsConnection().execute(sql).fetchall()


def test_labelsInAFixedOrderRunWithGroupByOneOrAnAggregateSortKey():
    groupByOne = f'SELECT {PART_OF_DAY} AS part, COUNT(*) AS n FROM events GROUP BY 1 ORDER BY {PART_ORDER}'
    sortKey = f'SELECT {PART_OF_DAY} AS part, COUNT(*) AS n FROM events GROUP BY ALL ORDER BY MIN(hour("ts"))'
    connection = _eventsConnection()

    assert connection.execute(groupByOne).fetchall() == [("night", 1), ("morning", 1), ("afternoon", 1), ("evening", 2)]
    assert connection.execute(sortKey).fetchall() == [("night", 1), ("morning", 1), ("afternoon", 1), ("evening", 2)]


def test_aliasingACastWithTheSourceNameAndOrderingByItSortsAsText():
    connection = duckdb.connect()
    connection.register("bins", pa.table({"n": [1, 2, 10, 11]}))

    asText = connection.execute('SELECT CAST("n" AS VARCHAR) AS n, COUNT(*) AS c FROM bins GROUP BY "n" ORDER BY "n"').fetchall()
    asNumber = connection.execute('SELECT "n" AS n, COUNT(*) AS c FROM bins GROUP BY "n" ORDER BY "n"').fetchall()

    assert [row[0] for row in asText] == ["1", "10", "11", "2"]
    assert [row[0] for row in asNumber] == [1, 2, 10, 11]


def test_aTableCellCastToTextUnderANewNameSortsByItsSourceColumn():
    connection = duckdb.connect()
    connection.register("orders", pa.table({"order_id": [2, 10, 9, 100], "amount": [1.0, 2.0, 3.0, 4.0]}))
    connection.register(
        "sales", pa.table({"order_date": pa.array([datetime.date(year, 1, 1) for year in (2016, 2009, 2016, 2010)], pa.date32()), "amount": [1.0, 2.0, 3.0, 4.0]})
    )

    listing = connection.execute('SELECT CAST(o."order_id" AS VARCHAR) AS order_ref, o."amount" AS amount FROM "orders" AS o ORDER BY o."order_id"').fetchall()
    assert [row[0] for row in listing] == ["2", "9", "10", "100"]

    grouped = 'SELECT CAST(year(o."order_date") AS VARCHAR) AS order_year, SUM(o."amount") AS total FROM "sales" AS o GROUP BY ALL'
    with pytest.raises(duckdb.BinderException, match="must appear in the GROUP BY clause"):
        connection.execute(grouped + ' ORDER BY year(o."order_date")').fetchall()
    rows = connection.execute(grouped + ' ORDER BY MIN(year(o."order_date"))').fetchall()
    assert rows == [("2009", 2.0), ("2010", 4.0), ("2016", 4.0)]


def test_otherSliceNeedsANumericLabelCastToText():
    connection = duckdb.connect()
    connection.register("slices", pa.table({"yr": list(range(2000, 2012)), "m": [1.0] * 12}))
    ranked = "WITH ranked AS (SELECT yr, m, row_number() OVER (ORDER BY m DESC, yr) AS rn, COUNT(*) OVER () AS n FROM slices)"
    bare = ranked + " SELECT CASE WHEN rn <= 9 OR n <= 10 THEN yr ELSE 'Other' END AS label, SUM(m) AS m FROM ranked GROUP BY ALL ORDER BY MIN(rn)"
    cast = ranked + " SELECT CASE WHEN rn <= 9 OR n <= 10 THEN CAST(yr AS VARCHAR) ELSE 'Other' END AS label, SUM(m) AS m FROM ranked GROUP BY ALL ORDER BY MIN(rn)"

    with pytest.raises(duckdb.ConversionException):
        connection.execute(bare).fetchall()
    rows = connection.execute(cast).fetchall()
    assert rows[0] == ("2000", 1.0) and rows[-1] == ("Other", 3.0)


def test_theNamedSliceCountKeepsThatManySlicesThenOther():
    connection = duckdb.connect()
    connection.register("slices", pa.table({"label": list("abcdefgh"), "m": [8.0, 7.0, 6.0, 5.0, 4.0, 3.0, 2.0, 1.0]}))
    ranked = "WITH ranked AS (SELECT label, m, row_number() OVER (ORDER BY m DESC, label) AS rn, COUNT(*) OVER () AS n FROM slices)"
    sql = ranked + " SELECT CASE WHEN rn <= 5 OR n <= 6 THEN label ELSE 'Other' END AS label, SUM(m) AS m FROM ranked GROUP BY ALL ORDER BY MIN(rn)"
    rows = connection.execute(sql).fetchall()
    assert [label for label, _ in rows] == ["a", "b", "c", "d", "e", "Other"] and rows[-1][1] == 6.0


def test_carriedSumAndCountGiveTheRowAverageWhereAnAverageOfAveragesDoesNot():
    connection = duckdb.connect()
    # Order 1 has three reviews, order 2 has one: the row average is 2.0, the average of per-order averages 3.0.
    connection.register("reviews", pa.table({"order_id": [1, 1, 1, 2], "score": [1.0, 1.0, 1.0, 5.0]}))
    perOrder = "WITH per_order AS (SELECT order_id, SUM(score) AS score_sum, COUNT(score) AS score_count, AVG(score) AS score_avg FROM reviews GROUP BY order_id)"
    carried = connection.execute(perOrder + " SELECT SUM(score_sum) / NULLIF(SUM(score_count), 0) FROM per_order").fetchone()[0]
    averaged = connection.execute(perOrder + " SELECT AVG(score_avg) FROM per_order").fetchone()[0]
    assert (carried, averaged) == (2.0, 3.0)


def test_theGeoMapExampleAsksForTheLabelItShows():
    text = _formatted("sqlChartGeneratorPrompt")
    assert "Question: Map our stores, each labelled with the store name and its 2024 revenue" in text


def test_slicesRuleAndLabelRuleAgreeOnTheOtherSlice():
    for key in CHART_PROMPT_KEYS:
        text = _formatted(key)

        assert "when it shares a column with text, as in the 'Other' slice (CAST it AS VARCHAR inside that CASE)" in text
        assert "a numeric label must be CAST AS VARCHAR inside that CASE" in text


def test_noExampleAliasesAComputedColumnWithASortedSourceColumnName():
    sourceNames = {name for schema in EXAMPLE_SCHEMAS.values() for name in schema.names}
    offenders = []
    for request in _examples():
        select = sqlglot.parse_one(request.sql, read="duckdb")
        for scope in select.find_all(sqlglot.exp.Select):
            referenced = {
                column.name
                for clause in (scope.args.get("order"), scope.args.get("group"))
                if clause is not None
                for column in clause.find_all(sqlglot.exp.Column)
                if not column.table
            }
            for projection in scope.expressions:
                if not isinstance(projection, sqlglot.exp.Alias) or isinstance(projection.this, sqlglot.exp.Column):
                    continue  # a bare column renamed to its own name is not a computed column
                if projection.alias in sourceNames and projection.alias in referenced:
                    offenders.append((request.chartType, projection.alias))

    assert offenders == []


# ---------------------------------------------------------------------------
# Rules added after the user-perspective benchmark
# ---------------------------------------------------------------------------

BENCHMARK_CHART_RULES = {
    "countPeopleByTheirUniqueIdentifier": (
        "Count people or things (customers, sellers, products) by the column the schema describes as their unique "
        "identifier; a key described as belonging to one order or transaction counts orders, not people."
    ),
    "neverNotInASubquery": (
        "Never use NOT IN (SELECT ...): a NULL key on either side makes it match no row, so the answer comes out empty or 0."
    ),
    "unmatchedRowsWithNotExists": "use NOT EXISTS (SELECT 1 FROM ... WHERE the keys are equal) or a LEFT JOIN with WHERE the other table's key IS NULL.",
    "everyMeansNoLimit": '"Every", "all" or "each" with a category ("every product", "all cities") asks for more: no LIMIT 50, up to 500 labels.',
    "numberAxisIsNeverCut": "A number x axis (age, tenure, a score) is never cut: keep every value in order.",
}
REPHRASER_KEYS = ["sqlQueryRephraserAgentPrompt", "parallelSqlQueryRephraserAgentPrompt"]
BENCHMARK_PLAN_RULES = {
    "uniqueIdentifier": "use the column the metadata describes as their unique identifier. A key described as belonging to one order or one transaction identifies that order",
    "multiStepIsFine": "Multi-step calculations are fine: the next step writes DuckDB SQL with CTEs and window functions.",
    "standardMetrics": "repeat customer rate is the share of customers with more than one order; average order value is revenue divided by the number of orders.",
    "everyMeansAll": '"Every", "all" or "each" with a category ("every product", "all cities") asks for every value: keep them all, with no top-50 cut.',
    "numberAxisIsNeverCut": "A number axis (age, tenure, a score, a count of items) is ordered like time: keep every value in ascending order, never the top 50.",
    "oneMeasureIsACard": "One measure with no grouping named is one number → `card`: never split it by a category the user did not name.",
    "amongIsAFilter": '"Among X", "of X" and "for X" are filters, not groupings: "churn rate among seniors" is one rate over the seniors.',
    "averagePerIsOneAverage": '"Average X per customer" (per order, per unit) is one average over all of them; "X per month" or "X per state" is a grouping.',
    "oneShareIsACard": '"What share of X are Y" is one percentage → `card`; use a pie only when the user asks how the whole splits.',
    "mapLooksInEveryTable": "or any measure by place when the user asks for a map → `geoMap`. The coordinates may be in a different table from the measure, joined on the place name or code.",
    "mapPlanCarriesCoordinates": "average them to one point per place before joining, and list latitude, longitude and label in the result columns.",
    "barOnlyWithoutAnyCoordinates": "Only when no table has latitude and longitude columns, use a `bar` chart by place instead.",
}


@pytest.mark.parametrize("key", CHART_PROMPT_KEYS)
@pytest.mark.parametrize("rule", sorted(BENCHMARK_CHART_RULES))
def test_benchmarkRulesAreInBothChartPrompts(key, rule):
    assert BENCHMARK_CHART_RULES[rule] in _formatted(key)


@pytest.mark.parametrize("key", REPHRASER_KEYS)
@pytest.mark.parametrize("rule", sorted(BENCHMARK_PLAN_RULES))
def test_benchmarkPlanRulesAreInBothSqlRephrasers(key, rule):
    assert BENCHMARK_PLAN_RULES[rule] in _prompts()[key]


def test_theRephraserNeverDoubtsAMultiStepCalculationOrAStandardMetric():
    text = _prompts()["sqlQueryRephraserAgentPrompt"]

    assert "| The calculation needs several steps (a running total, a moving average, a growth rate, a rank, a cumulative share) | NO → Execute: the SQL step supports CTEs and window functions |" in text
    assert "| A standard business metric is named without its definition (repeat customer rate, average order value) | NO → Use its usual definition and state it in the plan |" in text
    assert '- "Moving averages require complex calculations beyond standard chart aggregation."' in text
    # The parallel rephraser never doubts, so it has no gate to extend.
    assert "NO → Execute: the SQL step supports CTEs and window functions" not in _prompts()["parallelSqlQueryRephraserAgentPrompt"]


ONE_TOTAL_EXAMPLE = (
    "Card showing total shipping cost. Steps: 1) From table 'shipments', sum 'shipping_cost' over all rows. "
    "2) Return one row with the total, labelled 'Total Shipping Cost'. 'carrier' is not split out: the question asks for "
    "one total. Result columns: total_shipping_cost."
)


@pytest.mark.parametrize("key", REPHRASER_KEYS)
def test_bothRephrasersShowATotalThatIsNotSplitByANearbyCategory(key):
    text = _prompts()[key]
    assert '**User Query:** "How much have we spent on shipping?"' in text
    assert ONE_TOTAL_EXAMPLE in text


def test_theEveryRuleAndTheBuilderAgreeOnTheLabelCap():
    from nubrix.components.chartRequest import LABEL_CAP

    for key in CHART_PROMPT_KEYS:
        sizeRule = next(line for line in _formatted(key).splitlines() if "at most 50 categories" in line)
        assert f"no LIMIT 50, up to {LABEL_CAP} labels" in sizeRule, key


def test_theHistogramRuleAndTheGuardAgreeOnTheBinLimit():
    from nubrix.components.chartGuards import MAX_HISTOGRAM_BINS

    for key in CHART_PROMPT_KEYS:
        assert f"widen the bins so there are at most {MAX_HISTOGRAM_BINS}" in _formatted(key)


UNLISTED = {
    "orders": pa.table({"order_id": [1, 2, 3, 4], "shop_id": pa.array([10, 11, None, 99], pa.int64()), "amount": [5, 7, 11, 13]}),
    "shops": pa.table({"id": pa.array([10, 11, None], pa.int64())}),
}


def test_notInFindsNothingWhereNotExistsAndALeftJoinFindTheUnmatchedRows():
    """The rule's claim on the pinned DuckDB: a NULL on either side empties NOT IN."""
    notIn = 'SELECT COALESCE(SUM("amount"), 0) FROM "orders" WHERE "shop_id" NOT IN (SELECT "id" FROM "shops")'
    notExists = 'SELECT SUM(o."amount") FROM "orders" o WHERE NOT EXISTS (SELECT 1 FROM "shops" s WHERE s."id" = o."shop_id")'
    leftJoin = 'SELECT SUM(o."amount") FROM "orders" o LEFT JOIN "shops" s ON s."id" = o."shop_id" WHERE s."id" IS NULL'

    assert _query(notIn, UNLISTED) == [(0,)]
    # Order 3 has no shop at all and order 4 a shop that is not listed: both are unmatched.
    assert _query(notExists, UNLISTED) == [(24,)]
    assert _query(leftJoin, UNLISTED) == [(24,)]


# ---------------------------------------------------------------------------
# No facts the data does not hold (currency, units, exchange rates, fiscal years, join keys)
# ---------------------------------------------------------------------------

CURRENCY_LABEL_RULE = (
    "only when the question, a column name or a column's sample values name it; otherwise name none. The same goes for any "
    "other unit (kg, hours, days), except a percent you computed."
)
FACTS = "Never assume a fact the data does not hold: a currency or unit, an exchange rate, a fiscal year that does not start in January, or a time zone."


@pytest.mark.parametrize("key", [*CHART_PROMPT_KEYS, *REPHRASER_KEYS])
def test_everySqlPromptNamesACurrencyOnlyFromEvidence(key):
    assert CURRENCY_LABEL_RULE in _prompts()[key]


@pytest.mark.parametrize("key", REPHRASER_KEYS)
def test_bothPlannersNeverAssumeAFactTheDataDoesNotHold(key):
    assert FACTS in _prompts()[key]


def test_thePlannerAsksForAFactItCannotTakeFromTheData():
    text = _prompts()["sqlQueryRephraserAgentPrompt"]
    assert "If the answer needs one the user did not give → **ask for it**." in text
    assert "| The answer needs a fact the data does not hold (an exchange rate, when the fiscal year starts, the currency to convert to) | YES → Ask for it |" in text


def test_theParallelPlannerNeverJoinsOnAGuessedKey():
    text = _prompts()["parallelSqlQueryRephraserAgentPrompt"]
    assert "use the most logical key" not in text and "Use the first id/key-like column" not in text
    assert "never join on a guessed key: plan the chart from the one table that holds the measure" in text
    assert "| No common join key | Never guess a key: plan the chart from the one table that holds the measure |" in text


@pytest.mark.parametrize("key", [*CHART_PROMPT_KEYS, *REPHRASER_KEYS])
def test_noSqlPromptExampleTeachesACurrency(key):
    text = _prompts()[key].replace("no ? or $1 parameters", "")  # a SQL parameter, not a currency
    # The rules name currencies only as kinds of fact; no example may carry a symbol or code to copy.
    assert not re.search(r"[$₹€£¥]|\b(USD|INR|EUR|GBP)\b", text)


FACT_REJECTION = (
    "- The answer needs a fact the data does not hold: an amount converted to a currency (no exchange rate is given), "
    "a fiscal year (the month it starts is not given), or a time zone the timestamps are not stored in\n"
)
CONVERT_DOUBT = (
    '"doubt": "The data gives no exchange rate, so I can\'t convert the amounts to euros. Should I show the total as it is '
    'stored?"'
)
FISCAL_DOUBT = '"doubt": "Which month does your fiscal year start in? I\'ll then total the right twelve months."'


def test_thePlannerRejectsAQuestionThatNeedsAFactTheDataDoesNotHold():
    text = _prompts()["sqlQueryRephraserAgentPrompt"]
    criteria = text[text.index("## **IMMEDIATE REJECTION CRITERIA**") : text.index("## **EXECUTION BIAS")]
    assert FACT_REJECTION in criteria


def test_thePlannerShowsAFiscalYearAsAQuestionToAsk():
    text = _prompts()["sqlQueryRephraserAgentPrompt"]
    assert '#### Example 7: A Fiscal Year' in text
    assert '**User Query:** "Revenue for fiscal year 2024"' in text and FISCAL_DOUBT in text


def test_thePlannerHasNoConversionExample():
    # A worked conversion example made the planner drop asked measures (benchmark G5); the rule line covers conversions.
    text = _prompts()["sqlQueryRephraserAgentPrompt"]
    assert '"Total sales in euros"' not in text and CONVERT_DOUBT not in text
