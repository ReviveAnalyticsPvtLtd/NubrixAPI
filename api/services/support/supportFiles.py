"""The private SupportFiles bucket: which files support accepts, and where they are stored.

Form screenshots are kept by user, and email attachments by the hash of the sender's address, so that deleting a user
finds both.
"""

__all__ = ["BUCKET", "MAX_FILE_BYTES", "emailFolder", "fileType", "imageType", "readFile", "uploadEmailFile", "uploadFormImage"]

import hashlib
import io
import re
import uuid
import zipfile

from storage3.exceptions import StorageApiError

from api.commons import client

BUCKET = "SupportFiles"
MAX_FILE_BYTES = 10 * 1024 * 1024

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "application/pdf": "pdf",
               "text/plain": "txt", "text/csv": "csv", XLSX: "xlsx"}
_TYPES = {extension: contentType for contentType, extension in _EXTENSIONS.items()}
# the service key can read every bucket, so only a path this module could have made is ever sent to storage
_PATH = re.compile(rf"(?:user/[A-Za-z0-9_-]+/[0-9a-f-]{{36}}|email/[0-9a-f]{{64}})/[0-9a-f-]+\.({'|'.join(_TYPES)})")
_CONTROL = re.compile(rb"[\x00-\x08\x0b\x0e-\x1f]")


def imageType(data: bytes) -> str | None:
    """The image's type from its first bytes; the name and type the browser claims are not trusted."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _isPlainWorkbook(data: bytes) -> bool:
    """An .xlsx file: a zip that holds a workbook and no macros."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = archive.namelist()
    except (zipfile.BadZipFile, ValueError, NotImplementedError):
        return False
    return "xl/workbook.xml" in names and not any(name.endswith("vbaProject.bin") for name in names)


def fileType(data: bytes, name: str) -> str | None:
    """The type of an email attachment from its content, or None when support does not accept it."""
    if not data:
        return None
    if image := imageType(data):
        return image
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith(b"PK"):
        return XLSX if _isPlainWorkbook(data) else None
    if _CONTROL.search(data):
        return None
    return "text/csv" if name.lower().endswith(".csv") else "text/plain"


def emailFolder(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()


def _upload(path: str, data: bytes, contentType: str) -> str:
    client.storage.from_(BUCKET).upload(path=path, file=data, file_options={"content-type": contentType, "upsert": "true"})
    return path


def uploadFormImage(userId: str, submissionId: str, number: int, data: bytes, contentType: str) -> str:
    """Store one screenshot. The path is fixed, so the same form sent again overwrites its own files."""
    return _upload(f"user/{userId}/{submissionId}/{number}.{_EXTENSIONS[contentType]}", data, contentType)


def uploadEmailFile(email: str, data: bytes, contentType: str) -> str:
    return _upload(f"email/{emailFolder(email)}/{uuid.uuid4()}.{_EXTENSIONS[contentType]}", data, contentType)


def readFile(path: str) -> tuple[bytes, str] | None:
    """A stored file and its type, or None when there is no such file."""
    match = _PATH.fullmatch(path)
    if not match:
        return None
    try:
        return client.storage.from_(BUCKET).download(path), _TYPES[match.group(1)]
    except StorageApiError as e:
        if e.code == "not_found":
            return None
        raise
