#!/usr/bin/env python3
"""Local statute citation verifier against verified_statutes_lock.json.

Blocks repealed PRC statutes and out-of-range fabricated article numbers in 0ms,
while separating locked verified citations from the Yuandian MCP delta queue.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from scripts.review.plan_contract import get_findings
from scripts.review.preflight import diagnostic

SKILL_ROOT = Path(__file__).resolve().parents[2]
LOCK_PATH = SKILL_ROOT / "assets/knowledge_v2/verified_statutes_lock.json"

_STATUTE_CITATION_RE = re.compile(
    r"《([^》]{2,60})》[^。；;，,、\n《》]{0,20}?第\s*([〇零一二三四五六七八九十百千\d]+)\s*条"
)
_HISTORICAL_CONTEXT_RE = re.compile(r"(?:原|旧|已废止|历史|废止前)")

_CN_NUM = {
    "零": 0, "〇": 0,
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000}


def parse_article_number(raw: str) -> int | None:
    s = raw.strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    total = 0
    current = 0
    has_unit = False
    for ch in s:
        if ch in _CN_NUM:
            current = _CN_NUM[ch]
        elif ch in _CN_UNIT:
            has_unit = True
            unit = _CN_UNIT[ch]
            total += (current if current else 1) * unit
            current = 0
        else:
            return None
    if not has_unit and len(s) > 1:
        # Positional Chinese digits such as "一二六〇"
        digits = "".join(str(_CN_NUM[c]) for c in s)
        return int(digits)
    return total + current


def _clean_law_title(raw_title: str) -> str:
    # Strip parenthetical revision year notes like "民事诉讼法（2023修正）" -> "民事诉讼法"
    cleaned = re.sub(r"[（(][^）)]*(?:修订|修正|施行|试行|\d{4})[^）)]*[）)]", "", raw_title)
    return cleaned.strip()


def load_statute_lock() -> dict[str, Any]:
    if not LOCK_PATH.is_file():
        return {"aliases": {}, "repealed_statutes": {}, "statute_bounds": {}, "locked_articles": {}}
    return json.loads(LOCK_PATH.read_text(encoding="utf-8"))


def audit_plan_legal_citations(plan: dict[str, Any]) -> dict[str, Any]:
    lock = load_statute_lock()
    aliases: dict[str, str] = lock.get("aliases", {})
    repealed: dict[str, dict[str, str]] = lock.get("repealed_statutes", {})
    bounds: dict[str, dict[str, Any]] = lock.get("statute_bounds", {})
    locked_articles: dict[str, dict[str, str]] = lock.get("locked_articles", {})

    errors: list[dict[str, Any]] = []
    locked_verified: list[dict[str, Any]] = []
    delta_queue: list[dict[str, Any]] = []
    seen_citations: set[tuple[str, int]] = set()

    for idx, finding in enumerate(get_findings(plan)):
        if not isinstance(finding, dict):
            continue
        fid = str(finding.get("id") or f"findings[{idx}]")
        basis_values = []
        for field in ("legal_basis", "basis", "source_references", "sources"):
            val = finding.get(field)
            if isinstance(val, list):
                basis_values.extend(str(x) for x in val if x)
            elif isinstance(val, str) and val.strip():
                basis_values.append(val.strip())
        combined_text = "；".join(basis_values)
        if not combined_text:
            continue

        for match in _STATUTE_CITATION_RE.finditer(combined_text):
            raw_law = match.group(1).strip()
            raw_art = match.group(2).strip()
            art_no = parse_article_number(raw_art)
            if art_no is None:
                continue

            cleaned_law = _clean_law_title(raw_law)
            canonical_law = aliases.get(cleaned_law, cleaned_law)
            prefix_ctx = combined_text[max(0, match.start() - 6) : match.start()]
            is_historical_note = bool(_HISTORICAL_CONTEXT_RE.search(prefix_ctx + raw_law))

            if canonical_law in repealed and not is_historical_note:
                rep_info = repealed[canonical_law]
                errors.append(
                    diagnostic(
                        f"引用了已于 {rep_info['repealed_at']} 废止的《{raw_law}》第{raw_art}条",
                        index=idx,
                        finding=finding,
                        code="REPEALED_STATUTE_CITED",
                        path=f"findings[{idx}].legal_basis",
                        suggestion=f"请改引现行有效法条：{rep_info['replaced_by']}（如确需提及历史沿革，请显式注明“原/已废止”）。",
                    )
                )
                continue

            if canonical_law in bounds:
                max_art = int(bounds[canonical_law]["max_article"])
                if art_no < 1 or art_no > max_art:
                    errors.append(
                        diagnostic(
                            f"《{canonical_law}》共 {max_art} 条，引用的“第{raw_art}条（第{art_no}条）”超出法定条文上限，疑似条号幻觉",
                            index=idx,
                            finding=finding,
                            code="STATUTE_ARTICLE_OUT_OF_RANGE",
                            path=f"findings[{idx}].legal_basis",
                            suggestion=f"核对《{canonical_law}》真实条文号（1..{max_art}）并通过法律数据库复核原文。",
                        )
                    )
                    continue

            cite_key = (canonical_law, art_no)
            if cite_key in seen_citations:
                continue
            seen_citations.add(cite_key)

            lock_key = f"{canonical_law}#{art_no}"
            if lock_key in locked_articles:
                info = locked_articles[lock_key]
                locked_verified.append(
                    {
                        "canonical_law": canonical_law,
                        "article_no": art_no,
                        "raw_citation": match.group(0),
                        "finding_id": fid,
                        "lock_status": "verified_local_lock",
                        "topic": info.get("topic"),
                        "verified_at": info.get("verified_at"),
                    }
                )
            else:
                delta_queue.append(
                    {
                        "canonical_law": canonical_law,
                        "article_no": art_no,
                        "raw_citation": match.group(0),
                        "finding_id": fid,
                        "lock_status": "needs_yuandian_delta_check",
                    }
                )

    return {
        "errors": errors,
        "lock_hit_count": len(locked_verified),
        "delta_unverified_count": len(delta_queue),
        "locked_verified": locked_verified,
        "needs_yuandian_delta_check": delta_queue,
    }
