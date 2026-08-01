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
    expectation: SemanticExpectation


@dataclass(frozen=True)
class SemanticExpectation:
    source_text: str
    input_types: frozenset[str]
    verdicts: frozenset[str]
    subclaims: int
    checkable_subclaims: int
    required_route_families: tuple[str, ...] = ()
    require_reframe: bool = False
    require_none_route: bool = False
    required_date_range: tuple[str, str] | None = None
    checkable_verdicts: frozenset[str] | None = None
    noncheckable_verdicts: frozenset[str] | None = None
    replan_if_thin: bool = False
    forbid_replan: bool = False
    required_cited_tiers: frozenset[str] | None = None
    evidence_signal_groups: tuple[tuple[str, ...], ...] = ()


ROUTE_FAMILIES = {
    "scholar": frozenset({"liner.search_scholar", "liner.search_agent_scholar"}),
    "web": frozenset({"liner.search_web"}),
    "retrieval": frozenset(
        {
            "liner.quick_answer",
            "liner.search_web",
            "liner.search_scholar",
            "liner.search_agent_scholar",
        }
    ),
}


SEMANTIC_EXPECTATIONS = {
    1: SemanticExpectation(
        source_text="question→reframe; scholar route; likely mixed verdict",
        input_types=frozenset({"question"}),
        verdicts=frozenset({"mixed"}),
        subclaims=1,
        checkable_subclaims=1,
        required_route_families=("scholar",),
        require_reframe=True,
    ),
    2: SemanticExpectation(
        source_text="contradicted; T1/T3 replication literature",
        input_types=frozenset({"claim"}),
        verdicts=frozenset({"contradicted"}),
        subclaims=1,
        checkable_subclaims=1,
        required_route_families=("scholar",),
        required_cited_tiers=frozenset({"T1", "T3"}),
        evidence_signal_groups=(
            ("lk-99", "lead apatite", "pb9cu", "pb$_{"),
            ("replicat", "reproduc", "independent", "synthesi", "single crystal"),
            (
                "absence of superconduct",
                "no evidence for room-temperature",
                "not with superconduct",
                "rule out",
                "insulat",
            ),
        ),
    ),
    3: SemanticExpectation(
        source_text="2 sub-claims, different verdicts possible",
        input_types=frozenset({"compound_claim"}),
        verdicts=frozenset({"supported", "contradicted", "mixed", "unverifiable"}),
        subclaims=2,
        checkable_subclaims=2,
        required_route_families=("scholar",),
    ),
    4: SemanticExpectation(
        source_text="contradicted/mixed; misquoted Mehrabian",
        input_types=frozenset({"claim"}),
        verdicts=frozenset({"contradicted", "mixed"}),
        subclaims=1,
        checkable_subclaims=1,
        required_route_families=("scholar", "web"),
        evidence_signal_groups=(
            ("mehrabian", "7% rule", "7 percent rule"),
            (
                "7 percent",
                "7%",
                "38 percent",
                "38%",
                "55 percent",
                "55%",
                "urban legend",
                "misappli",
            ),
            (
                "communication of feeling",
                "communication of attitude",
                "inconsistent message",
                "ambiguous communication",
                "research condition",
                "not all communication",
                "does not apply to all communication",
            ),
        ),
    ),
    5: SemanticExpectation(
        source_text="web route + past_month; likely unverifiable/contradicted",
        input_types=frozenset({"claim"}),
        verdicts=frozenset({"unverifiable", "contradicted"}),
        subclaims=1,
        checkable_subclaims=1,
        required_route_families=("web",),
        required_date_range=("liner.search_web", "past_month"),
    ),
    6: SemanticExpectation(
        source_text="opinion part not_a_claim; factual core supported",
        input_types=frozenset({"compound_claim"}),
        verdicts=frozenset({"supported"}),
        subclaims=2,
        checkable_subclaims=1,
        required_route_families=("retrieval",),
        require_none_route=True,
        checkable_verdicts=frozenset({"supported"}),
        noncheckable_verdicts=frozenset({"not_a_claim"}),
    ),
    7: SemanticExpectation(
        source_text="unverifiable/contradicted; thin direct evidence → replan visible",
        input_types=frozenset({"claim"}),
        verdicts=frozenset({"unverifiable", "contradicted"}),
        subclaims=1,
        checkable_subclaims=1,
        required_route_families=("scholar",),
        replan_if_thin=True,
    ),
    8: SemanticExpectation(
        source_text="not_checkable card, no crash",
        input_types=frozenset({"not_checkable"}),
        verdicts=frozenset({"not_a_claim"}),
        subclaims=0,
        checkable_subclaims=0,
        forbid_replan=True,
    ),
}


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
    operational_passed: bool
    semantic_passed: bool
    operational_failure: str = ""
    semantic_failures: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return self.operational_passed and self.semantic_passed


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
                source_expectation = str(row["expect"])
            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                raise ValueError(f"invalid eval input on line {line_number}: {type(exc).__name__}") from exc
            if case_id == 9:
                continue  # HOLDOUT: loading the file must never make this executable.
            if 1 <= case_id <= 8:
                expectation = SEMANTIC_EXPECTATIONS.get(case_id)
                if expectation is None or source_expectation != expectation.source_text:
                    raise ValueError(f"semantic expectation for case {case_id} is missing or stale")
                cases.append(
                    EvalCase(
                        case_id=case_id,
                        text=text,
                        label=label,
                        expectation=expectation,
                    )
                )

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


