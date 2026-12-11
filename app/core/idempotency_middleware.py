"""Replay a finished Idempotency-Key and attach X-Sync-Revision to writes."""

import logging
from typing import Optional

from sqlmodel import Session
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.idempotency import (
    claim_mutation,
    finish_mutation,
    release_claim,
    user_id_from_authorization,
)
from app.core.request_context import begin_request_box, current_revision
from app.models import ClientMutation

logger = logging.getLogger("uvicorn.error")

_MAX_KEY_LENGTH = 200


def _open_session() -> Session:
    # Look up the engine at call time so tests can swap in a sqlite engine.
    from app.database import engine

    return Session(engine)


def _replay(row: ClientMutation) -> Response:
    headers = {}
    if row.sync_revision is not None:
        headers["X-Sync-Revision"] = str(row.sync_revision)
    media_type = "application/json" if row.response_body else None
    return Response(
        content=row.response_body,
        status_code=row.status_code,
        headers=headers,
        media_type=media_type,
    )


def _with_revision(message: Message) -> Message:
    """Copy a response-start message and add the sync revision when one was written."""
    if message["type"] != "http.response.start":
        return message
    revision = current_revision()
    if revision is None:
        return message
    headers = MutableHeaders(raw=list(message.get("headers", [])))
    headers["X-Sync-Revision"] = str(revision)
    return {**message, "headers": headers.raw}


class IdempotencyMiddleware:
    """
    Phone writes send Idempotency-Key. The website does not.

    Website requests are forwarded as the route sent them, plus X-Sync-Revision.
    Rebuilding every response turned JSON into text/plain and could drop the
    connection. Browsers report that as a CORS error, and the website then says
    it cannot reach the API.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        device_id = headers.get("x-device-id")
        begin_request_box(device_id.strip() if device_id else None)

        method = scope.get("method", "GET").upper()
        raw_key = headers.get("idempotency-key")
        key = raw_key.strip() if raw_key else ""
        track = method not in ("GET", "HEAD", "OPTIONS") and bool(key)

        user_id: Optional[int] = None
        claimed = False
        stored = False

        async def send_through(message: Message) -> None:
            await send(_with_revision(message))

        try:
            if track:
                if len(key) > _MAX_KEY_LENGTH:
                    response = JSONResponse(
                        status_code=400,
                        content={"detail": "Idempotency-Key is too long"},
                    )
                    await response(scope, receive, send)
                    return

                user_id = user_id_from_authorization(headers.get("authorization"))
                if user_id is not None:
                    with _open_session() as db:
                        claimed_row = claim_mutation(db, user_id, key)
                    if isinstance(claimed_row, ClientMutation) and claimed_row.status_code != 0:
                        await _replay(claimed_row)(scope, receive, send)
                        return
                    if claimed_row == "in_progress":
                        response = JSONResponse(
                            status_code=409,
                            content={
                                "detail": "A request with this Idempotency-Key is already running.",
                            },
                        )
                        await response(scope, receive, send)
                        return
                    claimed = True

            if not claimed:
                await self.app(scope, receive, send_through)
                return

            status_code = 500
            raw_headers: list[tuple[bytes, bytes]] = []
            body = bytearray()

            async def send_buffered(message: Message) -> None:
                nonlocal status_code, raw_headers, stored
                if message["type"] == "http.response.start":
                    status_code = message["status"]
                    raw_headers = list(message.get("headers", []))
                    return
                if message["type"] != "http.response.body":
                    await send(message)
                    return

                body.extend(message.get("body", b""))
                if message.get("more_body", False):
                    return
                if stored:
                    return

                revision = current_revision()
                response_headers = MutableHeaders(raw=raw_headers)
                if revision is not None:
                    response_headers["X-Sync-Revision"] = str(revision)
                text = bytes(body).decode("utf-8", errors="replace")
                assert user_id is not None
                with _open_session() as db:
                    finish_mutation(db, user_id, key, status_code, text, revision)
                stored = True
                await send(
                    {
                        "type": "http.response.start",
                        "status": status_code,
                        "headers": response_headers.raw,
                    }
                )
                await send(
                    {
                        "type": "http.response.body",
                        "body": bytes(body),
                        "more_body": False,
                    }
                )

            await self.app(scope, receive, send_buffered)
        finally:
            if claimed and not stored and user_id is not None:
                try:
                    with _open_session() as db:
                        release_claim(db, user_id, key)
                except Exception:
                    logger.exception("Failed to release idempotency claim")
