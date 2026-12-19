#!/usr/bin/env python3
"""Single-command deterministic pre-review context compiler for One-Contract.

Combines source-mapped DOCX extraction, source comment & revision inventory,
clause reference indexing, deterministic commercial/legal pre-scanners
(uppercase/Arabic amount checks, broken internal cross-references, party/deposit
term consistency, statutory/redline signal locators, attachment cross-check),
and v2 contract routing + catalog role/scene resolution in one fast pass.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import re
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import defusedxml.ElementTree as ET

SKILL_ROOT = Path(__file__).resolve().parents[2]
if str(SKILL_ROOT) not in sys.path:
    sys.path.insert(0, str(SKILL_ROOT))

from scripts.docx_engine.quality_gate import W, inspect_docx
from scripts.docx_engine.revision_views import REVISION_TAGS, _safe_extract
from scripts.docx_engine.reviewer import ContractReviewer
from scripts.knowledge.route_enterprise_contract import load_taxonomy, route as route_contract
from scripts.knowledge.select_active_assets import (
    load as load_knowledge_json,
    load_active_traits,
    project_agent_compact_assets,
    select_assets,
)
from scripts.review.comment_targets import load_source_comments, orphan_comments
from scripts.review.delivery_checks import (
    _normalize_number,
    contract_references,
    inspect_view,
    source_clause_references,
)

W14 = "http://schemas.microsoft.com/office/word/2010/wordml"

_CN_DIGITS = {
    "零": 0, "〇": 0,
    "壹": 1, "一": 1,
    "贰": 2, "貳": 2, "二": 2, "两": 2,
    "叁": 3, "參": 3, "三": 3,
    "肆": 4, "四": 4,
    "伍": 5, "五": 5,
    "陆": 6, "陸": 6, "六": 6,
    "柒": 7, "七": 7,
    "捌": 8, "八": 8,
    "玖": 9, "九": 9,
}
_CN_SMALL_UNITS = {"拾": 10, "十": 10, "佰": 100, "百": 100, "仟": 1000, "千": 1000}
_CN_BIG_UNITS = {"万": 10_000, "萬": 10_000, "亿": 100_000_000, "億": 100_000_000}

_PAIRED_AMOUNT_FWD_RE = re.compile(
    r"(?:人民币|RMB)?\s*([零〇壹贰貳叁參肆伍陆陸柒捌玖拾佰仟万萬亿億]+(?:圆|元)"
    r"(?:[零〇壹贰貳叁參肆伍陆陸柒捌玖]+角)?(?:[零〇壹贰貳叁參肆伍陆陸柒捌玖]+分)?(?:整|正)?)"
    r"[^。；\n]{0,28}?(?:[（(]\s*(?:小写\s*[:：]?\s*)?(?:人民币|RMB|¥|￥)?\s*"
    r"(\d[\d,]*(?:\.\d+)?)\s*(万|亿)?\s*元?\s*[）)])"
)
_PAIRED_AMOUNT_REV_RE = re.compile(
    r"(?:人民币|RMB|¥|￥)\s*(\d[\d,]*(?:\.\d+)?)\s*(万|亿)?\s*元?"
    r"[^。；\n]{0,28}?[（(]\s*(?:大写\s*[:：]?\s*)?(?:人民币)?\s*"
    r"([零〇壹贰貳叁參肆伍陆陸柒捌玖拾佰仟万萬亿億]+(?:圆|元)"
    r"(?:[零〇壹贰貳叁參肆伍陆陸柒捌玖]+角)?(?:[零〇壹贰貳叁參肆伍陆陸柒捌玖]+分)?(?:整|正)?)\s*[）)]"
)

_DIRECT_ROLE_MAP = {
    "buyer": "buyer",
    "买方": "buyer",
    "采购方": "buyer",
    "采购人": "buyer",
    "客户": "buyer",
    "委托方": "buyer",
    "委托人": "buyer",
    "发包人": "buyer",
    "发包方": "buyer",
    "定作人": "buyer",
    "承租方": "buyer",
    "承租人": "buyer",
    "被许可方": "buyer",
    "supplier": "supplier",
    "卖方": "supplier",
    "供方": "supplier",
    "供应商": "supplier",
    "服务方": "supplier",
    "服务商": "supplier",
    "受托方": "supplier",
    "受托人": "supplier",
    "承包人": "supplier",
    "承包方": "supplier",
    "承揽人": "supplier",
    "出租方": "supplier",
    "出租人": "supplier",
    "许可方": "supplier",
    "transferor": "transferor",
    "转让方": "transferor",
    "出让方": "transferor",
    "原股东": "transferor",
    "transferee": "transferee",
    "受让方": "transferee",
    "投资方": "transferee",
    "收购方": "transferee",
    "target_company": "target_company",
    "目标公司": "target_company",
    "标的公司": "target_company",
    "other_shareholder": "other_shareholder",
    "其他股东": "other_shareholder",
    "employer": "employer",
    "用人单位": "employer",
    "聘用方": "employer",
    "employee": "employee",
    "劳动者": "employee",
    "员工": "employee",
    "受聘人": "employee",
}

_PARTY_HEADER_RE = re.compile(
    r"^\s*(甲方|乙方|丙方)\s*(?:[（(]\s*([^）)]{1,16})\s*[）)])?\s*[:：]\s*(.+?)\s*$"
)


def _infer_contract_title(non_empty_paras: list[dict[str, Any]], fallback_stem: str) -> str:
    meta_prefix_re = re.compile(
        r"^\s*(?:合同编号|协议编号|编号|项目编号|档案编号|密级|保密等级|版本|版本号|签署日期|签署地点|日期)\s*[:：]"
    )
    title_keyword_re = re.compile(r"(?:合同|协议|契约|备忘录|确认书|意向书|订单|采购单|章程|函)\s*$")
    candidates: list[str] = []
    for p in non_empty_paras[:12]:
        line = p["accepted_text"].strip()
        if not line or len(line) > 64 or meta_prefix_re.match(line) or _PARTY_HEADER_RE.match(line):
            continue
        if title_keyword_re.search(line):
            return line
        candidates.append(line)
    return candidates[0] if candidates else fallback_stem

_REDLINE_SIGNALS = (
    ("PLAINTIFF_FORUM_CLAUSE", r"原告所在地|起诉方所在地|守约方所在地.*法院", "约定原告/起诉方所在地管辖，易触发管辖约定不明或不对等争议"),
    ("VAGUE_JURISDICTION", r"有管辖权的人民法院", "仅写“有管辖权的人民法院”等同未约定专属协议管辖，退回法定管辖"),
    ("BACK_TO_BACK_PAYMENT", r"背靠背|收到(?:上游|业主|发包人|第三方).*款项后.*支付", "存在背靠背付款条件，须核查付款确定性与中小企业账款合规风险"),
    ("BLANKET_LIABILITY_EXEMPTION", r"不承担任何(?:法律)?责任|概不负责|免除全部责任", "存在概括免责表述，可能触及《民法典》第五百零六条免责条款效力边界"),
    ("AUTO_RENEWAL_SIGNAL", r"自动续期|自动顺延|自动延续", "存在自动续期机制，须核查退出通知窗口期与价格重谈机制"),
    ("BROAD_IP_LICENSE_SIGNAL", r"(?:永久|不可撤销).{0,16}(?:免费|无偿).{0,16}(?:许可|授权)", "存在宽泛永久/不可撤销免费授权条款，须逐项核对权利要件"),
)


def parse_chinese_currency(expr: str) -> float | None:
    """Parse Chinese financial uppercase currency strings into float yuan."""
    if not any(ch in expr for ch in "壹贰貳叁參肆伍陆陸柒捌玖拾佰仟"):
        return None
    if "圆" in expr:
        int_part, frac_part = expr.split("圆", 1)
    elif "元" in expr:
        int_part, frac_part = expr.split("元", 1)
    else:
        return None

    total = 0
    section = 0
    current = 0
    for ch in int_part:
        if ch in _CN_DIGITS:
            current = _CN_DIGITS[ch]
        elif ch in _CN_SMALL_UNITS:
            unit = _CN_SMALL_UNITS[ch]
            section += (current or 1) * unit
            current = 0
        elif ch in _CN_BIG_UNITS:
            section += current
            current = 0
            big = _CN_BIG_UNITS[ch]
            if big == 100_000_000:
                total = (total + section) * big
            else:
                total += section * big
            section = 0
    integer_val = float(total + section + current)

    frac_val = 0.0
    jiao_match = re.search(r"([零〇壹贰貳叁參肆伍陆陸柒捌玖])角", frac_part)
    fen_match = re.search(r"([零〇壹贰貳叁參肆伍陆陸柒捌玖])分", frac_part)
    if jiao_match:
        frac_val += _CN_DIGITS[jiao_match.group(1)] * 0.1
    if fen_match:
        frac_val += _CN_DIGITS[fen_match.group(1)] * 0.01
    return round(integer_val + frac_val, 2)


def _parse_arabic_currency(num_str: str, unit_suffix: str | None) -> float:
    val = float(num_str.replace(",", ""))
    if unit_suffix == "万":
        val *= 10_000.0
    elif unit_suffix == "亿":
        val *= 100_000_000.0
    return round(val, 2)


def _scan_amounts(paragraphs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for para in paragraphs:
        text = para["accepted_text"]
        para_id = para["para_id"]
        pairs: list[tuple[str, str, str | None]] = []
        for m in _PAIRED_AMOUNT_FWD_RE.finditer(text):
            pairs.append((m.group(1), m.group(2), m.group(3)))
        for m in _PAIRED_AMOUNT_REV_RE.finditer(text):
            pairs.append((m.group(3), m.group(1), m.group(2)))
        for cn_raw, ar_raw, ar_unit in pairs:
            key = (para_id, cn_raw, f"{ar_raw}{ar_unit or ''}")
            if key in seen:
                continue
            seen.add(key)
            cn_val = parse_chinese_currency(cn_raw)
            if cn_val is None:
                continue
            ar_val = _parse_arabic_currency(ar_raw, ar_unit)
            matched = abs(cn_val - ar_val) < 0.005
            checks.append(
                {
                    "para_id": para_id,
                    "status": "match" if matched else "mismatch",
                    "code": "AMOUNT_OK" if matched else "AMOUNT_UPPER_LOWER_MISMATCH",
                    "chinese_text": cn_raw,
                    "chinese_value": cn_val,
                    "arabic_text": f"{ar_raw}{ar_unit or ''}",
                    "arabic_value": ar_val,
                }
            )
    return checks


def _extract_source_mapped_paragraphs(unpacked_root: Path) -> tuple[list[dict[str, Any]], int, set[str]]:
    """Extract ordered body & table paragraphs using ContractReviewer's exact accepted-text semantics."""
    doc_xml = unpacked_root / "word" / "document.xml"
    et_root = ET.fromstring(doc_xml.read_bytes())
    body = et_root.find(f"{{{W}}}body")

    # Build ordered structural location list matching getElementsByTagName("w:p") DFS order
    locations: list[tuple[str, str | None, set[str], bool]] = []
    table_count = 0

    def walk_container(elem, prefix: str) -> None:
        nonlocal table_count
        t_idx = 0
        for child in elem:
            if child.tag == f"{{{W}}}p":
                xml_pid = child.attrib.get(f"{{{W14}}}paraId")
                cids: set[str] = set()
                has_rev = False
                for node in child.iter():
                    local = node.tag.rsplit("}", 1)[-1]
                    if f"w:{local}" in REVISION_TAGS:
                        has_rev = True
                    if local in {"commentRangeStart", "commentRangeEnd", "commentReference"}:
                        cid = node.attrib.get(f"{{{W}}}id")
                        if cid is not None:
                            cids.add(cid)
                locations.append((prefix, xml_pid, cids, has_rev))
            elif child.tag == f"{{{W}}}tbl":
                cur_tbl = table_count
                table_count += 1
                t_idx += 1
                for r_idx, tr in enumerate(child.findall(f"{{{W}}}tr")):
                    for c_idx, tc in enumerate(tr.findall(f"{{{W}}}tc")):
                        walk_container(tc, f"table[{cur_tbl}].row[{r_idx}].cell[{c_idx}]")

    if body is not None:
        walk_container(body, "body")

    # Collect revision authors across document.xml
    rev_authors: set[str] = set()
    for node in et_root.iter():
        local = node.tag.rsplit("}", 1)[-1]
        if f"w:{local}" in REVISION_TAGS:
            author = node.attrib.get(f"{{{W}}}author")
            if author:
                rev_authors.add(author)

    with contextlib.redirect_stdout(sys.stderr):
        reviewer = ContractReviewer(unpacked_root, author="预处理只读", initials="PR")
    xml_editor = reviewer.doc["word/document.xml"]
    dom_paragraphs = xml_editor.dom.getElementsByTagName("w:p")

    paragraphs: list[dict[str, Any]] = []
    for idx, dom_p in enumerate(dom_paragraphs):
        accepted_text = reviewer._get_accepted_text(dom_p)
        raw_text = xml_editor._get_element_text(dom_p)
        loc, xml_pid, cids, has_rev = (
            locations[idx] if idx < len(locations) else ("body", None, set(), False)
        )
        entry: dict[str, Any] = {
            "para_id": f"P{idx + 1:03d}",
            "index": idx,
            "location": loc,
            "accepted_text": accepted_text,
        }
        if raw_text != accepted_text:
            entry["raw_text"] = raw_text
        if xml_pid:
            entry["xml_para_id"] = xml_pid
        if has_rev:
            entry["has_revisions"] = True
        if cids:
            entry["comment_ids"] = sorted(cids, key=lambda x: int(x) if x.isdigit() else x)
        paragraphs.append(entry)
    return paragraphs, table_count, rev_authors


