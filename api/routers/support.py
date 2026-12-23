"""
support.py

The contact form. A signed-in user sends it as multipart: `ticket` (JSON) and up to three `screenshots`. No active
plan is needed: someone whose plan ended must still be able to ask for help.
"""

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import ORJSONResponse
from starlette.datastructures import UploadFile

from api.commons import UserContext, requireProjectOwner, subscriptionEntitlementService, verifyUser
from api.services.support.masking import maskSecrets
from api.services.support.supportFiles import imageType, uploadFormImage
from api.services.support.supportForm import UNREADABLE, InvalidForm, SupportForm, parseForm
from api.services.support.supportRepository import RateLimited, supportRepository
from utils.exceptionHandler import raiseFeatureGateHttpException
from utils.logger import logger
from utils.requestBody import cappedBody

router = APIRouter()

MAX_IMAGES = 3
MAX_IMAGE_BYTES = 5 * 1024 * 1024
_FORM_ROOM = 128 * 1024  # the ticket JSON and the part headers around the images
TOO_LARGE = "Each image must be 5 MB or smaller."


def _refuse(status: int, message: str, errorCode: str, reason: str):
    raiseFeatureGateHttpException(statusCode=status, uiMessage=message, errorCode=errorCode,
                                  backendLogMessage=f"Support form refused: {reason}")


async def _readForm(request: Request) -> tuple[SupportForm, list[dict]]:
    body = await cappedBody(request, MAX_IMAGES * MAX_IMAGE_BYTES + _FORM_ROOM)
    if body is None:
        raise InvalidForm(TOO_LARGE)

    async def replay():
        return {"type": "http.request", "body": body, "more_body": False}

    images = []
    try:
        # one image over the limit is still read, so that the user hears which limit was passed
        async with Request(request.scope, replay).form(max_files=MAX_IMAGES + 1, max_fields=1) as form:
            ticket = form.get("ticket")
            for upload in form.getlist("screenshots"):
                if isinstance(upload, UploadFile):
                    images.append({"name": upload.filename or "", "data": await upload.read(MAX_IMAGE_BYTES + 1)})
    except Exception:
        raise InvalidForm(UNREADABLE) from None
    if not isinstance(ticket, str):
        raise InvalidForm(UNREADABLE)
    parsed = parseForm(ticket)
    if len(images) > MAX_IMAGES:
        raise InvalidForm("Choose up to 3 images.")
    for image in images:
        if len(image["data"]) > MAX_IMAGE_BYTES:
            raise InvalidForm(TOO_LARGE)
        image["type"] = imageType(image["data"])
        if image["type"] is None:
            raise InvalidForm("Use PNG, JPG or WebP images.")
    return parsed, images


def _plan(userId: str) -> tuple[str | None, str | None]:
    """The user's plan and its status, for whoever answers. A billing problem must not stop a request for help."""
    try:
        entitlement = subscriptionEntitlementService.get(userId)
        return entitlement.planType, entitlement.status
    except Exception as e:
        logger.warning("Support form: plan lookup failed for userId={}: {}", userId, type(e).__name__)
        return None, None


def _save(form: SupportForm, images: list[dict], user: UserContext, browser: str) -> int:
    submissionId = str(form.submissionId)
    existing = supportRepository.checkForm(user.userId, submissionId)
    if existing is not None:
        return existing
    plan, planStatus = _plan(user.userId)
    attachments = [
        # cut first: cleaning takes far longer for a longer text
        {"name": maskSecrets("".join(c for c in image["name"][:200] if c.isprintable())) or f"screenshot-{number}",
         "type": image["type"], "size": len(image["data"]),
         "path": uploadFormImage(user.userId, submissionId, number, image["data"], image["type"])}
        for number, image in enumerate(images, start=1)
    ]
    help_ = form.kind == "help"
    ticket = {
        "kind": form.kind, "topic": form.topic if help_ else form.area, "issue": form.issue if help_ else None,
        "blocking": form.blocking if help_ else None, "name": form.name, "email": user.email, "userId": user.userId,
        "projectId": form.project, "plan": plan, "submissionId": submissionId,
        "form": {**form.answers(), "browser": browser[:300], **({"planStatus": planStatus} if planStatus else {})},
    }
    return supportRepository.saveForm(ticket, {"subject": form.subject, "body": form.description}, attachments)


@router.post("/tickets")
async def createTicket(request: Request, user: UserContext = Depends(verifyUser)):
    """Save the form as a ticket. Sending the same submissionId again returns the same ticket."""
    try:
        form, images = await _readForm(request)
        if form.project:
            await asyncio.to_thread(requireProjectOwner, form.project, user)
        ticketId = await asyncio.to_thread(_save, form, images, user, request.headers.get("user-agent", ""))
    except InvalidForm as e:
        _refuse(422, str(e), "INVALID_FORM", "invalid")
    except RateLimited:
        _refuse(429, "You've sent several requests in a short time. Please try again later.", "RATE_LIMITED",
                f"rate limit, userId={user.userId}")
    except HTTPException:
        raise  # already flat: the project check's 404 or 503
    except Exception as e:
        # only the type: a database error can quote the row, which holds the customer's text
        logger.error("Support form could not be saved for userId={}: {}", user.userId, type(e).__name__)
        _refuse(503, "Support is not available right now. Please try again later.", "SUPPORT_UNAVAILABLE", type(e).__name__)
    return ORJSONResponse({"status": "SUCCESS", "data": {"ticketNumber": f"T-{ticketId}", "email": user.email}})
