"""PaperTrail trust-layer data contract. DO NOT EDIT except where marked CODING-AGENT.

Three layers:
  PlanOutput      — S1 extracts claims from pre-publication copy (strict, drives routing)
  EvidenceLedger  — S3/S4 accumulating evidence state
  VerdictReport   — S5 evidence verdicts + safer rewrite (strict, drives deterministic renderer)
"""
from __future__ import annotations

from enum import Enum
from typing import Literal, Optional
from pydantic import BaseModel, Field

# ---------- shared ----------

class ClaimKind(str, Enum):
    definitional = "definitional"      # "what is X" grounding
    current_events = "current_events"  # freshness-sensitive, web
    scientific = "scientific"          # needs peer-reviewed literature
    statistical = "statistical"        # a number/rate; web+scholar
    opinion = "opinion"                # not checkable; no retrieval

class Stance(str, Enum):
    supports = "supports"
    contradicts = "contradicts"
    mixed = "mixed"
    irrelevant = "irrelevant"

class Verdict(str, Enum):
    supported = "supported"
    contradicted = "contradicted"
    mixed = "mixed"
    unverifiable = "unverifiable"
    not_a_claim = "not_a_claim"

SOURCE_TIERS = {
    "T1": "meta-analysis / systematic review / RCT in peer-reviewed venue",
    "T2": "other peer-reviewed study or official body (WHO, gov stats)",
    "T3": "preprint / institutional report / conference non-archival",
    "T4": "established news media",
    "T5": "blog / social / unknown",
}

# ---------- S1: plan ----------

class Route(BaseModel):
    tool: Literal[
        "liner.quick_answer",
        "liner.search_web",
        "liner.search_scholar",
        "liner.search_agent_scholar",
        "none",
    ]
    why: str = Field(description="One sentence, shown to judges in the stream")
    query: str = Field(description="Search-optimized query, English for scholar tools")
    date_range: Optional[Literal["past_day", "past_week", "past_month", "past_year"]] = None

class SubClaimPlan(BaseModel):
    id: str                      # "c1", "c2", ...
    text: str                    # atomic claim, English normalized
    text_display: str            # claim in the input's language for UI
    kind: ClaimKind
    checkable: bool
    routes: list[Route]          # 1-2 routes; executed in parallel
    stop_condition: str          # e.g. ">=3 usable sources or 2 rounds"

class PlanOutput(BaseModel):
    input_type: Literal["claim", "compound_claim", "question", "opinion", "not_checkable"]
    input_lang: str              # BCP-47-ish: "ko", "en", ...
    reframed_note: Optional[str] = None  # if question/opinion was reframed, say how
    sub_claims: list[SubClaimPlan]

# ---------- evidence ----------

class SourceMeta(BaseModel):
    title: str
    url: str
    hostname: str = ""
    date: Optional[str] = None
    tier: Literal["T1", "T2", "T3", "T4", "T5"] = "T5"
    tier_basis: str = ""
    citation_count: Optional[int] = None
    journal: Optional[str] = None
    authors: list[str] = []

class EvidenceItem(BaseModel):
    id: str                      # "e1", ...
    sub_claim_id: str
    source: SourceMeta
    finding: str                 # 1-2 sentence factual summary of what source says
    quote: str = ""              # exact snippet if available; never invented
    stance: Stance
    relevance: float = Field(ge=0, le=1)

class Gap(BaseModel):
    sub_claim_id: str
    reason: str
    action: Literal["replan_round_2", "accept_thin"]

class EvidenceLedger(BaseModel):
    run_id: str
    input_text: str
    input_lang: str = "en"
    sub_claims: list[SubClaimPlan] = []
    evidence: list[EvidenceItem] = []
    gaps: list[Gap] = []

    def for_sub_claim(self, cid: str) -> list[EvidenceItem]:
        return [e for e in self.evidence if e.sub_claim_id == cid and e.stance != Stance.irrelevant]

# ---------- S5: verdict ----------

class Meter(BaseModel):
    supports: int = 0
    contradicts: int = 0
    mixed: int = 0

class SubClaimVerdict(BaseModel):
    id: str
    text_display: str
    verdict: Verdict
    confidence: float = Field(ge=0, le=1)
    meter: Meter
    summary: str                 # "what the evidence actually says", <=2 sentences, output lang
    evidence_ids: list[str]
    strongest_for: Optional[str] = None
    strongest_against: Optional[str] = None
    caveats: list[str] = []

class RunStats(BaseModel):
    sources_seen: int = 0
    sources_used: int = 0
    liner_calls: int = 0
    openai_calls: int = 0
    elapsed_s: float = 0
    rounds: int = 1

class OverallVerdict(BaseModel):
    verdict: Verdict
    confidence: float = Field(ge=0, le=1)
    headline: str                # output lang, <=90 chars, decision-ready for a marketer

class VerdictReport(BaseModel):
    run_id: str
    input_text: str
    output_lang: str
    overall: OverallVerdict
    sub_claims: list[SubClaimVerdict]
    safe_phrasing: str           # evidence-bounded safer marketing rewrite, output lang
    stats: RunStats

# JSON Schemas for OpenAI structured outputs (strict mode)
PLAN_JSON_SCHEMA = PlanOutput.model_json_schema()
REPORT_JSON_SCHEMA = VerdictReport.model_json_schema()

# ---------- SSE protocol (backend -> frontend) ----------
# type: run_started | plan | tool_call | tool_result | ledger_item | gap | replan
#       | verdict_partial | verdict | viz_ready | stats | done | error
# tool_call payload:  {"name": "...", "args": {...}}                  <- raw pane prints verbatim
# tool_result payload:{"name": "...", "elapsed_ms": int, "result": <truncated to 2000 chars>}
# verdict payload:    {"report": VerdictReport, "html": "<rendered card>"}
