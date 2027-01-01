"""Reading a register page: header mode, continuation mode, cut-off replies and an unreachable model."""
import asyncio
import hashlib
import json

import pytest

from nubrix.components import handwrittenTableExtractor as module
from nubrix.components.handwrittenTableExtractor import HandwrittenTableExtractor, PageUnreadable, ReadingServiceDown, modelRefused

SETTINGS = {"model": "m", "maxTokens": 100, "maxRetries": 1, "retryDelay": 0, "maxConcurrency": 2, "dailyPageLimit": 600}


class Reply:
    def __init__(self, content):
        self.content = content


class FakeLlm:
    """Answers each call from `replies` in turn; an Exception reply is raised. Records token limits, bound settings and messages."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.tokens = []
        self.messages = []

    def factory(self, model, max_tokens):
        self.tokens.append(max_tokens)
        return self

    def bind(self, **kwargs):
        self.bound = kwargs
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


# the automatic review of a read page
def review(llm, columns=("Item", "Qty"), rows=(("Tea", "7"),)):
    extractor = HandwrittenTableExtractor(llmFactory=llm.factory, settings=SETTINGS)
    return asyncio.run(extractor.reviewPage("aGVsbG8=", list(columns), [list(r) for r in rows]))


def test_a_review_sends_the_photo_before_the_table_with_the_tested_settings():
    """The table first made the model repeat it as the rows of the photo, so a lost row stayed unseen."""
    answer = {"photoRows": [["Tea", "7"]], "issues": []}
    llm = FakeLlm([json.dumps(answer)])
    assert review(llm, ["Item", "Item  2"], [["Tea\nmasala", "7"], ["Rice", ""]]) == answer
    system, human = llm.messages[0]
    assert human.content[1]["text"] == "The table:\nrow\tItem\tItem  2\nr1\tTea masala\t7\nr2\tRice\t"   # both spaces stay
    assert human.content[0]["image_url"]["url"] == "data:image/jpeg;base64,aGVsbG8="
    assert hashlib.sha256(system.content.encode()).hexdigest() == "db3e8eed1a9667726bcd5a5b2dddf8b21a2318486a6bcc3ef74841c691cd556a"
    assert llm.bound == {"response_mime_type": "application/json", "response_json_schema": module.REVIEW_SCHEMA,
                         "thinking_level": "low", "timeout": 60, "max_retries": 1}
    assert llm.tokens == [100]


@pytest.mark.parametrize("reply", ["not json", "[]", '{"issues": "none"}', ""])
def test_an_unusable_review_answer_is_not_asked_for_again(reply):
    llm = FakeLlm([reply])
    with pytest.raises(PageUnreadable):
        review(llm)
    assert len(llm.messages) == 1


@pytest.mark.parametrize("text,refused", [
    ("503 UNAVAILABLE", False), ("504 Deadline exceeded", False), ("400 API key not valid", True),
    ("429 Your prepayment credits are depleted. Please manage your project and billing.", True),
    ("402 RESOURCE_EXHAUSTED. Your prepayment credits are depleted.", True),
    ("429 You exceeded your current quota, please check your plan and billing details.", True)])
def test_a_refusal_is_told_from_a_page_that_keeps_failing(text, refused):
    with pytest.raises(ReadingServiceDown) as down:
        review(FakeLlm([RuntimeError(text)] * 2))
    assert modelRefused(down.value) is refused


def test_the_review_settings_reach_the_request(monkeypatch):
    from utils.llm import getGenaiLlm
    monkeypatch.setenv("GEMINI_API_KEY", "dummy")
    llm = FakeLlm(['{"issues": []}'])
    review(llm)
    bound = getGenaiLlm(model="gemini-3.8-flash", max_tokens=16384).bind(**llm.bound)
    config = bound.bound._prepare_request(llm.messages[0], **bound.kwargs)["config"]
    assert config.thinking_config.thinking_level.value == "LOW"
    assert (config.http_options.timeout, config.http_options.retry_options.attempts) == (60000, 1)
    assert (config.max_output_tokens, config.response_mime_type, config.response_json_schema) == (16384, "application/json", module.REVIEW_SCHEMA)
