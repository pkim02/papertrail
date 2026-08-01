#!/usr/bin/env python3
"""Run PaperTrail's fixed evaluation battery through its HTTP application."""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
ENV_PATH = ROOT / ".env.local"
INPUTS_PATH = ROOT / "eval" / "inputs.jsonl"
SECRET_NAMES = ("OPENAI_API_KEY", "LINER_API_KEY")
MODEL_NAMES = ("OPENAI_MODEL_PLANNER", "OPENAI_MODEL_WORKER")


@dataclass
class EvalCase:
    case_id: int
    text: str
    label: str


@dataclass
class CaseResult:
    case_id: int
    text: str
    elapsed_s: float
    verdict: str
    subclaims: int
    liner_calls: int
    degradations: list[str]
    run_id: str
    trace_path: str
    report_path: str
    passed: bool
    failure: str = ""


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run PaperTrail eval inputs 1-8 sequentially through FastAPI.",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Mock every LINER endpoint; OpenAI remains live and still needs a key.",
    )
    parser.add_argument(
        "--case",
        dest="case_ids",
        action="append",
        type=int,
        choices=range(1, 9),
        metavar="1-8",
        help="Run one allowed case (repeatable); default is all cases 1-8.",
    )
    return parser.parse_args()


def _load_local_env(path: Path) -> None:
    """Load simple dotenv assignments without ever echoing their values."""
    if not path.exists():
        return
    key_pattern = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or not key_pattern.fullmatch(key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        os.environ.setdefault(key, value)


def _redact(value: object) -> str:
    text = str(value)
    for name in SECRET_NAMES:
        secret = os.environ.get(name, "")
        if len(secret) >= 4:
            text = text.replace(secret, "[REDACTED]")
    return text


def _configure_environment(mock: bool) -> list[str]:
    if mock:
        os.environ["LINER_MOCK"] = "1"
        os.environ.setdefault("LINER_API_KEY", "mock-not-used")
        required = ("OPENAI_API_KEY", *MODEL_NAMES)
    else:
        os.environ["LINER_MOCK"] = "0"
        required = (*SECRET_NAMES, *MODEL_NAMES)
    return [name for name in required if not os.environ.get(name, "").strip()]


def _missing_dependencies() -> list[str]:
    modules = {
        "fastapi": "fastapi",
        "httpx": "httpx",
        "pydantic": "pydantic",
        "uvicorn": "uvicorn",
        "agents": "openai-agents",
    }
    return [package for module, package in modules.items() if importlib.util.find_spec(module) is None]


def _load_cases(selected: list[int] | None) -> list[EvalCase]:
    cases: list[EvalCase] = []
    with INPUTS_PATH.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                case_id = int(row["id"])
                text = str(row["input"])
                label = str(row.get("type", ""))
            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                raise ValueError(f"invalid eval input on line {line_number}: {type(exc).__name__}") from exc
            if case_id == 9:
                continue  # HOLDOUT: loading the file must never make this executable.
            if 1 <= case_id <= 8:
                cases.append(EvalCase(case_id=case_id, text=text, label=label))

    ids = [case.case_id for case in cases]
    if ids != list(range(1, 9)):
        raise ValueError(f"eval inputs must contain cases 1-8 exactly once; found {ids}")
    if selected:
        wanted = set(selected)
        cases = [case for case in cases if case.case_id in wanted]
    return cases


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _start_server(port: int) -> asyncio.subprocess.Process:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "uvicorn",
        "server.app:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--log-level",
        "critical",
        "--no-access-log",
        cwd=str(ROOT),
        env=os.environ.copy(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return process


async def _wait_for_server(process: asyncio.subprocess.Process, base_url: str, httpx: Any) -> None:
    deadline = time.monotonic() + 12
    async with httpx.AsyncClient(base_url=base_url, timeout=1.0) as client:
        while time.monotonic() < deadline:
            if process.returncode is not None:
                raise RuntimeError(f"uvicorn exited during startup with status {process.returncode}")
            try:
                response = await client.get("/health")
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.15)
    raise RuntimeError("uvicorn health check did not pass within 12s")


async def _stop_server(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    process.terminate()
    try:
        await asyncio.wait_for(process.wait(), timeout=5)
    except TimeoutError:
        process.kill()
        await process.wait()


async def _collect_events(client: Any, run_id: str, httpx: Any) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    async with client.stream("GET", f"/events/{run_id}") as response:
        response.raise_for_status()
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            raw = line[5:].lstrip()
            try:
                event = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise RuntimeError("events endpoint emitted invalid JSON") from exc
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                raise RuntimeError("events endpoint emitted an invalid event envelope")
            events.append(event)
            if event["type"] == "done":
                break
    if not events or events[-1]["type"] != "done":
        raise RuntimeError("events stream ended without done")
    return events


def _read_trace(run_id: str) -> tuple[list[dict[str, Any]], Path]:
    trace_path = ROOT / "runs" / run_id / "trace.jsonl"
    if not trace_path.is_file():
        raise RuntimeError("trace.jsonl was not written")
    events: list[dict[str, Any]] = []
    for line_number, line in enumerate(trace_path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"trace.jsonl line {line_number} is invalid JSON") from exc
        if not isinstance(event, dict):
            raise RuntimeError(f"trace.jsonl line {line_number} is not an object")
        events.append(event)
    return events, trace_path


def _compact(value: object, limit: int = 120) -> str:
    text = " ".join(_redact(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _degradations(events: list[dict[str, Any]]) -> list[str]:
    found: list[str] = []
    for event in events:
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        if event.get("type") == "tool_result" and payload.get("error"):
            found.append(f"{payload.get('name', 'tool')}:{_compact(payload['error'])}")
        elif event.get("type") == "error":
            found.append(f"pipeline:{_compact(payload.get('kind', payload.get('message', 'error')))}")
        elif event.get("type") == "done" and payload.get("status") != "complete":
            found.append(f"status:{_compact(payload.get('status', 'unknown'))}")
    return list(dict.fromkeys(found))


def _last_event(events: list[dict[str, Any]], event_type: str) -> dict[str, Any] | None:
    for event in reversed(events):
        if event.get("type") == event_type:
            return event
    return None


async def _run_case_inner(case: EvalCase, base_url: str, httpx: Any) -> CaseResult:
    started = time.monotonic()
    timeout = httpx.Timeout(None, connect=5.0, write=10.0, pool=5.0)
    async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
        response = await client.post("/run", json={"text": case.text})
        response.raise_for_status()
        body = response.json()
        run_id = str(body.get("run_id", ""))
        if not re.fullmatch(r"r_[0-9a-f]{8}", run_id):
            raise RuntimeError("POST /run returned an invalid run_id")

        sse_events = await _collect_events(client, run_id, httpx)
        report_response = await client.get(f"/report/{run_id}")
        if report_response.status_code != 200:
            raise RuntimeError(f"GET /report returned HTTP {report_response.status_code}")
        report_html = report_response.text

    trace_events, trace_path = _read_trace(run_id)
    if trace_events != sse_events:
        raise RuntimeError("SSE events and persisted trace differ")
    if trace_events[0].get("type") != "run_started":
        raise RuntimeError("trace does not start with run_started")

    verdict_event = _last_event(trace_events, "verdict")
    if verdict_event is None:
        raise RuntimeError("trace has no verdict event")
    verdict_payload = verdict_event.get("payload")
    if not isinstance(verdict_payload, dict):
        raise RuntimeError("verdict payload is not an object")
    report = verdict_payload.get("report")
    emitted_html = verdict_payload.get("html")
    if not isinstance(report, dict) or not isinstance(emitted_html, str):
        raise RuntimeError("verdict payload is missing report or html")
    if report.get("run_id") != run_id:
        raise RuntimeError("verdict report run_id differs from POST /run")
    if emitted_html not in report_html:
        raise RuntimeError("GET /report does not contain the emitted verdict fragment")
    if "data-papertrail-report" not in report_html:
        raise RuntimeError("rendered card marker is missing")

    report_path = trace_path.parent / "report.html"
    if not report_path.is_file():
        raise RuntimeError("durable report.html was not written")
    if report_path.read_text(encoding="utf-8") != emitted_html:
        raise RuntimeError("durable report fragment differs from verdict HTML")

    overall = report.get("overall")
    stats = report.get("stats")
    sub_claims = report.get("sub_claims")
    if not isinstance(overall, dict) or not isinstance(stats, dict) or not isinstance(sub_claims, list):
        raise RuntimeError("verdict report has an invalid shape")
    verdict = str(overall.get("verdict", "unknown"))
    liner_calls = int(stats.get("liner_calls", 0))
    degradations = _degradations(trace_events)

    error_events = [event for event in trace_events if event.get("type") == "error"]
    unhandled = [
        event
        for event in error_events
        if not isinstance(event.get("payload"), dict)
        or event["payload"].get("recoverable") is not True
    ]
    done_event = trace_events[-1]
    done_payload = done_event.get("payload")
    done_status = done_payload.get("status") if isinstance(done_payload, dict) else None
    failure = ""
    if unhandled:
        failure = "trace contains an unhandled error event"
    elif error_events:
        failure = "pipeline emitted an error and returned a partial card"
    elif done_status != "complete":
        failure = f"run ended with status {done_status!r}"

    return CaseResult(
        case_id=case.case_id,
        text=case.text,
        elapsed_s=round(time.monotonic() - started, 1),
        verdict=verdict,
        subclaims=len(sub_claims),
        liner_calls=liner_calls,
        degradations=degradations,
        run_id=run_id,
        trace_path=str(trace_path.relative_to(ROOT)),
        report_path=str(report_path.relative_to(ROOT)),
        passed=not failure,
        failure=failure,
    )


async def _run_case(case: EvalCase, base_url: str, httpx: Any) -> CaseResult:
    deadline_s = 15 if case.case_id == 8 else 90
    started = time.monotonic()
    try:
        async with asyncio.timeout(deadline_s):
            return await _run_case_inner(case, base_url, httpx)
    except TimeoutError:
        failure = f"deadline exceeded ({deadline_s}s)"
    except Exception as exc:
        failure = _compact(f"{type(exc).__name__}: {exc}")
    return CaseResult(
        case_id=case.case_id,
        text=case.text,
        elapsed_s=round(time.monotonic() - started, 1),
        verdict="unknown",
        subclaims=0,
        liner_calls=0,
        degradations=[],
        run_id="",
        trace_path="",
        report_path="",
        passed=False,
        failure=failure,
    )


def _print_result(result: CaseResult, index: int, total: int) -> None:
    status = "PASS" if result.passed else "FAIL"
    degradation_text = "; ".join(result.degradations) if result.degradations else "none"
    print(
        f"[{index}/{total}] #{result.case_id} {status} "
        f"elapsed={result.elapsed_s:.1f}s verdict={result.verdict} "
        f"subclaims={result.subclaims} liner_calls={result.liner_calls} "
        f"degradations={degradation_text}",
        flush=True,
    )
    if result.failure:
        print(f"  failure={_compact(result.failure)}", flush=True)


def _markdown_cell(value: object) -> str:
    return _redact(value).replace("|", "\\|").replace("\n", " ")


def _write_results(results: list[CaseResult], mock: bool) -> Path:
    stamp = datetime.now().astimezone()
    path = ROOT / "eval" / f"results-{stamp.strftime('%Y%m%d-%H%M%S')}.md"
    overall = "PASS" if results and all(result.passed for result in results) else "FAIL"
    lines = [
        "# PaperTrail evaluation",
        "",
        f"- Generated: {stamp.isoformat(timespec='seconds')}",
        f"- Mode: {'LINER mock / OpenAI live' if mock else 'real APIs'}",
        f"- Overall: {overall}",
        "",
        "| ID | Input | Elapsed | Verdict | Subclaims | LINER calls | Degradations | Result | Artifacts |",
        "|---:|---|---:|---|---:|---:|---|---|---|",
    ]
    for result in results:
        degradation_text = "; ".join(result.degradations) if result.degradations else "none"
        outcome = "PASS" if result.passed else f"FAIL: {result.failure}"
        artifacts = ""
        if result.trace_path or result.report_path:
            artifacts = f"{result.trace_path}; {result.report_path}".strip("; ")
        lines.append(
            "| "
            + " | ".join(
                [
                    str(result.case_id),
                    _markdown_cell(result.text),
                    f"{result.elapsed_s:.1f}s",
                    _markdown_cell(result.verdict),
                    str(result.subclaims),
                    str(result.liner_calls),
                    _markdown_cell(degradation_text),
                    _markdown_cell(outcome),
                    _markdown_cell(artifacts),
                ]
            )
            + " |"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


async def _evaluate(cases: list[EvalCase], mock: bool, httpx: Any) -> tuple[list[CaseResult], Path]:
    results: list[CaseResult] = []
    for index, case in enumerate(cases, 1):
        port = _free_local_port()
        base_url = f"http://127.0.0.1:{port}"
        process = await _start_server(port)
        try:
            await _wait_for_server(process, base_url, httpx)
            result = await _run_case(case, base_url, httpx)
        except Exception as exc:
            result = CaseResult(
                case_id=case.case_id,
                text=case.text,
                elapsed_s=0,
                verdict="unknown",
                subclaims=0,
                liner_calls=0,
                degradations=[],
                run_id="",
                trace_path="",
                report_path="",
                passed=False,
                failure=_compact(f"server failure: {type(exc).__name__}: {exc}"),
            )
        finally:
            await _stop_server(process)
        results.append(result)
        _print_result(result, index, len(cases))
    return results, _write_results(results, mock)


def main() -> int:
    args = _parse_args()
    _load_local_env(ENV_PATH)
    missing_env = _configure_environment(args.mock)
    if missing_env:
        print("FAIL missing required environment variables: " + ", ".join(missing_env), file=sys.stderr)
        return 2
    missing_packages = _missing_dependencies()
    if missing_packages:
        print("FAIL missing packages: " + ", ".join(missing_packages), file=sys.stderr)
        print("Install requirements.txt before running the evaluation.", file=sys.stderr)
        return 2
    try:
        cases = _load_cases(args.case_ids)
    except (OSError, ValueError) as exc:
        print(f"FAIL {_redact(exc)}", file=sys.stderr)
        return 2

    import httpx

    mode = "LINER MOCK / OpenAI live" if args.mock else "REAL APIs"
    print(f"PaperTrail eval: {mode}; cases={','.join(str(case.case_id) for case in cases)}", flush=True)
    try:
        results, output_path = asyncio.run(_evaluate(cases, args.mock, httpx))
    except KeyboardInterrupt:
        print("Interrupted; no further cases were started.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"FAIL evaluation harness: {_compact(f'{type(exc).__name__}: {exc}')}", file=sys.stderr)
        return 1

    print(f"Results: {output_path.relative_to(ROOT)}", flush=True)
    expected_count = len(cases)
    if len(results) != expected_count or any(not result.passed for result in results):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
