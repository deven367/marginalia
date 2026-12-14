"""Local storage for Zotero metadata and versioned annotation analyses."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path

DEFAULT_DB = Path("data/loops.db")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS collections (
    key TEXT PRIMARY KEY, name TEXT NOT NULL, parent_collection TEXT, version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS items (
    key TEXT PRIMARY KEY, item_type TEXT NOT NULL, parent_item TEXT, title TEXT,
    creators_json TEXT, date_str TEXT, date_added TEXT, date_modified TEXT,
    collections_json TEXT, tags_json TEXT, content_type TEXT, annotation_type TEXT,
    annotation_text TEXT, annotation_comment TEXT, annotation_color TEXT,
    annotation_page_label TEXT, annotation_page_index INTEGER, version INTEGER NOT NULL,
    raw_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS items_parent ON items (parent_item, item_type);
CREATE TABLE IF NOT EXISTS analyses (
    annotation_key TEXT NOT NULL REFERENCES items(key) ON DELETE CASCADE,
    annotation_version INTEGER NOT NULL, model TEXT NOT NULL,
    kind TEXT NOT NULL, gap_type TEXT NOT NULL, answered_by_paper INTEGER NOT NULL,
    paper_quote TEXT, reference_answer TEXT, defense_prompt TEXT, falsifying_check TEXT,
    had_context INTEGER NOT NULL DEFAULT 0,
    analyzed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (annotation_key, annotation_version, model)
);
CREATE TABLE IF NOT EXISTS cards (
    annotation_key TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'open',
    stability REAL NOT NULL DEFAULT 0.0,
    difficulty REAL NOT NULL DEFAULT 5.0,
    reps INTEGER NOT NULL DEFAULT 0,
    lapses INTEGER NOT NULL DEFAULT 0,
    due_at TEXT,
    last_reviewed_at TEXT,
    user_answer TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    annotation_key TEXT NOT NULL,
    rating INTEGER NOT NULL,
    user_answer TEXT NOT NULL DEFAULT '',
    scheduled_days REAL NOT NULL,
    reviewed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS reviews_annotation ON reviews (annotation_key);
"""
_CARD_FIELDS = (
    "status", "stability", "difficulty", "reps", "lapses", "due_at", "last_reviewed_at", "user_answer",
)
_ITEM_FIELDS = {
    "item_type": "itemType",
    "parent_item": "parentItem",
    "title": "title",
    "date_str": "date",
    "date_added": "dateAdded",
    "date_modified": "dateModified",
    "content_type": "contentType",
    "annotation_type": "annotationType",
    "annotation_text": "annotationText",
    "annotation_comment": "annotationComment",
    "annotation_color": "annotationColor",
    "annotation_page_label": "annotationPageLabel",
}
_ANALYSIS_FIELDS = (
    "kind", "gap_type", "answered_by_paper", "paper_quote",
    "reference_answer", "defense_prompt", "falsifying_check", "had_context",
)
_LIBRARY_ITEMS = """
WITH library_items AS NOT MATERIALIZED (
    SELECT *, coalesce(json_extract(raw_json, '$.data.deleted'),
                       json_extract(raw_json, '$.deleted'), 0) AS trashed
    FROM items
)
"""
_PAPER_TYPES = "NOT IN ('attachment', 'annotation', 'note')"


def _page_index(data: dict) -> int | None:
    position = data.get("annotationPosition")
    if isinstance(position, str):
        try:
            position = json.loads(position)
        except ValueError:
            position = None
    values = [data.get("annotationPageIndex")]
    if isinstance(position, dict):
        values.append(position.get("pageIndex"))
    sort_index = data.get("annotationSortIndex") or ""
    if "|" in sort_index:
        values.append(sort_index.split("|", 1)[0])
    for value in values:
        if type(value) is int and value >= 0:
            return value
        if isinstance(value, str) and value.isascii() and value.isdecimal():
            return int(value)
    return None


