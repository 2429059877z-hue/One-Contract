"""Collect ordered edit diagnostics on a disposable, transactional source copy."""
from copy import deepcopy
from scripts.review.plan_contract import get_findings
from pathlib import Path
import shutil
import tempfile
import zipfile
from defusedxml.minidom import parseString
from scripts.docx_engine.revision_views import _safe_extract, resolve_unpacked_revisions
from scripts.docx_engine.reviewer import ContractReviewer
from scripts.review.action_executor import apply_finding
from scripts.review.comment_hygiene import resolve_orphan_comments


class PlanValidationError(ValueError):
    """A compatible ValueError carrying all machine-readable plan diagnostics."""

    def __init__(self, diagnostics):
        self.diagnostics = diagnostics
        lines = []
        for error in diagnostics['errors']:
            location = error.get('path') or 'plan'
            if error.get('finding_id'):
                location += f" ({error['finding_id']})"
            lines.append(f"{location}：{error['cause']}；建议：{error['suggestion']}")
        super().__init__('审查计划校验/预检失败；未生成交付文件：\n- ' + '\n- '.join(lines))


def diagnostic(cause, *, index=None, finding=None, code='PLAN_VALIDATION_ERROR',
               path=None, suggestion=None):
    return {
        'code': code,
        'finding_id': str(finding.get('id') or '') if isinstance(finding, dict) else None,
        'finding_index': index,
        'path': path or (f'findings[{index}]' if index is not None else 'plan'),
        'cause': str(cause),
        'suggestion': suggestion or repair_suggestion(str(cause)),
    }


def repair_suggestion(cause):
    lower = cause.lower()
    if 'occurrence' in lower or 'multiple' in lower or '不唯一' in cause:
        return ('在执行时的接受视图核对剩余匹配数，补充或调整 occurrence/selector；'
                '前一项已改掉第一处后，下一项通常仍应使用 occurrence=1。')
    if 'not found' in lower or 'no ' in lower or '未找到' in cause or '找不到' in cause:
        return ('核对接受视图中的 target_text/selector 和执行顺序；'
                '若锚点由前项生成，先修复该前项后重新预检。')
    if '修订' in cause or 'revision' in lower or 'insertion' in lower:
        return ('缩小 target_text 至可安全定位的范围；涉及历史修订时核对作者和结构，'
                '按委托要求选择 accept-existing，或保留原文并批注。')
    if 'pending_kind' in cause:
        return '将 pending_kind 改为 fill、verify、authorization 之一，或删除不适用的字段。'
    if 'risk_level' in cause:
        return '将 risk_level 改为 P0、P1、P2 之一。'
    if 'evidence_state' in cause:
        return '核对事实与授权后使用 confirmed、reasonable_assumption、major_choice 或 not_applicable。'
    return '按原因补齐或更正该字段；修复全部错误后重新预检。'


def replacement_range_warnings(plan):
    """Advisory only: common unchanged edges do not need wholesale redlining."""
    from scripts.review.action_executor import (
        infer_auto_action, normalize_action, resolve_delivery_action, resolve_replacement_text,
    )
    warnings = []
    policy = plan.get('meta', {}).get('edit_policy', 'revise-first')
    for index, finding in enumerate(get_findings(plan)):
        if not isinstance(finding, dict):
            continue
        try:
            requested = normalize_action(finding.get('action'), default='auto')
            action = infer_auto_action(finding, edit_policy=policy) if requested == 'auto' else requested
            action = resolve_delivery_action(finding, requested_action=requested, action=action, edit_policy=policy)
            if action != 'replace':
                continue
            target = finding.get('target_text') or finding.get('search')
            replacement = resolve_replacement_text(finding, edit_policy=policy)
            if not isinstance(target, str) or replacement is None or len(target) < 32:
                continue
            # 纯追加（replacement 以 target 为前缀、只在句末追加）是常见合法改法，
            # 不属"过宽修订"，放行（B-02）。避免逼人缩 target 到 32 字以下钻阈值漏洞。
            if isinstance(replacement, str) and len(replacement) > len(target) and replacement.startswith(target):
                continue
            prefix = 0
            while prefix < min(len(target), len(replacement)) and target[prefix] == replacement[prefix]:
                prefix += 1
            suffix = 0
            while (suffix < min(len(target), len(replacement)) - prefix
                   and target[-1-suffix] == replacement[-1-suffix]):
                suffix += 1
            unchanged = prefix + suffix
            if unchanged < 24 or unchanged / len(target) < .65:
                continue
            warning = diagnostic(
                f'target_text 共 {len(target)} 字，其中 {unchanged} 字为未变化的公共前后缀，修订痕迹可能过宽',
                index=index, finding=finding, code='EXCESSIVE_REPLACE_RANGE',
                suggestion=('保留必要的唯一定位上下文，缩小 target_text 与 replacement_text 的共同前后缀；'
                            '若只是句末追加，改用短尾锚（仅定位句末少量文字）即可避免过宽，不必硬缩 target。'
                            '须在执行时接受视图核对唯一性，不自动改写计划。'))
            warning.update(target_length=len(target), common_prefix_length=prefix,
                           common_suffix_length=suffix, changed_source_length=len(target)-unchanged,
                           changed_replacement_length=len(replacement)-unchanged)
            warnings.append(warning)
        except (TypeError, ValueError):
            continue  # Invalid strategy fields are reported by validation.
    return warnings


