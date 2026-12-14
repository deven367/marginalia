"""Serve the local reading trainer and live metrics over HTTP."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from .classifier import GAP_HABITS, analyze_candidate, classify_candidate, resolve_model
from .fsrs import Rating, preview_intervals, schedule_card
from .report import reading_overview
from .store import Store

_BODY_LIMIT = 64 * 1024
_DUE_LIMIT = 8
_HIGHLIGHT_LIMIT = 3
_MIN_ANSWER_CHARS = 10
_ARCHIVE_ROUTE = re.compile(r"/api/cards/([^/]+)/archive")
_DEFAULT_ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_CSP = "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'"
_GAP_LABELS = {
    "undefined_term": "Undefined term",
    "unjustified_choice": "Unjustified choice",
    "scope_or_hedge": "Scope or hedge",
    "eval_validity": "Evaluation validity",
    "prerequisite_math": "Prerequisite math",
    "mechanism_or_derivation": "Mechanism or derivation",
    "untested_hypothesis": "Untested hypothesis",
    "highlight_defense": "Highlight defense",
}
_HIGHLIGHT_DRILL = {
    "kind": "highlight_drill",
    "gap_type": "highlight_defense",
    "defense_prompt": "State the highlighted claim, cite its strongest evidence, and name the strongest objection.",
    "answered_by_paper": False,
    "reference_answer": "",
    "paper_quote": "",
    "falsifying_check": "Find the result that supports the claim and name one observation that would contradict it.",
}


def _gap_label(gap: str) -> str:
    return _GAP_LABELS.get(gap, gap.replace("_", " ").capitalize())


def _now() -> datetime:
    return datetime.now().astimezone()


def _hostname(header: str) -> str:
    value = header.strip()
    if not value:
        return ""
    if "://" in value:
        try:
            return (urlsplit(value).hostname or "").casefold()
        except ValueError:
            return ""
    try:
        return (urlsplit(f"//{value}").hostname or "").casefold()
    except ValueError:
        return ""


def _allowed_hosts(extra: tuple[str, ...] = ()) -> frozenset[str]:
    configured = [
        host.strip().casefold()
        for host in os.environ.get("MARGINALIA_ALLOWED_HOSTS", "").split(",")
        if host.strip()
    ]
    return _DEFAULT_ALLOWED_HOSTS | frozenset(configured) | frozenset(h.casefold() for h in extra if h)


class APIError(Exception):
    def __init__(self, status: HTTPStatus, message: str):
        super().__init__(message)
        self.status = status


class _Study:
    """A consistent local view shared by the session, overview, and insights endpoints."""

    def __init__(self, store: Store, now: datetime):
        self.now = now
        today = now.date()
        annotations = store.list_annotations()
        papers = store.list_papers()
        self.cards = {row["annotation_key"]: row for row in store.list_cards()}
        self.first_reviewed_today = store.first_reviewed_today(today)
        inactive = frozenset(key for key, card in self.cards.items() if card["status"] != "open")
        analyses = {row["annotation_key"]: row for row in store.list_latest_analyses()}
        for row in annotations:
            if row["key"] not in analyses and classify_candidate(row) in ("open_loop", "hypothesis"):
                analyses[row["key"]] = analyze_candidate(row, "", use_llm=False)

        metrics, self.loops, self.queue, sampler, self.triage = reading_overview(
            annotations, papers, analyses, today, inactive_loop_keys=inactive,
        )
        self.new_loops = [row for row in self.loops if row["key"] not in inactive]
        self.sampler = [dict(row, **_HIGHLIGHT_DRILL) for row in sampler]
        annotation_by_key = {row["key"]: row for row in annotations}
        self.due = []
        for key, card in self.cards.items():
            if key in annotation_by_key and card["status"] == "review" and card["due_at"]:
                due_at = datetime.fromisoformat(card["due_at"])
                if due_at.tzinfo is None:
                    due_at = due_at.replace(tzinfo=UTC)
                row = dict(annotation_by_key[key], **analyses.get(key, _HIGHLIGHT_DRILL))
                self.due.append((due_at, row))
        self.due.sort(key=lambda entry: entry[0])
        tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        top_gap_type = metrics["top_gap_type"] or ""
        rec = metrics["recommended_unread_paper"]
        self.insights = {
            "status": "ok",
            "as_of": now.isoformat(),
            "open_loops_total": len(self.loops),
            "open_loops_unclosed": len(self.new_loops),
            "loops_closed": sum(self.cards.get(row["key"], {}).get("reps", 0) > 0 for row in self.loops),
            "loops_archived": sum(
                self.cards.get(row["key"], {}).get("status") == "archived" for row in self.loops
            ),
            "cards_due_today": sum(due_at < tomorrow for due_at, _ in self.due),
            "reviewed_today": store.reviewed_today_count(today),
            "streak_days": store.review_streak_days(today),
            "oldest_open_loop_days": metrics["oldest_open_loop_days"] or 0,
            "hypotheses_count": metrics["hypotheses_count"],
            "papers_touched": metrics["papers_touched"],
            "papers_total": metrics["papers_total"],
            "highlights_total": metrics["highlights_total"],
            "top_gap_type": top_gap_type,
            "top_gap_label": _gap_label(top_gap_type) if top_gap_type else "",
            "top_gaps": [dict(gap, label=_gap_label(gap["gap_type"])) for gap in metrics["top_gaps"]],
            "recommended_unread_paper": rec or {"key": "", "title": "", "score": 0, "matched_keywords": []},
            "recommended_unread_paper_title": rec["title"] if rec else "",
        }
        self.hygiene = {
            "orphan_annotations": metrics["orphan_annotations"],
            "papers_unfiled": metrics["papers_unfiled"],
        }

    def _entry(self, row: dict, *, practice: bool = False) -> dict:
        card = self.cards.get(row["key"])
        page = row["annotation_page_label"]
        if not page and row["annotation_page_index"] is not None:
            page = str(row["annotation_page_index"] + 1)
        gap = row["gap_type"]
        return {
            "annotation_key": row["key"],
            "paper_title": row["paper_title"] or row["attachment_title"] or (
                "Untitled paper" if row["paper_key"] else "Unlinked annotation"
            ),
            "page": page,
            "annotation_text": row["annotation_text"] or "",
            "annotation_comment": row["annotation_comment"] or "",
            "kind": row["kind"],
            "gap_type": gap,
            "gap_label": _gap_label(gap),
            "gap_habit": GAP_HABITS.get(gap, "Review this gap against the cited pages."),
            "defense_prompt": row["defense_prompt"] or "",
            "answered_by_paper": row["answered_by_paper"],
            "paper_quote": row["paper_quote"] or "",
            "reference_answer": row["reference_answer"] or "",
            "falsifying_check": row["falsifying_check"] or "",
            "card_state": card["status"] if card else "open",
            "user_answer": card["user_answer"] if card else "",
            "interval_previews": preview_intervals(card, self.now) if practice else {},
        }

    def session(self, include_all: bool) -> dict:
        due = [row for due_at, row in self.due if due_at <= self.now][:_DUE_LIMIT]
        took_new_loop = any(row["key"] in self.first_reviewed_today for row in self.loops)
        new = self.new_loops
        if not include_all:
            new = [] if took_new_loop else new[:1]
        highlights = []
        if not due and not new:
            highlights = [
                row for row in self.sampler
                if self.cards.get(row["key"], {}).get("status", "open") == "open"
            ][:_HIGHLIGHT_LIMIT]
        upcoming = [
            int((due_at - self.now).total_seconds())
            for due_at, _ in self.due
            if due_at > self.now and (due_at - self.now).total_seconds() <= 3600
        ]
        return {
            "due_cards": [self._entry(row, practice=True) for row in due],
            "new_loops": [self._entry(row, practice=True) for row in new],
            "highlight_drills": [self._entry(row, practice=True) for row in highlights],
            "next_due_in_seconds": min(upcoming) if upcoming else None,
        }

    def overview(self) -> dict:
        return {
            "insights": self.insights,
            "loops": [self._entry(row) for row in self.loops],
            "queue": [self._entry(row) for row in self.queue],
            "sampler": [self._entry(row) for row in self.sampler[:_HIGHLIGHT_LIMIT]],
            "triage": {"papers": self.triage, **self.hygiene},
        }


class MarginaliaApp:
    def __init__(
        self, db_path: Path, reports_dir: Path | None = None,
        allowed_hosts: tuple[str, ...] = (),
    ):
        self.db_path = db_path
        self.reports_dir = reports_dir
        self.allowed_hosts = _allowed_hosts(allowed_hosts)

    def handler(self):
        return partial(_Handler, app=self)

    def get(self, path: str, query: str) -> dict:
        if path not in ("/api/insights", "/api/session", "/api/overview"):
            raise APIError(HTTPStatus.NOT_FOUND, "Endpoint not found.")
        with Store(self.db_path) as store, store.transaction(immediate=False):
            study = _Study(store, _now())
        if path == "/api/session":
            return study.session("1" in parse_qs(query).get("include_all", []))
        if path == "/api/overview":
            return study.overview()
        return study.insights

    def review(self, body: dict) -> dict:
        key = body.get("annotation_key")
        rating = body.get("rating")
        answer = body.get("user_answer")
        if not isinstance(key, str) or not key.strip():
            raise APIError(HTTPStatus.BAD_REQUEST, "annotation_key must be a non-empty string.")
        if type(rating) is not int or rating not in tuple(Rating):
            raise APIError(HTTPStatus.BAD_REQUEST, "rating must be an integer from 1 to 4.")
        if not isinstance(answer, str):
            raise APIError(HTTPStatus.BAD_REQUEST, "user_answer must be a string.")
        answer = answer.strip()

        with Store(self.db_path) as store:
            now = _now()
            with store.transaction():
                self._require_annotation(store, key)
                card = store.get_card(key)
                if card and card["status"] == "archived":
                    raise APIError(HTTPStatus.CONFLICT, "Restore this archived card before reviewing it.")
                if card and card["status"] == "review" and card["due_at"]:
                    due_at = datetime.fromisoformat(card["due_at"])
                    if due_at.tzinfo is None:
                        due_at = due_at.replace(tzinfo=UTC)
                    if due_at > now:
                        raise APIError(HTTPStatus.CONFLICT, "This card is not due for review yet.")
                if not answer or ((not card or card["status"] == "open") and len(answer) < _MIN_ANSWER_CHARS):
                    raise APIError(
                        HTTPStatus.BAD_REQUEST,
                        f"Write at least {_MIN_ANSWER_CHARS} characters in your own words before rating.",
                    )
                updated = schedule_card(card, rating, now)
                updated["user_answer"] = answer
                store.upsert_card(key, updated)
                store.record_review(key, rating, answer, updated["scheduled_days"], updated["last_reviewed_at"])
                saved = store.get_card(key)
            with store.transaction(immediate=False):
                insights = _Study(store, now).insights
            return {"ok": True, "card": saved, "insights": insights}

    def archive(self, key: str, body: dict) -> dict:
        archived = body.get("archived")
        if type(archived) is not bool:
            raise APIError(HTTPStatus.BAD_REQUEST, "archived must be a boolean.")
        with Store(self.db_path) as store, store.transaction():
            self._require_annotation(store, key)
            card = store.get_card(key)
            restored_status = "review" if card and card["reps"] else "open"
            status = "archived" if archived else restored_status
            store.upsert_card(key, {"status": status})
            return {"ok": True, "card": store.get_card(key)}

    @staticmethod
    def _require_annotation(store: Store, key: str) -> None:
        if not store.list_annotations(key=key):
            raise APIError(HTTPStatus.NOT_FOUND, "Annotation not found.")


class _Handler(BaseHTTPRequestHandler):
    timeout = 10

    def __init__(self, *args, app: MarginaliaApp):
        self.app = app
        super().__init__(*args)

    def _check_request_origin(self, *, require_origin: bool = False) -> bool:
        host = _hostname(self.headers.get("Host", ""))
        if host and host not in self.app.allowed_hosts:
            self._json(HTTPStatus.FORBIDDEN, {"error": "Host not allowed."})
            return False
        origin = self.headers.get("Origin", "").strip()
        if origin and _hostname(origin) not in self.app.allowed_hosts:
            self._json(HTTPStatus.FORBIDDEN, {"error": "Origin not allowed."})
            return False
        return True

    def do_GET(self) -> None:
        if not self._check_request_origin():
            return
        try:
            url = urlsplit(self.path)
        except ValueError:
            self._json(HTTPStatus.BAD_REQUEST, {"error": "Malformed request URL."})
            return
        if url.path == "/":
            html = files("marginalia").joinpath("static", "index.html").read_bytes()
            self._send(HTTPStatus.OK, html, "text/html; charset=utf-8")
        elif url.path == "/favicon.svg":
            icon = files("marginalia").joinpath("static", "favicon.svg").read_bytes()
            self._send(HTTPStatus.OK, icon, "image/svg+xml")
        elif url.path == "/health":
            self._json(HTTPStatus.OK, {"status": "ok"})
        else:
            self._api(self.app.get, url.path, url.query)

    def do_POST(self) -> None:
        if not self._check_request_origin(require_origin=True):
            return
        try:
            path = urlsplit(self.path).path
        except ValueError:
            self._json(HTTPStatus.BAD_REQUEST, {"error": "Malformed request URL."})
            return
        archive = _ARCHIVE_ROUTE.fullmatch(path)
        if path == "/api/review":
            self._api(self._post, self.app.review)
        elif archive:
            self._api(self._post, partial(self.app.archive, unquote(archive[1])))
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "Endpoint not found."})

    def _post(self, action) -> dict:
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]):
            raise APIError(HTTPStatus.BAD_REQUEST, "A valid Content-Length is required.")
        digits = lengths[0].lstrip("0")
        if len(digits) > len(str(_BODY_LIMIT)) or int(digits or "0") > _BODY_LIMIT:
            raise APIError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Request body exceeds 64 KB.")
        if self.headers.get_content_type() != "application/json":
            raise APIError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Send the request body as application/json.")
        length = int(digits or "0")
        try:
            data = self.rfile.read(length)
            if len(data) != length:
                raise ValueError("Incomplete request body")
            body = json.loads(data.decode("utf-8"))
        except (ValueError, RecursionError, TimeoutError):
            raise APIError(HTTPStatus.BAD_REQUEST, "Request body must contain valid UTF-8 JSON.") from None
        if not isinstance(body, dict):
            raise APIError(HTTPStatus.BAD_REQUEST, "Request body must be a JSON object.")
        return action(body)

    def _api(self, action, *args) -> None:
        try:
            result = action(*args)
        except APIError as exc:
            self._json(exc.status, {"error": str(exc)})
        except sqlite3.Error as exc:
            self.log_error("SQLite request failed: %s", exc)
            self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "The local database is temporarily unavailable."})
        except UnicodeEncodeError:
            self._json(HTTPStatus.BAD_REQUEST, {"error": "Request fields must contain valid Unicode."})
        except Exception as exc:
            self.log_error("Unexpected request error: %s", exc)
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Internal server error."})
        else:
            self._json(HTTPStatus.OK, result)

    def _json(self, status: HTTPStatus, result: dict) -> None:
        self._send(status, json.dumps(result).encode("utf-8"), "application/json; charset=utf-8")

    def _send(self, status: HTTPStatus, content: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", _CSP)
        self.end_headers()
        self.wfile.write(content)


def serve(
    db_path: Path, reports_dir: Path | None = None, host: str = "127.0.0.1", port: int = 8781,
    allowed_hosts: tuple[str, ...] = (),
) -> None:
    app = MarginaliaApp(db_path, reports_dir, allowed_hosts=(host, *allowed_hosts))
    # Complete any migration before concurrent request threads open the database.
    with Store(db_path):
        pass
    with ThreadingHTTPServer((host, port), app.handler()) as server:
        print(f"Marginalia listening on http://{host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
