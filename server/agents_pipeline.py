"""PaperTrail pipeline — deterministic spine, OpenAI Agents SDK at the judgment joints.

Why hybrid (narrate this to judges): retrieval order/parallelism/timeouts are engineering
decisions and stay in code (reliable, fast, budgeted); everything requiring judgment —
decomposition, routing, evidence grading, gap decisions, verdict — is an Agents SDK agent.
Big model plans (S1) and judges (S5); small model does volume extraction (S3).

# CODING-AGENT: verify idioms against the installed `openai-agents` version
# (Agent, Runner.run, output_type=<pydantic model>) and adjust imports if the API moved.
"""
from __future__ import annotations

import asyncio, os, time, uuid
from agents import Agent, Runner  # openai-agents SDK

from .schemas import (ClaimKind, EvidenceItem, EvidenceLedger, Gap, PlanOutput,
                      RunStats, Stance, SubClaimPlan, VerdictReport)
from .liner import LinerClient
from .render import render_report  # CODING-AGENT: implement per BUILD-SPEC M3

PROMPTS = os.path.join(os.path.dirname(__file__), "prompts")
MODEL_PLANNER = os.environ["OPENAI_MODEL_PLANNER"]   # set after scripts/smoke.py; no silent default
MODEL_WORKER = os.environ["OPENAI_MODEL_WORKER"]

def _p(name: str) -> str:
    with open(os.path.join(PROMPTS, name), encoding="utf-8") as f:
        return f.read()

decomposer = Agent(name="decomposer", model=MODEL_PLANNER, instructions=_p("decomposer.md"), output_type=PlanOutput)
grader = Agent(name="grader", model=MODEL_WORKER, instructions=_p("grader.md"), output_type=list[EvidenceItem])
synthesizer = Agent(name="synthesizer", model=MODEL_PLANNER, instructions=_p("synthesizer.md"), output_type=VerdictReport)
# S4 replanner reuses `decomposer` with a round-2 context block (see run_pipeline) — one agent, two roles, cheaper.


