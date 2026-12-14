import contextlib
import io
import json
import os
import sqlite3
import unittest
from datetime import date
from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from openai import OpenAIError
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from marginalia import classifier, cli
from marginalia.classifier import analyze_candidate, classify_candidate
from marginalia.pdf_context import MAX_CONTEXT_CHARS, extract_pdf_context
from marginalia.report import write_report
from marginalia.store import Store
from marginalia.zotero_client import ZoteroClient, ZoteroError


def item(key, kind, version=1, **fields):
    return {"key": key, "version": version, "data": {"itemType": kind, **fields}}


def annotation(key, parent="PDF", version=1, **fields):
    return item(key, "annotation", version, parentItem=parent, annotationType="highlight", **fields)


class Response(io.BytesIO):
    def __init__(self, body, version=None, total=None):
        super().__init__(body if isinstance(body, bytes) else json.dumps(body).encode())
        self.headers = Message()
        if version is not None:
            self.headers["Last-Modified-Version"] = str(version)
        if total is not None:
            self.headers["Total-Results"] = str(total)


def write_pdf(path, texts, *, encrypted=False):
    writer = PdfWriter()
    for text in texts:
        page = writer.add_blank_page(width=612, height=792)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({
                NameObject("/F1"): DictionaryObject({
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject("/Helvetica"),
                }),
            }),
        })
        content = DecodedStreamObject()
        content.set_data(f"BT /F1 12 Tf 25 750 Td ({text}) Tj ET".encode())
        page.replace_contents(content)
    if encrypted:
        writer.encrypt("private")
    writer.write(path)
    return path


