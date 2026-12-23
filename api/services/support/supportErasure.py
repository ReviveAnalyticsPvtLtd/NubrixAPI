"""What support keeps about a user, for account erasure: their tickets, and the messages they sent on other tickets.

A ticket from an email may carry no user ID, so rows are also matched by the hash of the address. The hash is kept
with the erasure request, because a retry can run after the Users row is gone.
"""

__all__ = ["countSupportRows", "deleteSupportRows", "supportInventory"]

from api.services.support.supportFiles import emailFolder

_HASH = "encode(sha256(convert_to(lower(trim({})), 'UTF8')), 'hex') = any(%(hashes)s)"
_TICKETS = f"(user_id = %(userId)s or {_HASH.format('email')})"
_MESSAGES = f"(ticket_id in (select id from support.tickets where {_TICKETS}) or {_HASH.format('sender_email')})"


def _tablesExist(cursor) -> bool:
    cursor.execute("select to_regclass('support.tickets') is not null")
    return cursor.fetchone()[0]


def supportInventory(cursor, userId: str) -> dict:
    """The hashes of the user's address, and every stored file on the messages that will be deleted."""
    if not _tablesExist(cursor):
        return {"emailHashes": [], "files": []}
    cursor.execute('select email from public."Users" where "userId" = %s', (userId,))
    hashes = [emailFolder(row[0]) for row in cursor.fetchall() if row[0]]
    cursor.execute(
        f"""select storage_path from support.attachments
            where storage_path is not null and message_id in (select id from support.messages where {_MESSAGES})
            order by 1""",
        {"userId": userId, "hashes": hashes},
    )
    return {"emailHashes": hashes, "files": [row[0] for row in cursor.fetchall()]}


def deleteSupportRows(cursor, userId: str, emailHashes: list[str]) -> None:
    """Delete the user's messages and tickets; drafts, replies and file rows go with them."""
    if _tablesExist(cursor):
        values = {"userId": userId, "hashes": emailHashes}
        cursor.execute(f"delete from support.messages where {_MESSAGES}", values)
        cursor.execute(f"delete from support.tickets where {_TICKETS}", values)


def countSupportRows(cursor, userId: str) -> int:
    if not _tablesExist(cursor):
        return 0
    cursor.execute("select count(*) from support.tickets where user_id = %s", (userId,))
    return cursor.fetchone()[0]