def _capture_reviewer_checkpoint(reviewer):
    """Capture an in-memory transactional checkpoint before applying one finding.

    Avoids eager per-finding shutil.copytree + minidom re-parse + deepcopy on the
    99% happy path while preserving exact DOM, parse_position (for line_number
    selectors), comment IDs, and newly created comment XML parts on rollback.
    """
    doc = reviewer.doc
    comment_files = (
        doc.comments_path,
        doc.comments_extended_path,
        doc.comments_ids_path,
        doc.comments_extensible_path,
    )
    editors_snapshot = {}
    for key, editor in doc._editors.items():
        editors_snapshot[key] = (
            editor.dom.toxml(encoding='utf-8'),
            [getattr(elem, 'parse_position', None) for elem in editor.dom.getElementsByTagName('*')],
            editor.xml_path.read_bytes() if editor.xml_path.exists() else None,
        )
    disk_snapshot = {
        path: (path.read_bytes() if path.exists() else None)
        for path in comment_files
    }
    return {
        'next_comment_id': doc.next_comment_id,
        'existing_comments': deepcopy(doc.existing_comments),
        'timestamp_provider': doc._timestamp_provider,
        'editors': editors_snapshot,
        'disk': disk_snapshot,
    }


def _restore_reviewer_checkpoint(reviewer, checkpoint):
    """Roll back partial in-memory DOM and comment-file mutations after a failure."""
    doc = reviewer.doc
    for extra_key in list(doc._editors.keys()):
        if extra_key not in checkpoint['editors']:
            extra_editor = doc._editors.pop(extra_key)
            if extra_editor.xml_path not in checkpoint['disk'] and extra_editor.xml_path.exists():
                extra_editor.xml_path.unlink()

    for path, raw_bytes in checkpoint['disk'].items():
        if raw_bytes is None:
            if path.exists():
                path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw_bytes)

    for key, (xml_bytes, positions, disk_bytes) in checkpoint['editors'].items():
        editor = doc._editors[key]
        if editor.dom.toxml(encoding='utf-8') != xml_bytes:
            restored_dom = parseString(xml_bytes)
            for elem, pos in zip(restored_dom.getElementsByTagName('*'), positions):
                if pos is not None:
                    elem.parse_position = pos
            editor.dom = restored_dom
        if disk_bytes is None:
            if editor.xml_path.exists():
                editor.xml_path.unlink()
        elif not editor.xml_path.exists() or editor.xml_path.read_bytes() != disk_bytes:
            editor.xml_path.parent.mkdir(parents=True, exist_ok=True)
            editor.xml_path.write_bytes(disk_bytes)

    doc._document = doc._editors['word/document.xml']
    doc.next_comment_id = checkpoint['next_comment_id']
    doc.existing_comments = checkpoint['existing_comments']
    doc._timestamp_provider = checkpoint['timestamp_provider']


def _clone_reviewer(reviewer, destination):
    """Isolate the backing files as well as DOM and lazy editor state.

    Document owns its temp directory and removes it in __del__. A plain deep
    copy would share that directory and both comments and cleanup would leak
    across transactions. Remap paths *during* copying, before any destructor.
    """
    old_root = Path(reviewer.doc.temp_dir)
    shutil.copytree(old_root, destination)
    memo = {id(reviewer.doc.temp_dir): str(destination)}
    for owner in (reviewer.doc, *reviewer.doc._editors.values()):
        for value in vars(owner).values():
            if isinstance(value, Path) and value.is_relative_to(old_root):
                memo[id(value)] = destination / value.relative_to(old_root)
    # minidom has parent/previous/next links: deepcopy recurses through sibling
    # chains and overflows on normal 100+ paragraph contracts. Reparse each DOM
    # once and memoize it, preserving original selector line positions.
    for editor in reviewer.doc._editors.values():
        cloned_dom = parseString(editor.dom.toxml(encoding='utf-8'))
        memo[id(editor.dom)] = cloned_dom
        for original, cloned in zip(editor.dom.getElementsByTagName('*'), cloned_dom.getElementsByTagName('*')):
            memo[id(original)] = cloned
            if hasattr(original, 'parse_position'):
                cloned.parse_position = original.parse_position
    return deepcopy(reviewer, memo)


