"""Tests for the local scheduler, persistence, and trainer HTTP interface."""

from __future__ import annotations

import json
import socket
import sqlite3
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta, timezone
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from marginalia import cli, web
from marginalia.fsrs import Rating, preview_intervals, schedule_card
from marginalia.store import Store

NOW = datetime(2026, 12, 14, 12, tzinfo=UTC)


def _item(key, item_type, version=1, **fields):
    return {"key": key, "version": version, "data": {"itemType": item_type, **fields}}


def _annotation(key, version=1, *, parent="PDF", color="#ff6666", **fields):
    return _item(
        key, "annotation", version, parentItem=parent, annotationType="highlight",
        annotationColor=color, **fields,
    )


def _analysis(**changes):
    return {
        "kind": "open_loop",
        "gap_type": "eval_validity",
        "answered_by_paper": True,
        "paper_quote": "[Page 2] The encoder split is held out.",
        "reference_answer": "The split prevents training-set leakage.",
        "defense_prompt": "Which split measures encoder generalization?",
        "falsifying_check": "",
        "had_context": True,
        **changes,
    }


class SchedulerTests(unittest.TestCase):
    def test_new_card_intervals_are_exact(self):
        for rating, interval in zip(Rating, (10 / 1440, 1, 3, 7), strict=True):
            with self.subTest(rating=rating):
                card = schedule_card(None, rating, NOW)
                self.assertEqual(card["scheduled_days"], interval)
                self.assertEqual(card["stability"], interval)
                if interval < 1:
                    expected_due = (NOW + timedelta(days=interval)).isoformat()
                else:
                    expected_due = (NOW + timedelta(days=int(interval))).replace(
                        hour=0, minute=0, second=0, microsecond=0,
                    ).isoformat()
                self.assertEqual(card["due_at"], expected_due)
                self.assertEqual(card["last_reviewed_at"], NOW.isoformat())
                self.assertEqual((card["status"], card["reps"], card["lapses"]), ("review", 1, 0))
        self.assertEqual(preview_intervals({"reps": 0}, NOW), {1: "10m", 2: "1d", 3: "3d", 4: "7d"})

    def test_recall_growth_uses_rating_elapsed_time_and_difficulty(self):
        initial = schedule_card(None, Rating.GOOD, NOW)
        next_review = NOW + timedelta(days=3)
        intervals = [schedule_card(initial, rating, next_review)["scheduled_days"] for rating in Rating]
        self.assertEqual(intervals, sorted(set(intervals)))
        self.assertGreater(intervals[2], initial["scheduled_days"])

        initial = {"reps": 10, "stability": 40.0, "difficulty": 3.0, "last_reviewed_at": NOW.isoformat()}
        early = schedule_card(initial, Rating.GOOD, NOW)
        overdue = schedule_card(initial, Rating.GOOD, NOW + timedelta(days=360))
        difficult = schedule_card(dict(initial, difficulty=9.0), Rating.GOOD, NOW)
        self.assertGreater(overdue["stability"], early["stability"])
        self.assertLess(difficult["stability"], early["stability"])
        self.assertEqual(early["reps"], 11)

    def test_lapse_utc_normalization_and_interval_limits(self):
        initial = schedule_card(None, Rating.HARD, NOW)
        local = NOW.astimezone(timezone(timedelta(hours=-5)))
        lapse = schedule_card(dict(initial, status="archived"), Rating.AGAIN, local)
        self.assertEqual(lapse["due_at"], (NOW + timedelta(minutes=10)).isoformat())
        self.assertEqual((lapse["status"], lapse["lapses"]), ("archived", 1))
        self.assertLess(lapse["stability"], initial["stability"])
        self.assertGreater(lapse["difficulty"], initial["difficulty"])
        self.assertEqual(schedule_card(dict(lapse, difficulty=10), 1, NOW)["difficulty"], 10)
        recovered = schedule_card(dict(lapse, difficulty=1), 4, NOW.replace(tzinfo=None))
        self.assertEqual(recovered["difficulty"], 1)
        self.assertGreater(recovered["scheduled_days"], 1)

        # Multiplicative growth: 4 consecutive on-time Good reviews reach > 30 days.
        progressed = schedule_card(None, Rating.GOOD, NOW)
        t = NOW
        for _ in range(3):
            t = t + timedelta(days=int(progressed["scheduled_days"]))
            progressed = schedule_card(progressed, Rating.GOOD, t)
        self.assertGreater(progressed["scheduled_days"], 30)

        # Lapsing a high-stability card preserves proportional stability (no 1-day cap).
        mature = {"reps": 6, "stability": 80.0, "difficulty": 4.0, "last_reviewed_at": NOW.isoformat()}
        mature_lapse = schedule_card(mature, Rating.AGAIN, NOW + timedelta(days=80))
        self.assertGreater(mature_lapse["stability"], 10.0)
        self.assertEqual(mature_lapse["scheduled_days"], 10 / 1440)

        huge = {"reps": 50, "stability": 3650, "difficulty": 5}
        self.assertEqual(schedule_card(huge, 4, NOW)["scheduled_days"], 3650)
        self.assertEqual(preview_intervals(huge, NOW)[4], "10y")
        month = {"reps": 4, "stability": 55, "difficulty": 5, "last_reviewed_at": NOW.isoformat()}
        self.assertTrue(preview_intervals(month, NOW + timedelta(days=55))[3].endswith("mo"))
        week = {"reps": 2, "stability": 13, "difficulty": 10, "last_reviewed_at": "2026-12-14 12:00:00"}
        self.assertEqual(preview_intervals(week, NOW)[2], "2w")
        for invalid in (0, 5, "3", 3.0, True):
            with self.subTest(rating=invalid), self.assertRaises(ValueError):
                schedule_card(None, invalid, NOW)


