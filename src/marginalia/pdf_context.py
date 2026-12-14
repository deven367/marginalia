"""Extract a small, page-labelled window around a PDF annotation."""

from __future__ import annotations

from pathlib import Path

from pypdf import PdfReader

MAX_CONTEXT_CHARS = 12_000


def extract_pdf_context(
    pdf_path: Path | str | None, page_index: int | None, page_label: str | None,
) -> str:
    if pdf_path is None:
        return ""
    from_label = False
    if page_index is None:
        label = (page_label or "").strip()
        if not label.isdecimal():
            return ""
        page_index = int(label) - 1
        from_label = True

    try:
        with Path(pdf_path).open("rb") as stream:
            reader = PdfReader(stream)
            if reader.is_encrypted or not reader.pages:
                return ""
            if from_label and (page_index < 0 or page_index >= len(reader.pages)):
                return ""
            target = min(max(page_index, 0), len(reader.pages) - 1)
            window = range(max(0, target - 1), min(len(reader.pages), target + 2))
            sections = {}
            for index in window:
                page_text = (reader.pages[index].extract_text() or "").strip()
                if page_text:
                    sections[index] = f"[Page {index + 1}]\n{page_text}"
    except Exception:
        return ""

    kept = {}
    remaining = MAX_CONTEXT_CHARS
    if target in sections:
        kept[target] = sections.pop(target)[:remaining]
        remaining -= len(kept[target])
    neighbors = sorted(sections, key=lambda index: len(sections[index]))
    for offset, index in enumerate(neighbors):
        header, text = sections[index].split("\n", 1)
        text_budget = remaining // (len(neighbors) - offset) - len(header) - 3
        if text_budget > 0:
            excerpt = text[-text_budget:] if index < target else text[:text_budget]
            kept[index] = f"{header}\n{excerpt}"
            remaining -= len(kept[index]) + 2
    return "\n\n".join(kept[index] for index in sorted(kept))
