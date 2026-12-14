"""Render the reading-loop report and its dashboard metrics."""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import date, datetime, timezone
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile

from .classifier import GAP_HABITS
from .store import Store

_STOP_WORDS = set(
    "about after all also and are based because been being both but can could does doing during "
    "each for from had has have here how into its just large language may might model models more "
    "most much new non not one only other over paper such than that the their them then there "
    "these they this those through two under until use used using very via was were what when "
    "where which while who why will with would you your".split()
)


def _words(text: str) -> list[str]:
    return [word for word in re.findall(r"[^\W\d_]{3,}", text.casefold()) if word not in _STOP_WORDS]


def _triage(papers: list[dict], open_loops: list[dict]) -> list[dict]:
    terms = Counter(
        word
        for loop in open_loops
        for field in ("annotation_text", "annotation_comment")
        for word in _words(loop.get(field) or "")
    )
    ranked = []
    for paper in papers:
        tags = (tag.get("tag", "") if isinstance(tag, dict) else tag for tag in json.loads(paper["tags_json"]))
        keywords = set(_words(" ".join([paper["title"] or "", *tags])))
        matches = sorted(keywords & terms.keys(), key=lambda term: (-terms[term], term))
        if matches:
            ranked.append({
                "key": paper["key"],
                "title": paper["title"] or "Untitled paper",
                "score": sum(terms[term] for term in matches),
                "matched_keywords": matches,
            })
    return sorted(ranked, key=lambda row: (-row["score"], row["title"].casefold(), row["key"]))[:3]


def _age_days(loops: list[dict], today: date) -> int | None:
    ages = []
    for loop in loops:
        stamp = loop["date_added"] or loop["date_modified"]
        if stamp:
            try:
                ages.append(max(0, (today - date.fromisoformat(stamp[:10])).days))
            except ValueError:
                continue
    return max(ages, default=None)


def _inline(text: str) -> str:
    return re.sub(r"([\\`*_\[\]|])", r"\\\1", escape(" ".join(text.split()), quote=False))


def _location(annotation: dict) -> str:
    title = (
        annotation.get("paper_title")
        or annotation.get("attachment_title")
        or ("Untitled paper" if annotation.get("paper_key") else "Unlinked annotation")
    )
    page = annotation["annotation_page_label"]
    index = annotation["annotation_page_index"]
    if not page and index is not None:
        page = str(index + 1)
    return f"{_inline(title)} · p. {_inline(page)}" if page else _inline(title)


def _markdown(
    metrics: dict, loops: list[dict], queue: list[dict], sampler: list[dict], triage: list[dict],
) -> str:
    lines = [
        "# Reading Loops",
        "",
        f'{metrics["open_loops_count"]} open loops · {metrics["hypotheses_count"]} margin hunches · '
        f'{metrics["papers_touched"]}/{metrics["papers_total"]} papers touched · '
        f'{metrics["highlights_total"]} highlights',
        "",
        "## Top Reading Gaps",
        "",
    ]
    if metrics["gap_counts"]:
        lines.extend(["| Gap | Count | Share | Reading habit |", "| --- | ---: | ---: | --- |"])
        total = sum(metrics["gap_counts"].values())
        lines.extend(
            f'| {gap} | {count} | {count / total:.0%} | '
            f'{GAP_HABITS.get(gap, "Review this gap against the cited pages.")} |'
            for gap, count in metrics["gap_counts"].items()
        )
    else:
        lines.append("No reading gaps recorded.")
    lines.extend(["", "## Open Loops to Close", ""])
    if not loops:
        lines.append("No open loops recorded.")
    for loop in loops:
        lines.extend([f"### {_location(loop)}", ""])
        if loop["annotation_text"]:
            lines.extend([f'> {_inline(loop["annotation_text"])}', ""])
        if loop["annotation_comment"]:
            lines.extend([f'**Margin comment** · {_inline(loop["annotation_comment"])}', ""])
        lines.extend([
            f'**Gap** · {loop["gap_type"]}',
            "",
            f'**Advisor Challenge** · {_inline(loop["defense_prompt"])}',
            "",
        ])
        if loop["answered_by_paper"]:
            lines.extend([
                "<details><summary>Check paper-grounded reference</summary>",
                "",
                f'> {_inline(loop["paper_quote"])}',
                "",
                f'**Reference** · {_inline(loop["reference_answer"])}',
                "",
                "</details>",
                "",
            ])
        else:
            lines.extend([f'**Unanswered by paper** · {_inline(loop["falsifying_check"])}', ""])
            if loop.get("analysis_source") == "llm" and loop.get("had_context") and loop.get("reference_answer"):
                lines.extend([
                    "<details><summary>Examiner notes (not directly answered on cited pages)</summary>",
                    "",
                    f'**Notes** · {_inline(loop["reference_answer"])}',
                    "",
                    "</details>",
                    "",
                ])

    lines.extend(["", "## Margin Hunches → Experiment Queue", ""])
    if not queue:
        lines.append("No checks queued.")
    for entry in queue:
        text = entry["annotation_comment"] or entry["annotation_text"]
        lines.append(f'- **{_location(entry)}** · {_inline(text or entry["defense_prompt"])}')
        lines.append(f'  - **Cheapest check** · {_inline(entry["falsifying_check"])}')

    lines.extend(["", "## Highlight-to-Defense Sampler", ""])
    if not sampler:
        lines.append("No uncommented yellow highlights to sample.")
    for highlight in sampler:
        lines.extend([
            f"- **{_location(highlight)}** · “{_inline(highlight['annotation_text'])}”",
            "  - *Claim / Evidence / Strongest Objection*",
        ])

    lines.extend(["", "## Loop-Driven Unread Triage & Hygiene", ""])
    for rank, paper in enumerate(triage, start=1):
        matches = _inline(", ".join(paper["matched_keywords"]))
        lines.append(f'{rank}. **{_inline(paper["title"])}** · matches {matches}')
    if not triage:
        lines.append("No untouched papers matched the open-loop keywords.")
    lines.extend([
        "",
        f'{metrics["orphan_annotations"]} orphan annotations · {metrics["papers_unfiled"]} unfiled papers',
        "",
    ])
    return "\n".join(lines)


