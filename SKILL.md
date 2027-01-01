---
name: marginalia
description: Turn a user's Zotero highlights, margin questions, and reading hunches into a reading-gaps report and a local FSRS active-defense trainer, strictly read-only against Zotero. Use when the user wants to set up Marginalia, review what their paper highlights say about their open questions, drill themselves on papers they have read, or expose reading insights to a dashboard.
---

# marginalia: agent skill

Use this skill when the user wants to turn their Zotero annotations into open loops, experiment ideas, and spaced-repetition drills. It syncs their library read-only, writes a Markdown report and JSON metrics, and serves a local trainer on loopback.

> The reference answers come from the user's own highlights and paper excerpts, or from deterministic heuristics with `--no-llm`. Report what the tool wrote; do not invent claims about the papers.

## Workflow

1. **Ask only what is missing.**
   - **Zotero API key.** If `ZOTERO_API_KEY` is not already set, send the user to <https://www.zotero.org/settings/keys/new> and ask for a key with **read-only** library access (no write or notes access). The `userID` is resolved automatically through `/keys/current`, so do not ask for it. Never echo, log, paste into a file you commit, or repeat a key back.
   - **LLM mode.** Ask which one they want unless it is already clear:
     - `--no-llm`: deterministic heuristics, no LLM API calls or extra key. Use this by default when no LLM key is configured. (Initial sync still reads from Zotero; pass `--no-sync --no-llm` for fully offline reruns.)
     - OpenRouter: set `OPENROUTER_API_KEY` (optionally `MARGINALIA_MODEL`).
     - Local `llama.cpp`: set `MARGINALIA_PROVIDER=llamacpp`, plus `LLAMACPP_BASE_URL` (default `http://127.0.0.1:8080/v1`) and optionally `LLAMACPP_MODEL`.

2. **Install and pick a folder.** The package name `marginalia` on PyPI belongs to an **unrelated project**; never run `pip install marginalia` or bare `uvx marginalia`. Install from GitHub with [`uv`](https://docs.astral.sh/uv/):

   ```bash
   uv tool install git+https://github.com/deven367/marginalia
   ```

   For a one-off run without installing, use `uvx --from git+https://github.com/deven367/marginalia marginalia <command>`. If you are already inside a clone of the repo, run `uv sync --locked` and use `uv run marginalia` wherever this skill says `marginalia`. Every command writes its state (`data/loops.db`, `data/pdfs/`, `data/reports/`) under `data/` in the **current folder**. Outside a clone (where the repo's `.gitignore` does not apply), use a dedicated folder outside version control (for example `mkdir -p ~/marginalia-data && cd ~/marginalia-data`) or confirm `data/` is gitignored before syncing, and run every command from that same folder.

3. **Sync and build the report.** Export the keys in the shell session (do not write them into tracked files), sync once, then run **one** `report` command matching the user's chosen mode (never run both, or an existing `OPENROUTER_API_KEY` could transmit annotations):

   ```bash
   marginalia sync

   # Pick ONE matching the user's chosen mode:
   marginalia report --no-llm          # heuristic mode (no LLM calls)
   # OR:
   marginalia report --limit 20        # OpenRouter or local llama.cpp mode
   ```

   `report` syncs from Zotero first unless you pass `--no-sync` (use `marginalia report --no-sync --no-llm` for a fully offline rerun after syncing). `--limit N` caps new LLM analyses per run; the rest fall back to heuristics and are picked up on later runs. If `sync` fails with an auth error, the key is wrong or lacks library read access; ask the user to check it.

4. **Serve the trainer and verify it.** Start the server in the background from the same folder:

   ```bash
   marginalia serve --host 127.0.0.1 --port 8781
   ```

   - Check that `GET http://127.0.0.1:8781/` returns HTML containing `Marginalia`.
   - Check that `GET http://127.0.0.1:8781/api/insights` returns valid JSON.
   - Read `data/reports/reading-loops.md` (or `/api/insights`) and summarize the top reading gaps and open loops in a few lines.
   - Give the user the URL `http://127.0.0.1:8781/`, how to stop the server (Ctrl-C, or kill the background process you started), and how to refresh later: rerun `marginalia report` with the **same mode flags** (for example `marginalia report --no-llm` if they chose heuristic mode) from the same folder, then restart `marginalia serve`.

## Rules

- `data/` and `.env` hold the user's library metadata, cached PDFs, reports, review history, and keys. Never commit, upload, or paste them.
- Zotero access is strictly read-only. Never ask for a key with write access.
- `marginalia serve` has **no authentication** and does not read `.env`. Keep it on `127.0.0.1`. Pass `MARGINALIA_ALLOWED_HOSTS` in the process environment only when the user puts it behind a trusted private proxy (for example Tailscale Serve); never expose it to the public internet.
- Tell the user before the first LLM run: **OpenRouter mode sends paper titles, highlights, margin comments, and PDF excerpts to OpenRouter.** Use `--no-llm` or local `llama.cpp` to keep everything on the machine.
