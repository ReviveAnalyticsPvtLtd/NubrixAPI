"""The contact form: what it accepts, what it stores and what it refuses.

Tests that need the support tables run on the disposable PostgreSQL named by SUPPORT_TEST_DATABASE_URL.
"""
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import psycopg2
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from loguru import logger

from api.commons import UserContext, verifyUser
from api.routers import support
from api.services.support import supportFiles
from api.services.support.catalog import AREAS, OTHER, TOPICS
from api.services.support.supportForm import InvalidForm, parseForm
from api.services.support.supportRepository import SupportRepository
from test.test_support_schema_migration import DATABASE_URL, admin, needsDatabase, rows  # noqa: F401 (fixture)

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 100
WEBP = b"RIFF\x00\x00\x00\x00WEBP" + b"0" * 100
URL = "/support/tickets"


def helpForm(**changes):
    return {"submissionId": str(uuid.uuid4()), "kind": "help", "name": "Test Person", "topic": "Account",
            "issue": "Change my details", "blocking": False, "description": "I want to change the name on my account.",
            **changes}


def request(**changes):
    return {"submissionId": str(uuid.uuid4()), "kind": "feature_request", "name": "Test Person", "area": "Dashboards and KPIs",
            "request": "Email me my dashboard", "description": "I copy the numbers into an email every Monday.", **changes}


class Bucket:
    def __init__(self):
        self.files, self.name, self.fail = {}, None, False

    @property
    def storage(self):
        return self

    def from_(self, name):
        self.name = name
        return self

    def upload(self, path, file, file_options):
        if self.fail:
            raise ConnectionError("storage is down")
        self.files[path] = (file, file_options["content-type"])


class Env:
    def __init__(self, client, user, bucket, logs):
        self.client, self.user, self.bucket, self.logs = client, user, bucket, logs

    def send(self, form, files=()):
        ticket = form if isinstance(form, str) else json.dumps(form)
        return self.client.post(URL, data={"ticket": ticket}, files=[("screenshots", f) for f in files] or {"none": b""})


@pytest.fixture
def env(monkeypatch):
    user = UserContext(userId=f"owner-user-{uuid.uuid4()}", email="Owner@test.example", token="t")
    bucket, logs = Bucket(), []
    monkeypatch.setattr(supportFiles, "client", bucket)
    monkeypatch.setattr(support, "requireProjectOwner", requireOwner)
    monkeypatch.setattr(support, "supportRepository", SupportRepository(lambda: psycopg2.connect(DATABASE_URL)))
    monkeypatch.setattr(support, "subscriptionEntitlementService", Lapsed())
    app = FastAPI()
    app.include_router(support.router, prefix="/support")
    app.dependency_overrides[verifyUser] = lambda: user

    @app.exception_handler(HTTPException)
    async def flat(_, exc):
        return JSONResponse(exc.detail, exc.status_code)

    sink = logger.add(lambda message: logs.append(str(message)), level="DEBUG")
    yield Env(TestClient(app), user, bucket, logs)
    logger.remove(sink)


def requireOwner(projectId, user):
    if projectId != "p1":
        raise HTTPException(404, {"status": 404, "message": "Project not found.", "errorCode": "PROJECT_NOT_FOUND"})


class Lapsed:
    def get(self, userId):
        return type("E", (), {"planType": "pro", "status": "expired"})()


class Broken:
    def get(self, userId):
        raise ConnectionError("billing is down")


# ---- the checks, without a database ----

