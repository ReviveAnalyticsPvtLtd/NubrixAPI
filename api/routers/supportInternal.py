"""
supportInternal.py

Private routes for the support service: look up one customer, store and fetch files. They answer only to the key in
SUPPORT_SERVICE_KEY, and only over the private network. Everyone else gets the 404 of a route that does not exist.
"""

import asyncio
import hmac
import json
import os

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import ORJSONResponse, Response
from starlette.datastructures import UploadFile

from api.commons import subscriptionEntitlementService
from api.services.credits.creditPresentation import buildCreditView
from api.services.credits.creditService import creditService
from api.services.support.supportFiles import MAX_FILE_BYTES, fileType, readFile, uploadEmailFile
from api.services.support.supportRepository import supportRepository
from utils.exceptionHandler import raiseFeatureGateHttpException
from utils.logger import logger
from utils.requestBody import cappedBody


def requireSupportService(request: Request) -> None:
    key = os.environ.get("SUPPORT_SERVICE_KEY", "")
    given = request.headers.get("x-support-key", "")
    # Railway's edge adds X-Railway-Edge to every public request; the private network does not pass the edge
    fromPublic = "x-railway-edge" in request.headers
    if not key or fromPublic or not hmac.compare_digest(given.encode(), key.encode()):
        raise HTTPException(status_code=404)


router = APIRouter(dependencies=[Depends(requireSupportService)], include_in_schema=False)
_FORM_ROOM = 64 * 1024


def _refuse(status: int, message: str, errorCode: str):
    raiseFeatureGateHttpException(statusCode=status, uiMessage=message, errorCode=errorCode,
                                  backendLogMessage=f"Support service request refused: {errorCode}")


def _unavailable(what: str, error: Exception):
    # only the type: the error can quote a customer's address
    logger.error("Support service: {} failed: {}", what, type(error).__name__)
    _refuse(503, "Please try again.", "SUPPORT_UNAVAILABLE")


def _facts(user: dict) -> dict:
    """The plan and credits, each null when it could not be read: a wrong 0 would reach the customer as a fact."""
    try:
        entitlement = subscriptionEntitlementService.get(user["userId"])
        plan, status = entitlement.planType, entitlement.status
    except Exception as e:
        logger.warning("Support service: plan lookup failed for userId={}: {}", user["userId"], type(e).__name__)
        plan = status = None
    snapshot = creditService.getBalanceSnapshot(user["userId"])
    return {"found": True, **user, "plan": plan, "status": status,
            "credits": buildCreditView(snapshot) if snapshot.get("initialized") else None}


@router.post("/customer")
async def findCustomer(request: Request):
    """One account, by `userId` or by `email` in any letter case."""
    # the body is read here, not by FastAPI, which would answer a bad body with 422 before the key is checked
    try:
        body = json.loads(await cappedBody(request, _FORM_ROOM) or b"")
        userId, email = (value.strip() if isinstance(value, str) and "\x00" not in value else None
                         for value in (body.get("userId"), body.get("email")))
    except (ValueError, AttributeError, RecursionError):
        userId = email = None
    if not userId and not email:
        _refuse(422, "Send a userId or an email.", "BAD_REQUEST")
    try:
        user = await asyncio.to_thread(supportRepository.findUser, userId, email)
        return ORJSONResponse(await asyncio.to_thread(_facts, user) if user else {"found": False})
    except Exception as e:
        _unavailable("customer lookup", e)


@router.post("/files")
async def storeFile(request: Request):
    """Store one email attachment under its sender's address."""
    body = await cappedBody(request, MAX_FILE_BYTES + _FORM_ROOM)
    if body is None:
        _refuse(422, "The file is larger than 10 MB.", "FILE_REFUSED")

    async def replay():
        return {"type": "http.request", "body": body, "more_body": False}

    email = data = None
    name = ""
    try:
        async with Request(request.scope, replay).form(max_files=1, max_fields=1) as form:
            email, upload = form.get("email"), form.get("file")
            if isinstance(upload, UploadFile):
                name, data = upload.filename or "", await upload.read(MAX_FILE_BYTES + 1)
    except Exception:
        email = None
    if not isinstance(email, str) or "@" not in email or data is None:
        _refuse(422, "Send an email and a file.", "BAD_REQUEST")
    if len(data) > MAX_FILE_BYTES:
        _refuse(422, "The file is larger than 10 MB.", "FILE_REFUSED")
    contentType = await asyncio.to_thread(fileType, data, name)
    if contentType is None:
        _refuse(422, "This kind of file is not accepted.", "FILE_REFUSED")
    try:
        path = await asyncio.to_thread(uploadEmailFile, email, data, contentType)
    except Exception as e:
        _unavailable("file upload", e)
    return ORJSONResponse({"path": path, "type": contentType, "size": len(data)})


@router.get("/files")
async def fetchFile(path: str = ""):
    """Read one file of the SupportFiles bucket."""
    try:
        found = await asyncio.to_thread(readFile, path)
    except Exception as e:
        _unavailable("file read", e)
    if found is None:
        _refuse(404, "File not found.", "FILE_NOT_FOUND")
    data, contentType = found
    return Response(data, media_type=contentType,
                    headers={"X-Content-Type-Options": "nosniff", "Content-Disposition": "attachment"})
