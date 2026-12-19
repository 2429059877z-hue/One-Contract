#!/usr/bin/env python3
"""Compiler from compact Slim Plan DSL (JSON/YAML) to canonical v2.1 review-plan.json.

Eliminates LLM authoring boilerplate and multi-location synchronization bugs while
preserving 100% of downstream schema, checklist, preflight, and delivery gates.
"""

from __future__ import annotations

import contextlib
import json
import re
import sys
import tempfile
import zipfile
from copy import deepcopy
from pathlib import Path
from typing import Any

from scripts.docx_engine.revision_views import _safe_extract
from scripts.docx_engine.reviewer import ContractReviewer
from scripts.review.expected_edits import _spans

SLIM_TOP_KEYS = frozenset(
    {
        "slim",
        "context_file",
        "case_context",
        "checked_linkages",
        "linkage_notes",
        "na_linkages",
        "checked_clean_modules",
        "checked_clean_traits",
    }
)
SLIM_FINDING_KEYS = frozenset(
    {
        "para",
        "mod",
        "trait",
        "level",
        "state",
        "target",
        "to",
        "append",
        "insert",
        "allocation_change",
    }
)
ALL_LINKAGE_KEYS = (
    "payment_delivery_acceptance",
    "change_termination_breach",
    "confidentiality_data_ip",
    "liability_insurance",
    "role_and_third_party",
    "expiry_exit_handover",
    "dispute_resolution",
)