@pytest.mark.parametrize("changes,message", [
    ({"name": "  "}, "Enter your name."),
    ({"name": None}, "Enter your name."),
    ({"name": "x" * 81}, "Your name can be at most 80 characters."),
    ({"topic": "Weather"}, "Choose a topic from the list."),
    ({"topic": None}, "Choose a topic from the list."),
    ({"issue": "Apply failed"}, "Choose the closest issue."),
    ({"issue": None}, "Choose the closest issue."),
    ({"blocking": None}, "Tell us whether this is stopping your work."),
    ({"description": "too short"}, "Add a little more detail (at least 20 characters)."),
    ({"description": " " * 30}, "Add a little more detail (at least 20 characters)."),
    ({"description": "x" * 2001}, "The description can be at most 2,000 characters."),
    ({"topic": "Importing data", "issue": OTHER}, "Choose where the data is from."),
    ({"topic": "Importing data", "issue": OTHER, "importSource": "Other"}, "Enter the file type or source."),
    ({"kind": "complaint"}, "Please check the form and try again (kind)."),
    ({"submissionId": "1"}, "Please check the form and try again (submissionId)."),
    ({"name": ["a"]}, "Please check the form and try again (name)."),
])
def test_a_wrong_answer_says_what_to_change(changes, message):
    with pytest.raises(InvalidForm) as refused:
        parseForm(json.dumps(helpForm(**changes)))
    assert str(refused.value) == message


@pytest.mark.parametrize("changes,message", [
    ({"area": "Account"}, "Choose which part of Nubrix this is about."),
    ({"request": " "}, "Enter what you'd like."),
    ({"request": "x" * 151}, "Your request can be at most 150 characters."),
])
def test_a_wrong_feature_request_says_what_to_change(changes, message):
    with pytest.raises(InvalidForm) as refused:
        parseForm(json.dumps(request(**changes)))
    assert str(refused.value) == message


@pytest.mark.parametrize("raw", ["", "null", "[]", "{", '"text"', pytest.param("[" * 100_000, id="deep")])
def test_a_form_that_is_not_a_form_is_refused(raw):
    with pytest.raises(InvalidForm):
        parseForm(raw)


def test_every_choice_the_website_offers_is_accepted():
    for topic, issues in TOPICS.items():
        for issue in (*issues, OTHER):
            form = parseForm(json.dumps(helpForm(topic=topic, issue=issue, importSource="CSV")))
            assert (form.topic, form.issue) == (topic, issue)
    for area in AREAS:
        assert parseForm(json.dumps(request(area=area))).area == area


def test_text_is_cleaned_before_it_is_stored():
    form = parseForm(json.dumps(helpForm(
        name=" Test\r\nPerson ", description="Bad \x00 character, half an emoji \ud83d and password: hunter2",
        page="https://app.example.test/projects/p1?token=abc#secret")))
    assert form.name == "Test Person"
    assert form.description == "Bad  character, half an emoji  and password: [removed]"
    assert form.page == "/projects/p1"


def test_answers_left_from_another_topic_are_dropped():
    form = parseForm(json.dumps(helpForm(topic="Billing and refunds", issue="Cancel or refund", projectId="p2",
                                         importSource="CSV", chartQuestion="Sales?", paymentId="pay_ABC123",
                                         paymentDate="2026-12-01")))
    assert form.project is None
    assert form.answers() == {"paymentId": "pay_ABC123", "paymentDate": "2026-12-01"}


# ---- the route ----

def test_the_route_needs_a_signed_in_user():
    app = FastAPI()
    app.include_router(support.router, prefix="/support")
    assert TestClient(app).post(URL, data={"ticket": "{}"}).status_code in (401, 403)


def test_the_route_asks_for_sign_in_only():
    # a plan check here would lock out the people whose plan ended
    names = {d.call.__name__ for route in support.router.routes for d in route.dependant.dependencies}
    assert names == {"verifyUser"}


@pytest.mark.parametrize("files,message", [
    ([("a.png", PNG)] * 4, "Choose up to 3 images."),
    ([("a.png", b"just text")], "Use PNG, JPG or WebP images."),
    ([("a.png", b"")], "Use PNG, JPG or WebP images."),
    ([("a.png", PNG + b"0" * support.MAX_IMAGE_BYTES)], "Each image must be 5 MB or smaller."),
    ([("a.png", PNG + b"0" * support.MAX_IMAGE_BYTES)] * 4, "Each image must be 5 MB or smaller."),
])
def test_wrong_screenshots_are_refused(env, files, message):
    answer = env.send(helpForm(), files)
    assert answer.status_code == 422
    assert answer.json() == {"status": 422, "message": message, "errorCode": "INVALID_FORM"}
    assert env.bucket.files == {}


