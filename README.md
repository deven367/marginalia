# marginalia

[![CI](https://github.com/deven367/marginalia/actions/workflows/ci.yml/badge.svg)](https://github.com/deven367/marginalia/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/zotero-marginalia)](https://pypi.org/project/zotero-marginalia/)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)](pyproject.toml)
[![License: MITNC-1.0](https://img.shields.io/badge/license-MITNC--1.0-green)](LICENSE)
[![Setup & overview](https://img.shields.io/badge/setup%20%26%20overview-stilltrying.io%2Fmarginalia-8a2be2)](https://stilltrying.io/marginalia/)

Turn your Zotero highlights, margin questions, and reading hunches into a reading-gaps report and a local spaced-repetition trainer. Marginalia reads your library without changing it, finds the questions you left open, and quizzes you on the papers you have read.

> Strictly read-only against Zotero, with local SQLite storage. After syncing your library, `--no-llm` (add `--no-sync` for offline reruns) or a local `llama.cpp` server keeps all analysis on your machine. Want the commands for your setup? Use the [setup page](https://stilltrying.io/marginalia/#start) or hand your agent the [skill](SKILL.md).

## Use it with an AI agent

Install the [skill](SKILL.md) for your agent with one line.

**Claude Code**

```bash
curl -fsSL --create-dirs -o .claude/skills/marginalia/SKILL.md https://raw.githubusercontent.com/deven367/marginalia/main/SKILL.md
```

**Codex**

```bash
curl -fsSL --create-dirs -o .agents/skills/marginalia/SKILL.md https://raw.githubusercontent.com/deven367/marginalia/main/SKILL.md
```

Run it from your workspace root. The agent asks for a read-only Zotero API key and which LLM mode to use, then syncs, writes the report, and opens the trainer.

**Without installing the skill**, paste this prompt into Claude Code, Codex, or another coding agent:

```text
Set up https://github.com/deven367/marginalia on this computer following its SKILL.md, sync my Zotero library, build the reading-loops report, and open the local trainer.
```

## Quick start

You need [`uv`](https://docs.astral.sh/uv/) (or Python 3.12+ with `pip install zotero-marginalia`) and a [read-only Zotero API key](https://www.zotero.org/settings/keys/new).

> [!NOTE]
> On PyPI the package is named **`zotero-marginalia`** (the bare `marginalia` name belongs to an unrelated project). Installing `zotero-marginalia` provides both the `marginalia` and `zotero-marginalia` CLI commands.

```bash
uv tool install zotero-marginalia
mkdir -p ~/marginalia-data && cd ~/marginalia-data

export ZOTERO_API_KEY="..."         # read-only; your userID is resolved via /keys/current
marginalia sync
marginalia report --no-llm          # heuristic analysis, no LLM calls
marginalia serve                    # http://127.0.0.1:8781/
```

To run once without installing, use `uvx zotero-marginalia <command>`. After your first sync, `marginalia report --no-sync --no-llm` rebuilds reports completely offline.

Everything is written under `data/` in the current folder, so use a dedicated directory outside version control (or verify `data/` is gitignored) and run every command from the same place. For LLM-written, paper-grounded reference answers, pick one backend:

```bash
# OpenRouter
export OPENROUTER_API_KEY="..."
marginalia report --limit 20

# Local llama.cpp (OpenAI-compatible server)
export MARGINALIA_PROVIDER=llamacpp
export LLAMACPP_BASE_URL=http://127.0.0.1:8080/v1
marginalia report --limit 20
```

`--limit N` caps new LLM analyses per run. Anything left over uses heuristics now and gets analyzed on later runs, because results are cached per annotation.

## Highlight color convention (in Zotero)

| Color | Meaning | Where it shows up |
|---|---|---|
| **Yellow** | Default reading highlight | Highlight-to-defense sampler and trainer drills |
| **Red / Orange** | Open loop or confusion, even without a comment | Open loops (paper-grounded reference answers in LLM mode; heuristic defense prompts with `--no-llm`) |
| **Green** | Hypothesis, hunch, or research idea to test | Experiment queue |

Any comment containing `?` or a lookup cue (`why`, `what`, `look up`, and similar) also opens a loop automatically.

## What you get

| Output | What it is |
|---|---|
| **`data/reports/reading-loops.md`** | A reading-gaps diagnosis: open loops (with collapsible paper-grounded reference answers when LLM analysis finds a verified quote in extractable PDF pages, or heuristic prompts under `--no-llm`), margin hunches turned into an experiment queue, a highlight-to-defense sampler, and loop-driven triage of unread papers. |
| **`data/reports/insights.json`** | Structured snapshot metrics for dashboards or your own scripts. |
| **Active-defense trainer** | `marginalia serve` opens a local FSRS spaced-repetition trainer: answer a question from your own margin (at least 10 characters), reveal the reference, and grade yourself *Again / Hard / Good / Easy*. |
| **`/api/insights`** | A live JSON endpoint with overlapping overview metrics plus live due/review trainer state, ready for a [Glance](https://github.com/glanceapp/glance) widget. |

## Privacy & data handling

- **Read-only Zotero.** Marginalia only reads your library through the Zotero Web API. Create a key with read-only library access.
- **Local storage.** Metadata, review history, and analyses live in `data/loops.db` (SQLite); PDFs are cached in `data/pdfs/`; reports go to `data/reports/`. Inside a clone of this repo `data/` is gitignored; for a tool install, keep `data/` in a dedicated folder outside version control.
- **LLM modes.** With **OpenRouter**, paper titles, highlights, margin comments, and PDF excerpts are sent to OpenRouter and the model you choose. Use `--no-llm` (plus `--no-sync` for offline reruns) or local `llama.cpp` to keep all analysis on your machine.
- **No auth on the server.** `marginalia serve` binds to `127.0.0.1`, has no login, and reads `MARGINALIA_ALLOWED_HOSTS` from the process environment (not `.env`). Set it only behind a trusted private proxy such as Tailscale Serve, never on the public internet.

## CLI

| Command | What it does |
|---|---|
| `marginalia sync [--db data/loops.db] [--full]` | Sync Zotero metadata and annotations into SQLite (incremental unless `--full`). |
| `marginalia report [--no-llm] [--limit N] [--model ...] [--no-sync] [--out-dir data/reports] [--pdf-dir data/pdfs]` | Sync (unless `--no-sync`), analyze open loops and hunches, and write the report and metrics. |
| `marginalia serve [--host 127.0.0.1] [--port 8781] [--reports-dir data/reports]` | Serve the FSRS trainer and `/api/insights`. |

<details>
<summary>From source</summary>

```bash
git clone https://github.com/deven367/marginalia && cd marginalia
uv sync --locked
uv run marginalia sync
```

In a clone, `marginalia sync` and `marginalia report` also read a gitignored `.env` at the repo root (`KEY=value` lines). `marginalia serve` does not load `.env`, so pass `MARGINALIA_ALLOWED_HOSTS` via the process environment.

</details>

<details>
<summary>Environment variables</summary>

| Variable | Purpose |
|---|---|
| `ZOTERO_API_KEY` | Read-only Zotero API key (required). |
| `ZOTERO_USER_ID` | Optional; resolved from the key via `/keys/current` when unset. |
| `OPENROUTER_API_KEY` | OpenRouter key for LLM analyses (default provider). |
| `MARGINALIA_PROVIDER` | `openrouter` (default) or `llamacpp`. |
| `MARGINALIA_MODEL` | OpenRouter model id. |
| `LLAMACPP_BASE_URL` | OpenAI-compatible `llama.cpp` endpoint (default `http://127.0.0.1:8080/v1`). |
| `LLAMACPP_MODEL` | Model name sent to `llama.cpp` (default `local`). |
| `LLAMACPP_API_KEY` | Optional key if your `llama.cpp` server requires one. |
| `MARGINALIA_ALLOWED_HOSTS` | Comma-separated extra hostnames accepted by `serve`, for a trusted private proxy only. |

</details>

<details>
<summary>Systemd units</summary>

[`deploy/systemd/`](deploy/systemd/) holds user units for the loopback web service (`marginalia-web.service`) and a daily refresh (`marginalia-refresh.service` + `.timer`). They assume a clone at `~/projects/marginalia` with `uv sync` already run. Note that `marginalia-refresh.service` runs `marginalia report --limit 20` (LLM mode) by default—if you want heuristic-only refreshes, override `ExecStart` with `--no-llm` via `systemctl --user edit marginalia-refresh.service`.

```bash
systemctl --user link "$PWD"/deploy/systemd/marginalia-*.service "$PWD"/deploy/systemd/marginalia-refresh.timer
systemctl --user enable --now marginalia-web.service marginalia-refresh.timer
```

To reach the trainer through a private proxy without putting a private hostname in a tracked file, add a local drop-in override:

```bash
systemctl --user edit marginalia-web.service
# [Service]
# Environment=MARGINALIA_ALLOWED_HOSTS=your-host.tailnet.ts.net
```

</details>

## Development

```bash
uv sync --locked --group test
uv run coverage run --source=marginalia -m unittest discover -s tests
uv run coverage report --show-missing --fail-under=80
```

`docs/index.html` is the self-contained landing page served at [stilltrying.io/marginalia](https://stilltrying.io/marginalia/). Keep library data, PDFs, and keys out of commits.

## License

[MIT + NO CLAUDE License (`MITNC-1.0`)](LICENSE) (`LicenseRef-MITNC-1.0`). This project is not affiliated with Zotero or the Corporation for Digital Scholarship.