def _defined_clause_headings(paragraphs: list[dict[str, Any]]) -> tuple[set[str], list[str]]:
    """Collect clause numbers actually defined at paragraph starts (as opposed to body mentions)."""
    refs: set[str] = set()
    labels: list[str] = []
    head_di_re = re.compile(r"^\s*(第\s*([0-9]+(?:[.．][0-9]+)*|[一二三四五六七八九十百千〇零]+)\s*条)")
    head_num_re = re.compile(r"^\s*(\d+(?:[.．]\d+)*)(?![\d.．])(?:[、．.\[【（(]|\s|(?=[\u4e00-\u9fff]))")
    head_cn_re = re.compile(r"^\s*([一二三四五六七八九十百千〇零]+)、")
    for p in paragraphs:
        txt = p["accepted_text"]
        m_di = head_di_re.match(txt)
        if m_di:
            refs.add(_normalize_number(m_di.group(2)))
            if m_di.group(1) not in labels:
                labels.append(m_di.group(1))
            continue
        m_num = head_num_re.match(txt)
        if m_num:
            refs.add(_normalize_number(m_num.group(1)))
            if m_num.group(1) not in labels:
                labels.append(m_num.group(1))
            continue
        m_cn = head_cn_re.match(txt)
        if m_cn:
            refs.add(_normalize_number(m_cn.group(1)))
            label = f"{m_cn.group(1)}、"
            if label not in labels:
                labels.append(label)
    return refs, labels