def test_a_body_that_is_not_a_form_is_refused(env):
    for answer in (env.client.post(URL, json={"kind": "help"}), env.client.post(URL),
                   env.client.post(URL, content=b"broken", headers={"content-type": "multipart/form-data; boundary=x"})):
        assert answer.status_code == 422, answer.text


def test_someone_elses_project_is_refused(env):
    answer = env.send(helpForm(topic="Importing data", issue=OTHER, importSource="CSV", projectId="p2"))
    assert (answer.status_code, answer.json()["errorCode"]) == (404, "PROJECT_NOT_FOUND")


def test_before_the_migration_the_form_says_support_is_unavailable(env, monkeypatch):
    class NoTables:
        def checkForm(self, *_):
            raise psycopg2.errors.UndefinedTable('relation "support.tickets" does not exist')

    monkeypatch.setattr(support, "supportRepository", NoTables())
    answer = env.send(helpForm(), [("a.png", PNG)])
    assert answer.status_code == 503
    assert answer.json()["message"] == "Support is not available right now. Please try again later."
    assert env.bucket.files == {}


@needsDatabase
def test_a_help_form_is_saved_with_its_screenshots(env, admin):
    form = helpForm(topic="Charts and AI answers", issue="Numbers look wrong", blocking=True, projectId="p1",
                    chartQuestion="Show sales", description="The total is wrong. My password is Hunter2!")
    answer = env.send(form, [("one.png", PNG), ("two\u202e.jpg", JPEG), ("three.webp", WEBP)])
    assert answer.status_code == 200, answer.text
    number = answer.json()["data"]["ticketNumber"]
    assert answer.json() == {"status": "SUCCESS", "data": {"ticketNumber": number, "email": "Owner@test.example"}}
    ticketId = int(number.removeprefix("T-"))

    assert rows(admin, """select kind, source, topic, issue, blocking, name, email, user_id, project_id, plan, status,
                                 person_required, form - 'browser' from support.tickets where id = %s""", ticketId) == [(
        "help", "form", "Charts and AI answers", "Numbers look wrong", True, "Test Person", "Owner@test.example",
        env.user.userId, "p1", "pro", "new", True, {"chartQuestion": "Show sales", "planStatus": "expired"})]
    assert rows(admin, "select direction, kind, subject, body, sender_email, sender_verified from support.messages "
                       "where ticket_id = %s", ticketId) == [(
        "in", "customer", "Charts and AI answers: Numbers look wrong", "The total is wrong. My password is [removed]",
        "Owner@test.example", True)]
    folder = f"user/{env.user.userId}/{form['submissionId']}"
    assert rows(admin, "select name, type, size, storage_path from support.attachments where ticket_id = %s order by id",
                ticketId) == [("one.png", "image/png", len(PNG), f"{folder}/1.png"),
                              ("two.jpg", "image/jpeg", len(JPEG), f"{folder}/2.jpg"),
                              ("three.webp", "image/webp", len(WEBP), f"{folder}/3.webp")]
    assert env.bucket.name == "SupportFiles"
    assert env.bucket.files[f"{folder}/2.jpg"] == (JPEG, "image/jpeg")


@needsDatabase
def test_a_very_long_file_name_is_cut(env, admin):
    began = time.monotonic()
    answer = env.send(helpForm(), [("a." * 20_000, PNG)])
    assert time.monotonic() - began < 2
    ticketId = int(answer.json()["data"]["ticketNumber"][2:])
    assert rows(admin, "select name from support.attachments where ticket_id = %s", ticketId) == [("a." * 100,)]


