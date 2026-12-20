"""
The text a card shows for its number: 21,371,131.69 is "21.37M", and 26.5 under the label "Churn rate (%)" is "26.5%".
A map label keeps its full number, with separators: "Los Angeles: 852725.0 revenue" is "Los Angeles: 852,725 revenue".

Only what is sent to a screen is changed. Saved widgets keep the number, because dashboard insights, chart
comparisons and the export check read it.
"""

import re
from math import isfinite

_UNITS = ("", "K", "M", "B", "T")
# Below this a card keeps its digits, so a year such as 2024 never shows as "2.02K".
_SHORTEN_FROM = 10_000
# The chart model marks a percent card by ending its label in "(%)"; the label is kept, as the client exports it back.
_PERCENT_LABEL = re.compile(r"\(\s*(?:in\s+)?%\s*\)\s*$", re.IGNORECASE)

# A number with a decimal part is a measure. A whole number may be a zip code or an id, so it is left as it is, and so
# is anything joined to more letters, digits, dots or commas (a version, a date, a number that has its separators).
_LABEL_NUMBER = re.compile(r"(?<![\w.,])(0|[1-9][0-9]{0,14})\.([0-9]+)(?!\w|[.,][0-9])")


def _twoDecimals(number: float) -> str:
    text = f"{number:,.2f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def formatCardValue(value: object) -> object:
    """
    The text a card shows for a finite number: at most 2 decimals, and K, M, B or T from 10,000.

    4512 is "4,512", 26.4315 is "26.43", 99441 is "99.44K", 999999 is "1M". Anything else (text, None, a bool, NaN,
    infinity, a number too large for a float) is returned unchanged.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return value
    try:
        magnitude = abs(float(value))
    except OverflowError:
        return value
    if not isfinite(magnitude):
        return value
    tier = 0
    # Compared after rounding, so 9,999.996 is "10K" like 10,000 and never "10,000".
    if float(f"{magnitude:.2f}") >= _SHORTEN_FROM:
        tier = 1
        # Move up a unit while rounding would show 1,000 of this one (999,999 is "1M", not "1,000K").
        while tier < len(_UNITS) - 1 and float(f"{magnitude / 1000 ** tier:.2f}") >= 1000:
            tier += 1
    text = _twoDecimals(magnitude / 1000 ** tier) + _UNITS[tier]
    return text if value >= 0 or text == "0" else f"-{text}"


def isPercentLabel(label: object) -> bool:
    """Whether a card's label ends in "(%)" or "(in %)", so its number is shown with a percent sign."""
    return isinstance(label, str) and _PERCENT_LABEL.search(label) is not None


def isCardText(text: str, percentLabel: bool = False) -> bool:
    """Whether `withShownText` gives exactly this text for some number, under a percent label or not."""
    if percentLabel != text.endswith("%"):
        return False
    text = text[:-1] if percentLabel else text
    multiplier = 1000 ** _UNITS.index(text[-1]) if text and text[-1] in _UNITS[1:] else 1
    digits = text[:-1] if multiplier > 1 else text
    try:
        number = float(digits.replace(",", "")) * multiplier
    except ValueError:
        return False
    return formatCardValue(number) == text


def _labelText(label: object) -> object:
    if not isinstance(label, str):
        return label
    return _LABEL_NUMBER.sub(lambda m: f"{int(m[1]):,}" + (f".{m[2]}" if m[2].strip("0") else ""), label)


def _withLabelText(chart: dict) -> dict:
    data = chart["map"].get("data")
    points = data.get("points") if isinstance(data, dict) else None
    if not isinstance(points, list):
        return chart
    shown = [{**p, "label": _labelText(p["label"])} if isinstance(p, dict) and "label" in p else p for p in points]
    return {**chart, "map": {**chart["map"], "data": {**data, "points": shown}}}


def withShownText(chart: object) -> object:
    """A copy of a card or map chart with the text its number or labels show; any other value is returned as it is."""
    if isinstance(chart, dict) and chart.get("chartType") == "card" and "data" in chart:
        value = chart["data"]
        text = formatCardValue(value)
        if text is not value and isPercentLabel(chart.get("label")):
            text = f"{text}%"
        return {**chart, "data": text}
    if isinstance(chart, dict) and isinstance(chart.get("map"), dict):
        return _withLabelText(chart)
    return chart


def pageWithShownText(page: object) -> object:
    """A copy of a dashboard page whose cards and maps show their text; the saved page is not changed."""
    if isinstance(page, dict) and isinstance(page.get("widgets"), list):
        return {**page, "widgets": [withShownText(widget) for widget in page["widgets"]]}
    return page