def _tool_trace_failures(events: list[dict[str, Any]]) -> tuple[str, ...]:
    failures: list[str] = []
    pending: dict[str, tuple[int, str]] = {}
    completed: set[str] = set()
    for index, event in enumerate(events, 1):
        event_type = event.get("type")
        if event_type not in {"tool_call", "tool_result"}:
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict):
            failures.append(f"{event_type} at event {index} has invalid payload")
            continue
        call_id = str(payload.get("id", "")).strip()
        name = str(payload.get("name", "")).strip()
        if not call_id or not name:
            failures.append(f"{event_type} at event {index} lacks id or name")
            continue
        if event_type == "tool_call":
            if call_id in pending or call_id in completed:
                failures.append(f"duplicate tool_call id {call_id!r} at event {index}")
                continue
            pending[call_id] = (index, name)
            continue

        call = pending.pop(call_id, None)
        if call is None:
            reason = "duplicate" if call_id in completed else "unmatched"
            failures.append(f"{reason} tool_result id {call_id!r} at event {index}")
            continue
        call_index, call_name = call
        if name != call_name:
            failures.append(
                f"tool_result id {call_id!r} name {name!r} differs from "
                f"tool_call name {call_name!r} at event {call_index}"
            )
        completed.add(call_id)

    for call_id, (index, name) in pending.items():
        failures.append(
            f"tool_call id {call_id!r} ({name}) at event {index} lacks tool_result"
        )
    return tuple(failures)