def _resolve_role_and_catalog(
    *,
    raw_role: str,
    party_headers: list[dict[str, str]],
    primary_type_id: str,
    full_text: str,
) -> tuple[str, list[str], list[str]]:
    modules = [
        m
        for m in load_knowledge_json("module_catalog.json").get("assets", [])
        if m.get("approval_status") == "active"
        and m.get("activation_status") == "active"
        and primary_type_id in set(m.get("type_ids", [m.get("type_id")]))
    ]
    available_roles = sorted({r for m in modules for r in m.get("roles", []) if r})
    available_scenes = sorted({s for m in modules for s in m.get("scene_tags", []) if s})

    cleaned_role = (raw_role or "").strip()
    if cleaned_role in _DIRECT_ROLE_MAP:
        candidate = _DIRECT_ROLE_MAP[cleaned_role]
        if not available_roles or candidate in available_roles or "any" in available_roles:
            return candidate, available_roles, available_scenes

    # Resolve 甲方 / 乙方 via party header parenthetical role or contract domain defaults
    if cleaned_role in {"甲方", "乙方", "丙方"}:
        for header in party_headers:
            if header["party"] == cleaned_role and header.get("alias"):
                for token, mapped in _DIRECT_ROLE_MAP.items():
                    if token in header["alias"]:
                        return mapped, available_roles, available_scenes
        # Fallback heuristics by contract type family & body text
        non_any_roles = [r for r in available_roles if r != "any"]
        if {"transferor", "transferee"}.issubset(set(non_any_roles)):
            if re.search(r"甲方.{0,12}(?:将其|持有|转让给乙方)", full_text):
                return ("transferor" if cleaned_role == "甲方" else "transferee"), available_roles, available_scenes
            return ("transferee" if cleaned_role == "乙方" else "transferor"), available_roles, available_scenes
        if {"employer", "employee"}.issubset(set(non_any_roles)):
            return ("employer" if cleaned_role == "甲方" else "employee"), available_roles, available_scenes
        if {"buyer", "supplier"}.intersection(set(non_any_roles)):
            if re.search(r"乙方.{0,16}(?:委托甲方|向甲方采购)", full_text):
                return ("supplier" if cleaned_role == "甲方" else "buyer"), available_roles, available_scenes
            return ("buyer" if cleaned_role == "甲方" else "supplier"), available_roles, available_scenes

    return (cleaned_role or "unknown"), available_roles, available_scenes


