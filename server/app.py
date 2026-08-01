"""FastAPI surface for PaperTrail runs, replayable SSE, and rendered reports."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Protocol

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .liner import LinerBudget, LinerClient
from .render import render_report
from .schemas import (
    EvidenceItem,
    EvidenceLedger,
    Meter,
    OverallVerdict,
    PlanOutput,
    RunStats,
    Stance,
    SubClaimVerdict,
    Verdict,
    VerdictReport,
)


ROOT = Path(__file__).resolve().parents[1]
RUNS_DIR = ROOT / "runs"
WEB_DIR = ROOT / "web"
RUN_ID_RE = re.compile(r"r_[A-Za-z0-9_-]{1,64}\Z")


class RunRequest(BaseModel):
    text: str = Field(max_length=10_000)


@dataclass
class RunState:
    run_id: str
    input_text: str
    events: list[tuple[int, dict[str, Any]]] = field(default_factory=list)
    subscribers: set[asyncio.Queue[tuple[int, dict[str, Any]]]] = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    plan_payload: dict[str, Any] | None = None
    report_payload: dict[str, Any] | None = None
    report_html: str | None = None
    current_stage: str = "startup"
    terminal: bool = False
    completed_at: float | None = None
    persistence_error: str | None = None
    attempt_generation: int = 0
    pipeline_done: bool = False
    viz_done: bool = False
    task: asyncio.Task[None] | None = None
    bonus_task: asyncio.Task[None] | None = None


RUNS: dict[str, RunState] = {}
_PRUNE_LOCK = asyncio.Lock()
_PRUNE_TASK: asyncio.Task[None] | None = None
_PRUNE_REQUESTED = False


class TraceSink(Protocol):
    async def __call__(self, event_type: str, payload: dict[str, Any]) -> None: ...


def _jsonable(value: Any) -> Any:
    """Normalize Pydantic/enums before writing an event to disk or SSE."""
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _logical_liner_calls(state: RunState) -> int:
    return sum(
        event["type"] == "tool_call"
        and str(event.get("payload", {}).get("name", "")).startswith("liner.")
        for _, event in state.events
    )


def _append_jsonl(path: Path, event: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")))
        handle.write("\n")


def _write_report(path: Path, html: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(html, encoding="utf-8")


def _standalone_document(fragment: str) -> str:
    return (
        "<!doctype html><html lang=\"ko\"><head><meta charset=\"utf-8\">"
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>PaperTrail report</title>"
        "<style>body{margin:0;padding:24px;background:#f5f1e8}</style>"
        f"</head><body>{fragment}"
        "<script>document.addEventListener('click',async function(e){"
        "const b=e.target.closest('[data-copy-safe]');if(!b)return;"
        "const t=b.closest('.pt-safe')?.querySelector('.pt-safe-text')?.innerText||'';"
        "if(!t)return;try{await navigator.clipboard.writeText(t);b.textContent='복사됨'}"
        "catch(_){b.textContent='복사 실패'}})</script>"
        "</body></html>"
    )


def _run_retention() -> int:
    try:
        return max(1, int(os.environ.get("RUN_RETENTION", "20")))
    except ValueError:
        return 20


def _run_dir_mtime(path: Path) -> float:
    mtimes: list[float] = []
    for candidate in (path, path / "trace.jsonl", path / "report.html"):
        try:
            mtimes.append(candidate.stat().st_mtime)
        except OSError:
            continue
    return max(mtimes, default=0.0)


def _snapshot_run_dirs() -> tuple[Path, ...]:
    """Capture candidates before yielding so newly active runs cannot be pruned."""
    try:
        if not RUNS_DIR.exists():
            return ()
        return tuple(
            path
            for path in RUNS_DIR.iterdir()
            if path.is_dir()
            and not path.is_symlink()
            and RUN_ID_RE.fullmatch(path.name)
        )
    except OSError:
        return ()


def _prune_run_dirs(
    protected: set[str],
    finished_at: dict[str, float] | None = None,
    snapshot: tuple[Path, ...] | None = None,
) -> None:
    try:
        root = RUNS_DIR.resolve()
    except OSError:
        return
    candidates = [
        path
        for path in (snapshot if snapshot is not None else _snapshot_run_dirs())
        if path.name not in protected
        and path.is_dir()
        and not path.is_symlink()
    ]
    known_finished_at = finished_at or {}
    candidates.sort(
        key=lambda path: (
            known_finished_at[path.name]
            if path.name in known_finished_at
            else _run_dir_mtime(path),
            path.name,
        ),
        reverse=True,
    )
    for stale in candidates[_run_retention() :]:
        try:
            resolved = stale.resolve()
            if resolved.parent == root:
                shutil.rmtree(resolved)
        except OSError:
            continue


async def _prune_finished_runs() -> None:
    async with _PRUNE_LOCK:
        directory_snapshot = _snapshot_run_dirs()
        protected: set[str] = set()
        finished: list[tuple[str, RunState]] = []
        finished_at: dict[str, float] = {}
        for run_id, state in RUNS.items():
            active = (
                not state.terminal
                or bool(state.subscribers)
                or bool(state.task and not state.task.done())
                or bool(state.bonus_task and not state.bonus_task.done())
            )
            if active:
                protected.add(run_id)
            else:
                finished.append((run_id, state))
                finished_at[run_id] = (
                    state.completed_at
                    if state.completed_at is not None
                    else _run_dir_mtime(RUNS_DIR / run_id)
                )

        finished.sort(
            key=lambda item: (finished_at[item[0]], item[0]), reverse=True
        )
        for run_id, state in finished[_run_retention() :]:
            if RUNS.get(run_id) is state:
                RUNS.pop(run_id)

        await asyncio.to_thread(
            _prune_run_dirs, protected, finished_at, directory_snapshot
        )


async def _drain_prune_requests() -> None:
    global _PRUNE_REQUESTED
    while True:
        _PRUNE_REQUESTED = False
        try:
            await _prune_finished_runs()
        except Exception:
            # Retention is best-effort and must never damage a completed run.
            pass
        if not _PRUNE_REQUESTED:
            return


def _prune_task_done(task: asyncio.Task[None]) -> None:
    global _PRUNE_TASK
    try:
        task.exception()
    except asyncio.CancelledError:
        pass
    if _PRUNE_TASK is task:
        _PRUNE_TASK = None


def _schedule_prune() -> None:
    global _PRUNE_REQUESTED, _PRUNE_TASK
    _PRUNE_REQUESTED = True
    if _PRUNE_TASK is not None and not _PRUNE_TASK.done():
        return
    try:
        _PRUNE_TASK = asyncio.get_running_loop().create_task(_drain_prune_requests())
    except RuntimeError:
        return
    _PRUNE_TASK.add_done_callback(_prune_task_done)


class Tracer:
    """Persist each event once, then fan it out to every live subscriber."""

    def __init__(self, state: RunState):
        self.state = state
        self.trace_path = RUNS_DIR / state.run_id / "trace.jsonl"

    async def __call__(self, event_type: str, payload: dict[str, Any]) -> None:
        async with self.state.lock:
            if self.state.terminal:
                return
            safe_payload = _jsonable(payload)
            if event_type == "plan" and isinstance(safe_payload, dict):
                self.state.plan_payload = safe_payload
                self.state.current_stage = "S2"
            elif event_type == "agent_step" and isinstance(safe_payload, dict):
                self.state.current_stage = str(safe_payload.get("stage", self.state.current_stage))
            elif event_type == "tool_call":
                self.state.current_stage = "S2"
            elif event_type in {"tool_result", "ledger_item"}:
                self.state.current_stage = "S3"
            elif event_type in {"gap", "replan"}:
                self.state.current_stage = "S4"
            if event_type == "verdict" and isinstance(safe_payload, dict):
                report = safe_payload.get("report")
                if isinstance(report, dict):
                    report["run_id"] = self.state.run_id
                    stats = report.get("stats")
                    if isinstance(stats, dict):
                        stats["liner_calls"] = _logical_liner_calls(self.state)
                    try:
                        report_model = VerdictReport.model_validate(report)
                        safe_payload["html"] = render_report(
                            report_model,
                            _ledger_from_state(self.state),
                        )
                    except Exception:
                        pass
                    self.state.report_payload = report
                html = safe_payload.get("html")
                if isinstance(html, str):
                    self.state.report_html = html
                    try:
                        _write_report(RUNS_DIR / self.state.run_id / "report.html", html)
                    except OSError as exc:
                        self.state.persistence_error = type(exc).__name__

            sequence = len(self.state.events) + 1
            event = {"type": event_type, "payload": safe_payload}
            self.state.events.append((sequence, event))
            try:
                _append_jsonl(self.trace_path, event)
            except OSError as exc:
                self.state.persistence_error = type(exc).__name__
            for queue in tuple(self.state.subscribers):
                queue.put_nowait((sequence, event))
            if event_type == "done":
                self.state.terminal = True
                self.state.completed_at = time.time()


class AttemptTracer:
    """Discard late events from a superseded structured-output attempt."""

    def __init__(self, tracer: Tracer, generation: int):
        self.tracer = tracer
        self.generation = generation

    async def __call__(self, event_type: str, payload: dict[str, Any]) -> None:
        if self.tracer.state.attempt_generation == self.generation:
            await self.tracer(event_type, payload)


def _sse(sequence: int, event: dict[str, Any]) -> str:
    data = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
    return f"id: {sequence}\nevent: data\ndata: {data}\n\n"


async def _subscribe(state: RunState, after_sequence: int = 0) -> AsyncIterator[str]:
    queue: asyncio.Queue[tuple[int, dict[str, Any]]] = asyncio.Queue()
    async with state.lock:
        replay = [item for item in state.events if item[0] > after_sequence]
        already_terminal = state.terminal
        state.subscribers.add(queue)
    try:
        if already_terminal and not replay:
            return
        for sequence, event in replay:
            yield _sse(sequence, event)
            if event["type"] == "done":
                return
        while True:
            try:
                sequence, event = await asyncio.wait_for(queue.get(), timeout=10)
            except TimeoutError:
                yield ": heartbeat\n\n"
            else:
                yield _sse(sequence, event)
                if event["type"] == "done":
                    return
    finally:
        async with state.lock:
            state.subscribers.discard(queue)
        _schedule_prune()


def _ledger_from_state(state: RunState) -> EvidenceLedger:
    input_lang = "ko" if any("가" <= ch <= "힣" for ch in state.input_text) else "en"
    sub_claims = []
    if state.plan_payload:
        try:
            plan = PlanOutput.model_validate(state.plan_payload)
            input_lang = plan.input_lang
            sub_claims = plan.sub_claims
        except Exception:
            pass
    evidence: list[EvidenceItem] = []
    for _, event in state.events:
        if event["type"] != "ledger_item":
            continue
        try:
            evidence.append(EvidenceItem.model_validate(event["payload"]))
        except Exception:
            continue
    return EvidenceLedger(
        run_id=state.run_id,
        input_text=state.input_text,
        input_lang=input_lang,
        sub_claims=sub_claims,
        evidence=evidence,
    )


def _fallback_report(state: RunState, started: float) -> tuple[VerdictReport, EvidenceLedger]:
    ledger = _ledger_from_state(state)
    input_type: str | None = None
    if state.plan_payload:
        try:
            input_type = PlanOutput.model_validate(state.plan_payload).input_type
        except Exception:
            pass
    sub_verdicts: list[SubClaimVerdict] = []
    for sub_claim in ledger.sub_claims:
        items = ledger.for_sub_claim(sub_claim.id)
        meter = Meter(
            supports=sum(item.stance == Stance.supports for item in items),
            contradicts=sum(item.stance == Stance.contradicts for item in items),
            mixed=sum(item.stance == Stance.mixed for item in items),
        )
        summary = (
            "자동 판정이 완료되지 않았습니다. 아래 수집 근거를 직접 확인하세요."
            if ledger.input_lang == "ko"
            else "Automated synthesis did not finish; inspect the collected evidence below."
        )
        sub_verdicts.append(
            SubClaimVerdict(
                id=sub_claim.id,
                text_display=sub_claim.text_display,
                verdict=Verdict.unverifiable if sub_claim.checkable else Verdict.not_a_claim,
                confidence=0,
                meter=meter,
                summary=summary,
                evidence_ids=[item.id for item in items],
                caveats=["partial run"],
            )
        )

    not_a_claim = input_type in {"not_checkable", "opinion"} or (
        bool(ledger.sub_claims) and all(not item.checkable for item in ledger.sub_claims)
    )
    verdict = Verdict.not_a_claim if not_a_claim else Verdict.unverifiable
    korean = ledger.input_lang == "ko"
    headline = "검증을 완료하지 못했습니다 — 수집 근거를 확인하세요" if korean else "Verification incomplete — inspect the collected evidence"
    safe_phrasing = "현재 수집된 근거만으로는 이 주장을 단정할 수 없습니다." if korean else "The evidence collected in this run is insufficient to verify the claim."
    liner_calls = _logical_liner_calls(state)
    stats = RunStats(
        sources_seen=len(ledger.evidence),
        sources_used=len([item for item in ledger.evidence if item.stance != Stance.irrelevant]),
        liner_calls=liner_calls,
        elapsed_s=round(time.time() - started, 1),
        rounds=2 if any(event["type"] == "replan" for _, event in state.events) else 1,
    )
    report = VerdictReport(
        run_id=state.run_id,
        input_text=state.input_text,
        output_lang=ledger.input_lang,
        overall=OverallVerdict(verdict=verdict, confidence=0, headline=headline),
        sub_claims=sub_verdicts,
        safe_phrasing=safe_phrasing,
        stats=stats,
    )
    return report, ledger


def compose_viz_query(report: VerdictReport) -> str:
    rows = [
        {
            "claim": item.text_display,
            "verdict": item.verdict.value,
            "supports": item.meter.supports,
            "mixed": item.meter.mixed,
            "contradicts": item.meter.contradicts,
        }
        for item in report.sub_claims
    ]
    return (
        "Create a compact evidence-balance chart. Preserve the supplied verdict labels; "
        "do not add facts. Data: "
        + json.dumps(rows, ensure_ascii=False)
    )


async def _finish_with_visualization(
    report: VerdictReport,
    tracer: Tracer,
    run_started_monotonic: float,
) -> None:
    """Run the optional slow panel after the deterministic report is available."""
    try:
        calls_used = _logical_liner_calls(tracer.state)
        max_calls = int(os.environ.get("LINER_BUDGET", "12"))
        remaining_s = 88 - (time.monotonic() - run_started_monotonic)
        if report.sub_claims and calls_used < max_calls and remaining_s > 0:
            liner = LinerClient(trace=tracer, budget=LinerBudget(max_calls=1))
            async with asyncio.timeout(remaining_s):
                html = await liner.visualization(compose_viz_query(report))
            if html:
                await tracer("viz_ready", {"html": html})
    except Exception:
        # The deterministic report is already complete; the bonus panel may
        # disappear, but it must never turn the run into an exception task.
        pass
    finally:
        tracer.state.viz_done = True
        await tracer("done", {"run_id": tracer.state.run_id, "status": "complete"})
        _schedule_prune()


async def _invoke_pipeline(input_text: str, tracer: TraceSink) -> VerdictReport:
    """Import agents lazily so `/health` works before model env is configured."""
    from .agents_pipeline import run_pipeline

    return await run_pipeline(input_text, tracer)


async def _run_with_structured_repair(state: RunState, tracer: Tracer) -> VerdictReport:
    """Run once; the pipeline retries only the exact failing structured agent call."""
    state.attempt_generation += 1
    guarded = AttemptTracer(tracer, state.attempt_generation)
    return await _invoke_pipeline(state.input_text, guarded)


def _consume_task_result(task: asyncio.Task[Any]) -> None:
    try:
        task.exception()
    except asyncio.CancelledError:
        pass
    _schedule_prune()


async def _execute_run(state: RunState) -> None:
    started = time.time()
    started_monotonic = time.monotonic()
    tracer = Tracer(state)
    try:
        await tracer("run_started", {"run_id": state.run_id, "text": state.input_text})
        async with asyncio.timeout(82):
            report = await _run_with_structured_repair(state, tracer)
        report.run_id = state.run_id
        report.stats.liner_calls = _logical_liner_calls(state)
        state.report_payload = report.model_dump(mode="json")

        if state.report_html is None:
            ledger = _ledger_from_state(state)
            state.report_html = render_report(report, ledger)
            await tracer(
                "verdict",
                {"report": state.report_payload, "html": state.report_html},
            )
        await tracer("stats", report.stats.model_dump(mode="json"))
        state.pipeline_done = True
        state.bonus_task = asyncio.create_task(
            _finish_with_visualization(report, tracer, started_monotonic)
        )
        state.bonus_task.add_done_callback(_consume_task_result)
    except Exception as exc:
        # Invalidate the guarded tracer before rendering the partial card so a
        # cancelled sibling cannot append late ledger events after fallback.
        state.attempt_generation += 1
        await tracer(
            "error",
            {
                "stage": state.current_stage,
                "kind": type(exc).__name__,
                "message": "Pipeline degraded to an honest partial report.",
                "recoverable": True,
            },
        )
        report, ledger = _fallback_report(state, started)
        state.report_payload = report.model_dump(mode="json")
        state.report_html = render_report(report, ledger)
        await tracer("verdict", {"report": state.report_payload, "html": state.report_html})
        await tracer("stats", report.stats.model_dump(mode="json"))
        await tracer("done", {"run_id": state.run_id, "status": "partial"})
        state.pipeline_done = True
        _schedule_prune()


app = FastAPI(title="PaperTrail", version="0.1.0")


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/run", status_code=202)
async def start_run(request: RunRequest) -> dict[str, str]:
    run_id = f"r_{uuid.uuid4().hex[:8]}"
    state = RunState(run_id=run_id, input_text=request.text.strip())
    if not state.input_text:
        raise HTTPException(status_code=422, detail="text must not be blank")
    RUNS[run_id] = state
    state.task = asyncio.create_task(_execute_run(state))
    state.task.add_done_callback(_consume_task_result)
    return {"run_id": run_id}


@app.get("/events/{run_id}")
async def events(run_id: str, request: Request) -> StreamingResponse:
    state = RUNS.get(run_id)
    if state is None:
        raise HTTPException(status_code=404, detail="run not found")
    try:
        after_sequence = max(0, int(request.headers.get("last-event-id", "0")))
    except ValueError:
        after_sequence = 0
    return StreamingResponse(
        _subscribe(state, after_sequence=after_sequence),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/report/{run_id}")
async def report(run_id: str) -> HTMLResponse:
    state = RUNS.get(run_id)
    if state is None:
        if not RUN_ID_RE.fullmatch(run_id):
            raise HTTPException(status_code=404, detail="run not found")
        try:
            saved_html = (RUNS_DIR / run_id / "report.html").read_text(encoding="utf-8")
        except (FileNotFoundError, OSError):
            raise HTTPException(status_code=404, detail="run not found") from None
        return HTMLResponse(_standalone_document(saved_html))
    if state.report_html is None:
        return HTMLResponse("<p>Report is still running.</p>", status_code=202)
    return HTMLResponse(_standalone_document(state.report_html))


app.mount("/", StaticFiles(directory=WEB_DIR, html=True, check_dir=False), name="web")
