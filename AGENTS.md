# AGENTS.md — PaperTrail (AGENT:24, LINER track)

You are building a hackathon demo due 08:00 KST. Optimize for a working live demo, not production.

## Hard rules
- Do NOT write unit tests except where BUILD-SPEC.md explicitly lists one. No CI, no Docker, no auth, no DB, no linting config.
- Do NOT create files not listed in BUILD-SPEC.md's tree without being asked.
- Do NOT modify `server/schemas.py`, `server/liner.py`, or `server/prompts/*` except where marked `# CODING-AGENT:`. These encode verified external API shapes and judged prompt text.
- Never invent OpenAI model names. Read them from env (`OPENAI_MODEL_PLANNER`, `OPENAI_MODEL_WORKER`); `scripts/smoke.py` lists what this key can access.
- All LINER calls go through `server/liner.py` (it enforces timeouts, retries, budget, tracing). Never call `platform.liner.com` directly elsewhere.
- Every stage must emit trace events via the provided `Tracer` — the raw tool_call/tool_result stream is a judged competition requirement, not logging.
- Failure paths are features: a run must ALWAYS end with a rendered card (possibly partial/`unverifiable`), never an exception page or blank pane.
- Commit small and often with clear messages (eligibility requires a post-14:00 commit trail).

## Style
- Python 3.11, type hints, async throughout. Small functions. No clever abstractions — three similar lines beat one framework.
- Frontend: ONE `web/index.html` and ONE `web/stream.html`, vanilla JS + CSS, no build step, no frameworks, no CDN dependencies except none.
- Korean-first UI labels with English subtitles where cheap.

## Definition of done (overall)
`uvicorn server.app:app` → open `index.html` → paste a claim → watch plan/stream/ledger fill live → verdict card renders ≤90s → evidence chip click shows quote+URL+tier → `/stream` shows the same events raw. Works on a claim never used during development.
