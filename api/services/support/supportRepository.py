"""PostgreSQL access to the support tables (supabase/migrations/*_create_support_schema.sql)."""

__all__ = ["RateLimited", "SupportRepository", "supportRepository"]

import os
from contextlib import closing

import psycopg2
from psycopg2.extras import Json

FORMS_PER_HOUR = 5
FORMS_PER_DAY = 20


class RateLimited(Exception):
    """The user has sent as many forms as they may for now."""


def _defaultConnection():
    databaseUrl = os.environ.get("DATABASE_URL")
    if not databaseUrl:
        raise RuntimeError("DATABASE_URL is not configured")
    return psycopg2.connect(databaseUrl, application_name="nubrix-support", connect_timeout=5)


class SupportRepository:
    def __init__(self, connectionFactory=None):
        self.connectionFactory = connectionFactory or _defaultConnection

    def _run(self, work):
        """Run `work(cursor)` in one short transaction."""
        with closing(self.connectionFactory()) as connection, connection, connection.cursor() as cursor:
            cursor.execute("set local statement_timeout = '5s'")
            return work(cursor)

    @staticmethod
    def _existingOrAllowed(cursor, userId: str, submissionId: str) -> int | None:
        """The ticket this submission already made, or None when a new one may be made. Raises RateLimited."""
        cursor.execute("select id from support.tickets where user_id = %s and submission_id = %s", (userId, submissionId))
        row = cursor.fetchone()
        if row:
            return row[0]
        cursor.execute(
            """select count(*) filter (where created_at > now() - interval '1 hour'), count(*)
               from support.tickets
               where user_id = %s and source = 'form' and created_at > now() - interval '1 day'""",
            (userId,),
        )
        lastHour, lastDay = cursor.fetchone()
        if lastHour >= FORMS_PER_HOUR or lastDay >= FORMS_PER_DAY:
            raise RateLimited()
        return None

    def checkForm(self, userId: str, submissionId: str) -> int | None:
        """Asked before any file is uploaded: a repeated or refused form stores nothing."""
        return self._run(lambda cursor: self._existingOrAllowed(cursor, userId, submissionId))

    def saveForm(self, ticket: dict, message: dict, attachments: list[dict]) -> int:
        """Save a form's ticket, message and files together; the same submission again gives the same ticket."""
        def work(cursor):
            # one form at a time for each user, so two arriving together cannot both pass the checks
            cursor.execute("select pg_advisory_xact_lock(hashtextextended('support-form:' || %s, 0))", (ticket["userId"],))
            existing = self._existingOrAllowed(cursor, ticket["userId"], ticket["submissionId"])
            if existing is not None:
                return existing
            cursor.execute(
                """insert into support.tickets
                       (kind, source, topic, issue, blocking, name, email, user_id, project_id, plan, form, submission_id)
                   values (%(kind)s, 'form', %(topic)s, %(issue)s, %(blocking)s, %(name)s, %(email)s, %(userId)s,
                           %(projectId)s, %(plan)s, %(form)s, %(submissionId)s)
                   returning id""",
                {**ticket, "form": Json(ticket["form"])},
            )
            ticketId = cursor.fetchone()[0]
            cursor.execute(
                """insert into support.messages
                       (ticket_id, direction, kind, message_id, subject, body, sender_email, sender_verified)
                   values (%s, 'in', 'customer', %s, %s, %s, %s, true) returning id""",
                (ticketId, f"form:{ticket['userId']}:{ticket['submissionId']}", message["subject"], message["body"],
                 ticket["email"]),
            )
            messageId = cursor.fetchone()[0]
            for file in attachments:
                cursor.execute(
                    """insert into support.attachments (ticket_id, message_id, name, type, size, storage_path)
                       values (%s, %s, %s, %s, %s, %s)""",
                    (ticketId, messageId, file["name"], file["type"], file["size"], file["path"]),
                )
            return ticketId
        return self._run(work)

    def findUser(self, userId: str | None, email: str | None) -> dict | None:
        """One account by ID, or by email in any letter case. Two accounts that differ only in case are told apart
        by the exact address, and are not guessed at without it."""
        def work(cursor):
            if userId:
                cursor.execute('select "userId", email, "fullName" from public."Users" where "userId" = %s', (userId,))
            else:
                cursor.execute('select "userId", email, "fullName" from public."Users" where lower(email) = lower(%s)', (email,))
            found = cursor.fetchall()
            if len(found) > 1:
                found = [row for row in found if row[1] == email]
            return {"userId": found[0][0], "name": found[0][2]} if found else None
        return self._run(work)


supportRepository = SupportRepository()
