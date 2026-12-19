---
name: one-contract
description: 合同起草与审查助手。用于审查、修改、批注、修订或起草合同，产出含真实 Word 修订与批注的审阅件、配套审查意见书及独立 OOXML 质量验证。不要用于代替律师终审、虚构交易事实，或在没有文件时声称已交付 Word 成果；规则工作台运维与资产治理请使用配套技能 one-contract-studio。
license: CC-BY-NC
metadata:
  version: "3.5"
---

# One-Contract（编译态极速工作流）

## 一、交付契约与适用边界

- **核心目标**：产出可直接投入业务谈判与签署流程的 Word 修订成果。任何工程提速不得删减应落实的正文修改，不得降低修订真实性（`w:ins`/`w:del`）、批注有效性、格式保真与独立质量门标准。
- **默认对外交付物（仅两份）**：
  1. `<原文件名>-修订版.docx`（真实修订痕迹与短批注）；
  2. `<原文件名>-审查报告.docx`（与修订稿机制一致的黑白公文版审查意见书，末尾含 `【待填事项汇总】` 与 `【涉税建议】`）。
  *注：计划 JSON、执行日志、接受/拒绝副本与质量门报告均为归档流程产物，不对外混交。*
- **平台与身份边界**：单机离线运行（已验证 macOS；客户数据仅存外部目录，不入包；本机审查人资料仅为自述留痕，不构成身份认证、电子签名或不可抵赖证明；对外发送前保留律师终审）。工作台运维与规则入库治理已拆分至配套子技能 `one-contract-studio`。

---

## 二、最小按需读取矩阵（严禁遍历知识库或读取未激活候选资产）

### 1. 每次审查必读（仅 3 份编译态策略规范）
- `references/review-doctrine.md`：四类硬边界、义务清单法、七大联动组、五标准验收、涉税口径与审查力度两档。
- `references/redline-comment-policy.md`：证据四态动作分流、`rule_hit` 强制落笔、填数三条线、`report-only` 尽调隔离、权利要件核对（D-03）与源批注四态回复禁词。
- `references/common-clause-doctrine.md`：争议解决管辖三档与诉讼位置判断、付款节奏与 2025 中小企业账期红线、组织协调三段式隔离、限责 `1×` 与单边要求对方投保五要素、十四项标准落笔补缺库（8.1–8.14）。

### 2. 条件按需读取（仅命中对应场景时加载）
- **股权转让（`type-equity-transfer`）**：读 `references/equity-transfer-doctrine.md`，并在计划中提供 `transaction_facts`（或运行 `scripts/knowledge/detect_equity_transfer_triggers.py`）触发 P0 精确 `output_kind` 定向阻断。
- **劳动解除 / 离职结算**：读 `references/employment-termination-{doctrine,cases,antipatterns}.md`。
- **底层排错备查（常规无需预读）**：仅当遇到罕见嵌套历史修订冲突或环境缺依赖时，按需查 `references/ooxml-quality-gates.md`、`references/review-plan-integrity.md`、`references/setup-dependencies.md` 或 `scripts/README.md`。

---

## 三、标准四步执行流水线

### Step 1：确认两项开关 + 单命令确定性预处理（`<0.1s`）
1. **主动确认/明示两项开关**：
   - `meta.review_intensity`：默认 `常规`；若对方为强主体或用户要求精简/省时，确认采用 `克制`（仅审必要条款，硬边界不降，报告声明标注“精简版·非全量审查”）。
   - `meta.commercial_precheck`：默认 `false`；价格/规格/行业参数密集时主动建议开启，经用户确认后开启。
2. **运行单命令预处理**：
   ```bash
   python3 scripts/review/prepare_case.py \
     --input <原合同.docx> --our-role "<我方身份，如甲方/采购方/乙方>" \
     --out <案件工作目录>/case_context.json
   ```
   一次性取得：`[P001]..[Pnnn]` 接受态源码映射段落、可用条号集合、`deterministic_prescan`（大小写金额核算、内部断链条号、定金/订金与称谓一致性、管辖/背靠背/免责信号定位、附件断链核查）、路由器初判、自动识别挂载的跨大类正交特征包（`detected_traits` / `active_assets_compact.traits`，如 AIGC、个人信息保护、政企/中小企业账期、驻场资产托管、定制开发与开源传染）及内嵌 `active_assets_compact`（仅含 `active` 资产）。
