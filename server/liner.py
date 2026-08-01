"""LINER API client. Shapes verified against liner.com/developers/docs on 2026-08-01.
DO NOT EDIT except where marked CODING-AGENT.

Design: every call (a) emits tool_call/tool_result trace events (judged requirement),
(b) enforces timeout + 1 retry + per-run budget, (c) degrades instead of raising.
"""
from __future__ import annotations

import asyncio, json, os, time, uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable, Optional

import httpx

BASE = "https://platform.liner.com"
MOCK = os.environ.get("LINER_MOCK", "0") == "1"

TIMEOUTS = {           # seconds, end-to-end per attempt
    "search_web": 10, "search_scholar": 10,
    "quick_answer": 12, "search_agent": 25, "visualization": 35,
}
MAX_CALLS_PER_RUN = int(os.environ.get("LINER_BUDGET", "12"))

TraceFn = Callable[[str, dict], Awaitable[None]]  # (event_type, payload)


@dataclass
class LinerBudget:
    max_calls: int = MAX_CALLS_PER_RUN
    used: int = 0
    def take(self) -> bool:
        if self.used >= self.max_calls:
            return False
        self.used += 1
        return True


@dataclass
class LinerClient:
    trace: TraceFn
    budget: LinerBudget = field(default_factory=LinerBudget)
    api_key: str = field(default_factory=lambda: os.environ.get("LINER_API_KEY", ""))
    _result_tasks: dict[str, asyncio.Task[None]] = field(
        default_factory=dict, init=False, repr=False
    )

    # ---------------- internals ----------------

    @staticmethod
    async def _await_critical(task: asyncio.Task[None]) -> None:
        """Let a tiny trace write finish even if cancellation is requested again."""
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        task.result()

    async def _traced(self, name: str, args: dict) -> str:
        call_id = f"lc_{uuid.uuid4().hex[:8]}"
        t0 = time.time()
        call_task = asyncio.create_task(
            self.trace("tool_call", {"id": call_id, "name": name, "args": args})
        )
        try:
            await asyncio.shield(call_task)
        except asyncio.CancelledError as cancelled:
            # Finish the call event before its paired cancellation result so a
            # deadline can never leave a dangling tool_call in the trace.
            try:
                await self._await_critical(call_task)
                result_task = self._ensure_result_task(
                    call_id, name, t0, {}, "CancelledError: call cancelled"
                )
                await self._await_critical(result_task)
            finally:
                raise cancelled
        return call_id

    def _ensure_result_task(
        self,
        call_id: str,
        name: str,
        t0: float,
        result: Any,
        error: str | None = None,
    ) -> asyncio.Task[None]:
        preview = json.dumps(result, ensure_ascii=False, default=str)
        if len(preview) > 2000:
            preview = preview[:2000] + "…[truncated]"
        payload = {
            "id": call_id, "name": name, "elapsed_ms": int((time.time() - t0) * 1000),
            "error": error, "result": json.loads(preview) if error is None and len(preview) <= 2000 else preview,
        }
        # A cancellation may arrive while the result is being traced. Reusing
        # the same shielded task makes result emission idempotent on retry.
        result_task = self._result_tasks.get(call_id)
        if result_task is None:
            result_task = asyncio.create_task(self.trace("tool_result", payload))
            self._result_tasks[call_id] = result_task
        return result_task

    async def _result(
        self,
        call_id: str,
        name: str,
        t0: float,
        result: Any,
        error: str | None = None,
    ) -> None:
        result_task = self._ensure_result_task(call_id, name, t0, result, error)
        try:
            await asyncio.shield(result_task)
        except asyncio.CancelledError as cancelled:
            try:
                await self._await_critical(result_task)
            finally:
                raise cancelled

    async def _result_then_cancel(
        self, call_id: str, name: str, t0: float, cancelled: asyncio.CancelledError
    ) -> None:
        try:
            result_task = self._ensure_result_task(
                call_id, name, t0, {}, "CancelledError: call cancelled"
            )
            await self._await_critical(result_task)
        finally:
            raise cancelled

    async def _post_json(self, path: str, body: dict, timeout: float) -> dict:
        async with httpx.AsyncClient(timeout=timeout) as cx:
            r = await cx.post(f"{BASE}{path}", json=body,
                              headers={"x-api-key": self.api_key, "Content-Type": "application/json"})
            if r.status_code == 429:
                ra = min(float(r.headers.get("Retry-After", "2")), 5.0)
                await asyncio.sleep(ra)
                r = await cx.post(f"{BASE}{path}", json=body,
                                  headers={"x-api-key": self.api_key, "Content-Type": "application/json"})
            r.raise_for_status()
            return r.json()

    async def _post_sse(self, path: str, body: dict, timeout: float) -> AsyncIterator[dict]:
        """Yield parsed `data: {...}` JSON events until [DONE]."""
        async with httpx.AsyncClient(timeout=timeout) as cx:
            async with cx.stream("POST", f"{BASE}{path}", json=body,
                                 headers={"x-api-key": self.api_key, "Content-Type": "application/json"}) as r:
                r.raise_for_status()
                async for line in r.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        return
                    try:
                        yield json.loads(data)
                    except json.JSONDecodeError:
                        continue

    # ---------------- Tools API ----------------

    async def search_web(self, query: str, *, lang: str = "en",
                         date_range: str | None = None, max_results: int = 8) -> list[dict]:
        """POST /api/v1/tools/search/web -> [{title,url,hostname,description,date,favicon_url}]"""
        name = "liner.search_web"
        args = {"query": query, "lang": lang, "max_results": max_results,
                **({"date_range": date_range} if date_range else {})}
        call_id = await self._traced(name, args); t0 = time.time()
        try:
            if MOCK:
                res = _mock_search(query, scholar=False)
                await self._result(call_id, name, t0, res); return res
            if not self.budget.take():
                await self._result(call_id, name, t0, [], "budget_exhausted"); return []
            data = await self._post_json("/api/v1/tools/search/web", args, TIMEOUTS["search_web"])
            res = data.get("results", [])
            await self._result(call_id, name, t0, res); return res
        except asyncio.CancelledError as cancelled:
            await self._result_then_cancel(call_id, name, t0, cancelled)
        except Exception as e:  # degrade, never raise into the pipeline
            await self._result(call_id, name, t0, [], f"{type(e).__name__}: {e}"); return []

    async def search_scholar(self, query: str, *, max_results: int = 8) -> list[dict]:
        """POST /api/v1/tools/search/scholar -> web fields + citation_count, authors, journal"""
        name = "liner.search_scholar"
        args = {"query": query, "max_results": max_results}
        call_id = await self._traced(name, args); t0 = time.time()
        try:
            if MOCK:
                res = _mock_search(query, scholar=True)
                await self._result(call_id, name, t0, res); return res
            if not self.budget.take():
                await self._result(call_id, name, t0, [], "budget_exhausted"); return []
            data = await self._post_json("/api/v1/tools/search/scholar", args, TIMEOUTS["search_scholar"])
            res = data.get("results", [])
            await self._result(call_id, name, t0, res); return res
        except asyncio.CancelledError as cancelled:
            await self._result_then_cancel(call_id, name, t0, cancelled)
        except Exception as e:
            await self._result(call_id, name, t0, [], f"{type(e).__name__}: {e}")
            return await self.search_web(query + " study evidence", max_results=max_results)  # fallback path

    # ---------------- Agent APIs (SSE) ----------------

    async def quick_answer(self, question: str) -> dict:
        """POST /api/v1/agents/quick-answer -> {"answer": str, "references": [...]}  (~200 chars, <=3 refs)"""
        name = "liner.quick_answer"
        call_id = await self._traced(name, {"question": question}); t0 = time.time()
        answer, refs = [], []
        try:
            if MOCK:
                res = {"answer": f"[mock] short grounded answer for: {question}", "references": _mock_search(question, False)[:2]}
                await self._result(call_id, name, t0, res); return res
            if not self.budget.take():
                await self._result(call_id, name, t0, {}, "budget_exhausted"); return {"answer": "", "references": []}
            async for ev in self._post_sse("/api/v1/agents/quick-answer",
                                           {"messages": [{"role": "user", "content": question}]},
                                           TIMEOUTS["quick_answer"]):
                t = ev.get("type", "")
                if t == "text-delta":
                    answer.append(ev.get("delta", ""))
                elif t == "data-search-references":
                    refs = ev.get("data", {}).get("references", [])
                elif t == "data-error":
                    raise RuntimeError(str(ev.get("data")))
            res = {"answer": "".join(answer), "references": refs}
            await self._result(call_id, name, t0, res); return res
        except asyncio.CancelledError as cancelled:
            await self._result_then_cancel(call_id, name, t0, cancelled)
        except Exception as e:
            await self._result(call_id, name, t0, {}, f"{type(e).__name__}: {e}")
            return {"answer": "", "references": []}

    async def search_agent(self, question: str, *, mode: str = "scholar", lang: str = "en") -> dict:
        """POST /api/v1/agents/search -> {"answer", "references", "chunks"} with inline [n] citations."""
        name = f"liner.search_agent_{mode}"
        call_id = await self._traced(name, {"question": question, "mode": mode}); t0 = time.time()
        answer, refs, chunks = [], [], []
        try:
            if MOCK:
                res = {"answer": f"[mock cited synthesis [1]] for: {question}",
                       "references": _mock_search(question, mode == "scholar")[:4],
                       "chunks": [{"num": 1, "content": "mock chunk", "sourceTitle": "Mock", "sourceUrl": "https://example.org"}]}
                await self._result(call_id, name, t0, res); return res
            if not self.budget.take():
                await self._result(call_id, name, t0, {}, "budget_exhausted"); return {"answer": "", "references": [], "chunks": []}
            async for ev in self._post_sse("/api/v1/agents/search",
                                           {"messages": [{"role": "user", "content": question}],
                                            "mode": mode, "lang": lang},
                                           TIMEOUTS["search_agent"]):
                t = ev.get("type", "")
                if t == "text-delta":
                    answer.append(ev.get("delta", ""))
                elif t == "data-search-references":
                    refs = ev.get("data", {}).get("references", [])
                elif t == "data-search-chunks":
                    chunks = ev.get("data", {}).get("referenceChunks", [])
                elif t == "data-error":
                    raise RuntimeError(str(ev.get("data")))
            res = {"answer": "".join(answer), "references": refs, "chunks": chunks}
            await self._result(call_id, name, t0, res); return res
        except asyncio.CancelledError as cancelled:
            await self._result_then_cancel(call_id, name, t0, cancelled)
        except Exception as e:
            await self._result(call_id, name, t0, {}, f"{type(e).__name__}: {e}")
            return {"answer": "", "references": [], "chunks": []}

    async def visualization(self, query: str) -> Optional[str]:
        """POST /api/v1/tools/visualization -> atlasArtifact.html (complete doc for iframe srcdoc).
        BONUS PANEL ONLY — 20-30s avg latency per official docs. Caller must not await on critical path."""
        name = "liner.visualization"
        call_id = await self._traced(name, {"query": query}); t0 = time.time()
        try:
            if MOCK:
                await self._result(call_id, name, t0, {"theme": "mock"}); return "<!DOCTYPE html><html><body>[mock viz]</body></html>"
            if not self.budget.take():
                await self._result(call_id, name, t0, {}, "budget_exhausted"); return None
            async for ev in self._post_sse("/api/v1/tools/visualization",
                                           {"query": query, "appearance": "light"},
                                           TIMEOUTS["visualization"]):
                if ev.get("type") == "data-atlas":
                    art = ev.get("data", {}).get("atlasArtifact", {})
                    await self._result(call_id, name, t0, {"theme": art.get("theme"), "description": art.get("description")})
                    return art.get("html")
                if ev.get("type") == "data-error":
                    raise RuntimeError(str(ev.get("data")))
            await self._result(call_id, name, t0, {}, "no data-atlas event"); return None
        except asyncio.CancelledError as cancelled:
            await self._result_then_cancel(call_id, name, t0, cancelled)
        except Exception as e:
            await self._result(call_id, name, t0, {}, f"{type(e).__name__}: {e}"); return None


# ---------------- mock fixtures (dev-only; LINER_MOCK=1) ----------------

def _mock_search(query: str, scholar: bool) -> list[dict]:
    base = {"title": f"[mock] result for {query[:40]}", "url": "https://example.org/a",
            "hostname": "example.org", "description": "Mock snippet describing the finding in one sentence.",
            "date": "2025-11-02", "favicon_url": ""}
    if scholar:
        base |= {"citation_count": 412, "authors": ["A. Researcher"], "journal": "Mock J. Med."}
    return [dict(base, url=f"https://example.org/{i}") for i in range(3)]