class Store:
    def __init__(self, path: Path | str = DEFAULT_DB):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path, isolation_level=None)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        try:
            if path != ":memory:":
                self.connection.execute("PRAGMA busy_timeout = 5000")
                if self.connection.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                    self.connection.execute("PRAGMA journal_mode = WAL")
            self.connection.executescript(_SCHEMA)
            self._migrate()
        except sqlite3.Error:
            self.connection.close()
            raise

    def _has_analysis_context(self) -> bool:
        return any(
            row["name"] == "had_context"
            for row in self.connection.execute("PRAGMA table_info(analyses)")
        )

    def _table_has_fk(self, table: str) -> bool:
        return bool(self.connection.execute(f"PRAGMA foreign_key_list({table})").fetchall())

    def _migrate(self) -> None:
        needs_context = not self._has_analysis_context()
        needs_cards = self._table_has_fk("cards")
        needs_reviews = self._table_has_fk("reviews")
        if not (needs_context or needs_cards or needs_reviews):
            return
        with self.transaction():
            if not self._has_analysis_context():
                self.connection.execute(
                    "ALTER TABLE analyses ADD COLUMN had_context INTEGER NOT NULL DEFAULT 0"
                )
            if self._table_has_fk("cards"):
                self.connection.execute("""
                    CREATE TABLE cards_new (
                        annotation_key TEXT PRIMARY KEY,
                        status TEXT NOT NULL DEFAULT 'open',
                        stability REAL NOT NULL DEFAULT 0.0,
                        difficulty REAL NOT NULL DEFAULT 5.0,
                        reps INTEGER NOT NULL DEFAULT 0,
                        lapses INTEGER NOT NULL DEFAULT 0,
                        due_at TEXT,
                        last_reviewed_at TEXT,
                        user_answer TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                self.connection.execute("INSERT INTO cards_new SELECT * FROM cards")
                self.connection.execute("DROP TABLE cards")
                self.connection.execute("ALTER TABLE cards_new RENAME TO cards")
            if self._table_has_fk("reviews"):
                self.connection.execute("""
                    CREATE TABLE reviews_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        annotation_key TEXT NOT NULL,
                        rating INTEGER NOT NULL,
                        user_answer TEXT NOT NULL DEFAULT '',
                        scheduled_days REAL NOT NULL,
                        reviewed_at TEXT NOT NULL
                    )
                """)
                self.connection.execute("INSERT INTO reviews_new SELECT * FROM reviews")
                self.connection.execute("DROP TABLE reviews")
                self.connection.execute("ALTER TABLE reviews_new RENAME TO reviews")
                self.connection.execute(
                    "CREATE INDEX IF NOT EXISTS reviews_annotation ON reviews (annotation_key)"
                )

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *_exc):
        self.connection.close()

    @contextmanager
    def transaction(self, *, immediate: bool = True):
        self.connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        with self.connection:
            yield

    def get_meta(self, key: str) -> str | None:
        row = self.connection.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str | int) -> None:
        self._upsert("meta", {"key": key, "value": str(value)}, ("key",))

    def upsert_collection(self, entry: dict) -> None:
        data = entry.get("data", entry)
        self._upsert("collections", {
            "key": entry.get("key") or data["key"],
            "name": data["name"],
            "parent_collection": data.get("parentCollection") or None,
            "version": entry.get("version", data.get("version", 0)),
        }, ("key",))

    def upsert_item(self, entry: dict) -> None:
        data = entry.get("data", entry)
        fields = {column: data.get(key) or None for column, key in _ITEM_FIELDS.items()}
        fields.update(
            key=entry.get("key") or data["key"],
            version=entry.get("version", data.get("version", 0)),
            raw_json=json.dumps(entry, ensure_ascii=False),
            annotation_page_index=_page_index(data),
        )
        for name in ("creators", "collections", "tags"):
            fields[f"{name}_json"] = json.dumps(data.get(name) or [], ensure_ascii=False)
        self._upsert("items", fields, ("key",))

    def _upsert(self, table: str, values: dict, keys: tuple[str, ...]) -> None:
        # Table and column names come from the fixed schema above.
        columns = ", ".join(values)
        params = ", ".join(f":{column}" for column in values)
        updates = ", ".join(f"{column} = excluded.{column}" for column in values if column not in keys)
        self.connection.execute(
            f"INSERT INTO {table} ({columns}) VALUES ({params}) "
            f"ON CONFLICT ({', '.join(keys)}) DO UPDATE SET {updates}",
            values,
        )

    def delete_items(self, keys: Iterable[str]) -> None:
        self.connection.executemany("DELETE FROM items WHERE key = ?", ((key,) for key in keys))

    def delete_collections(self, keys: Iterable[str]) -> None:
        self.connection.executemany("DELETE FROM collections WHERE key = ?", ((key,) for key in keys))

    def prune_missing(self, item_keys: set[str], collection_keys: set[str]) -> None:
        stored_items = {row["key"] for row in self.connection.execute("SELECT key FROM items")}
        stored_collections = {row["key"] for row in self.connection.execute("SELECT key FROM collections")}
        self.delete_items(stored_items - item_keys)
        self.delete_collections(stored_collections - collection_keys)

    def resolve_parent_paper(self, attachment_key: str) -> dict | None:
        row = self.connection.execute(_LIBRARY_ITEMS + f"""
            SELECT paper.*
            FROM library_items AS attachment JOIN library_items AS paper
                ON paper.key = attachment.parent_item
            WHERE attachment.key = ? AND attachment.item_type = 'attachment'
                AND paper.item_type {_PAPER_TYPES} AND paper.parent_item IS NULL
                AND NOT attachment.trashed AND NOT paper.trashed
        """, (attachment_key,)).fetchone()
        return dict(row) if row else None

    def list_annotations(self, *, key: str | None = None) -> list[dict]:
        by_key = "AND a.key = ?" if key is not None else ""
        rows = self.connection.execute(_LIBRARY_ITEMS + f"""
            SELECT a.*, attachment.key AS attachment_key,
                   attachment.title AS attachment_title,
                   attachment.content_type AS attachment_content_type,
                   paper.key AS paper_key, paper.title AS paper_title
            FROM library_items AS a
            LEFT JOIN library_items AS attachment
                ON attachment.key = a.parent_item AND attachment.item_type = 'attachment'
            LEFT JOIN library_items AS paper
                ON paper.key = attachment.parent_item AND paper.item_type {_PAPER_TYPES}
                AND paper.parent_item IS NULL
            WHERE a.item_type = 'annotation' AND NOT a.trashed
                AND NOT coalesce(attachment.trashed, 0) AND NOT coalesce(paper.trashed, 0)
                {by_key}
            ORDER BY a.date_added DESC, a.key
        """, (key,) if key is not None else ())
        return [dict(row) for row in rows]

    def list_papers(self) -> list[dict]:
        rows = self.connection.execute(_LIBRARY_ITEMS + f"""
            SELECT paper.*, EXISTS (
                SELECT 1 FROM library_items AS attachment
                WHERE attachment.parent_item = paper.key AND attachment.item_type = 'attachment'
                    AND lower(attachment.content_type) = 'application/pdf'
                    AND NOT attachment.trashed
            ) AS has_pdf, EXISTS (
                SELECT 1 FROM json_each(paper.collections_json) AS membership
                JOIN collections ON collections.key = membership.value
            ) AS is_filed
            FROM library_items AS paper
            WHERE paper.parent_item IS NULL AND paper.item_type {_PAPER_TYPES} AND NOT paper.trashed
            ORDER BY paper.date_added DESC, paper.key
        """)
        return [dict(row) for row in rows]

    def reading_snapshot(self) -> tuple[list[dict], list[dict]]:
        with self.transaction(immediate=False):
            return self.list_annotations(), self.list_papers()

    def get_analysis(self, annotation_key: str, annotation_version: int, model: str) -> dict | None:
        row = self.connection.execute(
            "SELECT * FROM analyses WHERE annotation_key = ? AND annotation_version = ? AND model = ?",
            (annotation_key, annotation_version, model),
        ).fetchone()
        return _analysis_row(row) if row else None

    def list_latest_analyses(self, model: str | None = None) -> list[dict]:
        model_filter = "AND a.model = ?" if model is not None else ""
        rows = self.connection.execute(f"""
            WITH ranked AS (
                SELECT a.annotation_key, a.annotation_version, a.model, a.analyzed_at,
                       {", ".join(f"a.{field}" for field in _ANALYSIS_FIELDS)},
                       row_number() OVER (
                           PARTITION BY a.annotation_key
                           ORDER BY a.had_context DESC, a.analyzed_at DESC, a.model
                       ) AS preference
                FROM analyses AS a
                JOIN items AS i ON i.key = a.annotation_key AND i.version = a.annotation_version
                WHERE i.item_type = 'annotation' {model_filter}
            )
            SELECT annotation_key, annotation_version, model, analyzed_at,
                   {", ".join(_ANALYSIS_FIELDS)}
            FROM ranked WHERE preference = 1 ORDER BY annotation_key
        """, (model,) if model is not None else ())
        return [_analysis_row(row) for row in rows]

    def save_analysis(
        self, annotation_key: str, annotation_version: int, model: str, analysis: Mapping,
    ) -> None:
        values = [annotation_key, annotation_version, model]
        values.extend(
            int(bool(analysis.get(field, False))) if field in ("answered_by_paper", "had_context")
            else analysis[field]
            for field in _ANALYSIS_FIELDS
        )
        updates = ", ".join(f"{field} = excluded.{field}" for field in _ANALYSIS_FIELDS)
        self.connection.execute(
            f"""INSERT INTO analyses
                (annotation_key, annotation_version, model, {', '.join(_ANALYSIS_FIELDS)})
                SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ? FROM items
                WHERE key = ? AND version = ? AND item_type = 'annotation'
                ON CONFLICT (annotation_key, annotation_version, model) DO UPDATE SET
                    {updates}, analyzed_at = CURRENT_TIMESTAMP
                WHERE excluded.had_context >= analyses.had_context""",
            [*values, annotation_key, annotation_version],
        )

    def get_card(self, key: str) -> dict | None:
        row = self.connection.execute(
            "SELECT * FROM cards WHERE annotation_key = ?", (key,),
        ).fetchone()
        return dict(row) if row else None

    def upsert_card(self, key: str, data: Mapping) -> None:
        values = {field: data[field] for field in _CARD_FIELDS if field in data}
        self._upsert("cards", {
            "annotation_key": key, **values, "updated_at": datetime.now(UTC).isoformat(),
        }, ("annotation_key",))

    def record_review(
        self, key: str, rating: int, user_answer: str, scheduled_days: float, reviewed_at: str,
    ) -> None:
        self.connection.execute("""
            INSERT INTO reviews (annotation_key, rating, user_answer, scheduled_days, reviewed_at)
            VALUES (?, ?, ?, ?, ?)
        """, (key, rating, user_answer, scheduled_days, reviewed_at))

    def list_cards(self) -> list[dict]:
        return [dict(row) for row in self.connection.execute("SELECT * FROM cards ORDER BY annotation_key")]

    def list_reviews(self) -> list[dict]:
        return [dict(row) for row in self.connection.execute("SELECT * FROM reviews ORDER BY id")]

    def reviewed_today_count(self, today: date) -> int:
        return self.connection.execute(
            "SELECT count(*) FROM reviews WHERE date(reviewed_at, 'localtime') = ?",
            (today.isoformat(),),
        ).fetchone()[0]

    def review_streak_days(self, today: date) -> int:
        """Count consecutive local dates, retaining yesterday's streak until today's first review."""
        days = self.connection.execute("""
            SELECT DISTINCT date(reviewed_at, 'localtime') AS day FROM reviews
            WHERE date(reviewed_at, 'localtime') <= ? ORDER BY day DESC
        """, (today.isoformat(),))
        expected_age = 0
        streak = 0
        for row in days:
            age = (today - date.fromisoformat(row["day"])).days
            if streak == 0 and age == 1:
                expected_age = 1
            if age != expected_age:
                break
            streak += 1
            expected_age += 1
        return streak

    def first_reviewed_today(self, today: date) -> set[str]:
        rows = self.connection.execute("""
            SELECT annotation_key FROM reviews GROUP BY annotation_key
            HAVING min(date(reviewed_at, 'localtime')) = ?
        """, (today.isoformat(),))
        return {row["annotation_key"] for row in rows}


def _analysis_row(row: sqlite3.Row) -> dict:
    return dict(
        row,
        answered_by_paper=bool(row["answered_by_paper"]),
        had_context=bool(row["had_context"]),
        analysis_source="llm",
    )