def _same_paragraph_replace_warnings(reviewer, plan):
    """B-01：同一段落多条 replace 在预检阶段提前提示合并/换锚点。

    第一条 replace 后段落含修订痕迹，第二条须走嵌套修订衔接；衔接仅适用于特定区间
    关系，不满足时报"目标段落含修订"。与其等执行失败，不如预检先提示。仅提示，不阻断。
    """
    from scripts.review.action_executor import (
        infer_auto_action, normalize_action, resolve_delivery_action,
    )
    policy = plan.get('meta', {}).get('edit_policy', 'revise-first')
    findings = get_findings(plan)
    groups = {}
    for index, finding in enumerate(findings):
        if not isinstance(finding, dict):
            continue
        try:
            requested = normalize_action(finding.get('action'), default='auto')
            action = infer_auto_action(finding, edit_policy=policy) if requested == 'auto' else requested
            action = resolve_delivery_action(finding, requested_action=requested, action=action, edit_policy=policy)
            if action != 'replace':
                continue
            target = finding.get('target_text') or finding.get('search')
            if not isinstance(target, str) or not target:
                continue
            matches = reviewer._locate_text_occurrences_in_paragraphs(target)
            if not matches:
                continue
            occurrence = finding.get('occurrence') or (finding.get('selector') or {}).get('occurrence')
            idx = (int(occurrence) - 1) if occurrence else 0
            if idx < 0 or idx >= len(matches):
                continue
            paragraph = matches[idx]['paragraph']
            groups.setdefault(id(paragraph), []).append((index, str(finding.get('id') or index)))
        except Exception:
            continue
    warnings = []
    for items in groups.values():
        if len(items) > 1:
            ids = '、'.join(item[1] for item in items)
            warnings.append(diagnostic(
                f'同一段落有 {len(items)} 条 replace（{ids}）：第一条改写后段落含修订痕迹，'
                '第二条须走嵌套修订衔接，可能因区间关系不适用而失败',
                index=items[1][0], finding=findings[items[1][0]],
                code='SAME_PARAGRAPH_MULTI_REPLACE',
                suggestion='同一段落的多处修改合并为一次 replace；或改用批注/换锚点。'
                           '若确属输入稿历史修订，可先 accept-existing 固定基线。'))
    return warnings


def preflight_plan(plan, source_docx, *, existing_revisions='reject', author=None,
                   skip_indices=(), raise_on_error=True):
    diagnostics = {'errors': [], 'warnings': replacement_range_warnings(plan)}
    with tempfile.TemporaryDirectory(prefix='one-contract-preflight-') as temporary:
        root = Path(temporary)/'source'
        with zipfile.ZipFile(source_docx) as archive:
            _safe_extract(archive, root)
        if existing_revisions == 'accept-existing':
            resolve_unpacked_revisions(root, 'accept', prune_comments=False)
        resolve_orphan_comments(root, export_path=Path(temporary)/'orphans.json')
        reviewer = ContractReviewer(root, author=author or plan.get('meta', {}).get('reviewer') or '预检', initials='PF')
        diagnostics['warnings'].extend(_same_paragraph_replace_warnings(reviewer, plan))
        failed_ids = []
        for index, finding in enumerate(get_findings(plan)):
            if index in skip_indices:
                failed_ids.append(str(finding.get('id') or index) if isinstance(finding, dict) else str(index))
                continue
            checkpoint = None
            try:
                if not isinstance(finding, dict):
                    raise ValueError('finding 必须是对象')
                for location in (finding, finding.get('selector')):
                    if not isinstance(location, dict):
                        continue
                    occurrence = location.get('occurrence')
                    if occurrence is not None and (type(occurrence) is not int or occurrence < 1):
                        raise ValueError('occurrence 必须为从 1 开始的整数')
                # Lazy transactional checkpoint: zero disk copytree / DOM re-parse on success.
                checkpoint = _capture_reviewer_checkpoint(reviewer)
                result = apply_finding(reviewer, finding,
                    edit_policy=plan.get('meta',{}).get('edit_policy','revise-first'))
                if result.get('status') == 'failed':
                    raise ValueError(result.get('message','执行失败'))
            except Exception as exc:
                if checkpoint is not None:
                    _restore_reviewer_checkpoint(reviewer, checkpoint)
                error = diagnostic(exc, index=index, finding=finding, code='PREFLIGHT_ACTION_FAILED')
                if failed_ids:
                    error['prior_failed_findings'] = list(failed_ids)
                    error['suggestion'] += ' 前序失败项未应用，若本项依赖前项生成的内容，请一并修复后重跑。'
                diagnostics['errors'].append(error)
                failed_ids.append(str(finding.get('id') or index) if isinstance(finding, dict) else str(index))
    if diagnostics['errors'] and raise_on_error:
        raise PlanValidationError(diagnostics)
    return diagnostics
