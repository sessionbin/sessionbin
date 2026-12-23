# AGENTS.md

## What is sessionbin

A transcript pastebin for agentic coding sessions. Upload a session file, get a slugged
share URL, anyone with the URL can view the rendered transcript. Anonymous upload,
delete-by-token. **It is a pastebin, not an observability platform** — resist features
that imply accounts, dashboards, or analytics.

Server-rendered HTML, no frontend SPA. HTMX is acceptable for small dynamic bits.

The CLI lives in `cli/` in this repo and has its own AGENTS.md. It uploads raw bytes and
never parses session files; the HTTP API is the only contract between them.

**The backend and the CLI are two separate uv projects, both distributed as `sessionbin`.**
They cannot share a virtualenv. `tox` handles this (backend envs build the root package,
CLI envs install `./cli`); the dev container installs the CLI with `uv tool install`.
Never point one `UV_PROJECT_ENVIRONMENT` at both — syncing from `cli/` will evict the
backend package from the environment.

## Prerequisite: gitleaks

`gitleaks` must be on `PATH`. `conf/settings/base.py` raises at import time if it is
missing, which takes down the entire pytest suite *and* mypy (django-stubs imports the
settings module to build its plugin) with errors that do not obviously point at gitleaks.

## Architecture

Data flow: raw bytes → redact → adapter → `Session` → render → store fragment and `Session.raw`.
The stored fragment is embedded in the page shell at serve time.

### Invariants

- **`schema/`, `adapters/`, and `security/` must never import Django.** They are pure
  Python and must stay importable without `DJANGO_SETTINGS_MODULE` set. Nothing enforces
  this.
- **Adapters emit the internal schema, never harness-native shapes.** The renderer must
  never branch on harness. If an adapter cannot represent something, add a schema field.
- **The stored raw file holds only the records behind the page.** An adapter adds a record to
  `Session.raw` when it makes a turn from it, or cuts it down to the fields it reads. Anything
  else, such as CLAUDE.md or a system prompt, is dropped at upload and cannot be recovered, so
  supporting a new record type never reaches pastes that already exist.
- **The renderer produces fragments, not pages.** Storage and DB writes belong to the
  service layer.
- **Slugs are the user-facing identity.** Two uploads of the same bytes produce two
  pastes with two slugs. The recorded sha256 is for analytics/dedup and is never exposed.
- **Static assets are hashed in production, and only there.** `prod.py` sets WhiteNoise's
  `CompressedManifestStaticFilesStorage`, and the `collectstatic` in `deploy/Containerfile`
  writes the hashed names and the manifest at image build, so WhiteNoise serves them
  immutable for a year instead of its 60-second default. Development stays unhashed: the
  hashing mixin returns the plain path whenever `DEBUG` is on, so nothing needs collecting
  to run the dev container. A `{% static %}` naming a file that was never collected is a
  500 in production, not a 404.
- **Rendered fragments are stored, so template changes do not reach existing pastes.**
  After editing `transcript.html`, run `manage.py render` to re-render every stored paste.
  Bumping `RENDERER_VERSION` makes that mandatory on deploy; nothing re-renders on its own.
  Fragments reference no static assets at all — only the page shell links them — so asset
  hashing never strands a stored fragment on a file that no longer exists.
- **The deployed image carries no domain.** `deploy/Containerfile` and `settings/prod.py` take
  the hostname from `DJANGO_ALLOWED_HOSTS` at runtime, and `CSRF_TRUSTED_ORIGINS` derives from
  it. Anyone can run their own instance, so never hardcode `sessionbin.dev` outside the CLI's
  overridable `DEFAULT_SERVER_URL`.

## Commands

```bash
uv sync                                                  # backend dependencies
uv run python src/sessionbin/manage.py render [<slug>]   # re-render stored pastes

tox run                    # everything below, in one go
tox run -e py314           # backend tests          tox run -e cli            # CLI tests
tox run -e typecheck       # backend mypy           tox run -e cli-typecheck  # CLI mypy
tox run -e lint            # ruff, both packages    tox run -e check-format   # format check
```

`lint-fix` and `format` are the autofixing variants.

Backend envs install exactly what `uv.lock` pins, because the production image does. A new
version is only tested once it is in the lock.

A dev container with the backend, the CLI, gitleaks, and every supported harness is in
`dev/` — see the README. Use it when you need a real session file to test against.
**If you add support for a new harness, install it in `dev/Containerfile` too.**

## Verification

Run `tox run` after every code change and fix what fails. Do not skip envs.

For anything touching templates, CSS, upload/delete flows, or API endpoints, also run the
`/e2e-test-runbook` skill against a running dev server.

## Conventions

- Python 3.14+, uv for everything. No `requirements.txt`.
- Fix lint errors at the source. No `# noqa`, no excluding files — migrations get linted
  and formatted like everything else.