class StoreTrainerTests(unittest.TestCase):
    def test_card_defaults_partial_updates_review_history_survive_item_delete(self):
        with Store(":memory:") as store:
            store.upsert_item(_annotation("A"))
            self.assertIsNone(store.get_card("A"))
            store.upsert_card("A", {})
            self.assertEqual(
                {key: value for key, value in store.get_card("A").items() if key != "updated_at"},
                {"annotation_key": "A", "status": "open", "stability": 0.0, "difficulty": 5.0,
                 "reps": 0, "lapses": 0, "due_at": None, "last_reviewed_at": None, "user_answer": ""},
            )
            with store.transaction():
                store.upsert_card("A", dict(schedule_card(None, 3, NOW), user_answer="first answer"))
                store.record_review("A", 3, "first answer", 3, NOW.isoformat())
            store.upsert_card("A", {"status": "archived"})
            self.assertEqual(store.list_cards(), [store.get_card("A")])
            self.assertEqual(store.get_card("A")["user_answer"], "first answer")
            self.assertEqual(store.get_card("A")["reps"], 1)
            self.assertEqual(store.list_reviews(), [{
                "id": 1, "annotation_key": "A", "rating": 3, "user_answer": "first answer",
                "scheduled_days": 3.0, "reviewed_at": NOW.isoformat(),
            }])
            # Zotero item deletion must NEVER wipe user cards or review history.
            store.delete_items(["A"])
            self.assertEqual(len(store.list_cards()), 1)
            self.assertEqual(len(store.list_reviews()), 1)

    def test_local_review_counts_streak_and_first_review_dates(self):
        today = NOW.date()
        with Store(":memory:") as store:
            self.assertEqual(store.reviewed_today_count(today), 0)
            self.assertEqual(store.review_streak_days(today), 0)
            for key, stamp in [
                ("A", "2026-12-10T15:00:00Z"), ("A", "2026-12-12T15:00:00Z"),
                ("A", "2026-12-13T15:00:00Z"), ("A", "2026-12-13T18:00:00Z"),
                ("B", "2026-12-16T15:00:00Z"),
            ]:
                store.upsert_item(_annotation(key))
                store.record_review(key, 3, "", 3, stamp)
            self.assertEqual(store.review_streak_days(today), 2)
            store.record_review("A", 3, "", 3, "2026-12-14T15:00:00Z")
            store.upsert_item(_annotation("C"))
            store.record_review("C", 3, "", 3, NOW.isoformat())
            self.assertEqual(store.reviewed_today_count(today), 2)
            self.assertEqual(store.review_streak_days(today), 3)
            self.assertEqual(store.first_reviewed_today(today), {"C"})
            self.assertEqual(store.review_streak_days(date(2026, 12, 19)), 0)

    def test_cache_prefers_current_version_context_and_recency(self):
        with Store(":memory:") as store:
            store.upsert_item(_annotation("A"))
            store.save_analysis("A", 1, "stale", _analysis())
            store.upsert_item(_annotation("A", 2))
            store.save_analysis("A", 2, "context-new", _analysis(reference_answer="preferred"))
            store.save_analysis("A", 2, "context-old", _analysis())
            store.save_analysis("A", 2, "no-context-newest", _analysis(had_context=False))
            store.connection.executemany("UPDATE analyses SET analyzed_at = ? WHERE model = ?", [
                ("2026-12-17T00:00:00", "stale"),
                ("2026-12-14T00:00:00", "context-new"),
                ("2026-12-13T00:00:00", "context-old"),
                ("2026-12-16T00:00:00", "no-context-newest"),
            ])
            [preferred] = store.list_latest_analyses()
            self.assertEqual(preferred["annotation_version"], 2)
            self.assertEqual(preferred["reference_answer"], "preferred")
            self.assertIs(preferred["had_context"], True)
            self.assertIs(preferred["answered_by_paper"], True)
            self.assertEqual(preferred["analysis_source"], "llm")
            self.assertEqual(store.list_latest_analyses("stale"), [])
            self.assertEqual(store.list_latest_analyses("no-context-newest")[0]["model"], "no-context-newest")

    def test_file_store_uses_wal_and_migrates_an_older_cache(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        path = root / "legacy.db"
        with Store(path) as store:
            store.upsert_item(_annotation("A"))
            store.save_analysis("A", 1, "older", _analysis(had_context=False))
            store.connection.execute("ALTER TABLE analyses DROP COLUMN had_context")
            store.connection.execute("DROP TABLE cards")
            store.connection.execute("DROP TABLE reviews")
            store.connection.execute("""
                CREATE TABLE cards (
                    annotation_key TEXT PRIMARY KEY REFERENCES items(key) ON DELETE CASCADE,
                    status TEXT NOT NULL DEFAULT 'open', stability REAL NOT NULL DEFAULT 0.0,
                    difficulty REAL NOT NULL DEFAULT 5.0, reps INTEGER NOT NULL DEFAULT 0,
                    lapses INTEGER NOT NULL DEFAULT 0, due_at TEXT, last_reviewed_at TEXT,
                    user_answer TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            store.connection.execute("""
                CREATE TABLE reviews (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    annotation_key TEXT NOT NULL REFERENCES items(key) ON DELETE CASCADE,
                    rating INTEGER NOT NULL, user_answer TEXT NOT NULL DEFAULT '',
                    scheduled_days REAL NOT NULL, reviewed_at TEXT NOT NULL
                )
            """)
            store.upsert_card("A", {"user_answer": "keep me", "reps": 1, "status": "review"})
            store.record_review("A", 3, "keep me", 3.0, NOW.isoformat())
        with Store(path) as store, Store(path) as reader:
            self.assertEqual(store.connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(store.connection.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
            self.assertIs(store.list_latest_analyses()[0]["had_context"], False)
            self.assertEqual(store.get_card("A")["user_answer"], "keep me")
            self.assertEqual(len(store.list_reviews()), 1)
            store.delete_items(["A"])
            self.assertEqual(store.get_card("A")["user_answer"], "keep me")
            self.assertEqual(len(store.list_reviews()), 1)
            with store.transaction():
                store.upsert_card("B", {})
                self.assertIsNone(reader.get_card("B"))
            self.assertIsNotNone(reader.get_card("B"))


class WebTrainerTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.db = root / "loops.db"
        self.reports = root / "reports"
        self.reports.mkdir()
        (self.reports / "insights.json").write_text('{"open_loops_total": 999}', encoding="utf-8")
        self.clock = self.enterContext(patch.object(web, "_now", return_value=NOW))
        self.enterContext(patch.object(web._Handler, "log_message"))
        with Store(self.db) as store:
            store.upsert_collection({"key": "C", "name": "Library"})
            for entry in (
                _item("P", "journalArticle", title="Encoder <Study>", collections=["C"]),
                _item("PDF", "attachment", parentItem="P", contentType="application/pdf"),
                _item("UNREAD", "preprint", title="Encoder calibration"),
                _item("OTHER", "book", title="Unrelated title"),
                _annotation("A", annotationText="The encoder split.", annotationComment="Why this encoder?",
                            annotationPageLabel="ii", dateAdded="2026-12-10T00:00:00Z"),
                _annotation("B", annotationText="Encoder calibration error.", annotationSortIndex="00008|00",
                            dateAdded="2026-12-01T00:00:00Z"),
                _annotation("C", annotationText="Encoder baseline."),
                _annotation("D", annotationText="Encoder comparisons."),
                _annotation("HUNCH", color="#5fb236", annotationComment="Maybe the encoder drifts."),
                _annotation("HIGHLIGHT", color="#ffd400", annotationText="An unadorned passage."),
                _annotation("ORPHAN", parent="MISSING", color="#ffd400", annotationText="Orphan text."),
                _annotation("TRASH", deleted=1, annotationText="Discarded."),
            ):
                store.upsert_item(entry)
            store.save_analysis("A", 1, "cached", _analysis())
            store.save_analysis("B", 1, "cached", _analysis(
                answered_by_paper=False, paper_quote="", reference_answer="Check the appendix first.",
                falsifying_check="Compare the encoder on one shifted split.",
            ))
        app = web.MarginaliaApp(self.db, self.reports)
        self.server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), app.handler()))
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, headers=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            if isinstance(body, (dict, list)):
                body = json.dumps(body).encode()
                headers = {"Content-Type": "application/json", **(headers or {})}
            connection.request(method, path, body, headers or {})
            response = connection.getresponse()
            content = response.read()
            if response.headers.get_content_type() == "application/json":
                self.assertEqual(response.headers["Content-Type"], "application/json; charset=utf-8")
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                content = json.loads(content)
            return response.status, response.headers, content
        finally:
            connection.close()

    def get(self, path):
        status, _, body = self.request("GET", path)
        self.assertEqual(status, 200)
        return body

    def post(self, path, body, *, status=200, headers=None):
        code, _, data = self.request("POST", path, body, headers)
        self.assertEqual(code, status, data)
        return data

    def test_root_health_and_unknown_routes(self):
        code, headers, html = self.request("GET", "/")
        self.assertEqual(code, 200)
        self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
        for text in (b"Daily Drill", b"Gaps &amp; Loops", b"Experiment Queue", b"Triage &amp; Hygiene",
                     b"Reveal Reference", b"textContent", b'/favicon.svg'):
            self.assertIn(text, html)
        self.assertNotIn(b"innerHTML", html)
        code, headers, icon = self.request("GET", "/favicon.svg")
        self.assertEqual((code, headers["Content-Type"]), (200, "image/svg+xml"))
        self.assertIn(b"<svg", icon)
        self.assertEqual(self.get("/health"), {"status": "ok"})
        for method in ("GET", "POST"):
            code, _, data = self.request(method, "/api/missing")
            self.assertEqual((code, data["error"]), (404, "Endpoint not found."))

    def test_session_cache_daily_target_and_overview(self):
        session = self.get("/api/session")
        self.assertEqual(session["due_cards"], [])
        self.assertEqual(session["highlight_drills"], [])
        [card] = session["new_loops"]
        self.assertEqual(card, {
            "annotation_key": "A", "paper_title": "Encoder <Study>", "page": "ii",
            "annotation_text": "The encoder split.", "annotation_comment": "Why this encoder?",
            "kind": "open_loop", "gap_type": "eval_validity", "gap_label": "Evaluation validity",
            "gap_habit": "Match the claim to the exact metric, baseline, and data split that test it.",
            "defense_prompt": "Which split measures encoder generalization?", "answered_by_paper": True,
            "paper_quote": "[Page 2] The encoder split is held out.",
            "reference_answer": "The split prevents training-set leakage.",
            "falsifying_check": "", "card_state": "open", "user_answer": "",
            "interval_previews": {"1": "10m", "2": "1d", "3": "3d", "4": "7d"},
        })
        overview = self.get("/api/overview")
        self.assertEqual(set(overview), {"insights", "loops", "queue", "sampler", "triage"})
        self.assertEqual(
            [row["annotation_key"] for row in self.get("/api/session?include_all=1")["new_loops"]],
            ["A", "B", "C", "D"],
        )
        self.assertEqual(overview["loops"][1]["page"], "9")
        self.assertEqual(overview["loops"][1]["reference_answer"], "Check the appendix first.")
        self.assertEqual(overview["queue"][0]["annotation_key"], "HUNCH")
        self.assertEqual(overview["queue"][1]["falsifying_check"], "Compare the encoder on one shifted split.")
        self.assertEqual(overview["sampler"][0]["kind"], "highlight_drill")
        self.assertEqual(overview["triage"]["orphan_annotations"], 1)
        self.assertEqual(overview["triage"]["papers_unfiled"], 2)
        insights = self.get("/api/insights")
        self.assertEqual(insights, overview["insights"])
        self.assertEqual(
            {field: insights[field] for field in (
                "status", "as_of", "open_loops_total", "open_loops_unclosed", "loops_closed", "cards_due_today",
                "reviewed_today", "streak_days", "oldest_open_loop_days", "hypotheses_count", "papers_touched",
                "papers_total", "highlights_total", "top_gap_type",
            )},
            {
                "status": "ok", "as_of": NOW.isoformat(), "open_loops_total": 4, "open_loops_unclosed": 4,
                "loops_closed": 0, "cards_due_today": 0, "reviewed_today": 0, "streak_days": 0,
                "oldest_open_loop_days": 13, "hypotheses_count": 1, "papers_touched": 1, "papers_total": 3,
                "highlights_total": 7, "top_gap_type": "eval_validity",
            },
        )
        self.assertEqual(len(insights["top_gaps"]), 3)
        self.assertEqual(insights["top_gaps"][0]["share"], 0.4)
        self.assertEqual(insights["recommended_unread_paper"]["key"], "UNREAD")

    def test_review_updates_live_insights_daily_quota_and_relearning(self):
        body = {"annotation_key": "A", "rating": 1, "user_answer": "  My defense. \n"}
        saved = self.post("/api/review", body)
        self.assertIs(saved["ok"], True)
        self.assertEqual(saved["card"]["user_answer"], "My defense.")
        self.assertEqual(saved["card"]["reps"], 1)
        self.assertEqual(saved["card"]["due_at"], (NOW + timedelta(minutes=10)).isoformat())
        self.assertEqual(self.get("/api/insights"), saved["insights"])
        self.assertEqual(saved["insights"]["open_loops_unclosed"], 3)
        self.assertEqual(saved["insights"]["loops_closed"], 1)
        self.assertEqual(saved["insights"]["cards_due_today"], 1)
        self.assertEqual(saved["insights"]["reviewed_today"], 1)
        self.assertEqual(saved["insights"]["streak_days"], 1)
        session = self.get("/api/session")
        self.assertEqual(session["due_cards"], [])
        self.assertEqual(session["new_loops"], [])
        self.assertEqual(session["highlight_drills"][0]["annotation_key"], "HIGHLIGHT")
        self.clock.return_value = NOW + timedelta(minutes=10)
        [due] = self.get("/api/session")["due_cards"]
        self.assertEqual(due["annotation_key"], "A")
        self.assertEqual(due["user_answer"], "My defense.")

        rereviewed = self.post("/api/review", dict(body, rating=3, user_answer="Recalled answer cleanly."))
        self.assertEqual(rereviewed["card"]["user_answer"], "Recalled answer cleanly.")
        self.assertEqual(rereviewed["card"]["reps"], 2)
        self.assertEqual(rereviewed["insights"]["reviewed_today"], 2)
        self.assertEqual(rereviewed["insights"]["loops_closed"], 1)
        # Re-rating a review card before it is due is rejected with 409.
        self.post("/api/review", dict(body, rating=3, user_answer="Premature duplicate answer."), status=409)
        with Store(self.db) as store:
            reviews = store.list_reviews()
            self.assertEqual([review["user_answer"] for review in reviews], ["My defense.", "Recalled answer cleanly."])
            self.assertAlmostEqual(reviews[0]["scheduled_days"], 10 / 1440)
        self.clock.return_value = NOW + timedelta(days=1)
        self.assertEqual(self.get("/api/session")["new_loops"][0]["annotation_key"], "B")

    def test_due_limit_and_order(self):
        expected = []
        with Store(self.db) as store:
            for index in range(10):
                key = f"DUE-{index}"
                expected.append(key)
                store.upsert_item(_annotation(key, color="#ffd400", annotationText="A previous drill"))
                stamp = NOW - timedelta(hours=10 - index)
                due = stamp.replace(tzinfo=None).isoformat() if index == 0 else stamp.isoformat()
                store.upsert_card(key, dict(schedule_card(None, 2, stamp), due_at=due))
        session = self.get("/api/session")
        self.assertEqual([card["annotation_key"] for card in session["due_cards"]], expected[:8])
        self.assertEqual([card["annotation_key"] for card in session["new_loops"]], ["A"])
        self.assertEqual(self.get("/api/insights")["cards_due_today"], 10)

    def test_archive_unarchive_and_missing_annotations(self):
        archived = self.post("/api/cards/A/archive", {"archived": True})
        self.assertEqual(archived["card"]["status"], "archived")
        self.assertEqual(self.get("/api/insights")["open_loops_unclosed"], 3)
        self.assertEqual(self.get("/api/insights")["loops_closed"], 0)
        self.assertEqual(self.get("/api/session")["new_loops"][0]["annotation_key"], "B")
        self.post("/api/review", {"annotation_key": "A", "rating": 3, "user_answer": "x"}, status=409)
        restored = self.post("/api/cards/%41/archive", {"archived": False})
        self.assertEqual(restored["card"]["status"], "open")
        self.post("/api/review", {"annotation_key": "A", "rating": 1, "user_answer": "A concrete defense."})
        self.post("/api/cards/A/archive", {"archived": True})
        self.assertEqual(self.get("/api/insights")["cards_due_today"], 0)
        self.assertEqual(self.get("/api/insights")["loops_closed"], 1)
        self.assertEqual(self.get("/api/insights")["loops_archived"], 1)
        restored = self.post("/api/cards/A/archive", {"archived": False})
        self.assertEqual(restored["card"]["status"], "review")
        self.assertEqual(restored["card"]["user_answer"], "A concrete defense.")
        self.assertEqual(self.get("/api/insights")["cards_due_today"], 1)
        for key in ("P", "TRASH", "UNKNOWN"):
            self.post(f"/api/cards/{key}/archive", {"archived": True}, status=404)
            self.post("/api/review", {"annotation_key": key, "rating": 3, "user_answer": "A concrete defense."}, status=404)
        self.post("/api/cards/A/archive", {"archived": 1}, status=400)

    def test_request_validation_security_headers_and_body_limit(self):
        good = {"annotation_key": "A", "rating": 3, "user_answer": "A concrete defense answer."}
        for patch_fields in (
            {"annotation_key": []}, {"annotation_key": ""}, {"rating": 5}, {"rating": "3"},
            {"rating": True}, {"rating": 3.0}, {"user_answer": None}, {"user_answer": " \n\t "},
            {"user_answer": "too short"},
        ):
            result = self.post("/api/review", dict(good, **patch_fields), status=400)
            self.assertTrue(result["error"])
        missing_answer = self.post("/api/review", {"annotation_key": "A", "rating": 3}, status=400)
        self.assertIn("user_answer", missing_answer["error"])
        empty_answer = self.post("/api/review", dict(good, user_answer=""), status=400)
        self.assertIn("before rating", empty_answer["error"])
        invalid_unicode = self.post("/api/review", dict(good, user_answer="long enough \ud800"), status=400)
        self.assertIn("Unicode", invalid_unicode["error"])
        self.post("/api/review", b"[", status=400, headers={"Content-Type": "application/json"})
        self.post("/api/review", b"\xff", status=400, headers={"Content-Type": "application/json"})
        self.post("/api/review", [], status=400)
        self.post("/api/review", b"{}", status=400, headers={"Content-Length": "-1"})
        self.post("/api/review", b"{}", status=415, headers={"Content-Type": "text/plain"})
        self.post("/api/review", b"", status=413, headers={"Content-Length": str(64 * 1024 + 1)})
        self.post("/api/review", b"", status=413, headers={"Content-Length": "9999999999999999999"})
        # Host / Origin / malformed URL protection.
        code, headers, _ = self.request("GET", "/health", headers={"Host": "evil.example"})
        self.assertEqual(code, 403)
        self.post("/api/review", good, status=403, headers={"Origin": "https://evil.example"})
        with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=3) as raw:
            raw.sendall(b"GET http://[ HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            raw_reply = b"".join(iter(lambda: raw.recv(4096), b""))
        self.assertIn(b"400 Bad Request", raw_reply)
        self.assertIn(b"Malformed request URL", raw_reply)
        _, ok_headers, _ = self.request("GET", "/")
        self.assertEqual(ok_headers["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", ok_headers["Content-Security-Policy"])
        self.assertEqual(self.get("/api/insights")["reviewed_today"], 0)

        prefix = b'{"annotation_key":"A","rating":2,"user_answer":"'
        suffix = b'"}'
        at_limit = prefix + b"x" * (64 * 1024 - len(prefix) - len(suffix)) + suffix
        self.post("/api/review", at_limit, headers={"Content-Type": "application/json"})
        self.assertEqual(self.get("/api/insights")["reviewed_today"], 1)

    def test_review_is_atomic_and_concurrent_requests_enforce_single_close(self):
        body = {"annotation_key": "A", "rating": 3, "user_answer": "First complete defense."}
        with patch.object(Store, "record_review", side_effect=sqlite3.OperationalError("test failure")):
            result = self.post("/api/review", body, status=503)
            self.assertNotIn("test failure", result["error"])
        with Store(self.db) as store:
            self.assertIsNone(store.get_card("A"))
            self.assertEqual(store.list_reviews(), [])
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(self.request, "POST", "/api/review", dict(body, annotation_key="A"))
            f2 = pool.submit(self.request, "POST", "/api/review", dict(body, annotation_key="B"))
            self.assertEqual(sorted(f.result()[0] for f in (f1, f2)), [200, 200])
        with ThreadPoolExecutor(max_workers=2) as pool:
            dup1 = pool.submit(self.request, "POST", "/api/review", dict(body, annotation_key="C"))
            dup2 = pool.submit(self.request, "POST", "/api/review", dict(body, annotation_key="C"))
            self.assertEqual(sorted(f.result()[0] for f in (dup1, dup2)), [200, 409])
        with Store(self.db) as store:
            self.assertEqual(store.get_card("C")["reps"], 1)

    def test_highlight_practice_is_scheduled_and_archive_excludes_it(self):
        for key in ("A", "B", "C", "D", "HIGHLIGHT"):
            self.post(f"/api/cards/{key}/archive", {"archived": True})
        empty_session = self.get("/api/session")
        self.assertEqual(empty_session, {
            "due_cards": [], "new_loops": [], "highlight_drills": [], "next_due_in_seconds": None,
        })
        insights = self.get("/api/insights")
        self.assertEqual(insights["oldest_open_loop_days"], 0)
        self.assertEqual(insights["recommended_unread_paper_title"], "")
        self.assertEqual(insights["recommended_unread_paper"]["title"], "")
        self.post("/api/cards/HIGHLIGHT/archive", {"archived": False})
        [highlight] = self.get("/api/session")["highlight_drills"]
        self.assertEqual(highlight["annotation_key"], "HIGHLIGHT")
        self.assertIn("strongest objection", highlight["defense_prompt"])
        self.post("/api/review", {"annotation_key": "HIGHLIGHT", "rating": 1, "user_answer": "Evidence first here."})
        self.assertEqual(self.get("/api/insights")["loops_closed"], 0)
        self.assertGreater(self.get("/api/session")["next_due_in_seconds"], 0)
        self.clock.return_value = NOW + timedelta(minutes=11)
        [due] = self.get("/api/session")["due_cards"]
        self.assertEqual(due["kind"], "highlight_drill")


class ServeCliTests(unittest.TestCase):
    def test_serve_arguments_and_defaults_without_network_clients(self):
        with patch.object(cli, "serve") as serve, patch.object(cli, "_load_env") as load:
            self.assertEqual(cli.main(["serve"]), 0)
            serve.assert_called_once_with(Path("data/loops.db"), Path("data/reports"), host="127.0.0.1", port=8781)
            self.assertEqual(cli.main([
                "serve", "--db", "test.db", "--reports-dir", "reports", "--host", "0.0.0.0", "--port", "9876",
            ]), 0)
            serve.assert_called_with(Path("test.db"), Path("reports"), host="0.0.0.0", port=9876)
            load.assert_not_called()

    def test_serve_opens_database_and_shuts_down_on_interrupt(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        db = root / "loops.db"
        with patch.object(web.ThreadingHTTPServer, "serve_forever", side_effect=KeyboardInterrupt):
            with patch("builtins.print") as output:
                web.serve(db, root / "reports", port=0)
        self.assertTrue(db.exists())
        self.assertIn("127.0.0.1", output.call_args.args[0])