3. **分类三步复核与客户专属规则（按需）**：
   - 以**全文交易实质**复核路由器初判，运行 `scripts/knowledge/confirm_contract_type.py --title ... --proposed <type_id> --basis ... --our-role <英文角色> --out <工作目录>/分类溯源.json`：
     - 与中高置信（`medium`/`high`）初判分歧时，未经用户确认（`--human-confirmed`）不得加载专项资产；低置信（`low`）允许按实质改判并保留初判分歧；
     - 无成熟专项类型时诚实退回域级待细分（`coverage_level: domain_only`，由已启用大类卡接管；若仅启用大类卡写 `--domain-only`），并在报告「一.5 审查依据与覆盖层级」如实披露审查深度与 `stub_topics` 空壳议题，严禁拔高。
   - **仅当用户显式指定顾问客户档案**时，运行 `scripts/knowledge/resolve_effective_rules.py` 并将快照溯源与 `client_rule_dispositions` 真实 Word 批注证据写入计划。

### Step 2：推理并编写紧凑 `Slim Plan`（自动编译为 v2.1 `review-plan.json`）
先拉出「我方义务 vs 相对方义务」两列表并结合 `active_assets_compact.modules` 逐项核查，再输出紧凑 `Slim Plan` JSON（向后兼容完整 v2.1 JSON）：

```json
{
  "schema_version": "slim-1.0",
  "context_file": "case_context.json",
  "summary": {
    "overall_risk": "高|中|低",
    "core_conclusion": "核心签署结论",
    "overall_opinion": "整体利益倾向与核心问题概括",
    "transaction_content": "交易标的与履约结构",
    "price_overview": "价款与结算安排",
    "rights_obligations": "双方核心权利义务"
  },
  "checked_linkages": [
    "payment_delivery_acceptance", "change_termination_breach",
    "confidentiality_data_ip", "liability_insurance",
    "role_and_third_party", "dispute_resolution"
  ],
  "linkage_notes": {
    "dispute_resolution": "我方为买方大概率作维权原告；已将卖方所在地管辖改为原告住所地（见F03）"
  },
  "na_linkages": {
    "expiry_exit_handover": "单次货物买卖无持续期退出移交"
  },
  "checked_clean_modules": ["mod-xxx-clean"],
  "checked_clean_traits": ["trait-xxx-clean"],
  "findings": [
    {
      "id": "F01",
      "para": "P042",
      "mod": "mod-xxx-hit",
      "trait": "可选：命中的正交特征包 trait-xxx",
      "level": "P1",
      "state": "confirmed",
      "clause": "第3.1条",
      "title": "风险短标题",
      "risk": "风险与失败机制说明",
      "basis": "《中华人民共和国民法典》第五百一十条（或 实务判断：具体对价理由）",
      "target": "原句或局部锚点（编译器自动结合 P042 消歧并裁剪最小红线区间）",
      "to": "可直接签署的替换正文（句尾纯追加改用 append；新增独立段改用 insert）",
      "comment": "3句内短评：现按何口径修改、待确认点或备选退路",
      "allocation_change": {"alt": "仅当改变管辖/权利归属时填写退路，编译器自动汇总至报告首部"}
    }
  ],
  "responses": []
}
```

### Step 3：执行落文与独立双视图/渲染质量门
```bash
python3 scripts/review/apply_review_plan.py \
  --input <原合同.docx> \
  --plan <工作目录>/review-plan.json \
  --output <交付目录>/<原文件名>-修订版.docx \
  --report-docx <交付目录>/<原文件名>-审查报告.docx \
  --quality-dir <工作目录>/quality
```
执行器自动完成：`Slim Plan` 编译展开 → 法条锁表本地强校验（对照 `verified_statutes_lock.json` 硬阻断废止旧法与越界编造条号，并在 `legal-citations.json` 中标出锁表外待增量核验法条） → 惰性检查点批量预检 → 原位 Run 切片修订与线程化批注/源批注处置（默认 `--orphan-comments quarantine` 留痕隔离悬空批注） → 调用 `scripts/docx_engine/quality_gate.py` 执行 ZIP/XML/锚点核验、生成接受/拒绝修订副本、单进程批量渲染 PDF/PNG（macOS 缺 Poppler 时自动启用原生 `PDFKit` 转图兜底）并自动产出变更页 `2×2` 联络表（`render/delta-contact-sheets/`） → 独立 `delivery_checks.py` 校验 `rejected == 原稿基线` 与条号/外部文本合规。

### Step 4：视觉终核与交付（或起草新合同）
- **视觉终核**：优先查看 `quality/render/delta-contact-sheets/contact-sheet-*.png`（及 `delta-manifest.json` 中的分页增减提示），核验变更页无裁切、重叠、缺字或字体替代，确认正文、批注与报告五视图一致后，对外交付两份最终 `.docx`。若环境缺渲染工具降级为 `structural_validation`，必须如实标明“结构验证版”，不得冒充视觉终版结束任务。
- **起草新合同**：沿用同一交易画像与联动方法，从 `templates/`（每个子类型原则上单份基础 DOCX 骨架，差异由 `active` 模块变体表达）提取并按具体交易重写；未知参数一律用 `【待填：事项】` 占位。