def _detect_orthogonal_traits(non_empty_paras: list[dict[str, Any]], our_role: str) -> list[dict[str, Any]]:
    """Detect cross-domain active orthogonal trait mixins triggered by contract text signals."""
    detected: list[dict[str, Any]] = []
    for trait in load_active_traits():
        roles = set(trait.get("roles", []))
        if roles and "any" not in roles and our_role not in {"", "unknown", "mixed"} and our_role not in roles:
            continue
        keywords = [str(kw).strip() for kw in trait.get("signal_keywords", []) if str(kw).strip()]
        if not keywords:
            continue
        matched_paras: list[str] = []
        matched_signals: list[str] = []
        for p in non_empty_paras:
            txt = p["accepted_text"]
            for kw in keywords:
                if kw.lower() in txt.lower():
                    if p["para_id"] not in matched_paras:
                        matched_paras.append(p["para_id"])
                    if kw not in matched_signals:
                        matched_signals.append(kw)
        if matched_signals:
            detected.append(
                {
                    "trait_id": trait["trait_id"],
                    "name": trait.get("name", trait["trait_id"]),
                    "matched_para_ids": matched_paras[:8],
                    "matched_signals": matched_signals,
                }
            )
    return detected


def prepare_case(
    docx_path: str | Path,
    *,
    our_role: str = "unknown",
    title_override: str = "",
    legacy_type: str = "",
    scene_tags: list[str] | None = None,
    trait_ids: list[str] | None = None,
    auto_select_assets: bool = True,
) -> dict[str, Any]:
    path = Path(docx_path).resolve()
    raw_bytes = path.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()

    pkg_inspection = inspect_docx(path)
    accepted_view = inspect_view(path, "accept")
    source_refs, available_labels = source_clause_references(accepted_view)

    with tempfile.TemporaryDirectory(prefix="one-contract-prep-") as tmp_dir:
        unpacked = Path(tmp_dir) / "unpacked"
        with zipfile.ZipFile(path, "r") as archive:
            _safe_extract(archive, unpacked)
        paragraphs, table_count, rev_authors = _extract_source_mapped_paragraphs(unpacked)
        src_comments = load_source_comments(unpacked)
        orphans = orphan_comments(src_comments)

    non_empty_paras = [p for p in paragraphs if p["accepted_text"].strip()]
    inferred_title = title_override.strip() or _infer_contract_title(non_empty_paras, path.stem)

    party_headers: list[dict[str, str]] = []
    for p in non_empty_paras[:35]:
        m = _PARTY_HEADER_RE.match(p["accepted_text"])
        if m:
            party_headers.append(
                {
                    "para_id": p["para_id"],
                    "party": m.group(1),
                    "alias": (m.group(2) or "").strip(),
                    "entity_name": m.group(3).strip(),
                }
            )

    full_body_text = "\n".join(p["accepted_text"] for p in non_empty_paras)

    # 1) Deterministic amount upper/lower checks
    amount_checks = _scan_amounts(non_empty_paras)

    # 2) Deterministic broken internal cross-references (against actual defined clause headings)
    defined_heading_refs, defined_heading_labels = _defined_clause_headings(non_empty_paras)
    broken_xrefs: list[dict[str, str]] = []
    if defined_heading_refs:
        for p in non_empty_paras:
            for ref in dict.fromkeys(contract_references(p["accepted_text"])):
                if _normalize_number(ref) not in defined_heading_refs:
                    broken_xrefs.append(
                        {
                            "para_id": p["para_id"],
                            "code": "BROKEN_INTERNAL_REFERENCE",
                            "reference": ref,
                            "snippet": p["accepted_text"][:120],
                        }
                    )

    # 3) Term consistency checks (定金/订金 & party term mixing)
    term_issues: list[dict[str, Any]] = []
    dingjin_paras = [p["para_id"] for p in non_empty_paras if "定金" in p["accepted_text"]]
    dingjin2_paras = [p["para_id"] for p in non_empty_paras if "订金" in p["accepted_text"]]
    if dingjin_paras and dingjin2_paras:
        term_issues.append(
            {
                "code": "DEPOSIT_TERM_MIXED",
                "message": "全文同时出现“定金”（担保罚则）与“订金”（预付款性质），须核实真实意思并统一表述",
                "dingjin_para_ids": dingjin_paras,
                "prepayment_dingjin_para_ids": dingjin2_paras,
            }
        )
    has_jia_yi = any("甲方" in p["accepted_text"] or "乙方" in p["accepted_text"] for p in non_empty_paras)
    defined_aliases = {h["alias"] for h in party_headers if h.get("alias")}
    for alt_pair in (("买方", "卖方"), ("采购方", "供应商"), ("委托方", "受托方"), ("发包人", "承包人")):
        if has_jia_yi and any(
            term in full_body_text and term not in defined_aliases for term in alt_pair
        ):
            term_issues.append(
                {
                    "code": "PARTY_ALIAS_UNANCHORED",
                    "terms": list(alt_pair),
                    "message": f"正文使用了 {alt_pair} 称谓，但首部主体定义未显式括号锚定对应甲/乙方",
                }
            )

    # 4) Statutory & redline signal locators
    signals: list[dict[str, str]] = []
    for p in non_empty_paras:
        for code, pattern, note in _REDLINE_SIGNALS:
            if re.search(pattern, p["accepted_text"]):
                signals.append(
                    {
                        "para_id": p["para_id"],
                        "code": code,
                        "note": note,
                        "snippet": p["accepted_text"][:120],
                    }
                )

    # 5) Attachment mention vs attachment heading check
    mentioned_attachments: list[str] = []
    heading_attachments: set[str] = set()
    att_re = re.compile(r"附件[一二三四五六七八九十\d]+")
    att_head_re = re.compile(r"^\s*(附件[一二三四五六七八九十\d]+)(?:[\s:：、.—\-]|$)")
    for p in non_empty_paras:
        txt = p["accepted_text"]
        hm = att_head_re.match(txt)
        if hm:
            heading_attachments.add(hm.group(1))
        for m in att_re.finditer(txt):
            tok = m.group(0)
            if tok not in mentioned_attachments:
                mentioned_attachments.append(tok)
    missing_attachments = [a for a in mentioned_attachments if a not in heading_attachments]

    # 6) Headers / footers separated from body
    headers_footers = {
        part_name: lines
        for part_name, lines in accepted_view["paragraphs"].items()
        if part_name != "word/document.xml" and any(line.strip() for line in lines)
    }

    # 7) Routing & catalog role/scene resolution
    taxonomy = load_taxonomy()
    preliminary_route = route_contract(
        title=inferred_title,
        legacy_type=legacy_type,
        our_role=our_role or "unknown",
        transaction_structure=full_body_text[:600],
        scene_tags=list(scene_tags or []),
        taxonomy=taxonomy,
    )
    resolved_role, available_roles, available_scenes = _resolve_role_and_catalog(
        raw_role=our_role,
        party_headers=party_headers,
        primary_type_id=preliminary_route["primary_type_id"],
        full_text=full_body_text[:1500],
    )
    final_route = route_contract(
        title=inferred_title,
        legacy_type=legacy_type,
        our_role=resolved_role,
        transaction_structure=full_body_text[:600],
        scene_tags=list(scene_tags or available_scenes),
        taxonomy=taxonomy,
    )

    detected_traits = _detect_orthogonal_traits(non_empty_paras, resolved_role)
    effective_trait_ids = sorted(
        {*(trait_ids or []), *(t["trait_id"] for t in detected_traits)}
    )

    active_assets_compact = None
    effective_scenes = list(scene_tags) if scene_tags else (available_scenes or final_route["scene_tags"])
    if (
        auto_select_assets
        and resolved_role not in {"", "unknown", "mixed"}
        and final_route["primary_type_id"]
    ):
        raw_selection = select_assets(
            primary_type_id=final_route["primary_type_id"],
            secondary_type_ids=final_route["secondary_type_ids"],
            our_role=resolved_role,
            scene_tags=effective_scenes,
            classification_status=final_route["classification_status"],
            confirmed_domain_code=final_route["primary_domain_code"]
            if final_route["classification_status"] in {"high", "medium"}
            else "",
            trait_ids=effective_trait_ids,
        )
        active_assets_compact = project_agent_compact_assets(raw_selection)

    orphan_ids = {item.comment_id for item in orphans}
    return {
        "schema_version": "prepare-case-1.0",
        "document_overview": {
            "file_name": path.name,
            "sha256": sha256,
            "inferred_title": inferred_title,
            "package_status": pkg_inspection["status"],
            "paragraph_count": len(paragraphs),
            "non_empty_paragraph_count": len(non_empty_paras),
            "table_count": table_count,
            "header_footer_part_count": len(headers_footers),
            "existing_revision_count": pkg_inspection["metrics"]["revision_count"],
            "existing_revision_authors": sorted(rev_authors),
            "source_comment_count": len(src_comments),
            "orphan_comment_count": len(orphans),
            "party_headers": party_headers,
        },
        "routing_and_catalog": {
            "input_our_role": our_role,
            "resolved_catalog_role": resolved_role,
            "available_roles_for_primary_type": available_roles,
            "available_scene_tags": available_scenes,
            "detected_traits": detected_traits,
            "router_initial": final_route,
        },
        "available_clause_references": {
            "defined_headings": defined_heading_labels,
            "labels": available_labels,
            "normalized_numbers": sorted(source_refs),
        },
        "deterministic_prescan": {
            "amount_checks": amount_checks,
            "broken_cross_references": broken_xrefs,
            "term_consistency": term_issues,
            "statutory_and_redline_signals": signals,
            "attachment_check": {
                "mentioned": mentioned_attachments,
                "headings_present": sorted(heading_attachments),
                "missing_headings": missing_attachments,
            },
        },
        "source_comments": [
            dict(item.as_dict(), is_orphan=(item.comment_id in orphan_ids))
            for item in src_comments
        ],
        "headers_footers": headers_footers,
        "paragraphs": paragraphs,
        "active_assets_compact": active_assets_compact,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Single-command deterministic pre-review context compiler for DOCX contracts."
    )
    parser.add_argument("--input", required=True, type=Path, help="Source contract .docx path")
    parser.add_argument("--our-role", default="unknown", help="Party role (e.g. 甲方/乙方/采购方/buyer/supplier)")
    parser.add_argument("--title", default="", help="Optional explicit contract title override")
    parser.add_argument("--legacy-type", default="", help="Optional broad contract category")
    parser.add_argument("--scene-tag", action="append", default=[], help="Optional scene tags")
    parser.add_argument("--trait-id", action="append", default=[], help="Optional explicit cross-domain trait IDs")
    parser.add_argument(
        "--no-auto-assets",
        action="store_true",
        help="Skip auto-selecting agent-compact active knowledge assets",
    )
    parser.add_argument("--out", type=Path, default=None, help="Optional output JSON path")
    args = parser.parse_args()

    bundle = prepare_case(
        args.input,
        our_role=args.our_role,
        title_override=args.title,
        legacy_type=args.legacy_type,
        scene_tags=args.scene_tag,
        trait_ids=args.trait_id,
        auto_select_assets=not args.no_auto_assets,
    )
    rendered = json.dumps(bundle, ensure_ascii=False, indent=2) + "\n"
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
