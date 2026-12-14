"""Command-line entry point for syncing Zotero and generating reading reports."""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
from pathlib import Path

from openai import AuthenticationError, OpenAIError

from .classifier import analyze_candidate, classify_candidate, create_llm_client, resolve_model
from .pdf_context import extract_pdf_context
from .report import write_report
from .store import DEFAULT_DB, Store
from .web import serve
from .zotero_client import ZoteroClient, ZoteroError, is_cached_pdf

_ENV = Path(__file__).resolve().parents[2] / ".env"


def _load_env() -> None:
    if _ENV.is_file():
        for raw_line in _ENV.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[len("export "):].strip()
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            if key:
                os.environ.setdefault(key, value)


def _limit(value: str) -> int:
    limit = int(value)
    if limit < 0:
        raise argparse.ArgumentTypeError("limit must be nonnegative")
    return limit


def _analysis_context(annotation: dict, pdf_dir: Path, zotero: ZoteroClient | None, paths: dict) -> str:
    key = annotation["attachment_key"]
    if not key or not re.fullmatch(r"[A-Za-z0-9_-]+", key):
        return ""
    if (annotation["attachment_content_type"] or "").lower() != "application/pdf":
        return ""
    if key not in paths:
        path = pdf_dir / f"{key}.pdf"
        if is_cached_pdf(path):
            paths[key] = path
        else:
            paths[key] = zotero.download_pdf(key, path) if zotero else None
    return extract_pdf_context(
        paths[key], annotation["annotation_page_index"], annotation["annotation_page_label"],
    )


def _report(store: Store, args, zotero: ZoteroClient | None) -> None:
    model = resolve_model(args.model)
    annotations, papers = store.reading_snapshot()
    analyses = {}
    paths = {}
    client = None
    remaining = args.limit
    candidates = [
        row for row in annotations
        if classify_candidate(row) in ("open_loop", "hypothesis")
    ]
    for index, row in enumerate(candidates, start=1):
        key, version = row["key"], row["version"]
        cached = None if args.no_llm else store.get_analysis(key, version, model)
        context: str | None = None
        if cached is not None and not cached.get("had_context"):
            context = _analysis_context(row, args.pdf_dir, zotero, paths)
            if context.strip():
                cached = None
        if cached is not None:
            analyses[key] = cached
        elif args.no_llm or remaining == 0:
            analyses[key] = analyze_candidate(row, "", use_llm=False)
        else:
            if client is None:
                client = create_llm_client()
            if context is None:
                context = _analysis_context(row, args.pdf_dir, zotero, paths)
            try:
                analysis = analyze_candidate(row, context, client=client, model=model)
            except AuthenticationError:
                raise
            except OpenAIError as exc:
                status = getattr(exc, "status_code", None)
                detail = f"{type(exc).__name__}, HTTP {status}" if status else type(exc).__name__
                print(
                    f"marginalia: LLM request failed for {key} ({detail}); using heuristic.",
                    file=sys.stderr,
                )
                analyses[key] = analyze_candidate(row, context, use_llm=False)
            else:
                if analysis.get("analysis_source") == "llm":
                    store.save_analysis(key, version, model, analysis)
                analyses[key] = analysis
            if remaining is not None:
                remaining -= 1
    write_report(store, analyses, args.out_dir, snapshot=(annotations, papers))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="marginalia")
    commands = parser.add_subparsers(dest="command", required=True)
    sync = commands.add_parser("sync", help="Sync Zotero metadata into SQLite")
    sync.add_argument("--db", type=Path, default=DEFAULT_DB)
    sync.add_argument("--full", action="store_true")
    report = commands.add_parser("report", help="Write the reading-loop report and metrics")
    report.add_argument("--db", type=Path, default=DEFAULT_DB)
    report.add_argument("--out-dir", type=Path, default=Path("data/reports"))
    report.add_argument("--pdf-dir", type=Path, default=Path("data/pdfs"))
    report.add_argument("--no-sync", action="store_true", help="Use only local Zotero metadata and PDFs")
    report.add_argument("--no-llm", action="store_true", help="Use deterministic heuristics")
    report.add_argument("--model")
    report.add_argument(
        "--limit", type=_limit, metavar="N",
        help="Maximum new LLM analyses this run. Use heuristics for any uncached remainder.",
    )
    web = commands.add_parser("serve", help="Serve the local active-defense trainer")
    web.add_argument("--db", type=Path, default=DEFAULT_DB)
    web.add_argument("--reports-dir", type=Path, default=Path("data/reports"))
    web.add_argument("--host", default="127.0.0.1")
    web.add_argument("--port", type=int, default=8781)
    args = parser.parse_args(argv)
    try:
        if args.command == "serve":
            serve(args.db, args.reports_dir, host=args.host, port=args.port)
            return 0
        _load_env()
        with Store(args.db) as store:
            if args.command == "sync":
                version = ZoteroClient().sync_library(store, full=args.full)
                print(f"Zotero library synced at version {version}.")
            else:
                zotero = None if args.no_sync else ZoteroClient()
                if zotero is not None:
                    zotero.sync_library(store)
                _report(store, args, zotero)
                print(f"Reading-loop reports written to {args.out_dir}.")
    except (ZoteroError, OSError, sqlite3.Error) as exc:
        print(f"marginalia: {exc}", file=sys.stderr)
        return 1
    except OpenAIError as exc:
        status = getattr(exc, "status_code", None)
        detail = f"{type(exc).__name__}, HTTP {status}" if status else type(exc).__name__
        print(f"marginalia: LLM request failed ({detail}).", file=sys.stderr)
        return 1
    except KeyError as exc:
        if exc.args != ("OPENROUTER_API_KEY",):
            raise
        print("marginalia: Set OPENROUTER_API_KEY to analyze reading loops.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