def completion(content):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.http = self.enterContext(patch(
            "marginalia.zotero_client.urllib.request.urlopen",
            side_effect=AssertionError("unexpected Zotero request"),
        ))
        self.store = self.enterContext(Store(":memory:"))

    def test_discovery_pagination_incremental_deletion_and_full_sync(self):
        self.store.upsert_item(item("STALE", "book"))
        self.store.upsert_item(item("DELETE", "annotation"))
        self.store.upsert_collection({"key": "OLD", "name": "Old"})
        self.store.set_meta("last_library_version", 10)
        candidates = [item(f"P{i}", "journalArticle", 11, title=f"Paper {i}") for i in range(100)]
        self.http.side_effect = [
            Response({"userID": 42}),
            Response([{"key": "C", "data": {"name": "Current"}, "version": 11}], 11, 1),
            Response(candidates, 11, 102),
            Response([
                item("PDF", "attachment", 11, parentItem="P0", contentType="application/pdf"),
                annotation("ANN", version=11, annotationPosition='{"pageIndex": 4}', annotationPageLabel="iii"),
            ], 11, 102),
            Response({"collections": ["OLD"], "items": ["DELETE"]}, 11),
        ]
        self.store.save_analysis("DELETE", 1, "m", analyze_candidate({}, "", use_llm=False))
        with patch.dict(os.environ, {"ZOTERO_API_KEY": "secret", "ZOTERO_USER_ID": ""}):
            client = ZoteroClient()
            self.assertEqual(client.sync_library(self.store), 11)
        requests = [call.args[0] for call in self.http.call_args_list]
        self.assertEqual(
            [urlsplit(req.full_url).path for req in requests],
            ["/keys/current", "/users/42/collections", "/users/42/items", "/users/42/items", "/users/42/deleted"],
        )
        for req in requests:
            self.assertEqual(req.get_method(), "GET")
            self.assertEqual(req.get_header("Zotero-api-version"), "3")
            self.assertEqual(req.unredirected_hdrs["Zotero-api-key"], "secret")
            self.assertNotIn("secret", req.full_url)
        self.assertEqual(parse_qs(urlsplit(requests[3].full_url).query), {
            "since": ["10"], "start": ["100"], "limit": ["100"], "includeTrashed": ["1"],
        })
        self.assertEqual(parse_qs(urlsplit(requests[-1].full_url).query), {"since": ["10"]})
        self.assertEqual(self.store.get_meta("last_library_version"), "11")
        self.assertIsNone(self.store.get_analysis("DELETE", 1, "m"))
        self.assertEqual(self.store.resolve_parent_paper("PDF")["title"], "Paper 0")
        self.assertIsNone(self.store.resolve_parent_paper("MISSING"))
        row, = self.store.list_annotations()
        self.assertEqual((row["annotation_page_index"], row["paper_key"]), (4, "P0"))
        self.store.save_analysis("ANN", 11, "m", analyze_candidate(row, "", use_llm=False))
        self.assertIsNone(self.store.get_analysis("ANN", 12, "m"))
        self.assertIsNone(self.store.get_analysis("ANN", 11, "another"))

        self.http.reset_mock()
        self.http.side_effect = [
            Response([], 12, 0),
            Response([*candidates[:1], item("PDF", "attachment", parentItem="P0"),
                      annotation("ANN", version=11, annotationPageLabel="iii")], 12, 3),
            Response({}, 12),
        ]
        self.assertEqual(client.sync_library(self.store, full=True), 12)
        self.assertIn("since=0", self.http.call_args_list[0].args[0].full_url)
        self.assertEqual([row["key"] for row in self.store.list_papers()], ["P0"])
        self.assertIsNotNone(self.store.get_analysis("ANN", 11, "m"))
        self.assertEqual(self.store.connection.execute("SELECT count(*) FROM collections").fetchone()[0], 0)
        with self.assertRaisesRegex(ZoteroError, "another Zotero library"):
            ZoteroClient("secret", "10").sync_library(self.store)

    def test_changed_snapshot_retries_and_failed_snapshot_is_atomic(self):
        self.store.set_meta("last_library_version", 9)
        client = ZoteroClient("secret", "42")
        self.http.side_effect = [
            Response([{"key": "C1", "name": "Interim", "version": 10}], 10, 1),
            Response([], 11, 0),
            Response([], 11, 0),
            Response([], 11, 0),
            Response({}, 11),
        ]
        with patch("marginalia.zotero_client.time.sleep") as pause:
            self.assertEqual(client.sync_library(self.store), 11)
        pause.assert_called_once()
        self.assertEqual(self.store.connection.execute("SELECT count(*) FROM collections").fetchone()[0], 0)

        self.http.side_effect = [
            Response([{"key": "C2", "name": "Valid"}], 12, 1),
            Response([item("OK", "book"), {"key": "BROKEN"}], 12, 2),
            Response({}, 12),
        ]
        with self.assertRaises(sqlite3.IntegrityError) as error:
            client.sync_library(self.store)
        self.assertIn("item_type", str(error.exception))
        self.assertEqual(self.store.get_meta("last_library_version"), "11")
        self.assertEqual(self.store.list_papers(), [])
        self.assertEqual(self.store.connection.execute("SELECT count(*) FROM collections").fetchone()[0], 0)

    def test_bad_headers_and_incomplete_pages_preserve_cursor(self):
        client = ZoteroClient("secret", "42")
        for response, error in (
            (Response([], total=0), "Last-Modified-Version"),
            (Response([], version=2), "Total-Results"),
            (Response([], version=2, total=1), "pagination"),
            (Response({}, version=2, total=0), "pagination"),
        ):
            with self.subTest(error=error):
                self.http.side_effect = [response]
                with self.assertRaisesRegex(ZoteroError, error):
                    client.sync_library(self.store)
        self.assertIsNone(self.store.get_meta("last_library_version"))

    def test_failures_and_download_cache(self):
        with patch.dict(os.environ, {"ZOTERO_API_KEY": ""}):
            with self.assertRaisesRegex(ZoteroError, "ZOTERO_API_KEY"):
                ZoteroClient()
        with patch.dict(os.environ, {"ZOTERO_USER_ID": ""}):
            self.http.side_effect = [Response({})]
            with self.assertRaisesRegex(ZoteroError, "user ID"):
                ZoteroClient("secret").sync_library(self.store)
        client = ZoteroClient("secret", "42")
        self.http.side_effect = HTTPError("https://api.zotero.org", 403, "secret", {}, None)
        with self.assertRaisesRegex(ZoteroError, "HTTP 403") as failure:
            client.sync_library(self.store)
        self.assertNotIn("secret", str(failure.exception))
        self.http.side_effect = OSError("secret")
        with self.assertRaisesRegex(ZoteroError, "Could not read"):
            client.sync_library(self.store)

        with TemporaryDirectory() as temp:
            dest = Path(temp) / "pdfs" / "file.pdf"
            self.http.reset_mock()
            self.http.side_effect = [
                HTTPError("https://api.zotero.org", 404, "missing", {}, None),
                OSError("connection lost"),
                Response(b"<html>not a PDF</html>"),
                Response(b"%PDF-fake body for cache test"),
            ]
            self.assertIsNone(client.download_pdf("KEY", dest))
            self.assertIsNone(client.download_pdf("KEY", dest))
            self.assertIsNone(client.download_pdf("KEY", dest))
            self.assertFalse(dest.exists())
            self.assertEqual(client.download_pdf("KEY", dest), dest)
            self.assertEqual(dest.read_bytes(), b"%PDF-fake body for cache test")
            self.assertEqual(client.download_pdf("KEY", dest), dest)
            self.assertEqual(self.http.call_count, 4)
            self.assertTrue(self.http.call_args.args[0].full_url.endswith("/items/KEY/file"))


class PdfTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def test_physical_page_wins_and_window_is_clamped(self):
        path = write_pdf(self.root / "paper.pdf", ["first", "second", "third", "fourth"])
        self.assertEqual(extract_pdf_context(path, 1, "99"), "[Page 1]\nfirst\n\n[Page 2]\nsecond\n\n[Page 3]\nthird")
        self.assertEqual(extract_pdf_context(path, None, " 1 "), "[Page 1]\nfirst\n\n[Page 2]\nsecond")
        self.assertEqual(extract_pdf_context(path, 100, None), "[Page 3]\nthird\n\n[Page 4]\nfourth")
        self.assertEqual(extract_pdf_context(path, None, "iv"), "")

    def test_target_first_budget_and_unreadable_pdfs(self):
        target = "target " + "t" * 7000 + " end"
        path = write_pdf(self.root / "long.pdf", ["a" * 7000, target, "b" * 7000])
        result = extract_pdf_context(path, 1, "")
        self.assertIn(target, result)
        self.assertIn("[Page 1]\na", result)
        self.assertIn("[Page 3]\nb", result)
        self.assertLessEqual(len(result), MAX_CONTEXT_CHARS)

        blank = write_pdf(self.root / "blank.pdf", [""])
        encrypted = write_pdf(self.root / "encrypted.pdf", ["confidential"], encrypted=True)
        corrupt = self.root / "broken.pdf"
        corrupt.write_bytes(b"%PDF-1.7\ntruncated!")
        for path in (blank, encrypted, corrupt, None, self.root / "missing.pdf"):
            with self.subTest(path=path), self.assertNoLogs("pypdf", level="ERROR"):
                self.assertEqual(extract_pdf_context(path, 0, None), "")
        self.assertEqual(extract_pdf_context(write_pdf(self.root / "one.pdf", ["only page"]), None, "1234"), "")


