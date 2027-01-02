"""
handwrittenTableExtractor.py

Reads one photographed page of a handwritten register with a Gemini vision model.

Pages are read in header mode (headings and rows) until one gives a heading row, up to three tries; every later
page is read against those columns, because continuation pages of a register rarely repeat the heading row. Unlike PdfTableExtractor,
a reply that cannot be parsed is never taken for an empty page: it is read again with twice the token limit,
and then reported as PageUnreadable, so the draft can show the gap.

`reviewPage` compares a page that was read with its photo once more and lists what the owner should check.

Configuration: config.ini [SCANTABLE]; prompts: prompts.yaml handwrittenTableExtractionPrompt and scanPageReviewPrompt.
"""

__all__ = ["HandwrittenTableExtractor", "PageUnreadable", "ReadingServiceDown", "REVIEW_SCHEMA", "modelRefused", "scanSettings"]

import asyncio
import json
import re
import os

from langchain_core.messages import HumanMessage, SystemMessage

from nubrix.components.pdfTableExtractor import PdfTableExtractor
from nubrix.utils import getConfig, readYaml
from utils.creditsAlert import isCreditsDepleted
from utils.llm import getGenaiLlm
from utils.logger import logger

# the key, project or model is wrong: no page can be read until it is fixed, so the whole batch waits and retries
_CONFIGURATION = ("401", "403", "api key", "api_key", "permission", "unauthenticated", "billing")
# "rate limit", not "rate": a model error names the generateContent method, which would read as a rate limit
_TRANSIENT = ("429", "500", "502", "503", "504", "rate limit", "ratelimit", "rate_limit", "quota", "unavailable", "deadline", "timeout",
              "timed out", "connection", "overloaded", "resource_exhausted", "internal")

_TEXT = {"type": "string"}
_PROBLEMS = ["misread", "missing_value", "wrong_column", "does_not_add_up", "impossible_value", "spelling", "repeated_row"]
# photoRows comes first, so the rows are listed before the table is judged
REVIEW_SCHEMA = {"type": "object", "required": ["photoRows", "issues"], "properties": {
    "photoRows": {"type": "array", "items": {"type": "array", "items": _TEXT}}, "issues": {"type": "array", "items": {
    "type": "object", "required": ["row", "column", "problem", "seen", "reason"],
    "properties": {"row": _TEXT, "column": _TEXT, "problem": {"type": "string", "enum": _PROBLEMS}, "seen": _TEXT, "reason": _TEXT}}}}}


class PageUnreadable(Exception):
    """The model answered, but nothing usable could be read from this page."""


class ReadingServiceDown(Exception):
    """The model could not be reached after retries; the whole batch should try again later."""


def scanSettings() -> dict:
    config = getConfig(os.path.join(os.getcwd(), "config.ini"))
    return {
        "model": config.get("SCANTABLE", "model"),
        "maxTokens": config.getint("SCANTABLE", "maxTokens", fallback=16384),
        "maxRetries": config.getint("SCANTABLE", "maxRetries", fallback=2),
        "retryDelay": config.getfloat("SCANTABLE", "retryDelay", fallback=2.0),
        "maxConcurrency": config.getint("SCANTABLE", "maxConcurrency", fallback=5),
        "dailyPageLimit": config.getint("SCANTABLE", "dailyPageLimit", fallback=600),
        "blurWeakest": config.getfloat("SCANTABLE", "blurWeakest", fallback=8.0),
        "blurRatio": config.getfloat("SCANTABLE", "blurRatio", fallback=3.0),
    }


def _isConfiguration(error: Exception) -> bool:
    text = f"{type(error).__name__} {error}".lower()
    return any(marker in text for marker in _CONFIGURATION)


def modelRefused(error: ReadingServiceDown) -> bool:
    """True when the key, the quota or the credits are the reason: every other page would be refused too."""
    return _isConfiguration(error.__cause__) or isCreditsDepleted(error.__cause__)


def _describe(error: Exception) -> str:
    """Type and a short message for the log; a key passed in a URL is masked."""
    message = re.sub(r"(?i)(key=)[^&\s'\"]+", r"\1***", str(error))
    return f"{type(error).__name__}: {message[:300]}"


def _isTransient(error: Exception) -> bool:
    text = f"{type(error).__name__} {error}".lower()
    return any(marker in text for marker in _TRANSIENT)


def _parse(raw: str, headerMode: bool) -> dict:
    """The reply as {"headers", "rows", "doubtful"}; raises ValueError (or TypeError) for anything else."""
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        text = text.rsplit("```", 1)[0]
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
        raise ValueError("reply has no rows list")
    headers = data.get("headers") or []
    if headerMode and not (isinstance(headers, list) and headers
                           and all(isinstance(h, (str, int, float)) for h in headers)):
        raise ValueError("reply has no headers")
    doubtful = [d for d in data.get("doubtful") or []
                if isinstance(d, list) and len(d) == 2 and all(isinstance(v, int) for v in d)]
    return {"headers": [str(h).strip() for h in headers] if headerMode else [], "rows": data["rows"], "doubtful": doubtful}