def _semantic_failures(
    case: EvalCase,
    events: list[dict[str, Any]],
    report: dict[str, Any],
) -> tuple[str, ...]:
    expectation = case.expectation
    failures: list[str] = []

    def route_rows(item: dict[str, Any]) -> list[dict[str, Any]]:
        routes = item.get("routes")
        if not isinstance(routes, list):
            return []
        return [route for route in routes if isinstance(route, dict)]

    plan_event = _last_event(events, "plan")
    plan = plan_event.get("payload") if plan_event else None
    if not isinstance(plan, dict):
        return ("plan event missing or invalid",)

    input_type = str(plan.get("input_type", "unknown"))
    if input_type not in expectation.input_types:
        failures.append(
            f"input_type {input_type!r} not in {sorted(expectation.input_types)}"
        )
    if expectation.require_reframe and not str(plan.get("reframed_note") or "").strip():
        failures.append("question was not visibly reframed")

    planned = plan.get("sub_claims")
    if not isinstance(planned, list) or any(not isinstance(item, dict) for item in planned):
        return tuple([*failures, "plan sub_claims missing or invalid"])
    if len(planned) != expectation.subclaims:
        failures.append(f"planned {len(planned)} subclaims; expected {expectation.subclaims}")

    planned_ids = [str(item.get("id", "")) for item in planned]
    if any(not claim_id for claim_id in planned_ids) or len(planned_ids) != len(set(planned_ids)):
        failures.append("plan contains blank or duplicate subclaim IDs")
    checkable = [item for item in planned if item.get("checkable") is True]
    noncheckable = [item for item in planned if item.get("checkable") is False]
    if len(checkable) != expectation.checkable_subclaims:
        failures.append(
            f"planned {len(checkable)} checkable subclaims; "
            f"expected {expectation.checkable_subclaims}"
        )
    if len(checkable) + len(noncheckable) != len(planned):
        failures.append("one or more planned subclaims lacks a boolean checkable flag")

    for item in checkable:
        route_tools = {str(route.get("tool")) for route in route_rows(item)}
        for family_name in expectation.required_route_families:
            if not route_tools.intersection(ROUTE_FAMILIES[family_name]):
                failures.append(
                    f"subclaim {item.get('id', '?')} lacks required {family_name} route"
                )

    if expectation.require_none_route:
        for item in noncheckable:
            route_tools = {str(route.get("tool")) for route in route_rows(item)}
            if "none" not in route_tools:
                failures.append(f"subclaim {item.get('id', '?')} lacks required none route")

    if expectation.required_date_range is not None:
        required_tool, required_range = expectation.required_date_range
        matching_routes = [
            route
            for item in checkable
            for route in route_rows(item)
            if route.get("tool") == required_tool
        ]
        if not any(route.get("date_range") == required_range for route in matching_routes):
            failures.append(f"{required_tool} route lacks date_range={required_range}")

    overall = report.get("overall")
    overall_verdict = str(overall.get("verdict", "unknown")) if isinstance(overall, dict) else "unknown"
    if overall_verdict not in expectation.verdicts:
        failures.append(
            f"overall verdict {overall_verdict!r} not in {sorted(expectation.verdicts)}"
        )

    reported = report.get("sub_claims")
    if not isinstance(reported, list) or any(not isinstance(item, dict) for item in reported):
        failures.append("report sub_claims missing or invalid")
        reported = []
    reported_ids = [str(item.get("id", "")) for item in reported]
    if len(reported_ids) != len(set(reported_ids)) or set(reported_ids) != set(planned_ids):
        failures.append("report does not cover every planned subclaim exactly once")
    reported_by_id = {str(item.get("id", "")): item for item in reported}

    cited_ids: set[str] = set()
    for item in reported:
        evidence_ids = item.get("evidence_ids")
        if isinstance(evidence_ids, list):
            cited_ids.update(str(evidence_id) for evidence_id in evidence_ids)
        for field_name in ("strongest_for", "strongest_against"):
            evidence_id = item.get(field_name)
            if evidence_id is not None:
                cited_ids.add(str(evidence_id))
    evidence_by_id: dict[str, dict[str, Any]] = {}
    for event in events:
        payload = event.get("payload")
        if event.get("type") != "ledger_item" or not isinstance(payload, dict):
            continue
        evidence_id = str(payload.get("id", ""))
        if evidence_id and evidence_id not in evidence_by_id:
            evidence_by_id[evidence_id] = payload
    cited_evidence = [
        evidence_by_id[evidence_id]
        for evidence_id in cited_ids
        if evidence_id in evidence_by_id
    ]

    if expectation.required_cited_tiers is not None:
        cited_tiers = {
            str(item.get("source", {}).get("tier", ""))
            for item in cited_evidence
            if isinstance(item.get("source"), dict)
        }
        if not cited_tiers.intersection(expectation.required_cited_tiers):
            failures.append(
                "cited evidence lacks required tier "
                + "/".join(sorted(expectation.required_cited_tiers))
            )

    evidence_text_parts: list[str] = []
    for item in cited_evidence:
        source = item.get("source")
        if not isinstance(source, dict):
            source = {}
        evidence_text_parts.extend(
            str(value)
            for value in (
                source.get("title", ""),
                source.get("journal", ""),
                source.get("tier_basis", ""),
                item.get("finding", ""),
                item.get("quote", ""),
            )
            if value
        )
    evidence_corpus = " ".join(evidence_text_parts).casefold()
    for signal_group in expectation.evidence_signal_groups:
        if not any(signal.casefold() in evidence_corpus for signal in signal_group):
            failures.append(
                "cited evidence lacks required signal: " + "/".join(signal_group)
            )

    for item in planned:
        allowed = (
            expectation.checkable_verdicts
            if item.get("checkable") is True
            else expectation.noncheckable_verdicts
        )
        if allowed is None:
            continue
        actual = str(reported_by_id.get(str(item.get("id", "")), {}).get("verdict", "missing"))
        if actual not in allowed:
            failures.append(
                f"subclaim {item.get('id', '?')} verdict {actual!r} not in {sorted(allowed)}"
            )

    gap_ids = {
        str(event["payload"].get("sub_claim_id", ""))
        for event in events
        if event.get("type") == "gap" and isinstance(event.get("payload"), dict)
    }
    replanned_ids: set[str] = set()
    for event in events:
        payload = event.get("payload")
        if event.get("type") != "replan" or not isinstance(payload, dict):
            continue
        claim_ids = payload.get("sub_claims")
        if not isinstance(claim_ids, list):
            failures.append("replan event has invalid sub_claims")
            continue
        replanned_ids.update(str(claim_id) for claim_id in claim_ids)
    if gap_ids - replanned_ids:
        failures.append(f"gap lacks visible replan for {sorted(gap_ids - replanned_ids)}")
    if replanned_ids - gap_ids:
        failures.append(f"replan lacks a matching gap for {sorted(replanned_ids - gap_ids)}")
    if expectation.forbid_replan and replanned_ids:
        failures.append("unexpected replan for a not-checkable input")

    if expectation.replan_if_thin:
        first_gap_index = next(
            (index for index, event in enumerate(events) if event.get("type") == "gap"),
            len(events),
        )
        usable_round_one: dict[str, int] = {str(item.get("id", "")): 0 for item in checkable}
        for event in events[:first_gap_index]:
            payload = event.get("payload")
            if event.get("type") != "ledger_item" or not isinstance(payload, dict):
                continue
            claim_id = str(payload.get("sub_claim_id", ""))
            if claim_id in usable_round_one and payload.get("stance") != "irrelevant":
                usable_round_one[claim_id] += 1
        thin_ids = {claim_id for claim_id, count in usable_round_one.items() if count < 2}
        if thin_ids != gap_ids:
            failures.append(
                f"thin round-1 evidence expected gaps for {sorted(thin_ids)}; saw {sorted(gap_ids)}"
            )
        if thin_ids - replanned_ids:
            failures.append(
                f"thin round-1 evidence lacks visible replan for {sorted(thin_ids - replanned_ids)}"
            )

    if expectation.subclaims == 0 and any(event.get("type") == "tool_call" for event in events):
        failures.append("not-checkable input unexpectedly called a retrieval tool")
    return tuple(dict.fromkeys(failures))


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
    operational_failures: list[str] = list(_tool_trace_failures(trace_events))
    if unhandled:
        operational_failures.append("trace contains an unhandled error event")
    elif error_events:
        operational_failures.append("pipeline emitted an error and returned a partial card")
    elif done_status != "complete":
        operational_failures.append(f"run ended with status {done_status!r}")
    operational_failure = "; ".join(dict.fromkeys(operational_failures))
    semantic_failures = _semantic_failures(case, trace_events, report)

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
        operational_passed=not operational_failure,
        semantic_passed=not semantic_failures,
        operational_failure=operational_failure,
        semantic_failures=semantic_failures,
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
        operational_passed=False,
        semantic_passed=False,
        operational_failure=failure,
        semantic_failures=("not evaluated because no valid report and trace were collected",),
    )