class ClassifierTests(unittest.TestCase):
    def setUp(self):
        self.client = MagicMock()
        self.create = self.client.chat.completions.create
        self.row = {"annotation_comment": "How is this metric calculated?", "annotation_color": "#ffd400"}
        self.context = "[Page 6]\nThe metric is averaged over classes.\n\n[Page 7]\nAnother detail."
        self.payload = {
            "kind": "open_loop", "gap_type": "eval_validity", "answered_by_paper": True,
            "paper_quote": '[Page 6] "The metric is averaged over classes."',
            "reference_answer": "The mean is computed over classes. Each class has the same weight.",
            "defense_prompt": "Would reweighting classes alter this result?",
            "falsifying_check": "Rerun the metric.",
        }

    def test_annotation_cues_and_priority(self):
        self.assertEqual(classify_candidate({"annotation_color": "#ff6666"}), "empty_annotation")
        for color, comment, expected in (
            ("#FF6666", "", "open_loop"), ("#f19837", "maybe", "open_loop"),
            ("#e50000", "", "open_loop"), ("#cc0000", "", "open_loop"), ("#ff9900", "", "open_loop"),
            ("#5FB236", "", "hypothesis"), ("#5fb236", "could this be noise?", "open_loop"),
            ("#FFD400", "look this up", "open_loop"), ("", "Not sure", "open_loop"),
            ("", "I think the encoder leaks labels", "hypothesis"),
            ("", "Likely useful for a follow-up", "comment_note"),
            ("#ffd400", "  ", "highlight_only"), ("", "However, use this plot", "comment_note"),
        ):
            with self.subTest(color=color, comment=comment):
                self.assertEqual(classify_candidate({
                    "annotation_text": "some highlighted passage",
                    "annotation_color": color, "annotation_comment": comment,
                }), expected)
        result = analyze_candidate(self.row, self.context, use_llm=False, client=self.client)
        self.assertFalse(result["answered_by_paper"])
        self.assertEqual(result["gap_type"], "eval_validity")
        self.assertEqual(result["analysis_source"], "heuristic")
        self.assertTrue(result["falsifying_check"])
        self.create.assert_not_called()

    def test_grounded_fenced_json_and_advisor_prompt(self):
        self.create.return_value = completion("```json\n" + json.dumps(self.payload) + "\n```")
        result = analyze_candidate(self.row, self.context, client=self.client, model="examiner")
        self.assertTrue(result["answered_by_paper"])
        self.assertEqual(result["paper_quote"], "[Page 6] The metric is averaged over classes.")
        self.assertEqual(result["falsifying_check"], "")
        kwargs = self.create.call_args.kwargs
        self.assertEqual(kwargs["model"], "examiner")
        self.assertEqual(kwargs["response_format"], {"type": "json_object"})
        self.assertEqual(json.loads(kwargs["messages"][1]["content"])["pdf_pages"], self.context)

    def test_missing_or_fabricated_evidence_cannot_claim_an_answer(self):
        for context, quote in (
            ("   ", self.payload["paper_quote"]),
            (self.context, " "),
            (self.context, "[Page 6] the"),
            (self.context, "[Page 7] The metric is averaged over classes."),
            (self.context, "[Page 6] The metric is always a median."),
        ):
            with self.subTest(quote=quote):
                self.create.return_value = completion(json.dumps(dict(self.payload, paper_quote=quote)))
                result = analyze_candidate(self.row, context, client=self.client)
                self.assertFalse(result["answered_by_paper"])
                self.assertEqual(result["paper_quote"], "")
                self.assertNotEqual(result["reference_answer"], self.payload["reference_answer"])
                self.assertTrue(result["falsifying_check"])
        # Echoing the highlight itself cannot count as grounded evidence.
        echo_row = dict(self.row, annotation_text="The metric is averaged over classes.")
        self.create.return_value = completion(json.dumps(self.payload))
        echo_result = analyze_candidate(echo_row, self.context, client=self.client)
        self.assertFalse(echo_result["answered_by_paper"])

    def test_pdf_hyphenation_ligature_and_ellipsis_grounding(self):
        messy_ctx = (
            "[Page 6]\nThe \ufb01nal repre-\nsentation \u201caligns\u201d across "
            "text\u2013image pairs after scaling and rotation."
        )
        quote = '[Page 6] The final representation "aligns"... after scaling and rotation.'
        self.create.return_value = completion(json.dumps(dict(self.payload, paper_quote=quote)))
        result = analyze_candidate(self.row, messy_ctx, client=self.client)
        self.assertTrue(result["answered_by_paper"])
        self.assertIn("[Page 6]", result["paper_quote"])

    def test_invalid_json_values_and_answered_hypothesis(self):
        for content in ("no JSON", "[]", '{"kind": {}, "gap_type": [], "answered_by_paper": "true"}'):
            self.create.return_value = completion(content)
            result = analyze_candidate(self.row, self.context, client=self.client)
            self.assertEqual(result["kind"], "open_loop")
            self.assertEqual(result["gap_type"], "eval_validity")
            self.assertFalse(result["answered_by_paper"])
        self.create.return_value = completion(json.dumps(dict(
            self.payload, kind="hypothesis", gap_type="untested_hypothesis",
            paper_quote="The metric is averaged over classes.",
        )))
        result = analyze_candidate(self.row, self.context, client=self.client)
        self.assertTrue(result["answered_by_paper"])
        self.assertEqual(result["kind"], "hypothesis")
        self.assertEqual(result["falsifying_check"], "Rerun the metric.")

    def test_sdk_configuration_matches_application_providers(self):
        with patch.object(classifier, "OpenAI") as sdk, patch.dict(os.environ, {
            "MARGINALIA_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "fake",
        }, clear=True):
            self.assertEqual(classifier.resolve_model(), "deepseek/deepseek-v4-flash-0731")
            self.assertEqual(classifier.resolve_model("custom"), "custom")
            classifier.create_llm_client()
            sdk.assert_called_once_with(base_url="https://openrouter.ai/api/v1", api_key="fake")
        with patch.object(classifier, "OpenAI") as sdk, patch.dict(os.environ, {
            "MARGINALIA_PROVIDER": "llamacpp", "LLAMACPP_MODEL": "test-local",
        }, clear=True):
            self.assertEqual(classifier.resolve_model(), "test-local")
            classifier.create_llm_client()
            sdk.assert_called_once_with(base_url="http://127.0.0.1:8080/v1", api_key="not-needed")


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = self.enterContext(Store(self.root / "local" / "loops.db"))
        self.store.upsert_collection({"key": "C", "name": "Reading"})
        for entry in (
            item("READ", "journalArticle", title="Encoder <Study>", collections=["C"]),
            item("PDF", "attachment", parentItem="READ", contentType="application/pdf"),
            item("UNREAD", "preprint", title="Estimating Bias", tags=[{"tag": "encoder"}]),
            item("LESS", "journalArticle", title="Encoder Analysis"),
            item("OTHER", "book", title="Numerical Recipes"),
            item("TRASH", "journalArticle", title="Discarded", deleted=1),
            item("PDF2", "attachment", parentItem="TRASH", contentType="application/pdf"),
            annotation("A", annotationComment="Why does encoder bias appear?", annotationColor="#FF6666",
                       annotationText="The encoder bias matters.", annotationPageLabel="ii", dateAdded="2026-11-14T12:00:00Z"),
            annotation("B", annotationComment="What causes encoder drift?", annotationColor="#f19837",
                       annotationText="Drift varies.", annotationSortIndex="00009|000000|00000", dateAdded="bad-date"),
            annotation("C", annotationComment="I think the encoder drifts.", annotationColor="#5fb236"),
            annotation("EMPTY", annotationText="Proof idea", annotationColor="#FFD400"),
            annotation("ORPHAN", parent="MISSING", annotationText="Loose quotation", annotationColor="#ffd400"),
            annotation("TRASHED_PARENT", parent="PDF2", annotationColor="#ff6666"),
            annotation("TRASHED_HIGHLIGHT", deleted=1),
            item("NOTE", "annotation", parentItem="PDF", annotationType="note", annotationComment="Keep this."),
        ):
            self.store.upsert_item(entry)

    def test_markdown_and_insights(self):
        annotations = self.store.list_annotations()
        by_key = {row["key"]: row for row in annotations}
        self.assertEqual(by_key["B"]["annotation_page_index"], 9)
        analyses = {key: analyze_candidate(by_key[key], "", use_llm=False) for key in ("A", "B", "C")}
        analyses["A"].update(
            answered_by_paper=True, paper_quote="[Page 2] Encoder bias arises during training.",
            reference_answer="The training distribution shifts. This biases the encoder output.",
            falsifying_check="",
        )
        metrics = write_report(self.store, analyses, self.root / "reports", today=date(2026, 12, 14))
        self.assertEqual(metrics, json.loads((self.root / "reports" / "insights.json").read_text()))
        self.assertEqual(
            {key: metrics[key] for key in (
                "papers_total", "papers_with_pdf", "papers_touched", "papers_untouched", "papers_unfiled",
                "highlights_total", "highlight_colors", "comments_total", "orphan_annotations",
                "open_loops_count", "hypotheses_count", "oldest_open_loop_days", "status",
            )},
            {
                "papers_total": 4, "papers_with_pdf": 1, "papers_touched": 1, "papers_untouched": 3,
                "papers_unfiled": 3, "highlights_total": 5,
                "highlight_colors": {"#5fb236": 1, "#f19837": 1, "#ff6666": 1, "#ffd400": 2},
                "comments_total": 4, "orphan_annotations": 1, "open_loops_count": 2,
                "hypotheses_count": 1, "oldest_open_loop_days": 30, "status": "ok",
            },
        )
        self.assertEqual(metrics["top_gap_type"], "undefined_term")
        self.assertEqual(len(metrics["top_gaps"]), 3)
        self.assertEqual(sum(gap["count"] for gap in metrics["top_gaps"]), 3)
        self.assertEqual(metrics["recommended_unread_paper"]["key"], "UNREAD")
        markdown = (self.root / "reports" / "reading-loops.md").read_text()
        for text in (
            "# Reading Loops", "Top Reading Gaps", "Open Loops to Close",
            "Encoder &lt;Study&gt; · p. ii", "p. 10", "Why does encoder bias appear?",
            "The encoder bias matters.", "**Advisor Challenge**",
            "<details><summary>Check paper-grounded reference</summary>",
            "The training distribution shifts.", "**Unanswered by paper**",
            "Margin Hunches → Experiment Queue", "I think the encoder drifts.", "**Cheapest check**",
            "Highlight-to-Defense Sampler", "Claim / Evidence / Strongest Objection", "Proof idea",
            "Loop-Driven Unread Triage & Hygiene", "Estimating Bias", "Encoder Analysis",
        ):
            self.assertIn(text, markdown)
        self.assertNotIn("Numerical Recipes", markdown)
        self.assertNotIn("Loose quotation", markdown)
        self.assertNotIn("Discarded", markdown)

    def test_empty_report(self):
        with Store(":memory:") as store:
            metrics = write_report(store, {}, self.root)
        self.assertEqual(metrics["top_gaps"], [])
        self.assertIsNone(metrics["oldest_open_loop_days"])
        self.assertIsNone(metrics["recommended_unread_paper"])
        markdown = (self.root / "reading-loops.md").read_text()
        self.assertIn("No reading gaps recorded.", markdown)
        self.assertIn("No checks queued.", markdown)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / "loops.db"
        self.pdf_dir = self.root / "pdfs"
        self.out = self.root / "reports"
        self.command = [
            "report", "--db", str(self.db), "--pdf-dir", str(self.pdf_dir), "--out-dir", str(self.out),
        ]
        self.zotero = self.enterContext(patch.object(cli, "ZoteroClient"))
        self.llm = self.enterContext(patch.object(cli, "create_llm_client"))
        self.create = self.llm.return_value.chat.completions.create
        self.create.return_value = completion(json.dumps({
            "kind": "open_loop", "gap_type": "undefined_term", "answered_by_paper": True,
            "paper_quote": "[Page 1] Grounded passage explains the first pooling stage clearly.",
            "reference_answer": "The name refers to the first stage. It precedes pooling.",
            "defense_prompt": "Where is the first stage used?", "falsifying_check": "",
        }))
        self.stdout = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.stderr = self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.env = self.root / ".env"
        self.enterContext(patch.object(cli, "_ENV", self.env))

    def test_sync_command_and_env(self):
        self.env.write_text('# ignored=1\nexport ZOTERO_USER_ID="from-file"\nZOTERO_API_KEY=\'fake\'\n')
        self.zotero.return_value.sync_library.return_value = 22
        with patch.dict(os.environ, {"ZOTERO_USER_ID": "existing"}, clear=True):
            self.assertEqual(cli.main(["sync", "--db", str(self.db), "--full"]), 0)
            self.assertEqual(os.environ["ZOTERO_USER_ID"], "existing")
            self.assertEqual(os.environ["ZOTERO_API_KEY"], "fake")
            self.assertNotIn("# ignored", os.environ)
        self.assertTrue(self.zotero.return_value.sync_library.call_args.kwargs["full"])
        self.assertIn("version 22", self.stdout.getvalue())
        self.llm.assert_not_called()

    def test_offline_report_uses_cached_pdf_and_keys_llm_cache_by_version_and_model(self):
        self.pdf_dir.mkdir()
        write_pdf(self.pdf_dir / "PDF.pdf", ["Grounded passage explains the first pooling stage clearly."])
        with Store(self.db) as store:
            store.upsert_item(item("PAPER", "journalArticle", title="Example"))
            store.upsert_item(item("PDF", "attachment", parentItem="PAPER", contentType="application/pdf"))
            store.upsert_item(annotation("A", annotationText="pooling term", annotationColor="#ff6666", annotationPageIndex=0))
            store.upsert_item(annotation("B", annotationText="second term", annotationColor="#f19837", annotationPageIndex=0))
            store.upsert_item(annotation("YELLOW", annotationText="plain quote", annotationColor="#ffd400"))
        command = [*self.command, "--no-sync", "--model", "examiner", "--limit", "1"]
        self.assertEqual(cli.main(command), 0)
        self.assertEqual(self.create.call_count, 1)
        self.assertIn("Grounded passage explains", (self.out / "reading-loops.md").read_text())
        self.assertIn("**Unanswered by paper**", (self.out / "reading-loops.md").read_text())
        self.assertEqual(cli.main(command), 0)
        self.assertEqual(self.create.call_count, 2)
        self.assertEqual(cli.main(command), 0)
        self.assertEqual(self.create.call_count, 2)
        with Store(self.db) as store:
            store.upsert_item(annotation("A", version=2, annotationText="pooling term", annotationColor="#ff6666", annotationPageIndex=0))
        self.assertEqual(cli.main(command), 0)
        self.assertEqual(self.create.call_count, 3)
        self.assertEqual(cli.main([*command, "--model", "other"]), 0)
        self.assertEqual(self.create.call_count, 4)
        self.assertEqual(cli.main([*command, "--no-llm"]), 0)
        self.assertEqual(self.create.call_count, 4)
        self.assertNotIn("<details>", (self.out / "reading-loops.md").read_text())
        self.assertEqual(cli.main([*command, "--limit", "0"]), 0)
        self.assertEqual(self.create.call_count, 4)
        self.zotero.assert_not_called()

    def test_sync_report_downloads_pdf_once_and_upgrades_cache_when_pdf_arrives(self):
        with Store(self.db) as store:
            store.upsert_item(item("PDF", "attachment", title="Standalone.pdf", contentType="application/pdf"))
            store.upsert_item(annotation("A", annotationText="term A", annotationColor="#ff6666", annotationPageIndex=0))
            store.upsert_item(annotation("B", annotationText="term B", annotationColor="#ff6666", annotationPageIndex=0))
            store.upsert_item(annotation("C", parent="MISSING", annotationText="term C", annotationColor="#ff6666"))
            store.upsert_item(item("HTML", "attachment", contentType="text/html"))
            store.upsert_item(annotation("D", parent="HTML", annotationText="term D", annotationColor="#ff6666"))
        self.zotero.return_value.download_pdf.return_value = None
        self.assertEqual(cli.main(self.command), 0)
        self.zotero.return_value.sync_library.assert_called_once()
        self.zotero.return_value.download_pdf.assert_called_once_with("PDF", self.pdf_dir / "PDF.pdf")
        self.assertEqual(self.create.call_count, 4)
        md = (self.out / "reading-loops.md").read_text()
        self.assertIn("4 open loops", md)
        self.assertIn("Standalone.pdf", md)
        self.assertNotIn("<details>", md)
        # Once the PDF becomes available, context-less cached rows A and B are upgraded.
        self.pdf_dir.mkdir(exist_ok=True)
        write_pdf(self.pdf_dir / "PDF.pdf", ["Grounded passage explains the first pooling stage clearly."])
        self.assertEqual(cli.main([*self.command, "--no-sync"]), 0)
        self.assertEqual(self.create.call_count, 6)
        self.assertIn("<details>", (self.out / "reading-loops.md").read_text())

    def test_cli_errors_are_reported_without_credentials(self):
        with self.assertRaises(SystemExit) as invalid:
            cli.main([*self.command, "--limit", "-1"])
        self.assertEqual(invalid.exception.code, 2)
        self.zotero.side_effect = ZoteroError("Set ZOTERO_API_KEY")
        self.assertEqual(cli.main(["sync", "--db", str(self.db)]), 1)
        self.assertIn("ZOTERO_API_KEY", self.stderr.getvalue())
        with Store(self.db) as store:
            store.upsert_item(annotation("A", annotationText="term A", annotationColor="#ff6666"))
        self.llm.side_effect = KeyError("OPENROUTER_API_KEY")
        self.assertEqual(cli.main([*self.command, "--no-sync"]), 1)
        self.assertIn("OPENROUTER_API_KEY", self.stderr.getvalue())
        self.llm.side_effect = None
        # Non-auth OpenAIError degrades gracefully to heuristic without aborting or leaking body.
        self.create.side_effect = OpenAIError("sensitive request body")
        self.assertEqual(cli.main([*self.command, "--no-sync"]), 0)
        self.assertNotIn("sensitive request body", self.stderr.getvalue())
        # Auth errors still abort immediately without leaking body.
        self.llm.side_effect = OpenAIError("bad auth")
        self.assertEqual(cli.main([*self.command, "--no-sync"]), 1)
        self.assertNotIn("bad auth", self.stderr.getvalue())