@needsDatabase
def test_a_feature_request_is_saved(env, admin):
    ticketId = int(env.send(request()).json()["data"]["ticketNumber"][2:])
    assert rows(admin, "select kind, topic, issue, blocking, form->>'request' from support.tickets where id = %s", ticketId) == [
        ("feature_request", "Dashboards and KPIs", None, None, "Email me my dashboard")]


@needsDatabase
def test_a_failed_plan_lookup_does_not_stop_the_form(env, admin, monkeypatch):
    monkeypatch.setattr(support, "subscriptionEntitlementService", Broken())
    ticketId = int(env.send(helpForm()).json()["data"]["ticketNumber"][2:])
    assert rows(admin, "select plan from support.tickets where id = %s", ticketId) == [(None,)]


@needsDatabase
def test_the_same_form_twice_gives_one_ticket(env, admin):
    form = helpForm()
    first, second = env.send(form, [("a.png", PNG)]), env.send(form, [("a.png", PNG)])
    assert first.json() == second.json()
    assert rows(admin, "select count(*) from support.tickets where user_id = %s", env.user.userId) == [(1,)]
    assert len(env.bucket.files) == 1


@needsDatabase
def test_the_same_form_at_the_same_moment_gives_one_ticket(env, admin):
    form = helpForm()
    with ThreadPoolExecutor(8) as pool:
        numbers = {answer.json()["data"]["ticketNumber"] for answer in pool.map(lambda _: env.send(form), range(8))}
    assert len(numbers) == 1
    assert rows(admin, "select count(*) from support.tickets where user_id = %s", env.user.userId) == [(1,)]


@needsDatabase
def test_the_sixth_form_in_an_hour_is_refused(env, admin):
    forms = [helpForm() for _ in range(9)]
    with ThreadPoolExecutor(9) as pool:
        codes = sorted(answer.status_code for answer in pool.map(env.send, forms))
    assert codes == [200] * 5 + [429] * 4
    # a form that was saved before the limit was reached still gets its number
    saved = str(rows(admin, "select submission_id from support.tickets where user_id = %s limit 1", env.user.userId)[0][0])
    assert env.send(helpForm(submissionId=saved)).status_code == 200


@needsDatabase
def test_the_twenty_first_form_in_a_day_is_refused(env, admin):
    rows(admin, """insert into support.tickets (kind, source, name, email, user_id, submission_id, created_at)
                   select 'help', 'form', 'Test', 'a@example.test', %s, gen_random_uuid(), now() - interval '2 hours'
                   from generate_series(1, 20)""", env.user.userId)
    assert env.send(helpForm()).status_code == 429
    rows(admin, "update support.tickets set created_at = now() - interval '25 hours' where user_id = %s", env.user.userId)
    assert env.send(helpForm()).status_code == 200


@needsDatabase
def test_a_storage_problem_saves_no_half_ticket(env, admin):
    env.bucket.fail = True
    form = helpForm(description="A text that must never reach the logs")
    assert env.send(form, [("a.png", PNG)]).status_code == 503
    assert rows(admin, "select count(*) from support.tickets where user_id = %s", env.user.userId) == [(0,)]
    env.bucket.fail = False
    assert env.send(form, [("a.png", PNG)]).status_code == 200


@needsDatabase
def test_the_logs_never_quote_the_customer(env, monkeypatch):
    class Quoting(SupportRepository):
        def saveForm(self, ticket, message, attachments):
            raise psycopg2.errors.CheckViolation(f"Failing row contains ({message['body']})")

    monkeypatch.setattr(support, "supportRepository", Quoting(lambda: psycopg2.connect(DATABASE_URL)))
    assert env.send(helpForm(description="A text that must never reach the logs")).status_code == 503
    assert "never reach the logs" not in "".join(env.logs)
    assert "CheckViolation" in "".join(env.logs)