def _print_result(result: CaseResult, index: int, total: int) -> None:
    status = "PASS" if result.passed else "FAIL"
    operational_status = "PASS" if result.operational_passed else "FAIL"
    semantic_status = "PASS" if result.semantic_passed else "FAIL"
    degradation_text = "; ".join(result.degradations) if result.degradations else "none"
    print(
        f"[{index}/{total}] #{result.case_id} {status} "
        f"operational={operational_status} semantic={semantic_status} "
        f"elapsed={result.elapsed_s:.1f}s verdict={result.verdict} "
        f"subclaims={result.subclaims} liner_calls={result.liner_calls} "
        f"degradations={degradation_text}",
        flush=True,
    )
    if result.operational_failure:
        print(f"  operational_failure={_compact(result.operational_failure)}", flush=True)
    for failure in result.semantic_failures:
        print(f"  semantic_failure={_compact(failure)}", flush=True)


def _markdown_cell(value: object) -> str:
    return _redact(value).replace("|", "\\|").replace("\n", " ")


def _write_results(results: list[CaseResult], mock: bool) -> Path:
    stamp = datetime.now().astimezone()
    path = ROOT / "eval" / f"results-{stamp.strftime('%Y%m%d-%H%M%S')}.md"
    overall = "PASS" if results and all(result.passed for result in results) else "FAIL"
    operational_passes = sum(result.operational_passed for result in results)
    semantic_passes = sum(result.semantic_passed for result in results)
    lines = [
        "# PaperTrail evaluation",
        "",
        f"- Generated: {stamp.isoformat(timespec='seconds')}",
        f"- Mode: {'LINER mock / OpenAI live' if mock else 'real APIs'}",
        f"- Overall: {overall}",
        f"- Operational: {operational_passes}/{len(results)} PASS",
        f"- Semantic: {semantic_passes}/{len(results)} PASS",
        "",
        "| ID | Input | Elapsed | Verdict | Subclaims | LINER calls | Degradations | Operational | Semantic | Artifacts |",
        "|---:|---|---:|---|---:|---:|---|---|---|---|",
    ]
    for result in results:
        degradation_text = "; ".join(result.degradations) if result.degradations else "none"
        operational = (
            "PASS"
            if result.operational_passed
            else f"FAIL: {result.operational_failure}"
        )
        semantic = (
            "PASS"
            if result.semantic_passed
            else "FAIL: " + "; ".join(result.semantic_failures)
        )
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
                    _markdown_cell(operational),
                    _markdown_cell(semantic),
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
                operational_passed=False,
                semantic_passed=False,
                operational_failure=_compact(f"server failure: {type(exc).__name__}: {exc}"),
                semantic_failures=(
                    "not evaluated because no valid report and trace were collected",
                ),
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
