"""Reading a register page: header mode, continuation mode, cut-off replies and an unreachable model."""
import asyncio
import json

import pytest

from nubrix.components import handwrittenTableExtractor as module
from nubrix.components.handwrittenTableExtractor import HandwrittenTableExtractor, PageUnreadable, ReadingServiceDown

SETTINGS = {"model": "m", "maxTokens": 100, "maxRetries": 1, "retryDelay": 0, "maxConcurrency": 2, "dailyPageLimit": 600}


class Reply:
    def __init__(self, content):
        self.content = content


class FakeLlm:
    """Answers each call from `replies` in turn; an Exception reply is raised. Records token limits and messages."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.tokens = []
        self.messages = []

    def factory(self, model, max_tokens):
        self.tokens.append(max_tokens)
        return self

    def bind(self, **_):
        return self

    async def ainvoke(self, messages, config=None):
        self.messages.append(messages)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return Reply(reply)


@pytest.fixture(autouse=True)
def noTracing(monkeypatch):
    import utils.llm
    monkeypatch.setattr(utils.llm, "getLangfuseConfig", lambda **_: {})


def read(llm, columns=None):
    extractor = HandwrittenTableExtractor(llmFactory=llm.factory, settings=SETTINGS)
    return asyncio.run(extractor.readPage("aGVsbG8=", columns))


def test_the_first_page_gives_headers_rows_and_doubtful_cells():
    llm = FakeLlm([json.dumps({"headers": ["Date", " Amount "], "rows": [["1/11", "250"]], "doubtful": [[0, 1], "bad"]})])
    assert read(llm) == {"headers": ["Date", "Amount"], "rows": [["1/11", "250"]], "doubtful": [[0, 1]]}


def test_a_later_page_is_read_against_the_known_columns():
    llm = FakeLlm([json.dumps({"rows": [["2/11", "10"]]})])
    assert read(llm, ["Date", "Amount"]) == {"headers": [], "rows": [["2/11", "10"]], "doubtful": []}
    instruction = llm.messages[0][1].content[0]["text"]
    assert '["Date", "Amount"]' in instruction


def test_a_fenced_reply_is_read():
    llm = FakeLlm(['```json\n{"headers": ["A"], "rows": []}\n```'])
    assert read(llm)["headers"] == ["A"]


def test_a_cut_off_reply_is_read_again_with_twice_the_tokens():
    llm = FakeLlm(['{"rows": [["a"', json.dumps({"rows": [["a"]]})])
    assert read(llm, ["A"])["rows"] == [["a"]]
    assert llm.tokens == [100, 200]


def test_a_page_that_stays_unparseable_is_unreadable_not_empty():
    llm = FakeLlm(["not json", '{"no": "rows"}'])
    with pytest.raises(PageUnreadable):
        read(llm, ["A"])


def test_a_refusal_that_is_not_transient_marks_the_page_unreadable():
    llm = FakeLlm([ValueError("image could not be processed")])
    with pytest.raises(PageUnreadable):
        read(llm)


def test_a_model_error_naming_generate_content_is_not_taken_for_a_rate_limit():
    llm = FakeLlm([ValueError("400 models/x:generateContent: Request contains an invalid argument.")])
    with pytest.raises(PageUnreadable):
        read(llm)
    assert len(llm.tokens) == 1  # not retried


def test_a_transient_fault_is_retried():
    llm = FakeLlm([RuntimeError("503 Service Unavailable"), json.dumps({"rows": []})])
    assert read(llm, ["A"])["rows"] == []


def test_a_model_that_stays_unreachable_stops_the_batch():
    llm = FakeLlm([RuntimeError("429 RESOURCE_EXHAUSTED"), RuntimeError("429 RESOURCE_EXHAUSTED")])
    with pytest.raises(ReadingServiceDown):
        read(llm, ["A"])


def test_the_prompt_and_settings_exist():
    extractor = HandwrittenTableExtractor(llmFactory=FakeLlm([]).factory)
    assert "register" in extractor.prompt
    assert module.scanSettings()["dailyPageLimit"] == 600


def test_a_first_page_without_headings_is_unreadable_so_its_rows_show_as_a_gap():
    llm = FakeLlm([json.dumps({"headers": [], "rows": [["1/11", "250"]]}), json.dumps({"rows": [["1/11", "250"]]})])
    with pytest.raises(PageUnreadable):
        read(llm)


def test_a_refused_key_stops_the_batch_at_once_and_is_logged_without_the_key(monkeypatch):
    logged = []
    monkeypatch.setattr(module.logger, "error", logged.append)
    llm = FakeLlm([PermissionError("403 API key not valid: https://g/v1?key=AIzaSECRET&x=1")])
    with pytest.raises(ReadingServiceDown):
        read(llm)
    assert len(llm.tokens) == 1
    assert logged and "403" in logged[0] and "AIzaSECRET" not in logged[0]


def test_an_unreadable_page_logs_why(monkeypatch):
    logged = []
    monkeypatch.setattr(module.logger, "error", logged.append)
    with pytest.raises(PageUnreadable):
        read(FakeLlm([ValueError("image could not be processed")]))
    assert "image could not be processed" in logged[0]
