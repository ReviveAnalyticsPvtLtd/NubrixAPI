"""Read a request body without ever holding an oversized one in memory."""

__all__ = ["cappedBody"]

from fastapi import Request

_DRAIN_BYTES = 16 * 1024 * 1024  # a phone's full-size photo sent by mistake still gets the "too large" answer


async def cappedBody(request: Request, cap: int) -> bytes | None:
    """The request body, or None once it passes `cap`, so an oversized body is never held whole. The rest is read
    and dropped (up to _DRAIN_BYTES or twice the cap): answering before the client finishes sending resets its connection instead."""
    body, seen = bytearray(), 0
    async for chunk in request.stream():
        seen += len(chunk)
        if seen > cap:
            body = None
            if seen > max(_DRAIN_BYTES, 2 * cap):
                break
        else:
            body += chunk
    return None if body is None else bytes(body)
