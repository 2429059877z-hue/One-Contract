# 红线修订与批注分流策略（编译态策略规范）

核心准则：**先分对类别，再按证据状态定动作。** 多瑕并存时严格按 `删改 → 补增 → 建议 → 提示` 次序处理（先清错误，再补缺口，最后谈建议与提示）。

---

## 一、动作分流状态机与规则命中强制落笔

```yaml
action_dispatch:
  axes:
    category: ["删改(原文违法/错误/失衡)", "补增(机制结构缺失)", "建议(双向商业取舍)", "提示(待核实/外部尽调)"]
    evidence_state:
      confirmed: "事实与规则明确 -> 直接落笔正文(replace/insert/delete/delete_paragraph)；P0/P1或重大改动附短批注"
      reasonable_assumption: "主方案可成立但含待核变量 -> 直接落笔保护性主方案 + 批注(写明假设、待谁确认、备选方向)"
      major_choice: "无明确规则可依的双向商业取舍，或方案实质互斥缺授权 -> 仅批注(comment)，不替客户在正文下注"
      not_applicable: "事实足以排除 -> skip(不输出至正文与对外报告)"

  rule_hit_override: # 1.5 硬约束：命中明确规则时必须落笔，禁止以"属商务条款"为由退化为仅批注
    when: "命中三层架构(全局/大类卡/类型模块)中的明确 active 规则，且改动方向明确(direction_clear=true)"
    require:
      - "填写 rule_hit 与 direction_clear: true"
      - "evidence_state 必须为 confirmed 或 reasonable_assumption（严禁标为 major_choice，validate_plan 硬拦截）"
      - "直接落笔修订正文 + 批注说明口径与可退让空间（保险、退出、对账确认、占用费等均适用）"

  report_only_isolation: # 四之二硬约束：签约前尽调与内部审批只进报告、绝不落审阅件批注
    when: "相对方主体资格/证照许可、资信/涉诉/失信被执行/经营异常/实控人核查，或我方内部审批/用印授权提醒"
    do: "action: report-only（审阅件是要发给对方看的文本工作件，严禁在 Word 批注里写'核查对方是否失信'自毁谈判气氛）"
```

---

## 二、填数三条线、待填占位与正文纯净度

```yaml
number_filling_lines: # 1.6 硬约束：能写比例就不写金额
  days_and_deadlines:
    examples: ["通知期 3 日", "对账异议期 5 个工作日", "补正期 15 日"]
    do: "直接填入通行实务默认值 + 批注注明'可调整'"
  ratios_and_multipliers:
    examples: ["逾期违约金日万分之五", "赔偿上限单笔订单额 100%(1x)", "折旧赔偿下限交付价值 10%"]
    do: "直接填入通行比例 + 批注注明'可调整'"
  concrete_monetary_amounts:
    examples: ["押金 X 元", "日占用费 X 元", "赔偿封顶 X 万元", "合同总价"]
    do: "严禁填入数字！正文一律写【待填：具体金额项】，批注给出计算口径（基数 × 比例 × 期间）"

pending_placeholders:
  syntax: "【待填：具体事项名称】" # 禁用纯数字【待填：123】、【　】、下划线或纯空格
  comment_rule: "文首或首次出现处只做一处汇总批注，不逐处重复刷批注；意见书末尾自动汇总至【待填事项汇总】"
  risk_level_rule: "单纯信息留空（姓名/账号/签署日/价款）定为 P2，不得因留空误升级为 P0/P1（除非缺失改变担保/控制权等法律定性）"

redline_body_purity:
  allow_in_body: "确定、可直接签署的合同机制文本（含合同自身的触发条件句，如'逾期超30日甲方有权解除'）"
  forbid_in_body: # 以下三类一律进批注或报告，严禁混入 replacement_text / insert_text
    - "待核实前提（如'如公司章程另有规定'）"
    - "审查假设（如'假设标的股权尚未实缴'）"
    - "律师建议语或涉税判断（如'建议双方另行确认…'）"
```

---

## 三、微创定位、权利要件核对与源批注回复

```yaml
editing_and_comments:
  locator_and_minimal_diff:
    preferred_slim_syntax: "优先使用 Slim Plan 指定 para: 'P042' + target/to 或 append（编译器自动锁定接受态段落并裁剪最小变更区间）"
    manual_fallback: "手写完整 plan 时，target_text 取唯一最小充分短语；insert 的 target_text 仅作插入锚点（不删锚点）；多段修改收敛为 2-6 个清晰修订块"

  rights_elements_guard: # D-03 硬约束
    when: "replace 改写授权/许可/知识产权/排他等权利条款，且删减了原文权利要件（永久/免费/非独占/独占/可转授权/不可撤销/不可转让/排他/无偿/全球）"
    require: "必须在 finding.rights_elements_review 逐项列明 [{element, decision, reason}]，严禁无声削减权利要件"

  comment_style:
    max_length: "不超过 3-4 句短评（严禁复制整段正文、堆砌法条全文或只写'存在风险建议修改'空话）"
    template: "现按【口径/假设】修改。请确认【待核事项】；如对方不同意，可退守【备选方案】。"

  source_comment_responses: # 十一硬约束：处理源文档既有批注（plan.responses）
    forbidden_party_voice: ["已采纳", "予以采纳", "同意该意见", "接受该意见", "认可该意见", "我方同意", "我们会落实"] # validate_plan 硬拦截！审查人不是当事人，不得越位表态
    allowed_stances:
      already_present: "经核对，现稿第 X 条/附件 X 已体现（必填真实条号/落点 evidence，否则执行器报错）"
      addressed_in_revision: "本轮已在第 X 条补充/修改（须与实际正文修订一致）"
      not_adopted_with_reason: "未按该意见修改，理由及风险说明：……"
      pending_confirmation: "涉及商业条件/待核事实，需委托人签署前确认：……"
    orphan_comments: "无正文锚点的悬空批注由引擎默认 quarantine 导出至 orphan-comments.json 并在报告单列披露，严禁伪造'已回复'"
```