class HandwrittenTableExtractor:
    def __init__(self, projectId: str | None = None, userId: str | None = None, llmFactory=getGenaiLlm, settings: dict | None = None):
        self.projectId = projectId
        self.userId = userId
        self.settings = settings or scanSettings()
        prompts = readYaml(filePath=os.path.join(os.getcwd(), "prompts.yaml"))
        self.prompt = prompts.get("handwrittenTableExtractionPrompt", "")
        self.reviewPrompt = prompts.get("scanPageReviewPrompt", "")
        self._llmFactory = llmFactory

    def _llm(self, maxTokens: int, **bound):
        llm = self._llmFactory(model=self.settings["model"], max_tokens=maxTokens)
        return llm.bind(response_mime_type="application/json", **bound)

    @staticmethod
    def _instruction(columns: list[str] | None) -> str:
        if not columns:
            return ("This is the first page of a handwritten register. Read its column headings and every data row. "
                    "Answer with keys headers, rows and doubtful.")
        return ("This page continues a register whose columns are, in this order: " + json.dumps(columns, ensure_ascii=False)
                + ". Return every data row in exactly this column order, one value per column. If the page repeats the "
                "heading row, leave it out. Answer with keys rows and doubtful.")

    async def readPage(self, b64Image: str, columns: list[str] | None = None) -> dict:
        """One page as {"headers", "rows", "doubtful"}. Header mode when `columns` is empty."""
        from utils.llm import getLangfuseConfig
        headerMode = not columns
        messages = [
            SystemMessage(content=self.prompt),
            HumanMessage(content=[
                {"type": "text", "text": self._instruction(columns)},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64Image}"}},
            ]),
        ]
        config = getLangfuseConfig(trace_name="HandwrittenTableExtractor-ReadPage", projectId=self.projectId, userId=self.userId) or None
        for maxTokens in (self.settings["maxTokens"], self.settings["maxTokens"] * 2):
            response = await self._invoke(self._llm(maxTokens), messages, config)
            try:
                return _parse(PdfTableExtractor._responseToText(response), headerMode)
            except (ValueError, TypeError) as e:
                logger.warning(f"HandwrittenTableExtractor: unusable reply at {maxTokens} tokens ({type(e).__name__}).")
        raise PageUnreadable("no usable reply after the larger token limit")

    async def reviewPage(self, b64Image: str, columns: list[str], rows: list[list[str]]) -> dict:
        """The model's check of a page that was read, as it answered: {"photoRows", "issues"}, for scanDrafts.pageFindings.
        An unusable answer is not asked for again (PageUnreadable): the review is an extra."""
        from utils.llm import getLangfuseConfig
        # only tabs and line breaks become a space: two headings can differ in their other spaces
        table = "\n".join("\t".join(re.sub(r"[\t\r\n]+", " ", cell) for cell in line)
                          for line in [["row", *columns], *([f"r{n}", *row] for n, row in enumerate(rows, 1))])
        messages = [
            SystemMessage(content=self.reviewPrompt),
            HumanMessage(content=[
                # the photo first: after the table, the model takes the table's rows for those of the photo
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64Image}"}},
                {"type": "text", "text": f"The table:\n{table}"},
            ]),
        ]
        config = getLangfuseConfig(trace_name="HandwrittenTableExtractor-ReviewPage", projectId=self.projectId, userId=self.userId) or None
        llm = self._llm(self.settings["maxTokens"], response_json_schema=REVIEW_SCHEMA, thinking_level="low", timeout=60, max_retries=1)
        response = await self._invoke(llm, messages, config)
        try:
            answer = json.loads(PdfTableExtractor._responseToText(response))
            issues = answer["issues"]
        except (ValueError, TypeError, KeyError) as e:
            raise PageUnreadable("unusable review answer") from e
        if not isinstance(issues, list):
            raise PageUnreadable("unusable review answer")
        return answer

    async def _invoke(self, llm, messages, config):
        """Call the model. Transient faults are retried; a refused key or model stops the batch (ReadingServiceDown);
        any other fault means this page is unreadable."""
        for attempt in range(self.settings["maxRetries"] + 1):
            try:
                return await llm.ainvoke(messages, config=config)
            except Exception as e:
                if _isConfiguration(e):
                    logger.error(f"HandwrittenTableExtractor: model refused the request: {_describe(e)}")
                    raise ReadingServiceDown(type(e).__name__) from e
                if not _isTransient(e):
                    logger.error(f"HandwrittenTableExtractor: page could not be read: {_describe(e)}")
                    raise PageUnreadable(type(e).__name__) from e
                if attempt == self.settings["maxRetries"]:
                    raise ReadingServiceDown(type(e).__name__) from e
                logger.warning(f"HandwrittenTableExtractor: transient fault, retrying: {_describe(e)}")
                await asyncio.sleep(self.settings["retryDelay"] * (attempt + 1))
