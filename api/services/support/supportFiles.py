"""The private SupportFiles bucket: which files support accepts, and where they are stored."""

__all__ = ["BUCKET", "imageType", "uploadFormImage"]

from api.commons import client

BUCKET = "SupportFiles"

_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}


def imageType(data: bytes) -> str | None:
    """The image's type from its first bytes; the name and type the browser claims are not trusted."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def uploadFormImage(userId: str, submissionId: str, number: int, data: bytes, contentType: str) -> str:
    """Store one screenshot. The path is fixed, so the same form sent again overwrites its own files."""
    path = f"user/{userId}/{submissionId}/{number}.{_EXTENSIONS[contentType]}"
    client.storage.from_(BUCKET).upload(path=path, file=data, file_options={"content-type": contentType, "upsert": "true"})
    return path
