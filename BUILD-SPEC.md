# BUILD-SPEC — PaperTrail
For the coding agent. Read AGENTS.md first. Provided files are DONE — do not rewrite them.
Provided: `server/schemas.py` · `server/liner.py` · `server/agents_pipeline.py` (reference; verify SDK idioms) · `server/prompts/*` · `eval/inputs.jsonl`
You build: `server/app.py` · `server/render.py` · `web/index.html` · `web/stream.html` · `scripts/smoke.py` · `scripts/eval_run.py` · `requirements.txt` · `README.md` (run instructions, 10 lines max)

## Env
```
OPENAI_API_KEY=…           LINER_API_KEY=…
OPENAI_MODEL_PLANNER=…     OPENAI_MODEL_WORKER=…    # pick from scripts/smoke.py model listing
LINER_MOCK=0               LINER_BUDGET=12
```
`pip install fastapi uvicorn httpx pydantic openai openai-agents`

## M0 — scripts/smoke.py (BUILD FIRST, run with real keys)
Prints PASS/FAIL for: (1) OpenAI: list available models (suggest planner=strongest reasoning model, worker=cheapest fast model), one 1-token completion; (2) LINER: one real call each to search/web, search/scholar, quick-answer, agents/search mode=scholar, visualization — print elapsed_ms and first result title each. Total spend ~6 LINER calls. If scholar or visualization fails, print which degradation path activates (see liner.py). ACCEPT: all five LINER endpoints confirmed live + model names chosen and exported.

## M1 — server/app.py (vertical slice)
FastAPI:
- `POST /run {text}` → `{run_id}`; spawns `run_pipeline` as task; Tracer = async queue per run_id + append JSONL to `runs/<run_id>/trace.jsonl`.
- `GET /events/{run_id}` → SSE relay of the queue (`event: data`, JSON per schemas.py SSE protocol; heartbeat every 10s).
- `GET /report/{run_id}` → standalone rendered card HTML.
- After S5 completes, fire-and-forget `liner.visualization(compose_viz_query(report))` → on success emit `viz_ready {html}` (bonus panel; never blocks).
- Static mount for `web/`.
ACCEPT: `curl POST /run` with eval input #2 (LINER_MOCK=1) → events stream in order run_started → agent_step → plan → tool_call/tool_result… → ledger_item… → verdict → done; trace.jsonl written; then same with LINER_MOCK=0 completes ≤90s.

## M2 — web/stream.html + web/index.html
- `stream.html?run={id}`: RAW pane — competition requirement. Monospace, black bg, autoscroll, one JSON object per line EXACTLY as received (pretty-print indent 2, no field renaming/filtering). tool_call lines prefixed `▶`, tool_result `◀` with elapsed_ms. Nothing else.
- `index.html`: input box + run button; pane 1 plan view (sub-claim cards with kind badge + route + why + stop condition; gap/replan events flash amber); pane 2 embedded stream (iframe to stream.html + "두 번째 화면에서 열기" link — finals second screen); pane 3 verdict card (inject `verdict.html` payload; skeleton shimmer while running; viz_ready adds "Evidence chart" tab with iframe srcdoc).
ACCEPT: full run watchable live with zero refreshes; stream window standalone works; a thrown mid-run error still ends with an honest partial card (kill wifi once to prove it).

## M3 — server/render.py (deterministic, no LLM)
`render_report(report, ledger) -> str` complete HTML fragment:
- Header: input text · overall verdict pill (supported #16a34a / contradicted #dc2626 / mixed #d97706 / unverifiable #6b7280 / not_a_claim #6b7280) · confidence % · headline · stats line ("74s · LINER 6회 · 근거 9건 · 라운드 2").
- Per sub-claim: text, verdict pill, split meter bar (supports/mixed/contradicts widths from meter), summary, caveat chips, evidence chips.
- Evidence chip = favicon-less badge `[T1] hostname` colored by tier (T1 #0f766e, T2 #0e7490, T3 #7c3aed, T4 #b45309, T5 #64748b); click → expands quote (blockquote), finding, tier_basis, link out. strongest_for/against pinned first with ★.
- Safe-phrasing box: copy button, label "그대로 인용 가능한 문장".
- Pure function of its inputs; if report partial (missing sub-claim verdicts) render present ones + gray "검증 미완료 n건" row. Inline CSS in the fragment; no external assets.
ACCEPT: same JSON → byte-identical HTML twice; renders sanely for eval #2 (contradicted), #3 (compound), #8 (not_a_claim).

## M4 — scripts/eval_run.py + hardening
Run eval/inputs.jsonl 1–8 sequentially against real APIs; per input print: elapsed_s, verdict, sub-claim count, liner_calls, any degradations; write `eval/results-<ts>.md` table. ACCEPT: 8/8 finish with a rendered card ≤90s each (nonsense #8 ≤15s); zero unhandled exceptions in trace.
Hardening checklist: budget exhaustion mid-run → honest card; scholar 5xx → web fallback fires (visible in stream); OpenAI structured-output failure → one repair retry then partial render.

## M5 — demo helpers (only after M4 green)
- `?demo=1` on index.html: 20% larger fonts, input box autofocused (projector).
- `runs/` keeps last N traces; `GET /report/{id}` stable for video retakes.
- README: exact two-command startup + hotspot note.

## Order & discipline
M0 → M1 → M2 → M3 → M4 → M5. Commit per milestone minimum ("M1: vertical slice streaming"). If blocked >20 min on the Agents SDK structured-output idiom, fall back to plain `openai` client with `response_format={"type":"json_schema","json_schema":{…,"strict":true}}` for grader/synthesizer BUT keep decomposer on Agents SDK (the requirement is ≥1 meaningful use; planner+replanner on the SDK satisfies it) — note the fallback in README.
