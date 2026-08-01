#!/usr/bin/env python3
"""Live M0 connectivity check for PaperTrail's OpenAI and LINER APIs."""
from __future__ import annotations

import asyncio
import os
import re
import shlex
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = ROOT / ".env.local"


def load_local_env(path: Path = ENV_FILE) -> None:
    """Load simple KEY=VALUE entries without logging credential contents."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, value = line.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        os.environ.setdefault(key, value)


def result_line(ok: bool, label: str, detail: str = "") -> None:
    suffix = f" — {detail}" if detail else ""
    print(f"[{'PASS' if ok else 'FAIL'}] {label}{suffix}", flush=True)


def error_kind(exc: BaseException) -> str:
    """Describe a failure without echoing request headers or credential values."""
    status = getattr(exc, "status_code", None)
    return f"{type(exc).__name__} (HTTP {status})" if status else type(exc).__name__


def compact_title(value: Any) -> str:
    title = " ".join(str(value or "(none)").split())
    return title[:157] + "..." if len(title) > 160 else title


def text_model_ids(model_ids: list[str]) -> list[str]:
    blocked = (
        "audio", "embedding", "image", "moderation", "realtime", "search",
        "transcribe", "tts", "whisper", "instruct",
    )
    return [
        model_id
        for model_id in model_ids
        if (model_id.startswith("gpt-") or re.match(r"^o\d", model_id))
        and not any(marker in model_id.lower() for marker in blocked)
    ]


def model_version(model_id: str) -> tuple[int, int]:
    match = re.search(r"gpt-(\d+)(?:\.(\d+))?", model_id)
    if match:
        return int(match.group(1)), int(match.group(2) or 0)
    match = re.match(r"o(\d+)", model_id)
    return (4, int(match.group(1))) if match else (0, 0)


def planner_rank(model_id: str) -> tuple[int, int, int, str]:
    lower = model_id.lower()
    major, minor = model_version(lower)
    quality = 3 if "pro" in lower else 2 if "sol" in lower else 1
    small_penalty = 2 if "nano" in lower else 1 if "mini" in lower else 0
    snapshot_penalty = int(bool(re.search(r"20\d{2}-\d{2}-\d{2}", lower)))
    return (major * 100 + minor, quality - small_penalty, -snapshot_penalty, lower)


def worker_rank(model_id: str) -> tuple[int, int, int, str]:
    lower = model_id.lower()
    major, minor = model_version(lower)
    size = 3 if "nano" in lower else 2 if "mini" in lower else 1
    snapshot_penalty = int(bool(re.search(r"20\d{2}-\d{2}-\d{2}", lower)))
    return (size, major * 100 + minor, -snapshot_penalty, lower)


def select_models(model_ids: list[str]) -> tuple[str | None, str | None]:
    candidates = text_model_ids(model_ids)
    if not candidates:
        return None, None
    planner = max(candidates, key=planner_rank)
    worker = max(candidates, key=worker_rank)
    return planner, worker


async def list_all_models(client: Any) -> list[str]:
    page = await client.models.list()
    model_ids: list[str] = []
    while True:
        model_ids.extend(model.id for model in page.data)
        if not page.has_next_page():
            break
        page = await page.get_next_page()
    return sorted(set(model_ids))


async def check_openai() -> bool:
    try:
        from openai import AsyncOpenAI
    except Exception as exc:
        result_line(False, "OpenAI SDK import", error_kind(exc))
        return False

    client = AsyncOpenAI(api_key=os.environ["OPENAI_API_KEY"], timeout=30.0, max_retries=1)
    try:
        model_ids = await list_all_models(client)
        result_line(bool(model_ids), "OpenAI model listing", f"{len(model_ids)} available")
        for model_id in model_ids:
            print(f"  {model_id}")

        suggested_planner, suggested_worker = select_models(model_ids)
        if not suggested_planner or not suggested_worker:
            result_line(False, "OpenAI model selection", "no Responses-capable text candidate found")
            return False

        configured_planner = os.environ.get("OPENAI_MODEL_PLANNER")
        configured_worker = os.environ.get("OPENAI_MODEL_WORKER")
        planner = configured_planner or suggested_planner
        worker = configured_worker or suggested_worker
        configured_ok = True
        for env_name, configured, selected, suggestion in (
            ("OPENAI_MODEL_PLANNER", configured_planner, planner, suggested_planner),
            ("OPENAI_MODEL_WORKER", configured_worker, worker, suggested_worker),
        ):
            if configured and configured not in model_ids:
                result_line(False, env_name, "configured model is not in this project's model list")
                print(f"  suggested: export {env_name}={shlex.quote(suggestion)}")
                configured_ok = False
            elif configured:
                result_line(True, env_name, selected)
            else:
                role = "strongest reasoning candidate" if env_name.endswith("PLANNER") else "smallest fast candidate"
                print(f"[SUGGEST] {role}: export {env_name}={shlex.quote(selected)}")

        completion_model = worker if worker in model_ids else suggested_worker
        t0 = time.perf_counter()
        response = await client.responses.create(
            model=completion_model,
            input="Reply with one character.",
            # The current Responses API rejects values below 16 even when the
            # prompt asks for a one-character answer.
            max_output_tokens=16,
            store=False,
        )
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        response_ok = bool(getattr(response, "id", None))
        result_line(
            response_ok,
            "OpenAI minimal completion",
            f"model={completion_model} elapsed_ms={elapsed_ms} status={getattr(response, 'status', 'unknown')}",
        )
        return bool(model_ids) and response_ok and configured_ok
    except Exception as exc:
        result_line(False, "OpenAI live check", error_kind(exc))
        return False
    finally:
        await client.close()


def reference_title(result: Any) -> str:
    if isinstance(result, list) and result:
        return compact_title(result[0].get("title"))
    if isinstance(result, dict):
        references = result.get("references", [])
        if references:
            return compact_title(references[0].get("title") or references[0].get("sourceTitle"))
    return "(none)"


def visualization_title(html: Any) -> str:
    if not isinstance(html, str) or not html.strip():
        return "(none)"
    match = re.search(r"<title[^>]*>(.*?)</title>", html, flags=re.IGNORECASE | re.DOTALL)
    return compact_title(match.group(1) if match else "HTML visualization artifact")


async def check_liner() -> bool:
    os.environ["LINER_MOCK"] = "0"
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

    try:
        from server.liner import LinerBudget, LinerClient
    except Exception as exc:
        result_line(False, "LINER client import", error_kind(exc))
        return False

    trace_events: list[tuple[str, dict[str, Any]]] = []

    async def trace(event_type: str, payload: dict[str, Any]) -> None:
        trace_events.append((event_type, payload))

    client = LinerClient(trace=trace, budget=LinerBudget(max_calls=12))

    async def probe(
        label: str,
        trace_name: str,
        call: Callable[[], Awaitable[Any]],
        is_valid: Callable[[Any], bool],
        get_title: Callable[[Any], str],
    ) -> tuple[bool, Any]:
        event_start = len(trace_events)
        t0 = time.perf_counter()
        try:
            value = await call()
        except Exception as exc:
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            result_line(False, label, f"elapsed_ms={elapsed_ms} error={error_kind(exc)}")
            return False, None

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        endpoint_error = next(
            (
                payload.get("error")
                for event_type, payload in trace_events[event_start:]
                if event_type == "tool_result"
                and payload.get("name") == trace_name
                and payload.get("error")
            ),
            None,
        )
        ok = is_valid(value) and endpoint_error is None
        detail = f"elapsed_ms={elapsed_ms} first_result_title={get_title(value)!r}"
        if endpoint_error:
            detail += f" error={str(endpoint_error).split(':', 1)[0]}"
        result_line(ok, label, detail)
        return ok, value

    checks: list[bool] = []
    ok, _ = await probe(
        "LINER search/web",
        "liner.search_web",
        lambda: client.search_web("OpenAI Agents SDK official documentation", max_results=3),
        lambda value: isinstance(value, list) and bool(value),
        reference_title,
    )
    checks.append(ok)

    scholar_ok, _ = await probe(
        "LINER search/scholar",
        "liner.search_scholar",
        lambda: client.search_scholar("retrieval augmented generation factual accuracy", max_results=3),
        lambda value: isinstance(value, list) and bool(value),
        reference_title,
    )
    checks.append(scholar_ok)
    if not scholar_ok:
        print("[DEGRADE] search/scholar -> search/web fallback with an evidence-focused query")

    ok, _ = await probe(
        "LINER quick-answer",
        "liner.quick_answer",
        lambda: client.quick_answer("What is retrieval-augmented generation?"),
        lambda value: isinstance(value, dict) and bool(value.get("answer")) and bool(value.get("references")),
        reference_title,
    )
    checks.append(ok)

    ok, _ = await probe(
        "LINER agents/search mode=scholar",
        "liner.search_agent_scholar",
        lambda: client.search_agent(
            "Does retrieval-augmented generation improve factual accuracy?",
            mode="scholar",
        ),
        lambda value: isinstance(value, dict) and bool(value.get("answer")) and bool(value.get("references")),
        reference_title,
    )
    checks.append(ok)

    visualization_ok, _ = await probe(
        "LINER visualization",
        "liner.visualization",
        lambda: client.visualization(
            "Create a simple evidence chart with supported, mixed, and contradicted findings."
        ),
        lambda value: isinstance(value, str) and bool(value.strip()),
        visualization_title,
    )
    checks.append(visualization_ok)
    if not visualization_ok:
        print("[DEGRADE] visualization -> deterministic verdict card remains the primary surface")

    print(f"[INFO] LINER budget used: {client.budget.used}/{client.budget.max_calls}")
    return all(checks)


async def main() -> int:
    load_local_env()
    missing = [
        name
        for name in ("OPENAI_API_KEY", "LINER_API_KEY")
        if not os.environ.get(name, "").strip()
    ]
    if missing:
        result_line(False, "credentials", f"missing {', '.join(missing)}; no live API calls made")
        return 2

    print("PaperTrail M0 live smoke check (real APIs; credential values are never printed)")
    openai_ok = await check_openai()
    liner_ok = await check_liner()
    all_ok = openai_ok and liner_ok
    result_line(all_ok, "M0 acceptance", "all OpenAI and LINER checks passed" if all_ok else "see failures above")
    return 0 if all_ok else 1


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
