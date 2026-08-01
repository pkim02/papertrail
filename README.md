# PaperTrail — the trust layer for AI-generated marketing
*When words become infinite, value is what survives the evidence.* OpenAI agents and LINER evidence turn AI-written copy into a transparent publish, revise, or hold decision—so useful AI can move faster with trust.
Put `OPENAI_API_KEY`, `LINER_API_KEY`, `OPENAI_MODEL_PLANNER`, and `OPENAI_MODEL_WORKER` in `.env.local`.
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn server.app:app --env-file .env.local --host 0.0.0.0 --port 8000
```
Open `http://127.0.0.1:8000/?demo=1`; use `/stream.html?run=<id>` on the second screen.
Smoke: `.venv/bin/python scripts/smoke.py` · Eval: `.venv/bin/python scripts/eval_run.py` (case 9 is always excluded).
If venue Wi-Fi flakes, put both screens on one phone hotspot before starting a run.
