"""Serve the review queue on the loopback interface."""

from __future__ import annotations

import re
import secrets
import sqlite3
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

from pydantic import ValidationError

from bom_intelligence.review import (
    Action,
    AlreadyReviewedError,
    MappingCorrection,
    ReviewDecision,
    ReviewQueue,
    ReviewSnapshotError,
    ValueCorrection,
)
from bom_intelligence.review_view import item_page, page, queue_page

_ITEM = re.compile(r"/item/([0-9a-f]{64})")
_MAX_FORM_BYTES = 32_768


class ReviewServer(HTTPServer):
    def __init__(self, queue: ReviewQueue, port: int) -> None:
        self.queue = queue
        self.token = secrets.token_urlsafe(32)
        super().__init__(("127.0.0.1", port), _ReviewHandler)

    @property
    def host(self) -> str:
        return f"127.0.0.1:{self.server_port}"

    @property
    def url(self) -> str:
        return f"http://{self.host}"


class _ReviewHandler(BaseHTTPRequestHandler):
    server: ReviewServer
    timeout = 10

    def log_message(self, format: str, *args: object) -> None:
        # Request paths are local and individual item IDs need not be printed.
        pass

    def _headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        # Same-origin form submissions retain their Origin. Cross-origin referrers are omitted.
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
            "frame-ancestors 'none'; base-uri 'none'",
        )

    def _html(self, text: str, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = text.encode("utf-8")
        self.send_response(status)
        self._headers()
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: HTTPStatus) -> None:
        self._html(page(status.phrase, f"<h1>{status.phrase}</h1>"), status)

    def _valid_host(self) -> bool:
        if self.headers.get("Host") != self.server.host:
            self._error(HTTPStatus.FORBIDDEN)
            return False
        return True

    def do_GET(self) -> None:
        if not self._valid_host():
            return
        url = urlsplit(self.path)
        queue = self.server.queue
        if url.path == "/":
            params = parse_qs(url.query)
            offset = params.get("offset", ["0"])[0]
            if not re.fullmatch(r"[0-9]{1,8}", offset):
                self._error(HTTPStatus.BAD_REQUEST)
                return
            self._html(queue_page(list(queue.items.values()), queue.decisions(), int(offset)))
            return
        match = _ITEM.fullmatch(url.path)
        item = queue.items.get(match[1]) if match else None
        if item is None:
            self._error(HTTPStatus.NOT_FOUND)
            return
        self._html(item_page(item, queue.decisions().get(item.id), self.server.token))

    def do_POST(self) -> None:
        if not self._valid_host():
            return
        if self.headers.get("Origin") not in {None, self.server.url}:
            self._error(HTTPStatus.FORBIDDEN)
            return
        queue = self.server.queue
        match = _ITEM.fullmatch(self.path)
        item = queue.items.get(match[1]) if match else None
        if item is None:
            self._error(HTTPStatus.NOT_FOUND)
            return
        size = self.headers.get("Content-Length", "")
        if (
            self.headers.get_content_type() != "application/x-www-form-urlencoded"
            or not re.fullmatch(r"[0-9]{1,6}", size)
            or not 0 < int(size) <= _MAX_FORM_BYTES
        ):
            self._error(HTTPStatus.BAD_REQUEST)
            return
        evidence_count = len(item.mapping.request.evidence) if item.mapping is not None else 0
        try:
            values = parse_qs(
                self.rfile.read(int(size)).decode("utf-8"),
                keep_blank_values=True,
                errors="strict",
                max_num_fields=6 + evidence_count,
            )
            required_evidence = values.pop("required_evidence", [])
            if required_evidence and (
                len(required_evidence) > evidence_count
                or any(not re.fullmatch(r"[1-9][0-9]{0,5}", index) for index in required_evidence)
            ):
                raise ValueError("invalid required evidence")
            if any(len(entries) != 1 for entries in values.values()):
                raise ValueError("form fields must be unique")
            fields = {key: entries[0].strip() for key, entries in values.items()}
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST)
            return
        if not secrets.compare_digest(fields.get("csrf", "").encode(), self.server.token.encode()):
            self._error(HTTPStatus.FORBIDDEN)
            return
        try:
            action = Action(fields["action"])
            correction: ValueCorrection | MappingCorrection | None = None
            if action is Action.CORRECT:
                field, value = fields.get("field", ""), fields.get("value", "")
                correction = (
                    ValueCorrection(field=field, value=value)
                    if item.record is not None
                    else MappingCorrection.model_validate(
                        {
                            "field": field,
                            "subtype": value or None,
                            "required_evidence": tuple(int(index) for index in required_evidence),
                        }
                    )
                )
            decision = ReviewDecision(
                action=action,
                reviewer=fields.get("reviewer") or None,
                note=fields.get("note") or None,
                correction=correction,
            )
            queue.decide(item.id, decision)
        except AlreadyReviewedError:
            self._error(HTTPStatus.CONFLICT)
            return
        except ReviewSnapshotError:
            self._html(
                page(
                    "Batch changed",
                    "<h1>Review needs to be reopened</h1>"
                    "<p>Wait for the batch to finish, then restart the review command "
                    "to load the current candidates.</p>",
                ),
                HTTPStatus.CONFLICT,
            )
            return
        except ValidationError:
            self._html(
                item_page(
                    item,
                    None,
                    self.server.token,
                    error="Check that the correction uses the expected field and value format.",
                ),
                HTTPStatus.BAD_REQUEST,
            )
            return
        except (KeyError, ValueError):
            self._html(
                item_page(
                    item, None, self.server.token, error="Choose an action available for this item."
                ),
                HTTPStatus.BAD_REQUEST,
            )
            return
        except sqlite3.Error:
            self._error(HTTPStatus.SERVICE_UNAVAILABLE)
            return
        self.send_response(HTTPStatus.SEE_OTHER)
        self._headers()
        self.send_header("Location", f"/item/{item.id}")
        self.send_header("Content-Length", "0")
        self.end_headers()