async def run_pipeline(input_text: str, trace) -> VerdictReport:
    """trace(event_type: str, payload: dict) — every stage transition + tool call goes through it."""
    t0 = time.time()
    run_id = f"r_{uuid.uuid4().hex[:8]}"
    liner = LinerClient(trace=trace)
    stats = RunStats()

    # ---- S1 plan ----
    await trace("agent_step", {"stage": "S1", "msg": "decomposing & routing"})
    plan: PlanOutput = (await Runner.run(decomposer, input_text)).final_output
    stats.openai_calls += 1
    await trace("plan", plan.model_dump())
    ledger = EvidenceLedger(run_id=run_id, input_text=input_text,
                            input_lang=plan.input_lang, sub_claims=plan.sub_claims)

    if plan.input_type == "not_checkable" or not plan.sub_claims:
        return _empty_report(run_id, input_text, plan, stats, t0)  # CODING-AGENT: honest "no checkable claim" card

    # ---- S2+S3 retrieve & grade (parallel per sub-claim) ----
    async def work(sc: SubClaimPlan, round_no: int):
        raw = await _retrieve(sc, liner)                       # parallel LINER routes inside
        if not raw:
            return
        graded_input = {"sub_claim": sc.model_dump(), "results": raw, "round": round_no}
        items: list[EvidenceItem] = (await Runner.run(grader, _as_json(graded_input))).final_output
        stats.openai_calls += 1
        for it in items:
            it.sub_claim_id = sc.id
            ledger.evidence.append(it)
            await trace("ledger_item", it.model_dump())

    await asyncio.gather(*[work(sc, 1) for sc in plan.sub_claims if sc.checkable])

    # ---- S4 gap check -> at most ONE visible replan round ----
    thin = [sc for sc in plan.sub_claims if sc.checkable and len(ledger.for_sub_claim(sc.id)) < 2]
    if thin:
        stats.rounds = 2
        for sc in thin:
            gap = Gap(sub_claim_id=sc.id, reason=f"only {len(ledger.for_sub_claim(sc.id))} usable sources", action="replan_round_2")
            ledger.gaps.append(gap)
            await trace("gap", gap.model_dump())
        await trace("replan", {"sub_claims": [sc.id for sc in thin], "msg": "rewriting queries, round 2"})
        replan_ctx = (f"ROUND 2. These sub-claims got too little usable evidence. Rewrite BROADER or "
                      f"ALTERNATE-ANGLE queries (synonyms, drop qualifiers, adjacent terminology). "
                      f"Return PlanOutput with ONLY these sub-claims.\n{_as_json([sc.model_dump() for sc in thin])}\n"
                      f"Original input: {input_text}")
        plan2: PlanOutput = (await Runner.run(decomposer, replan_ctx)).final_output
        stats.openai_calls += 1
        await asyncio.gather(*[work(sc, 2) for sc in plan2.sub_claims if sc.checkable])

    # ---- S5 verdict ----
    await trace("agent_step", {"stage": "S5", "msg": "synthesizing verdict"})
    stats.sources_seen = len(ledger.evidence)
    stats.sources_used = len([e for e in ledger.evidence if e.stance != Stance.irrelevant])
    stats.liner_calls = liner.budget.used
    stats.elapsed_s = round(time.time() - t0, 1)
    synth_input = f"LEDGER:\n{ledger.model_dump_json()}\nSTATS:\n{stats.model_dump_json()}\nOUTPUT_LANG:{plan.input_lang}"
    report: VerdictReport = (await Runner.run(synthesizer, synth_input)).final_output
    stats.openai_calls += 1
    report.run_id, report.stats = run_id, stats
    report.stats.elapsed_s = round(time.time() - t0, 1)

    # ---- S6 render (deterministic) + bonus viz fired in background by app.py ----
    html = render_report(report, ledger)
    await trace("verdict", {"report": report.model_dump(), "html": html})
    return report


async def _retrieve(sc: SubClaimPlan, liner: LinerClient) -> list[dict]:
    """Execute the sub-claim's routes in parallel; tag provenance for the grader."""
    async def one(route):
        if route.tool == "liner.quick_answer":
            r = await liner.quick_answer(route.query)
            return [{"_via": "quick_answer", "answer": r["answer"], **ref} for ref in r["references"]]
        if route.tool == "liner.search_web":
            return [{"_via": "web", **x} for x in await liner.search_web(route.query, date_range=route.date_range)]
        if route.tool == "liner.search_scholar":
            return [{"_via": "scholar", **x} for x in await liner.search_scholar(route.query)]
        if route.tool == "liner.search_agent_scholar":
            r = await liner.search_agent(route.query, mode="scholar")
            out = [{"_via": "agent_scholar", **ref} for ref in r["references"]]
            for ch in r["chunks"]:
                out.append({"_via": "agent_chunk", "title": ch.get("sourceTitle", ""),
                            "url": ch.get("sourceUrl", ""), "description": ch.get("content", "")})
            return out
        return []
    parts = await asyncio.gather(*[one(rt) for rt in sc.routes if rt.tool != "none"])
    return [x for p in parts for x in p]


def _as_json(obj) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False, default=str)


def _empty_report(run_id, input_text, plan, stats, t0) -> VerdictReport:
    from .schemas import Meter, OverallVerdict, SubClaimVerdict, Verdict
    stats.elapsed_s = round(time.time() - t0, 1)
    note = plan.reframed_note or "입력에서 검증 가능한 사실 주장을 찾지 못했습니다."
    return VerdictReport(
        run_id=run_id, input_text=input_text, output_lang=plan.input_lang,
        overall=OverallVerdict(verdict=Verdict.not_a_claim, confidence=0.9, headline=note[:90]),
        sub_claims=[], safe_phrasing=note, stats=stats)
