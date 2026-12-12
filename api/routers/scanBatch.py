"""
scanBatch.py

Photo-to-Data routes, mounted at /loaders/scanBatch (handoff rev 2, §4). Every route but the status poll needs an
active subscription; the poll takes the cached plan check. Every route checks the caller owns the project (the poll:
that the batch is the caller's). Inputs are read raw and checked in the service, so a malformed request
gets the contract's 400 BAD_REQUEST rather than FastAPI's 422, which the mobile client reads as an unreadable batch.
"""

import asyncio
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.routing import APIRoute
from starlette.datastructures import UploadFile
from fastapi.responses import ORJSONResponse

from api.commons import UserContext, requireActiveSubscription, requireProductAccess, requireProjectOwner
from api.services.scanBatchService import MAX_PAGE_BYTES, PHOTO_TOO_LARGE, UNKNOWN_PROJECT, scanBatchService
from nubrix.triggers.tasks import scanBatchTask
from utils.exceptionHandler import CustomException, raiseHttpException

class _ScanRoute(APIRoute):
    """Answers the owner check's PROJECT_NOT_FOUND with the contract's NOT_FOUND."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request):
            try:
                return await handler(request)
            except HTTPException as e:
                if isinstance(e.detail, dict) and e.detail.get("errorCode") == "PROJECT_NOT_FOUND":
                    raise HTTPException(status_code=404, detail={"status": 404, "message": UNKNOWN_PROJECT, "errorCode": "NOT_FOUND"})
                raise
        return handle


router = APIRouter(route_class=_ScanRoute)
UNAVAILABLE = "Something went wrong on our side. Please try again."
MAX_CONFIRM_BYTES = 2 * 1024 * 1024
_MULTIPART_ROOM = 64 * 1024  # the index field and part headers around the photo


def _celeryApp():
    from nubrix.triggers import celery as celeryModule
    return celeryModule.celeryApp


async def _run(function, *args, status: int = 200):
    try:
        return ORJSONResponse(status_code=status, content=await asyncio.to_thread(function, *args))
    except CustomException as e:
        raiseHttpException(e)
    except HTTPException:
        raise  # already flat, e.g. the owner check's 503 PROJECT_ACCESS_UNAVAILABLE
    except Exception as e:
        # any unexpected error (a database or storage outage, or a bug): flat 503, the detail stays in the log
        raiseHttpException(CustomException(e, statusCode=503, uiMessage=UNAVAILABLE))


def _badRequest(message: str):
    raiseHttpException(CustomException(ValueError(message), statusCode=400, uiMessage=message, errorCode="BAD_REQUEST"))


_DRAIN_BYTES = 16 * 1024 * 1024  # a phone's full-size photo sent by mistake still gets the "too large" answer


async def _cappedBody(request: Request, cap: int) -> bytes | None:
    """The request body, or None once it passes `cap`, so an oversized body is never held whole. The rest is read
    and dropped (up to _DRAIN_BYTES): answering before the client finishes sending resets its connection instead."""
    body, seen = bytearray(), 0
    async for chunk in request.stream():
        seen += len(chunk)
        if seen > cap:
            body = None
            if seen > _DRAIN_BYTES:
                break
        else:
            body += chunk
    return None if body is None else bytes(body)


# Declared before the batch routes, so "open" is never read as a batch id.
@router.get("/open/{projectId}")
async def listOpenBatches(projectId: str, user: UserContext = Depends(requireActiveSubscription)):
    """The caller's unconfirmed batches in a project, for the resume banner."""
    await asyncio.to_thread(requireProjectOwner, projectId, user)
    return await _run(scanBatchService.listOpen, projectId, user)


@router.post("/{projectId}")
async def createBatch(projectId: str, user: UserContext = Depends(requireActiveSubscription)):
    """Open a new, empty batch in a project."""
    await asyncio.to_thread(requireProjectOwner, projectId, user)
    return await _run(scanBatchService.createBatch, projectId, user)


@router.post("/{batchId}/page")
async def uploadPage(batchId: str, request: Request, user: UserContext = Depends(requireActiveSubscription)):
    """Store one page photo at its index; a page sent again for the same index replaces it."""
    body = await _cappedBody(request, MAX_PAGE_BYTES + _MULTIPART_ROOM)
    if body is None:
        _badRequest(PHOTO_TOO_LARGE)

    async def replay():
        return {"type": "http.request", "body": body, "more_body": False}

    data, index = None, None
    try:
        async with Request(request.scope, replay).form(max_files=1, max_fields=4) as form:
            upload, index = form.get("file"), form.get("index")
            if isinstance(upload, UploadFile):
                data = await upload.read(MAX_PAGE_BYTES + 1)
    except Exception:
        _badRequest("The page could not be uploaded. Please try again.")
    return await _run(scanBatchService.uploadPage, batchId, user, index, data)


@router.post("/{batchId}/process", status_code=202)
async def startProcessing(batchId: str, user: UserContext = Depends(requireActiveSubscription)):
    """Close the batch to uploads and start reading its pages."""
    return await _run(scanBatchService.startProcessing, batchId, user,
                      lambda b: scanBatchTask.sendProcess(_celeryApp(), b), status=202)


# Polled every 1.25 s: requireProductAccess remembers the plan answer for a minute, where requireActiveSubscription
# reads it on every call. Only an active subscription can create a batch, and the batch's user is checked each time.
@router.get("/{batchId}/status")
async def getStatus(batchId: str, user: UserContext = Depends(requireProductAccess)):
    """Reading progress. A pure read: the mobile client polls it every few seconds."""
    return await _run(scanBatchService.getStatus, batchId, user)


@router.get("/{batchId}/result")
async def getResult(batchId: str, user: UserContext = Depends(requireActiveSubscription)):
    """The whole draft table once the batch is ready."""
    return await _run(scanBatchService.getResult, batchId, user)


@router.delete("/{batchId}")
async def discardBatch(batchId: str, user: UserContext = Depends(requireActiveSubscription)):
    """Delete an unconfirmed batch and its photos. Discarding a missing batch also succeeds."""
    return await _run(scanBatchService.discard, batchId, user)


@router.post("/{batchId}/confirm", status_code=201)
async def confirmBatch(batchId: str, request: Request, user: UserContext = Depends(requireActiveSubscription)):
    """Store the user's reviewed table as a project table."""
    raw = await _cappedBody(request, MAX_CONFIRM_BYTES)
    if raw is None:
        _badRequest("This table is too large to save. Please split it into smaller batches.")
    try:
        body = json.loads(raw)
    except Exception:
        _badRequest("The table could not be saved because the request was not valid.")
    return await _run(scanBatchService.confirm, batchId, user, body,
                      lambda projectId, userId: scanBatchTask.sendKpis(_celeryApp(), projectId, userId), status=201)