- **No underscore-prefixed "private" function names.** This is an application, not a
  published library, so there is no external API surface for the convention to protect.
- **Type annotations should describe what the code actually accepts.** If you reach for
  `typing.cast()` to bridge two things you control, the annotation is wrong — widen or
  correct it. A `cast` on genuinely untyped external data (a settings dict, parsed JSON)
  is fine.
- Tests live under `tests/`. No `tests.py` in app directories. Schema and adapter tests
  are pure Python and run without a database.
- Fixtures are real session files (redacted as needed) under `tests/fixtures/<harness>/`.
  Reproduce an adapter bug with a fixture and a failing test before fixing it.
- **Never test against session files from the local system** (`~/.claude/projects/`,
  `~/.codex/sessions/`, `~/.pi/agent/sessions/`, an OpenCode database, or anything else
  outside the repo). They are the user's own transcripts and may hold private content.
  Only ever use the files under `tests/fixtures/`. If no fixture has the shape you need,
  stop and ask the user either for permission to generate one in the dev container or to
  supply one themselves.

## Rendering notes

Text and thinking blocks render markdown via `mistune` with `pygments` highlighting.
Tool-use input is highlighted as JSON, unless the adapter set `tool_input_text` (a script
or patch), which renders as plain `<pre>`. **Tool results stay plain `<pre>`** — their
output is arbitrary text, not always JSON.

Pygments emits class-based output, so light (default) and dark (monokai) CSS both live in
`transcript.css`, the dark half keyed to the existing `[data-theme="dark"]` selector.
`base.html` stamps that attribute on `<html>` before first paint, from `localStorage` or
`prefers-color-scheme`; no stylesheet queries the media feature itself.

## Session format notes

Reverse-engineered from real files; the fixtures are the ground truth, and the adapters
are the reference for field names. What follows is the reasoning behind the choices that
are not obvious from the code.

Rules shared by every adapter:

- Each adapter keeps a list of known bookkeeping line or entry types and warns on a new
  one. Harnesses add types regularly, so when uploads start warning, extend the list
  rather than the parser.
- The working directory (`cwd`, `gitBranch`, `info.directory`) is never parsed: it
  identifies the uploader's machine and nothing renders it.
- A tool result is attached directly behind its call in the assistant turn that made it,
  so a call and its output read together even when a harness batches parallel calls into
  one message and streams every result afterwards.

### Claude Code (JSONL)

- One file per session under `~/.claude/projects/<encoded-cwd>/`.
- User lines with `isMeta: true` are harness-injected (the local-command caveat, skill
  bodies, image records, context-usage output) and are skipped.
- Each assistant line carries one content block, so one line is one turn.

### Codex (JSONL "rollout")

- One file per session under `~/.codex/sessions/YYYY/MM/DD/`. The `session_meta` first
  line is what auto-detection keys off.
- `event_msg` lines duplicate `response_item` content in UI shape and `compacted` replays
  history already in the file, so only `response_item` lines become turns.
- **Codex injects instructions under the user role** (`# AGENTS.md instructions`,
  `<environment_context>`, and similar), which is why the adapter drops user messages by
  prefix. `<user_shell_command>` (a `!cmd` in the TUI) is kept.
- The `exec` tool's free-text script is why `Block.tool_input_text` exists: rendering it
  as JSON would show an escaped string.
- Reasoning summaries are empty on API-key auth, so thinking blocks are usually blank.
  Nothing marks a tool result as an error.
- Sub-agent rollouts (`thread_source` other than `user`) live in the same tree and parse
  fine, but the CLI does not list them because they are pieces of another session.

### Pi (JSONL, append-only tree)

- One file per session under `~/.pi/agent/sessions/<encoded-cwd>/`. The `type: session`
  first line is what auto-detection keys off.
- Entries form a tree via `parentId` (`/tree`, `--fork`), but the adapter renders the
  file in order rather than following the leaf path, so an abandoned branch still shows
  up where it happened.
- Extension-injected content (`custom_message` entries and `custom` messages) is kept
  only when its `display` flag is set, matching what the user saw in the TUI.
- A `bashExecution` message (a `!cmd` in the TUI) is rendered as user text the way Pi
  presents it to the model. Compaction and branch summaries are dropped.
- Local models through Pi can emit the same tool call id twice in one message; the
  result attachment pairs the copies up in order.

### OpenCode (single JSON doc, from `opencode session export`)

- Sessions live in a SQLite database, not as files; the CLI shells out to export one.
- Version 2 has its own document shape, read by `parse_v2_messages`, and its own command and
  database table. Version 1 exports still parse. OpenCode's
  `packages/schema/src/session-message.ts` lists every version 2 message type.
- Version 2 has no `parentID`: consecutive assistant messages from one model are one turn.
- **In version 1, several assistant messages share one `parentID` and are merged into a single
  turn.**
  The turn ends at the last merged message's completion time, which is why
  `Turn.ended_at` exists.