def reading_overview(
    annotations: list[dict], papers: list[dict], analyses: dict[str, dict], today: date,
    *, inactive_loop_keys: frozenset[str] = frozenset(),
) -> tuple[dict, list[dict], list[dict], list[dict], list[dict]]:
    """Assemble the shared reading metrics and sections from one local snapshot."""
    touched = {row["paper_key"] for row in annotations if row["paper_key"]}
    unread = [paper for paper in papers if paper["key"] not in touched]
    highlights = [row for row in annotations if row["annotation_type"] == "highlight"]
    examined = [dict(row, **analyses[row["key"]]) for row in annotations if row["key"] in analyses]
    loops = [row for row in examined if row["kind"] == "open_loop"]
    open_loops = [row for row in loops if row["key"] not in inactive_loop_keys]
    hypotheses = [row for row in examined if row["kind"] == "hypothesis"]
    queue = hypotheses + [loop for loop in loops if not loop["answered_by_paper"]]
    gaps = Counter(row["gap_type"] for row in loops + hypotheses)
    ranked_gaps = sorted(gaps.items(), key=lambda pair: (-pair[1], pair[0]))
    sampler = [
        row for row in highlights
        if row["paper_key"] and (row["annotation_text"] or "").strip()
        and (row["annotation_color"] or "").strip().lower() == "#ffd400"
        and not (row["annotation_comment"] or "").strip()
    ]
    triage = _triage(unread, open_loops)
    metrics = {
        "status": "ok",
        "papers_total": len(papers),
        "papers_with_pdf": sum(paper["has_pdf"] for paper in papers),
        "papers_touched": len(papers) - len(unread),
        "papers_untouched": len(unread),
        "papers_unfiled": sum(not paper["is_filed"] for paper in papers),
        "highlights_total": len(highlights),
        "highlight_colors": dict(sorted(Counter(
            (row["annotation_color"] or "").strip().lower() or "unknown" for row in highlights
        ).items())),
        "comments_total": sum(bool((row["annotation_comment"] or "").strip()) for row in annotations),
        "orphan_annotations": sum(not row["paper_key"] for row in annotations),
        "standalone_pdf_annotations": sum(
            bool(row.get("attachment_key")) and not row["paper_key"] for row in annotations
        ),
        "open_loops_count": len(loops),
        "unanswered_by_paper_count": sum(not loop["answered_by_paper"] for loop in loops),
        "hypotheses_count": len(hypotheses),
        "llm_analyzed_count": sum(row.get("analysis_source") == "llm" for row in examined),
        "heuristic_count": sum(row.get("analysis_source") != "llm" for row in examined),
        "oldest_open_loop_days": _age_days(open_loops, today),
        "top_gap_type": ranked_gaps[0][0] if ranked_gaps else None,
        "gap_counts": dict(ranked_gaps),
        "top_gaps": [
            {
                "gap_type": gap,
                "count": count,
                "share": count / gaps.total(),
                "habit": GAP_HABITS.get(gap, "Review this gap against the cited pages."),
            }
            for gap, count in ranked_gaps[:3]
        ],
        "recommended_unread_paper": triage[0] if triage else None,
    }
    return metrics, loops, queue, sampler, triage


def write_report(
    store: Store, analyses: dict[str, dict], out_dir: Path | str, *, today: date | None = None,
    snapshot: tuple[list[dict], list[dict]] | None = None,
) -> dict:
    annotations, papers = store.reading_snapshot() if snapshot is None else snapshot
    metrics, loops, queue, sampler, triage = reading_overview(
        annotations, papers, analyses, today or datetime.now(timezone.utc).date(),
    )
    output = Path(out_dir)
    output.mkdir(parents=True, exist_ok=True)
    for name, content in (
        ("reading-loops.md", _markdown(metrics, loops, queue, sampler[:3], triage)),
        ("insights.json", json.dumps(metrics, indent=2, ensure_ascii=False) + "\n"),
    ):
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=output, delete_on_close=False) as tmp:
            tmp.write(content)
            tmp.close()
            Path(tmp.name).replace(output / name)
    return metrics
