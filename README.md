# marginalia

Turn your Zotero highlights, margin questions, and reading hunches into a concrete reading-gaps diagnosis and active-defense loop—strictly read-only against Zotero in the MVP.

## Quick start

```sh
export ZOTERO_API_KEY="..."        # userID resolved automatically via /keys/current
export OPENROUTER_API_KEY="..."    # optional if using --no-llm

uv sync --locked --group test
uv run marginalia sync
uv run marginalia report
```

Outputs are written locally under `data/reports/` (gitignored):
- `data/reports/reading-loops.md` — `patterns.md`-style reading gaps diagnosis, open loops with collapsible paper-grounded reference answers, margin hunches → experiment queue, highlight-to-defense sampler, and loop-driven unread triage.
- `data/reports/insights.json` — structured metrics ready for a Glance widget or web trainer.

## Highlight color convention (in Zotero)

- **Yellow** — default reading highlight
- **Red / Orange** — open loop / confusion (even without a comment)
- **Green** — hypothesis, hunch, or research idea to test

Any comment containing `?` or lookup cues (`why`, `what`, `look up`, etc.) also opens a loop automatically.

## CLI

```sh
uv run marginalia sync [--db data/loops.db] [--full]
uv run marginalia report [--db data/loops.db] [--out-dir data/reports] [--pdf-dir data/pdfs] [--no-sync] [--no-llm] [--model ...] [--limit N]
uv run marginalia serve [--db data/loops.db] [--host 127.0.0.1] [--port 8781]
```

`marginalia serve` launches the local FSRS active-defense trainer and live `/api/insights` endpoint for Glance. Set `MARGINALIA_ALLOWED_HOSTS` (comma-separated hostnames) when proxying over Tailscale Serve.

Systemd unit templates for the loopback web service and daily refresh timer live in `deploy/systemd/`.

## Tests

```sh
uv run coverage run --source=marginalia -m unittest discover -s tests
uv run coverage report --show-missing --fail-under=80
```
