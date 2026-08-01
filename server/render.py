"""Deterministic HTML renderer for PaperTrail verdict reports.

The renderer deliberately contains no JavaScript and performs no I/O.  Its
output is safe to inject into the trusted verdict pane; the surrounding page
owns copy-button behaviour and any other interaction beyond native HTML.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from html import escape
from ipaddress import ip_address
from math import isfinite
from urllib.parse import urlsplit, urlunsplit

from .schemas import EvidenceItem, EvidenceLedger, VerdictReport


_VERDICT_LABELS = {
    "supported": "지지됨 · Supported",
    "contradicted": "반박됨 · Contradicted",
    "mixed": "혼합 · Mixed",
    "unverifiable": "검증 불가 · Unverifiable",
    "not_a_claim": "사실 주장 아님 · Not a claim",
}

_VERDICT_CLASSES = {
    "supported": "pt-v-supported",
    "contradicted": "pt-v-contradicted",
    "mixed": "pt-v-mixed",
    "unverifiable": "pt-v-unverifiable",
    "not_a_claim": "pt-v-not-a-claim",
}

_TIER_CLASSES = {
    "T1": "pt-tier-t1",
    "T2": "pt-tier-t2",
    "T3": "pt-tier-t3",
    "T4": "pt-tier-t4",
    "T5": "pt-tier-t5",
}

_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
_BROWSER_IPV4_NUMBER = re.compile(r"(?:[0-9]+|0x[0-9a-f]+)", re.ASCII)

_CSS = """<style>
.pt-report{--pt-ink:#111827;--pt-muted:#6b7280;--pt-line:#e5e7eb;--pt-panel:#f8fafc;box-sizing:border-box;width:100%;max-width:1080px;margin:0 auto;color:var(--pt-ink);font-family:Inter,ui-sans-serif,system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;line-height:1.55}
.pt-report *{box-sizing:border-box}
.pt-report-header{padding:24px;border:1px solid var(--pt-line);border-radius:20px;background:#fff;box-shadow:0 12px 32px rgba(15,23,42,.08)}
.pt-kicker{margin:0 0 6px;color:var(--pt-muted);font-size:12px;font-weight:800;letter-spacing:.08em;text-transform:uppercase}
.pt-input{margin:0 0 18px;font-size:17px;font-weight:650;overflow-wrap:anywhere}
.pt-overall-row,.pt-sub-head,.pt-safe-head{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
.pt-verdict{display:inline-flex;align-items:center;border-radius:999px;padding:6px 11px;color:#fff;font-size:12px;font-weight:850;letter-spacing:.01em}
.pt-v-supported{background:#16a34a}.pt-v-contradicted{background:#dc2626}.pt-v-mixed{background:#d97706}.pt-v-unverifiable,.pt-v-not-a-claim{background:#6b7280}
.pt-confidence{color:var(--pt-muted);font-size:13px;font-weight:750}
.pt-headline{margin:15px 0 8px;font-size:clamp(24px,4vw,38px);line-height:1.18;letter-spacing:-.025em;overflow-wrap:anywhere}
.pt-stats{margin:0;color:var(--pt-muted);font-size:13px;font-variant-numeric:tabular-nums}
.pt-profile{margin-top:20px;padding:17px;border:1px solid #dbe3df;border-radius:15px;background:#f8fbf9}
.pt-profile-head{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
.pt-profile-title{margin:0;font-size:15px;font-weight:850;letter-spacing:-.01em}
.pt-decision{display:inline-flex;align-items:center;border-radius:999px;padding:6px 10px;color:#fff;font-size:11px;font-weight:900;letter-spacing:.05em}.pt-d-publish{background:#047857}.pt-d-revise{background:#b45309}.pt-d-hold{background:#b91c1c}.pt-d-na{background:#64748b}
.pt-profile-bar{display:flex;width:100%;height:14px;margin-top:14px;overflow:hidden;border-radius:999px;background:#d1d5db}.pt-profile-segment{display:block;height:100%}.pt-profile-supported{background:#16a34a}.pt-profile-contested{background:#d97706}.pt-profile-risky{background:#dc2626}
.pt-profile-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;margin-top:10px}.pt-profile-stat{padding:9px;border:1px solid #e2e8e5;border-radius:10px;background:#fff}.pt-profile-stat b{display:block;font-size:20px;font-variant-numeric:tabular-nums}.pt-profile-stat span{display:block;color:#475569;font-size:10px;font-weight:800;line-height:1.35}.pt-profile-empty{margin-top:13px;padding:12px;border-radius:10px;background:#e5e7eb;color:#4b5563;font-size:12px;font-weight:750;text-align:center}
.pt-profile-note{margin:10px 0 0;color:var(--pt-muted);font-size:10px;line-height:1.45}
.pt-subclaims{display:grid;gap:14px;margin-top:16px}
.pt-subclaim{padding:20px;border:1px solid var(--pt-line);border-radius:16px;background:#fff}
.pt-sub-title{margin:0;font-size:18px;line-height:1.35;overflow-wrap:anywhere}
.pt-sub-meta{display:flex;align-items:center;gap:9px;flex-wrap:wrap}
.pt-meter-wrap{margin:16px 0 13px}
.pt-meter{display:flex;width:100%;height:10px;overflow:hidden;border-radius:999px;background:#e5e7eb}
.pt-meter-segment{display:block;height:100%}.pt-meter-supports{background:#16a34a}.pt-meter-mixed{background:#d97706}.pt-meter-contradicts{background:#dc2626}.pt-meter-empty{width:100%;background:#d1d5db}
.pt-meter-legend{display:flex;gap:14px;flex-wrap:wrap;margin-top:7px;color:var(--pt-muted);font-size:11px;font-weight:700;font-variant-numeric:tabular-nums}
.pt-dot{display:inline-block;width:7px;height:7px;margin-right:4px;border-radius:999px}.pt-dot-supports{background:#16a34a}.pt-dot-mixed{background:#d97706}.pt-dot-contradicts{background:#dc2626}
.pt-summary{margin:0;overflow-wrap:anywhere}
.pt-caveats{display:flex;gap:7px;flex-wrap:wrap;margin-top:13px}
.pt-caveat{display:inline-flex;padding:5px 9px;border:1px solid #fcd34d;border-radius:999px;background:#fffbeb;color:#92400e;font-size:12px;font-weight:700;overflow-wrap:anywhere}
.pt-evidence-list{display:grid;gap:8px;margin-top:15px}
.pt-evidence{border:1px solid var(--pt-line);border-radius:12px;background:var(--pt-panel);overflow:hidden}
.pt-evidence summary{padding:10px 12px;cursor:pointer;list-style:none}.pt-evidence summary::-webkit-details-marker{display:none}.pt-evidence summary::after{content:"+";float:right;color:var(--pt-muted);font-weight:850}.pt-evidence[open] summary::after{content:"−"}
.pt-tier{display:inline-flex;align-items:center;border-radius:999px;padding:4px 8px;color:#fff;font-size:12px;font-weight:850}.pt-tier-t1{background:#0f766e}.pt-tier-t2{background:#0e7490}.pt-tier-t3{background:#7c3aed}.pt-tier-t4{background:#b45309}.pt-tier-t5{background:#64748b}
.pt-evidence-body{padding:0 12px 13px;color:#334155;font-size:13px;overflow-wrap:anywhere}.pt-evidence-title{margin:3px 0 9px;color:var(--pt-ink);font-weight:800}.pt-evidence-body p{margin:8px 0}.pt-evidence-body blockquote{margin:9px 0;padding:9px 12px;border-left:3px solid #94a3b8;background:#fff;color:#334155;white-space:pre-wrap}.pt-evidence-body a{color:#0369a1;font-weight:750}.pt-no-link,.pt-no-quote{color:var(--pt-muted);font-style:italic}
.pt-missing-evidence,.pt-incomplete{padding:11px 13px;border:1px dashed #9ca3af;border-radius:12px;background:#f3f4f6;color:#4b5563;font-size:13px;font-weight:750;overflow-wrap:anywhere}
.pt-incomplete{margin-top:16px;text-align:center}
.pt-safe{position:relative;margin-top:16px;padding:20px;border:1px solid #bfdbfe;border-radius:16px;background:#eff6ff}.pt-safe-label{margin:0;color:#1e40af;font-size:13px;font-weight:850}.pt-safe-text{margin:11px 0 0;color:#172554;font-size:16px;font-weight:650;white-space:pre-wrap;overflow-wrap:anywhere}.pt-copy{appearance:none;border:1px solid #93c5fd;border-radius:9px;padding:6px 10px;background:#fff;color:#1d4ed8;font:inherit;font-size:12px;font-weight:800;cursor:pointer}.pt-copy:hover{background:#dbeafe}.pt-copy:focus-visible{outline:3px solid #93c5fd;outline-offset:2px}
@media (max-width:640px){.pt-report-header,.pt-subclaim,.pt-safe{padding:16px}.pt-headline{font-size:25px}.pt-profile-grid{grid-template-columns:1fr}.pt-profile-stat{display:flex;align-items:center;justify-content:space-between;gap:10px}.pt-profile-stat b{font-size:18px}}
</style>"""


def _text(value: object) -> str:
    """Escape untrusted text for either HTML text or quoted attributes."""
    return escape("" if value is None else str(value), quote=True)


def _enum_value(value: object) -> str:
    raw = getattr(value, "value", value)
    return str(raw)


def _confidence_percent(value: object) -> int:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        number = Decimal(0)
    if not number.is_finite():
        number = Decimal(0)
    number = min(Decimal(1), max(Decimal(0), number))
    return int((number * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _elapsed(value: object) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "0"
    if not isfinite(number) or number < 0:
        return "0"
    if number.is_integer():
        return str(int(number))
    return f"{number:.1f}".rstrip("0").rstrip(".")


def _nonnegative_int(value: object) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _browser_ipv6(value: int) -> str:
    """Serialize an IPv6 integer using the browser/WHATWG compressed form."""
    pieces = [(value >> (16 * (7 - index))) & 0xFFFF for index in range(8)]
    best_start = -1
    best_length = 1
    index = 0
    while index < len(pieces):
        if pieces[index] != 0:
            index += 1
            continue
        end = index
        while end < len(pieces) and pieces[end] == 0:
            end += 1
        if end - index > best_length:
            best_start = index
            best_length = end - index
        index = end

    rendered = [format(piece, "x") for piece in pieces]
    if best_start < 0:
        return ":".join(rendered)
    prefix = ":".join(rendered[:best_start])
    suffix = ":".join(rendered[best_start + best_length :])
    return f"{prefix}::{suffix}"


def _canonical_hostname(value: str) -> str | None:
    """Return a browser-unambiguous ASCII DNS name or IP literal."""
    if not value or not value.isascii() or "%" in value:
        return None

    try:
        address = ip_address(value)
    except ValueError:
        if ":" in value:
            return None
    else:
        rendered = (
            _browser_ipv6(int(address)) if address.version == 6 else address.compressed.lower()
        )
        return f"[{rendered}]" if address.version == 6 else rendered

    trailing_dot = value.endswith(".")
    dns_name = value[:-1] if trailing_dot else value
    if not dns_name or len(dns_name) > 253:
        return None
    labels = dns_name.lower().split(".")
    if any(not _DNS_LABEL.fullmatch(label) for label in labels):
        return None

    # WHATWG treats a final decimal/hexadecimal label as an IPv4 candidate.
    # Reject these instead of allowing forms such as 2130706433 or 127.1 to
    # navigate to a different canonical address than the badge displays.
    if _BROWSER_IPV4_NUMBER.fullmatch(labels[-1]):
        return None

    for label in labels:
        if not label.startswith("xn--"):
            continue
        try:
            decoded = label.encode("ascii").decode("idna")
            recoded = decoded.encode("idna").decode("ascii")
        except UnicodeError:
            return None
        if recoded.lower() != label:
            return None

    return dns_name.lower() + ("." if trailing_dot else "")


def _safe_http_url(value: object) -> str | None:
    raw = "" if value is None else str(value).strip()
    if not raw:
        return None
    # Reject browser-ambiguous separators, whitespace, and all C0/C1 controls.
    if "\\" in raw or any(
        character.isspace() or ord(character) < 32 or 127 <= ord(character) <= 159
        for character in raw
    ):
        return None
    try:
        parsed = urlsplit(raw)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.netloc
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None

    canonical_hostname = _canonical_hostname(hostname)
    if canonical_hostname is None:
        return None
    netloc = canonical_hostname + (f":{port}" if port is not None else "")
    return urlunsplit(
        (parsed.scheme.lower(), netloc, parsed.path, parsed.query, parsed.fragment)
    )


def _source_hostname(item: EvidenceItem, safe_url: str | None) -> str:
    if safe_url:
        try:
            hostname = urlsplit(safe_url).hostname
        except ValueError:
            hostname = None
        if hostname:
            canonical_hostname = _canonical_hostname(hostname)
            if canonical_hostname:
                return canonical_hostname
    fallback_hostname = _canonical_hostname(item.source.hostname.strip())
    if fallback_hostname:
        return fallback_hostname
    return "출처"


def _meter_widths(supports: int, mixed: int, contradicts: int) -> tuple[int, int, int]:
    """Return stable integer percentages summing to 100, or all zero."""
    counts = [max(0, int(supports)), max(0, int(mixed)), max(0, int(contradicts))]
    total = sum(counts)
    if total == 0:
        return 0, 0, 0
    widths = [(count * 100) // total for count in counts]
    remainders = [(count * 100) % total for count in counts]
    order = sorted(range(3), key=lambda index: (-remainders[index], index))
    for index in order[: 100 - sum(widths)]:
        widths[index] += 1
    return widths[0], widths[1], widths[2]


def _render_evidence_profile(report: VerdictReport, incomplete: bool) -> str:
    """Summarize equal-weighted checkable-claim verdicts without inventing a truth score."""
    supported = 0
    contested = 0
    risky = 0
    for sub_claim in report.sub_claims:
        verdict = _enum_value(sub_claim.verdict)
        if verdict == "supported":
            supported += 1
        elif verdict == "mixed":
            contested += 1
        elif verdict in {"contradicted", "unverifiable"}:
            risky += 1
        # not_a_claim is intentionally excluded from the checkable-claim denominator.

    total = supported + contested + risky
    if incomplete or risky:
        decision_label, decision_class = "게시 보류 · HOLD", "pt-d-hold"
    elif contested:
        decision_label, decision_class = "수정 후 게시 · REVISE", "pt-d-revise"
    elif supported:
        decision_label, decision_class = "게시 가능 · PUBLISH", "pt-d-publish"
    else:
        decision_label, decision_class = "해당 없음 · N/A", "pt-d-na"

    if total == 0:
        profile_body = (
            '<div class="pt-profile-empty">'
            "검증 가능한 사실 주장 없음 · No checkable claims"
            "</div>"
        )
    else:
        supported_pct, contested_pct, risky_pct = _meter_widths(
            supported, contested, risky
        )
        bar = "".join(
            (
                '<span class="pt-profile-segment pt-profile-supported" '
                f'style="width:{supported_pct}%"></span>',
                '<span class="pt-profile-segment pt-profile-contested" '
                f'style="width:{contested_pct}%"></span>',
                '<span class="pt-profile-segment pt-profile-risky" '
                f'style="width:{risky_pct}%"></span>',
            )
        )
        aria = (
            f"Supported {supported_pct}%, Contested {contested_pct}%, "
            f"Risky as written {risky_pct}%"
        )
        profile_body = (
            f'<div class="pt-profile-bar" role="img" aria-label="{aria}">{bar}</div>'
            '<div class="pt-profile-grid">'
            '<div class="pt-profile-stat"><b>'
            f"{supported_pct}%"
            '</b><span>근거 지지 · Supported ('
            f"{supported}"
            ")</span></div>"
            '<div class="pt-profile-stat"><b>'
            f"{contested_pct}%"
            '</b><span>근거 충돌 · Contested ('
            f"{contested}"
            ")</span></div>"
            '<div class="pt-profile-stat"><b>'
            f"{risky_pct}%"
            '</b><span>현재 문구 위험 · Risky as written ('
            f"{risky}"
            ")</span></div>"
            "</div>"
        )

    return (
        '<section class="pt-profile" data-evidence-profile>'
        '<div class="pt-profile-head">'
        '<h2 class="pt-profile-title">Evidence Profile · 주장 분포</h2>'
        f'<span class="pt-decision {decision_class}">{decision_label}</span>'
        "</div>"
        f"{profile_body}"
        '<p class="pt-profile-note">각 검증 가능 사실 주장을 동일 가중치로 계산한 비중입니다. '
        "Share of extracted checkable claims · not a probability of truth.</p>"
        "</section>"
    )


def _verdict_pill(verdict: object) -> str:
    value = _enum_value(verdict)
    label = _VERDICT_LABELS.get(value, "검증 불가 · Unverifiable")
    css_class = _VERDICT_CLASSES.get(value, "pt-v-unverifiable")
    return f'<span class="pt-verdict {css_class}">{label}</span>'


def _render_meter(supports: int, mixed: int, contradicts: int) -> str:
    supports = _nonnegative_int(supports)
    mixed = _nonnegative_int(mixed)
    contradicts = _nonnegative_int(contradicts)
    support_width, mixed_width, contradict_width = _meter_widths(supports, mixed, contradicts)
    if support_width == mixed_width == contradict_width == 0:
        bar = '<span class="pt-meter-segment pt-meter-empty"></span>'
    else:
        bar = "".join(
            (
                f'<span class="pt-meter-segment pt-meter-supports" style="width:{support_width}%"></span>',
                f'<span class="pt-meter-segment pt-meter-mixed" style="width:{mixed_width}%"></span>',
                f'<span class="pt-meter-segment pt-meter-contradicts" style="width:{contradict_width}%"></span>',
            )
        )
    return (
        '<div class="pt-meter-wrap" aria-label="근거 방향 분포">'
        f'<div class="pt-meter">{bar}</div>'
        '<div class="pt-meter-legend">'
        f'<span><i class="pt-dot pt-dot-supports"></i>지지 {supports}</span>'
        f'<span><i class="pt-dot pt-dot-mixed"></i>혼합 {mixed}</span>'
        f'<span><i class="pt-dot pt-dot-contradicts"></i>반박 {contradicts}</span>'
        "</div></div>"
    )


def _render_evidence(item: EvidenceItem, starred: bool) -> str:
    tier = _enum_value(item.source.tier)
    tier_class = _TIER_CLASSES.get(tier, "pt-tier-t5")
    safe_url = _safe_http_url(item.source.url)
    hostname = _source_hostname(item, safe_url)
    star = "★ " if starred else ""
    if item.quote:
        quote = f"<blockquote>{_text(item.quote)}</blockquote>"
    else:
        quote = '<p class="pt-no-quote">제공된 원문 인용 없음</p>'
    if safe_url:
        link = (
            f'<a href="{_text(safe_url)}" target="_blank" rel="noopener noreferrer">'
            "원문 열기 ↗</a>"
        )
    else:
        link = '<span class="pt-no-link">안전한 원문 링크 없음</span>'
    tier_basis = item.source.tier_basis or "등급 기준 미제공"
    return (
        '<details class="pt-evidence">'
        "<summary>"
        f'<span class="pt-tier {tier_class}">{star}[{_text(tier)}] {_text(hostname)}</span>'
        "</summary>"
        '<div class="pt-evidence-body">'
        f'<p class="pt-evidence-title">{_text(item.source.title)}</p>'
        f"{quote}"
        f'<p><strong>확인 내용</strong> · {_text(item.finding)}</p>'
        f'<p><strong>등급 기준</strong> · {_text(tier_basis)}</p>'
        f"<p>{link}</p>"
        "</div></details>"
    )


def _evidence_order(sub_claim: object) -> tuple[list[str], set[str]]:
    strongest_for = getattr(sub_claim, "strongest_for", None)
    strongest_against = getattr(sub_claim, "strongest_against", None)
    evidence_ids = list(getattr(sub_claim, "evidence_ids", []))
    pinned = {value for value in (strongest_for, strongest_against) if value}
    ordered: list[str] = []
    seen: set[str] = set()
    for evidence_id in [strongest_for, strongest_against, *evidence_ids]:
        if evidence_id and evidence_id not in seen:
            seen.add(evidence_id)
            ordered.append(evidence_id)
    return ordered, pinned


def render_report(report: VerdictReport, ledger: EvidenceLedger) -> str:
    """Render a complete, byte-stable HTML fragment from validated inputs."""
    stats = report.stats
    stats_line = (
        f"{_elapsed(stats.elapsed_s)}s · LINER {_nonnegative_int(stats.liner_calls)}회 · "
        f"근거 {_nonnegative_int(stats.sources_used)}건 · 라운드 {_nonnegative_int(stats.rounds)}"
    )

    evidence_by_id: dict[str, EvidenceItem] = {}
    duplicate_evidence_ids: set[str] = set()
    for item in ledger.evidence:
        if item.id in evidence_by_id:
            duplicate_evidence_ids.add(item.id)
        else:
            evidence_by_id[item.id] = item
    for evidence_id in duplicate_evidence_ids:
        evidence_by_id.pop(evidence_id, None)

    sections: list[str] = []
    for sub_claim in report.sub_claims:
        caveats = "".join(
            f'<span class="pt-caveat">{_text(caveat)}</span>' for caveat in sub_claim.caveats
        )
        caveat_block = f'<div class="pt-caveats">{caveats}</div>' if caveats else ""

        ordered_ids, pinned_ids = _evidence_order(sub_claim)
        evidence_parts: list[str] = []
        for evidence_id in ordered_ids:
            item = evidence_by_id.get(evidence_id)
            if item is None or item.sub_claim_id != sub_claim.id:
                evidence_parts.append(
                    '<div class="pt-missing-evidence">'
                    f"근거 레코드 누락 또는 무결성 오류 · {_text(evidence_id)}"
                    "</div>"
                )
            else:
                evidence_parts.append(_render_evidence(item, evidence_id in pinned_ids))
        evidence_block = (
            f'<div class="pt-evidence-list">{"".join(evidence_parts)}</div>'
            if evidence_parts
            else ""
        )

        meter = sub_claim.meter
        sections.append(
            '<article class="pt-subclaim">'
            '<div class="pt-sub-head">'
            f'<h2 class="pt-sub-title">{_text(sub_claim.text_display)}</h2>'
            '<div class="pt-sub-meta">'
            f"{_verdict_pill(sub_claim.verdict)}"
            f'<span class="pt-confidence">확신도 {_confidence_percent(sub_claim.confidence)}%</span>'
            "</div></div>"
            f"{_render_meter(meter.supports, meter.mixed, meter.contradicts)}"
            f'<p class="pt-summary">{_text(sub_claim.summary)}</p>'
            f"{caveat_block}{evidence_block}"
            "</article>"
        )

    report_ids = {sub_claim.id for sub_claim in report.sub_claims}
    missing_ids: list[str] = []
    seen_ledger_ids: set[str] = set()
    for sub_claim in ledger.sub_claims:
        if sub_claim.id not in report_ids and sub_claim.id not in seen_ledger_ids:
            seen_ledger_ids.add(sub_claim.id)
            missing_ids.append(sub_claim.id)
    incomplete = (
        f'<div class="pt-incomplete">검증 미완료 {len(missing_ids)}건</div>'
        if missing_ids
        else ""
    )
    checkable_ids = {sub_claim.id for sub_claim in ledger.sub_claims if sub_claim.checkable}
    profile = _render_evidence_profile(
        report,
        incomplete=any(sub_claim_id in checkable_ids for sub_claim_id in missing_ids),
    )

    return (
        f"{_CSS}"
        '<section class="pt-report" data-papertrail-report>'
        '<header class="pt-report-header">'
        '<p class="pt-kicker">검증할 AI 마케팅 카피 · AI marketing copy</p>'
        f'<p class="pt-input">{_text(report.input_text)}</p>'
        '<div class="pt-overall-row">'
        f"{_verdict_pill(report.overall.verdict)}"
        f'<span class="pt-confidence">에이전트 판정 확신도 {_confidence_percent(report.overall.confidence)}%</span>'
        "</div>"
        f'<h1 class="pt-headline">{_text(report.overall.headline)}</h1>'
        f'<p class="pt-stats" aria-label="실행 통계">{stats_line}</p>'
        f"{profile}"
        "</header>"
        f'<div class="pt-subclaims">{"".join(sections)}</div>'
        f"{incomplete}"
        '<section class="pt-safe">'
        '<div class="pt-safe-head">'
        '<p class="pt-safe-label">근거가 감당할 수 있는 문장 · SAFER REWRITE</p>'
        '<button class="pt-copy" type="button" data-copy-safe aria-label="더 안전한 문구 복사">복사</button>'
        "</div>"
        f'<p class="pt-safe-text">{_text(report.safe_phrasing)}</p>'
        "</section>"
        "</section>"
    )