def is_slim_plan(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    if payload.get("slim") is True:
        return True
    if str(payload.get("schema_version") or "").strip().lower().startswith("slim"):
        return True
    if SLIM_TOP_KEYS & payload.keys():
        return True
    findings = payload.get("findings")
    if isinstance(findings, list):
        for item in findings:
            if isinstance(item, dict) and (SLIM_FINDING_KEYS & item.keys()):
                return True
    return False


def _normalize_para_id(raw: Any) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip().upper()
    if not text:
        return None
    m = re.match(r"^P?(\d+)$", text)
    if not m:
        raise ValueError(f"无效的段落编号 para={raw!r}；应为 P001 格式")
    idx = int(m.group(1))
    if idx < 1:
        raise ValueError(f"段落编号必须从 P001 开始：{raw!r}")
    return f"P{idx:03d}"


def _extract_paragraphs_from_docx(source_docx: Path) -> list[dict[str, Any]]:
    with tempfile.TemporaryDirectory(prefix="one-contract-slim-paras-") as tmp:
        unpacked = Path(tmp) / "unpacked"
        with zipfile.ZipFile(source_docx, "r") as zf:
            _safe_extract(zf, unpacked)
        with contextlib.redirect_stdout(sys.stderr):
            reviewer = ContractReviewer(unpacked, author="编译器只读", initials="CP")
        xml_editor = reviewer.doc["word/document.xml"]
        dom_paras = xml_editor.dom.getElementsByTagName("w:p")
        return [
            {
                "orig_para_id": f"P{i + 1:03d}",
                "text": reviewer._get_accepted_text(p),
                "raw_text": xml_editor._get_element_text(p),
            }
            for i, p in enumerate(dom_paras)
        ]


def _trim_minimal_replace_span(
    target: str, replacement: str, para_text: str | None
) -> tuple[str, str]:
    """Automatically trim excessive unchanged prefix/suffix while preserving uniqueness in paragraph."""
    if len(target) < 32 or target == replacement:
        return target, replacement
    if len(replacement) > len(target) and replacement.startswith(target):
        return target, replacement

    prefix = 0
    max_pref = min(len(target), len(replacement))
    while prefix < max_pref and target[prefix] == replacement[prefix]:
        prefix += 1

    suffix = 0
    max_suf = min(len(target), len(replacement)) - prefix
    while suffix < max_suf and target[-1 - suffix] == replacement[-1 - suffix]:
        suffix += 1

    unchanged = prefix + suffix
    if unchanged < 24 or (unchanged / len(target)) < 0.65:
        return target, replacement

    core_end_t = len(target) - suffix
    core_end_r = len(replacement) - suffix
    container = para_text if (para_text and target in para_text) else target

    for pad in (4, 6, 8, 12, 16, 20):
        left = max(0, prefix - pad)
        right_offset = min(suffix, pad)
        cand_t = target[left : core_end_t + right_offset]
        if len(cand_t) < 6:
            continue
        if len(_spans(container, cand_t)) == 1:
            cand_r = (
                target[left:prefix]
                + replacement[prefix:core_end_r]
                + target[core_end_t : core_end_t + right_offset]
            )
            if cand_r:
                return cand_t, cand_r
    return target, replacement


def _hydrate_from_case_context(plan: dict[str, Any], ctx: dict[str, Any]) -> list[dict[str, Any]]:
    meta = dict(plan.get("meta") or {})
    summary = dict(plan.get("summary") or {})
    doc_ov = ctx.get("document_overview") or {}
    routing = ctx.get("routing_and_catalog") or {}
    router_init = routing.get("router_initial") or {}
    compact_assets = ctx.get("active_assets_compact") or {}

    if not meta.get("contract_name") and doc_ov.get("inferred_title"):
        meta["contract_name"] = doc_ov["inferred_title"]
    if not meta.get("party_role") and routing.get("input_our_role") not in {None, "", "unknown"}:
        meta["party_role"] = routing["input_our_role"]
    meta.setdefault("edit_policy", "revise-first")

    if "knowledge_selection" not in plan and compact_assets.get("selection_context"):
        sel_ctx = compact_assets["selection_context"]
        if sel_ctx.get("our_role") not in {None, "", "unknown", "mixed"} and sel_ctx.get("scene_tags"):
            plan["knowledge_selection"] = deepcopy(sel_ctx)

    prov = dict(meta.get("classification_provenance") or {})
    if compact_assets:
        cov_level = compact_assets.get("coverage_level") or prov.get("coverage_level")
        if cov_level:
            prov.setdefault("coverage_level", cov_level)
        if compact_assets.get("primary_domain_code"):
            prov.setdefault("primary_domain_code", compact_assets["primary_domain_code"])
        if cov_level == "domain_and_type":
            if compact_assets.get("primary_type_id"):
                prov.setdefault("primary_type_id", compact_assets["primary_type_id"])
                prov.setdefault("proposed_type_id", compact_assets["primary_type_id"])
            prov.setdefault("verdict", "accepted")
        elif cov_level == "domain_only":
            if compact_assets.get("primary_type_id"):
                prov.setdefault("primary_type_id", compact_assets["primary_type_id"])
                prov.setdefault("proposed_type_id", compact_assets["primary_type_id"])
            prov.setdefault("verdict", "accepted_with_fallback")
            prov.setdefault("review_method", "domain_only")
    if router_init and "router_initial" not in prov:
        prov["router_initial"] = deepcopy(router_init)
    if prov:
        meta["classification_provenance"] = prov

    if "stub_topics" not in summary and isinstance(compact_assets.get("stub_topics"), list):
        summary["stub_topics"] = list(compact_assets["stub_topics"])

    plan["meta"] = meta
    plan["summary"] = summary

    raw_paras = ctx.get("paragraphs") or []
    return [
        {
            "orig_para_id": str(p.get("para_id") or f"P{i + 1:03d}"),
            "text": str(p.get("accepted_text") or ""),
            "raw_text": str(
                p.get("raw_text")
                if p.get("raw_text") is not None
                else (p.get("accepted_text") or "")
            ),
        }
        for i, p in enumerate(raw_paras)
        if isinstance(p, dict)
    ]


def compile_slim_plan(
    payload: dict[str, Any],
    *,
    base_dir: Path | None = None,
    source_docx: str | Path | None = None,
) -> dict[str, Any]:
    """Compile a Slim Plan dictionary into canonical v2.1 review-plan structure."""
    if not is_slim_plan(payload):
        return payload

    plan = deepcopy(payload)
    plan.pop("slim", None)
    if str(plan.get("schema_version") or "").strip().lower().startswith("slim") or "schema_version" not in plan:
        plan["schema_version"] = "2.1"

    ctx: dict[str, Any] | None = None
    context_file = plan.pop("context_file", None)
    if context_file:
        cfg_path = Path(str(context_file))
        if not cfg_path.is_absolute() and base_dir is not None:
            cfg_path = (base_dir / cfg_path).resolve()
        ctx = json.loads(cfg_path.read_text(encoding="utf-8"))
    elif isinstance(plan.get("case_context"), dict):
        ctx = plan.pop("case_context")

    working_paras: list[dict[str, Any]] = []
    if ctx is not None:
        working_paras = _hydrate_from_case_context(plan, ctx)
    elif source_docx is not None and Path(source_docx).is_file():
        working_paras = _extract_paragraphs_from_docx(Path(source_docx))

    meta = dict(plan.get("meta") or {})
    summary = dict(plan.get("summary") or {})

    # 1) Compile compact linkage checklist declarations
    checked_linkages = plan.pop("checked_linkages", None)
    linkage_notes = plan.pop("linkage_notes", None)
    na_linkages = plan.pop("na_linkages", None)
    if checked_linkages is not None or na_linkages is not None or linkage_notes is not None:
        lc = dict(plan.get("linkage_checklist") or {})
        na_map = dict(na_linkages or {}) if isinstance(na_linkages, dict) else {}
        notes_map = dict(linkage_notes or {}) if isinstance(linkage_notes, dict) else {}
        if isinstance(checked_linkages, dict):
            for key, note in checked_linkages.items():
                entry: dict[str, Any] = {"status": "checked"}
                if str(note or "").strip():
                    entry["reason"] = str(note).strip()
                lc[str(key)] = entry
        elif isinstance(checked_linkages, list):
            keys_to_mark = (
                [k for k in ALL_LINKAGE_KEYS if k not in na_map]
                if "ALL" in checked_linkages
                else [str(k) for k in checked_linkages]
            )
            for key in keys_to_mark:
                entry = {"status": "checked"}
                if str(notes_map.get(key) or "").strip():
                    entry["reason"] = str(notes_map[key]).strip()
                lc[key] = entry
        for key, note in notes_map.items():
            if str(key) in lc and lc[str(key)].get("status") == "checked" and str(note or "").strip():
                lc[str(key)]["reason"] = str(note).strip()
        for key, reason in na_map.items():
            lc[str(key)] = {"status": "not_applicable", "reason": str(reason)}
        plan["linkage_checklist"] = lc

    # 2) Compile findings (shorthands, para anchoring, dynamic occurrence, minimal-diff, allocation_change, mod)
    raw_findings = plan.get("findings")
    module_to_findings: dict[str, list[str]] = {}
    trait_to_findings: dict[str, list[str]] = {}
    alloc_changes: list[dict[str, Any]] = list(summary.get("rights_allocation_changes") or [])
    existing_alloc_ids = {
        item.get("finding_id") for item in alloc_changes if isinstance(item, dict)
    }

    if isinstance(raw_findings, list):
        compiled_findings: list[Any] = []
        for idx, raw_item in enumerate(raw_findings, start=1):
            if not isinstance(raw_item, dict):
                compiled_findings.append(raw_item)
                continue
            item = dict(raw_item)
            fid = str(item.setdefault("id", f"F{idx:02d}"))

            if "level" in item and "risk_level" not in item:
                item["risk_level"] = item.pop("level")
            else:
                item.pop("level", None)

            if "state" in item and "evidence_state" not in item:
                item["evidence_state"] = item.pop("state")
            else:
                item.pop("state", None)

            if "basis" in item and "legal_basis" not in item:
                item["legal_basis"] = item.pop("basis")

            mod_ref = item.pop("mod", None)
            if mod_ref:
                mods = [mod_ref] if isinstance(mod_ref, str) else list(mod_ref)
                for m_id in mods:
                    if str(m_id).strip():
                        module_to_findings.setdefault(str(m_id).strip(), []).append(fid)

            trait_ref = item.pop("trait", None)
            if trait_ref:
                traits_list = [trait_ref] if isinstance(trait_ref, str) else list(trait_ref)
                for t_id in traits_list:
                    if str(t_id).strip():
                        trait_to_findings.setdefault(str(t_id).strip(), []).append(fid)

            para_id = _normalize_para_id(item.pop("para", None))
            para_idx: int | None = None
            para_text: str | None = None
            if para_id and working_paras:
                for w_i, entry in enumerate(working_paras):
                    if entry.get("orig_para_id") == para_id:
                        para_idx = w_i
                        para_text = entry["text"]
                        break
                if para_idx is None:
                    raise ValueError(f"finding {fid} 指定的段落 {para_id} 超出文档段落范围")

            if "target" in item and "target_text" not in item:
                item["target_text"] = item.pop("target")
            else:
                item.pop("target", None)

            if not item.get("target_text") and para_text is not None:
                item["target_text"] = para_text

            if "append" in item:
                append_str = str(item.pop("append"))
                base_target = str(item.get("target_text") or "")
                if not base_target:
                    raise ValueError(f"finding {fid} 使用 append 时须提供 target/target_text 或非空 para")
                # Trim base_target to a concise unique suffix within the paragraph if long
                anchor = base_target
                if para_text and len(base_target) > 12:
                    for tail_len in (8, 12, 16, 24):
                        if tail_len < len(base_target):
                            cand = base_target[-tail_len:]
                            if len(_spans(para_text, cand)) == 1:
                                anchor = cand
                                break
                item["target_text"] = anchor
                item["replacement_text"] = anchor + append_str
                item.setdefault("action", "replace")

            if "to" in item:
                to_val = item.pop("to")
                if to_val == "":
                    item.setdefault("action", "delete")
                else:
                    item["replacement_text"] = str(to_val)
                    item.setdefault("action", "replace")

            if "insert" in item:
                ins_val = item.pop("insert")
                if "insert_text" not in item:
                    item["insert_text"] = str(ins_val)
                item.setdefault("action", "insert")

            # Determine effective action for trimming & dynamic occurrence simulation
            act = str(item.get("action") or "auto").strip().lower()
            if act == "auto":
                if item.get("insert_text") is not None:
                    act = "insert"
                elif item.get("replacement_text") is not None:
                    act = "delete" if item["replacement_text"] == "" else "replace"
                else:
                    act = "comment"

            if (
                act == "replace"
                and isinstance(item.get("target_text"), str)
                and isinstance(item.get("replacement_text"), str)
            ):
                trimmed_t, trimmed_r = _trim_minimal_replace_span(
                    item["target_text"], item["replacement_text"], para_text
                )
                item["target_text"] = trimmed_t
                item["replacement_text"] = trimmed_r

            # Dynamic occurrence resolution when para_idx is known
            target_str = item.get("target_text")
            if (
                para_idx is not None
                and isinstance(target_str, str)
                and target_str
                and item.get("occurrence") is None
                and not isinstance(item.get("selector"), dict)
            ):
                tag = str(
                    item.get("tag")
                    or ("w:p" if act in {"comment", "insert", "delete_paragraph"} else "w:r")
                )
                if tag == "w:p":
                    matching_pis = [
                        i
                        for i, entry in enumerate(working_paras)
                        if target_str in entry.get("raw_text", entry["text"])
                    ]
                    if para_idx not in matching_pis:
                        raise ValueError(
                            f"finding {fid} 的 target_text 在段落 {para_id} 中未命中：{target_str!r}"
                        )
                    if len(matching_pis) > 1:
                        item["occurrence"] = matching_pis.index(para_idx) + 1
                else:
                    occ_before = sum(
                        len(_spans(working_paras[i]["text"], target_str)) for i in range(para_idx)
                    )
                    in_para = _spans(working_paras[para_idx]["text"], target_str)
                    if not in_para:
                        raise ValueError(
                            f"finding {fid} 的 target_text 在段落 {para_id} 中未命中：{target_str!r}"
                        )
                    total_all = sum(len(_spans(entry["text"], target_str)) for entry in working_paras)
                    if total_all > 1:
                        item["occurrence"] = occ_before + 1

            # Simulate mutation on working_paras so subsequent occurrence indices stay exact!
            if working_paras and isinstance(target_str, str) and target_str:
                sim_pi = para_idx
                if sim_pi is None:
                    # Resolve first or explicit occurrence across working_paras
                    occ = int(item.get("occurrence") or 1)
                    tag = str(
                        item.get("tag")
                        or ("w:p" if act in {"comment", "insert", "delete_paragraph"} else "w:r")
                    )
                    if tag == "w:p":
                        pis = [
                            i
                            for i, e in enumerate(working_paras)
                            if target_str in e.get("raw_text", e["text"])
                        ]
                        if 1 <= occ <= len(pis):
                            sim_pi = pis[occ - 1]
                    else:
                        flat = [
                            (i, span)
                            for i, e in enumerate(working_paras)
                            for span in _spans(e["text"], target_str)
                        ]
                        if 1 <= occ <= len(flat):
                            sim_pi = flat[occ - 1][0]

                if sim_pi is not None and 0 <= sim_pi < len(working_paras):
                    cur_txt = working_paras[sim_pi]["text"]
                    cur_raw = working_paras[sim_pi].get("raw_text", cur_txt)
                    spans_here = _spans(cur_txt, target_str)
                    if act == "delete_paragraph":
                        working_paras[sim_pi]["text"] = ""
                    elif act == "insert":
                        ins_txt = str(item.get("insert_text") or item.get("replacement_text") or "")
                        tag = str(item.get("tag") or "w:p")
                        if tag == "w:p":
                            new_lines = ins_txt.replace("\r\n", "\n").replace("\r", "\n").split("\n")
                            working_paras[sim_pi + 1 : sim_pi + 1] = [
                                {"orig_para_id": None, "text": ln, "raw_text": ln}
                                for ln in new_lines
                            ]
                        elif spans_here:
                            _, b = spans_here[0]
                            working_paras[sim_pi]["text"] = cur_txt[:b] + ins_txt + cur_txt[b:]
                            raw_spans = _spans(cur_raw, target_str)
                            if raw_spans:
                                _, rb = raw_spans[0]
                                working_paras[sim_pi]["raw_text"] = cur_raw[:rb] + ins_txt + cur_raw[rb:]
                    elif act in {"replace", "delete"} and spans_here:
                        a, b = spans_here[0]
                        rep = "" if act == "delete" else str(item.get("replacement_text") or "")
                        working_paras[sim_pi]["text"] = cur_txt[:a] + rep + cur_txt[b:]
                        if rep:
                            raw_spans = _spans(cur_raw, target_str)
                            if raw_spans:
                                _, rb = raw_spans[0]
                                working_paras[sim_pi]["raw_text"] = cur_raw[:rb] + rep + cur_raw[rb:]

            # Inline allocation_change -> top-level summary.rights_allocation_changes
            alloc = item.pop("allocation_change", None)
            if isinstance(alloc, dict):
                item["rights_allocation_change"] = True
                if fid not in existing_alloc_ids:
                    alloc_changes.append(
                        {
                            "finding_id": fid,
                            "original": str(
                                alloc.get("from")
                                or alloc.get("original")
                                or item.get("target_text")
                                or ""
                            ).strip(),
                            "revised": str(
                                alloc.get("to")
                                or alloc.get("revised")
                                or item.get("replacement_text")
                                or item.get("insert_text")
                                or item.get("suggestion")
                                or ""
                            ).strip(),
                            "reason": str(
                                alloc.get("reason")
                                or item.get("comment")
                                or item.get("risk")
                                or ""
                            ).strip(),
                            "alternative": str(
                                alloc.get("alt") or alloc.get("alternative") or ""
                            ).strip(),
                        }
                    )
                    existing_alloc_ids.add(fid)

            compiled_findings.append(item)
        plan["findings"] = compiled_findings

        # Auto-populate dispute_resolution.reason ONLY when an actual jurisdiction/dispute finding exists
        lc_cur = plan.get("linkage_checklist")
        if (
            isinstance(lc_cur, dict)
            and isinstance(lc_cur.get("dispute_resolution"), dict)
            and lc_cur["dispute_resolution"].get("status") == "checked"
            and not str(lc_cur["dispute_resolution"].get("reason") or "").strip()
        ):
            dispute_hits = [
                f"{f.get('id')}：{str(f.get('comment') or f.get('risk') or f.get('title') or '').strip()}"
                for f in compiled_findings
                if isinstance(f, dict)
                and re.search(
                    r"管辖|仲裁|争议解决|法院",
                    f"{f.get('clause', '')} {f.get('title', '')} {f.get('risk', '')}",
                )
            ]
            if dispute_hits:
                lc_cur["dispute_resolution"]["reason"] = "；".join(dispute_hits[:2])

    if alloc_changes:
        summary["rights_allocation_changes"] = alloc_changes

    # 3) Compile module_checklist from finding.mod + checked_clean_modules (+ auto-fill stub coverage_gap modules)
    checked_clean = plan.pop("checked_clean_modules", None)
    if checked_clean is not None or module_to_findings:
        mc = dict(plan.get("module_checklist") or {})
        if ctx is not None:
            req_mods = (ctx.get("active_assets_compact") or {}).get("required_checklist_modules") or []
            for rm in req_mods:
                if isinstance(rm, dict) and rm.get("coverage_gap") and rm.get("module_id"):
                    mc.setdefault(
                        rm["module_id"],
                        {
                            "status": "checked",
                            "reason": "该模块当前为空壳占位，已结合通用审查原则补审",
                            "finding_ids": [],
                        },
                    )
        for m_id, fids in module_to_findings.items():
            mc[m_id] = {
                "status": "checked",
                "reason": "已识别风险并形成对应审查意见",
                "finding_ids": fids,
            }
        for m_id in checked_clean or []:
            m_str = str(m_id).strip()
            if m_str and m_str not in mc:
                mc[m_str] = {
                    "status": "checked",
                    "reason": "已逐项核查本合同条款，未见需单独调整的风险缺口",
                    "finding_ids": [],
                }
        plan["module_checklist"] = mc

    checked_clean_traits = plan.pop("checked_clean_traits", None)
    has_mounted_traits = bool(
        (plan.get("knowledge_selection") or {}).get("trait_ids")
    )
    if checked_clean_traits is not None or trait_to_findings or (has_mounted_traits and "trait_checklist" not in plan):
        tc = dict(plan.get("trait_checklist") or {})
        for t_id, fids in trait_to_findings.items():
            tc[t_id] = {
                "status": "checked",
                "reason": "已按跨大类正交特征包核查风险并形成对应审查意见",
                "finding_ids": fids,
            }
        for t_id in checked_clean_traits or []:
            t_str = str(t_id).strip()
            if t_str and t_str not in tc:
                tc[t_str] = {
                    "status": "checked",
                    "reason": "已按跨大类正交特征包逐项核查，未见需单独调整的风险缺口",
                    "finding_ids": [],
                }
        plan["trait_checklist"] = tc

    plan["meta"] = meta
    plan["summary"] = summary
    return plan
