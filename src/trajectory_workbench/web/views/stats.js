import { api, pollJob, runningJob } from "../api.js";
import { clear, empty, h } from "../dom.js";
import { HUMAN_LABELS, OUTCOME_LABELS, formatCount, formatDuration, percent, tierClass } from "../presentation.mjs";
import { t, tb } from "../i18n.mjs";

// Step flags take their labels from the taxonomy (ctx.taxonomy.jev_flags). These are only the
// keys it does not list: the task-level ones, and the step questions it dropped as unvalidated,
// which summaries stored before that change still count.
const JEV_KEYS = {
  misreads_observation: t("误读工具返回"),
  thought_action_mismatch: t("思行不一"),
  filler: t("空转/道歉"),
  violates_constraint: t("违反题目约束"),
  claims_done_unverified: t("未验证即宣称完成"),
  overclaim: t("声称完成但评分失败"),
  underclaim: t("自称未完成但评分通过"),
};

const GROUP_TITLES = {
  env: t("环境问题（沙箱 Slides 适用）"),
  unpenalized: t("Reward 未惩罚的行为（沙箱 Slides 适用）"),
  loop: t("打转信号（全部轨迹适用）"),
};

const LENGTH_ROWS = [
  ["steps", t("步数"), "int"],
  ["tokens", t("总 token"), "count"],
  ["completion_tokens", t("生成 token"), "count"],
  ["context_peak", t("上下文峰值"), "count"],
  ["max_turn_output_tokens", t("单轮最大输出"), "count"],
  ["duration_ms", t("时长"), "duration"],
  ["thinking_ratio", t("思考占比"), "pct"],
  ["loop_step_ratio", t("打转步数占比"), "pct"],
];

const SEVERITY_TONE = { fatal: "bad", major: "warn" };

function libHref(collection, params = {}) {
  const q = new URLSearchParams();
  if (collection) q.set("collection", collection);
  Object.entries(params).forEach(([k, v]) => {
    if (v !== undefined && v !== null && v !== "") q.set(k, String(v));
  });
  const qs = q.toString();
  return "#/library" + (qs ? "?" + qs : "");
}

function fmtNum(value, digits = 2) {
  return value === null || value === undefined || !Number.isFinite(Number(value)) ? "—" : Number(value).toFixed(digits);
}

function fmtRatio(hits, denom, digits = 1) {
  if (!denom) return "0/0 (—)";
  return hits + "/" + denom + " (" + percent(hits / denom, digits) + ")";
}

function fmtMetric(value, kind) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return "—";
  if (kind === "duration") return formatDuration(value);
  if (kind === "pct") return percent(value, 1);
  if (kind === "count") return formatCount(Math.round(value));
  return Number.isInteger(value) ? String(value) : Number(value).toFixed(1);
}

function fmtMetricPair(entry, kind) {
  if (!entry || !entry.n) return "—";
  return fmtMetric(entry.p50, kind) + " / " + fmtMetric(entry.p90, kind);
}

function fmtPpDelta(shareA, shareB) {
  if (shareA == null || shareB == null) return "—";
  const pp = (shareB - shareA) * 100;
  return (pp > 0 ? "+" : "") + pp.toFixed(1) + "pp";
}

function fmtSigned(delta, digits = 2) {
  if (delta == null || !Number.isFinite(Number(delta))) return "—";
  const v = Number(delta);
  return (v > 0 ? "+" : "") + v.toFixed(digits);
}

function fmtMetricDelta(aVal, bVal, kind) {
  if (aVal == null || bVal == null) return "—";
  const diff = bVal - aVal;
  const sign = diff > 0 ? "+" : diff < 0 ? "-" : "";
  const abs = Math.abs(diff);
  if (kind === "duration") return sign + formatDuration(abs);
  if (kind === "pct") return (diff > 0 ? "+" : "") + (diff * 100).toFixed(1) + "pp";
  if (kind === "count") return sign + formatCount(Math.round(abs));
  return (diff > 0 ? "+" : "") + (Number.isInteger(diff) ? String(diff) : diff.toFixed(1));
}

export async function renderStats(root, ctx, params, still) {
  const other = params?.get("b") && params.get("b") !== ctx.collection ? params.get("b") : "";
  const sharedOnly = params?.get("shared_only") === "1";

  const picker = h(
    "select",
    {
      "aria-label": t("对比集合"),
      onchange: () => {
        const next = picker.value ? "?b=" + encodeURIComponent(picker.value) : "";
        ctx.navigate("#/stats" + next);
      },
    },
    h("option", { value: "" }, t("不对比")),
    ctx.collections
      .filter((item) => item.collection !== ctx.collection)
      .map((item) => h("option", { value: item.collection }, t("对比：{name}", { name: item.collection })))
  );
  picker.value = other;

  if (other) {
    await renderCompareStats(root, ctx, other, sharedOnly, picker, still);
    return;
  }

  clear(root, empty(t("统计中…")));
  const stats = await api.stats(ctx.collection);
  if (!still()) return;
  const reviews = stats.reviews;
  const scope = ctx.collection || t("全部集合");

  const kpi = (label, value, note, tone = "") => h("div", { class: "metric " + tone }, h("label", {}, label), h("b", {}, value), h("small", {}, note));
  const kpis = h(
    "section",
    { class: "metrics panel" },
    kpi("Episode", formatCount(stats.total), Object.entries(stats.outcomes).map(([key, count]) => (OUTCOME_LABELS[key] || key) + " " + count).join(" · ")),
    kpi(t("已读"), String(reviews.count), t("占 {share}", { share: percent(stats.total ? reviews.count / stats.total : null, 1) })),
    kpi(t("评分器 vs 人工分歧"), percent(reviews.disagreement_rate), t("{n} 条可比", { n: reviews.comparable }), reviews.disagreement_rate > 0.1 ? "alert" : ""),
    kpi(t("评分虚高率"), percent(reviews.inflated_rate), t("评分器判过 → 人工判不过：{n}", { n: reviews.inflated }), reviews.inflated ? "alert" : ""),
    kpi(t("盲判准确率"), percent(reviews.blind_accuracy), t("{n} 次盲判", { n: reviews.blind_total })),
    kpi(t("Jev 已分析"), t("{n} 个 episode", { n: formatCount(stats.jev.analyzed) }), (ctx.collection ? t("本集合累计 {tokens} tokens ≈ ${cost}（含旧版本）", { tokens: formatCount(stats.jev.usage.input_tokens), cost: (stats.jev.usage.input_tokens * 0.042 / 1e6).toFixed(2) }) : t("全部集合累计 {tokens} tokens ≈ ${cost}（含旧版本）", { tokens: formatCount(stats.jev.usage.input_tokens), cost: (stats.jev.usage.input_tokens * 0.042 / 1e6).toFixed(2) })))
  );

  const signalTable = h(
    "section",
    { class: "panel stat-card" },
    h("div", { class: "panel-head" }, h("div", {}, h("h2", {}, t("自动信号（不用人读也能盯住）")), h("p", {}, t("同一信号在评分通过 / 失败样本里的比例差越大，越值得放进 KPI 卡")))),
    h(
      "table",
      { class: "stat-table" },
      h("tr", {}, h("th", {}, t("信号")), h("th", {}, t("命中")), h("th", {}, t("全体")), h("th", {}, t("通过样本中")), h("th", {}, t("失败样本中")), h("th", {}, "")),
      stats.signals.map((signal) =>
        h(
          "tr",
          {},
          h("td", {}, h("a", { href: libHref(ctx.collection, { flag: signal.key }) }, tb(signal.label))),
          h("td", { class: "num" }, String(signal.count)),
          h("td", { class: "num" }, percent(signal.share)),
          h("td", { class: "num" }, percent(signal.pass_share)),
          h("td", { class: "num" }, percent(signal.fail_share)),
          h("td", {}, bar(signal.share))
        )
      )
    )
  );

  const jevRows = Object.entries(stats.jev.prevalence).sort((a, b) => b[1] - a[1]);
  const jevCard = h(
    "section",
    { class: "panel stat-card" },
    h("div", { class: "panel-head" }, h("div", {}, h("h2", {}, t("Jev 语义信号")), h("p", {}, t("至少一步命中的轨迹数（共分析 {n} 条）", { n: stats.jev.analyzed })))),
    jevRows.length
      ? h("div", { class: "bar-list" }, jevRows.map(([key, count]) => barRow(tb(ctx.taxonomy?.jev_flags?.[key]) || JEV_KEYS[key] || key, count, stats.jev.analyzed)))
      : h("div", {}, empty(t("还没有 Jev 结果")), ctx.jevAvailable ? batchButton(ctx, still) : null)
  );

  const labelCard = h(
    "section",
    { class: "panel stat-card" },
    h("div", { class: "panel-head" }, h("div", {}, h("h2", {}, t("失败类型分布")), h("p", {}, t("最常见的几类，应该做成自动检测指标")))),
    reviews.labels.length
      ? h(
          "div",
          { class: "bar-list" },
          reviews.labels.map((item) =>
            barRow(
              tb(item.label) + (item.decisive ? " · " + t("决定性 {n}", { n: item.decisive }) : "") + (item.severe ? " · " + t("重 {n}", { n: item.severe }) : ""),
              item.count,
              reviews.count,
              "#/library?view=all&label=" + encodeURIComponent(item.key)
            )
          )
        )
      : empty(t("还没有带标签的阅读记录"))
  );

  const confusionCard = h(
    "section",
    { class: "panel stat-card" },
    h("div", { class: "panel-head" }, h("div", {}, h("h2", {}, t("评分器 × 人工判定")), h("p", {}, t("行：评分器；列：你的判断。左下与右上是 reward 与真实目标的差距")))),
    confusionTable(reviews.confusion)
  );

  const interventionCard = h(
    "section",
    { class: "panel stat-card" },
    h("div", { class: "panel-head" }, h("div", {}, h("h2", {}, t("修复手段与归因")), h("p", {}, t("读完之后准备怎么改：数据 / 奖励 / eval / 环境 / harness 四层")))),
    h("div", { class: "bar-list" }, Object.entries(reviews.interventions).sort((a, b) => b[1] - a[1]).map(([key, count]) => barRow(tb(ctx.taxonomy.interventions[key] || key), count, reviews.count))),
    h("div", { class: "bar-list" }, Object.entries(reviews.attributions).sort((a, b) => b[1] - a[1]).map(([key, count]) => barRow(t("归因 · {name}", { name: tb(ctx.taxonomy.attributions[key] || key) }), count, reviews.count)))
  );

  const maxTurning = Math.max(1, ...reviews.turning_histogram);
  const turningCard = h(
    "section",
    { class: "panel stat-card" },
    h("div", { class: "panel-head" }, h("div", {}, h("h2", {}, t("转折点出现在轨迹的哪里")), h("p", {}, t("按相对位置分 10 段；集中在后段常意味着长上下文遗忘或收尾不验证")))),
    h("div", { class: "histogram" }, reviews.turning_histogram.map((count, index) => h("span", { title: index * 10 + "–" + (index + 1) * 10 + "%: " + count, style: { height: (count / maxTurning) * 100 + "%" } })))
  );

  const maxDaily = Math.max(1, ...reviews.daily.map((day) => day.reviews || 0));
  const dailyCard = h(
    "section",
    { class: "panel stat-card" },
    h("div", { class: "panel-head" }, h("div", {}, h("h2", {}, t("最近 14 天")), h("p", {}, t("每天读了多少条")))),
    h("div", { class: "histogram daily" }, reviews.daily.map((day) => h("span", { title: day.date + ": " + (day.reviews || 0), style: { height: ((day.reviews || 0) / maxDaily) * 100 + "%" } })))
  );

  const ready = stats.readiness;
  const readinessCard = h(
    "section",
    { class: "panel stat-card" },
    h(
      "div",
      { class: "panel-head" },
      h(
        "div",
        {},
        h("h2", {}, t("训练就绪")),
        h(
          "p",
          {},
          ready.checked
            ? t("{ready} / {checked} 条可直接训练 · tokens P50 {p50} · P90 {p90} · 最长 {max}（上限 {limit}）· 平均训练 token 占 {share}", { ready: ready.ready, checked: ready.checked, p50: formatCount(ready.tokens.p50), p90: formatCount(ready.tokens.p90), max: formatCount(ready.tokens.max), limit: formatCount(ready.max_seq_len), share: percent(ready.trained_share) })
            : t("还没有检查结果（重新导入后生成）")
        )
      )
    ),
    ready.issues.length
      ? h("div", { class: "bar-list" }, ready.issues.map((item) => barRow(item.block && item.block < item.count ? t("{label}（{n} 条阻断）", { label: tb(item.label), n: item.block }) : tb(item.label), item.count, ready.checked, "#/library?view=all&issue=" + encodeURIComponent(item.key))))
      : null
  );

  const hx = stats.harness;
  const KIND = { mcp: "MCP", tool: t("工具"), skill: "Skill", subagent: t("子代理类型"), hook: "Hook", instruction: t("指令"), file: t("harness 文件") };
  const RELIANCE = { uses_component: t("要用/解读组件"), cites_instruction: t("拿 harness 指令当理由"), unclear: t("方式不明确") };
  const unanalyzed = hx.trajectories - hx.jev_analyzed;
  const harnessCard = h(
    "section",
    { class: "panel stat-card" },
    h("div", { class: "panel-head" }, h("div", {}, h("h2", {}, t("依赖 harness 的样本")), h("p", {}, t("按条（训练样本）统计，共 {n} 条", { n: formatCount(hx.trajectories) })))),
    h("h3", {}, t("Jev 语义判断：推理是否依赖 harness")),
    hx.jev_analyzed
      ? h(
          "p",
          {},
          h("a", { href: "#/library?view=all&jev_flag=harness_reliance" }, t("依赖 {hits} 条 / 已分析 {analyzed} 条", { hits: formatCount(hx.jev_hits), analyzed: formatCount(hx.jev_analyzed) })),
          Object.keys(hx.jev_kinds).length ? t("（{list}）", { list: Object.entries(hx.jev_kinds).map(([key, count]) => t("{label} {n} 条", { label: RELIANCE[key] || key, n: count })).join(" · ") }) : "",
          unanalyzed > 0 ? h("span", { class: "muted" }, " · " + t("还有 {n} 条没跑 Jev", { n: formatCount(unanalyzed) })) : null
        )
      : h("p", { class: "muted" }, t("还没跑 Jev（共 {n} 条未分析）。在轨迹库「对未分析的轨迹跑 Jev」后，这里给出语义判断的条数。", { n: formatCount(hx.trajectories) })),
    h("h3", {}, t("规则统计：模型回合里用到了哪些 harness 组件")),
    h(
      "p",
      { class: "hint" },
      hx.traced
        ? t("导入时由代码统计，不是 Jev 的判断，覆盖全部 {n} 条：调用组件、在参数里用 harness 文件、字面提到、或用到组件的产出。只要出现就算，包括顺带提一句的；推理是否真的依赖看上面的 Jev。", { n: formatCount(hx.traced) })
        : t("还没有组件记录（重新索引后生成）")
    ),
    hx.components.length
      ? h(
          "div",
          { class: "bar-list" },
          hx.components.slice(0, 12).map((item) =>
            barRow(
              KIND[item.kind] + " · " + item.name + (item.any ? t("（调用 {calls} · 参数 {files} · 提到 {mentions}{outputs}）", { calls: item.calls, files: item.files, mentions: item.mentions, outputs: item.outputs ? t(" · 用到其产出 {n}", { n: item.outputs }) : "" }) : item.agent_output ? t("（{n} 条里是 agent 自己写的产物：命名约定，不算依赖）", { n: item.agent_output }) : t("（有但没用到）")),
              item.any,
              hx.traced,
              "#/library?view=all&flag=harness_ref"
            )
          )
        )
      : null
  );

  const header = h(
    "header",
    { class: "page-head" },
    h("div", {}, h("span", { class: "eyebrow" }, t("统计 · {scope}", { scope })), h("h1", {}, t("读出来的东西，要变成指标"))),
    h(
      "div",
      { class: "head-actions" },
      picker,
      h("a", { class: "button-like", href: "#/runs" }, t("训练 Run 视图 →")),
      h("a", { class: "button-like", href: api.exportUrl(ctx.collection), download: "reviews.jsonl" }, t("导出阅读记录 JSONL")),
      h("a", { class: "button-like", href: api.correctionsUrl(ctx.collection, "sft"), download: "corrections-sft.jsonl", title: t("有转折点和修正续写的阅读记录 → SFT 样本") }, t("修正 → SFT")),
      h("a", { class: "button-like", href: api.correctionsUrl(ctx.collection, "dpo"), download: "corrections-dpo.jsonl", title: t("同一上下文：修正为 chosen，原来那一步为 rejected") }, t("修正 → DPO"))
    )
  );
  clear(
    root,
    header,
    kpis,
    rewardCard(stats.v4, ctx),
    behaviourPanel(stats.behaviour, stats.v4, ctx),
    h("div", { class: "stat-grid" }, readinessCard, harnessCard, signalTable, jevCard, labelCard, confusionCard, interventionCard, turningCard, dailyCard)
  );
}

/** Single-collection Behaviour & Environment panel: D1 signals, cross-items, design, length/thinking, errors. */
function behaviourPanel(beh, v4, ctx) {
  if (!beh) return null;
  const col = ctx.collection;
  const blind = ctx.blind;

  const groupRows = (groupKey) => {
    const items = beh.signals.filter((s) => s.group === groupKey);
    return [
      h("tr", { class: "stat-group-row" }, h("td", { colspan: blind ? 4 : 6 }, GROUP_TITLES[groupKey] || groupKey)),
      ...items.map((sig) => {
        const w = sig.with || {};
        const wo = sig.without || {};
        const fmtGrp = (g) => {
          if (!g.n) return "—";
          const top = g.top_tier ?? g.tier4 ?? 0;
          const share = g.top_tier_share ?? g.tier4_share;
          return fmtNum(g.r_mean) + " · pass " + top + "/" + g.n + " (" + percent(share, 0) + ")";
        };
        return h(
          "tr",
          {},
          h("td", {}, h("a", { href: libHref(col, { flag: sig.key }) }, tb(sig.label))),
          h("td", { class: "num" }, sig.hits + " / " + sig.applicable),
          h("td", { class: "num" }, sig.share == null ? "—" : percent(sig.share, 1)),
          h("td", {}, bar(sig.share)),
          blind ? null : h("td", { class: "num" }, fmtGrp(w)),
          blind ? null : h("td", { class: "num" }, fmtGrp(wo))
        );
      }),
    ];
  };

  const signalsTable = h(
    "div",
    { class: "beh-block" },
    h("h3", { class: "mini-title" }, t("环境与行为信号")),
    h(
      "p",
      { class: "hint" },
      t("沙箱 Slides 任务信号分母为适用 episode 数（{applicable} / {total}）；打转信号分母为全部 episode（{total}）。命中/未命中两列的 R 均值和最高档（pass）占比仅在有打分的轨迹上统计。", { applicable: beh.sandbox_slides, total: beh.total })
    ),
    h(
      "div",
      { class: "table-scroll" },
      h(
        "table",
        { class: "stat-table beh-signal-table" },
        h(
          "tr",
          {},
          h("th", {}, t("信号")),
          h("th", { class: "num" }, t("命中 / 适用")),
          h("th", { class: "num" }, t("占比")),
          h("th", {}, ""),
          blind ? null : h("th", { class: "num" }, t("命中组 R · 最高档")),
          blind ? null : h("th", { class: "num" }, t("未命中组 R · 最高档"))
        ),
        groupRows("env"),
        groupRows("unpenalized"),
        groupRows("loop")
      )
    )
  );

  // Cross items
  const crossCard = h(
    "div",
    { class: "beh-subcard" },
    h("h3", { class: "mini-title" }, t("交叉项")),
    h(
      "table",
      { class: "stat-table" },
      h("tr", {}, h("th", {}, t("组合条件")), h("th", { class: "num" }, t("条数 / 分母")), h("th", { class: "num" }, t("占比")), h("th", { class: "num" }, t("条件子集内"))),
      beh.cross_items.map((item) => {
        const hideOutcome = blind && (item.key === "claim_passed_below_top" || item.key === "claim_passed_below_t4");
        return h(
          "tr",
          {},
          h("td", {}, hideOutcome ? tb(item.label) : h("a", { href: libHref(col, item.filter) }, tb(item.label))),
          h("td", { class: "num" }, hideOutcome ? "—" : item.hits + " / " + item.applicable),
          h("td", { class: "num" }, hideOutcome || item.share == null ? "—" : percent(item.share, 1)),
          h("td", { class: "num" }, hideOutcome || !item.subset_n ? "—" : item.hits + "/" + item.subset_n + " (" + percent(item.subset_share, 1) + ")")
        );
      })
    )
  );

  // Design behaviour summary
  const d = beh.design;
  const designCard = h(
    "div",
    { class: "beh-subcard" },
    h("h3", { class: "mini-title" }, t("设计行为汇总")),
    h("p", { class: "hint" }, t("「看图」指转录里有看图调用且模型没有说看不到，不代表模型确实看懂了。适用沙箱 Slides {n} 条。", { n: d.applicable })),
    h(
      "div",
      { class: "beh-kv-grid" },
      h(
        "div",
        { class: "beh-kv" },
        h("label", {}, t("从没看到过图")),
        h("b", {}, fmtRatio(d.never_looked, d.applicable)),
        h("small", {}, d.attempted_but_blind ? t("其中 {n} 条尝试看图但模型说看不到", { n: d.attempted_but_blind }) : t("无看图调用记录"))
      ),
      h(
        "div",
        { class: "beh-kv" },
        h("label", {}, t("最后一次看图之后又改了")),
        h("b", {}, fmtRatio(d.changed_after_last_look, d.applicable)),
        h("small", {}, d.looked ? t("占看过图的 {k}/{looked} ({share})", { k: d.changed_after_last_look, looked: d.looked, share: percent(d.changed_after_last_look_among_looked_share, 1) }) : t("没有看过图的轨迹"))
      ),
      h(
        "div",
        { class: "beh-kv" },
        h("label", {}, t("看图后再改轮数中位数")),
        h("b", {}, d.cycles_median == null ? "—" : String(d.cycles_median)),
        h("small", {}, d.looked ? t("看过图轨迹中位数：{m}", { m: d.cycles_median_among_looked ?? "—" }) : "—")
      )
    )
  );

  // Length & thinking P50 / P90 (neutral colors!)
  const len = beh.length;
  const lengthCard = h(
    "div",
    { class: "beh-block" },
    h("h3", { class: "mini-title" }, t("长度与思考（P50 / P90）")),
    h("p", { class: "hint" }, t("Slides 任务里短轨迹常是跳过渲染看图或提前放弃，长度与思考占比只作中性描述，不代表短就是好。")),
    h(
      "div",
      { class: "table-scroll" },
      h(
        "table",
        { class: "stat-table" },
        h(
          "tr",
          {},
          h("th", {}, t("指标")),
          h("th", { class: "num" }, t("全部 P50 / P90 (n={n})", { n: len.all.episodes })),
          blind ? null : h("th", { class: "num" }, t("最高档（pass）P50 / P90 (n={n})", { n: (len.top_tier || len.tier4).episodes })),
          blind ? null : h("th", { class: "num" }, t("未达最高档 P50 / P90 (n={n})", { n: (len.below_top || len.tier0_3).episodes }))
        ),
        LENGTH_ROWS.map(([key, label, kind]) =>
          h(
            "tr",
            {},
            h("td", {}, label),
            h("td", { class: "num" }, fmtMetricPair(len.all.metrics[key], kind)),
            blind ? null : h("td", { class: "num" }, fmtMetricPair((len.top_tier || len.tier4).metrics[key], kind)),
            blind ? null : h("td", { class: "num" }, fmtMetricPair((len.below_top || len.tier0_3).metrics[key], kind))
          )
        )
      )
    )
  );

  // Underlying errors & masked breakdown
  const err = beh.errors;
  const maskedReasons = v4?.masked_reasons || [];
  const scorerEvents = v4?.scorer_events || null;
  const errorsCard = h(
    "div",
    { class: "beh-block" },
    h("h3", { class: "mini-title" }, t("错误：底层 trial 失败种类与 v4 masked 原因")),
    h(
      "p",
      { class: "hint" },
      t("底层 trial 状态不被 v4 奖励覆盖：{raw}。总计底层失败 {hits}/{total}。", {
        raw: Object.entries(err.raw_outcomes).map(([k, c]) => (OUTCOME_LABELS[k] || k) + " " + c).join(" · ") || "—",
        hits: err.trial_failure_total,
        total: err.total,
      })
    ),
    h(
      "div",
      { class: "beh-two-col" },
      h(
        "div",
        { class: "beh-subcard" },
        h("h4", { class: "mini-sub" }, t("底层 trial 失败种类")),
        err.by_kind.length
          ? h(
              "table",
              { class: "stat-table" },
              h("tr", {}, h("th", {}, t("种类")), h("th", { class: "num" }, t("条数 / 全体")), h("th", { class: "num" }, t("占比"))),
              err.by_kind.map((item) =>
                h(
                  "tr",
                  {},
                  h("td", {}, h("a", { href: libHref(col, { failure_kind: item.kind }) }, tb(item.label))),
                  h("td", { class: "num" }, item.count + " / " + err.total),
                  h("td", { class: "num" }, percent(item.share, 1))
                )
              )
            )
          : h("p", { class: "muted" }, t("无底层 trial 报错")),
        err.by_reason.length
          ? h(
              "div",
              { class: "beh-reason-list" },
              h("small", { class: "muted" }, t("具体异常：")),
              err.by_reason.slice(0, 8).map((r) =>
                h("span", { class: "chip muted", title: tb(r.label) }, r.name + " · " + r.count)
              )
            )
          : null,
        err.unscored_without_v4 > 0 && !blind
          ? h(
              "p",
              { class: "hint" },
              h("a", { href: libHref(col, { v4_tier: "none" }) }, t("另有 {n}/{total} 条没有 v4 奖励记录", { n: err.unscored_without_v4, total: err.total }))
            )
          : null
      ),
      h(
        "div",
        { class: "beh-subcard" },
        h("h4", { class: "mini-sub" }, t("v4 masked 按原因细分")),
        blind
          ? h("p", { class: "muted" }, t("盲判模式：v4 奖励统计已隐藏"))
          : !v4
            ? h("p", { class: "muted" }, t("该集合没有 v4 奖励"))
            : [
                maskedReasons.length
                  ? h(
                      "table",
                      { class: "stat-table" },
                      h("tr", {}, h("th", {}, t("masked 原因")), h("th", { class: "num" }, t("条数 / masked")), h("th", { class: "num" }, t("占全部 deck")), h("th", {}, t("细分"))),
                      maskedReasons.map((m) =>
                        h(
                          "tr",
                          {},
                          h("td", {}, h("a", { href: libHref(col, { v4_masked_reason: m.reason }) }, h("code", {}, m.reason))),
                          h("td", { class: "num" }, m.count + " / " + v4.masked),
                          h("td", { class: "num" }, percent(m.share_of_decks, 1)),
                          h("td", { class: "muted" }, (m.details || []).map((x) => x.label + " (" + x.count + ")").join(" · ") || "—")
                        )
                      )
                    )
                  : h("p", { class: "muted" }, t("无 masked 轨迹")),
                scorerEvents
                  ? h(
                      "p",
                      { class: "hint" },
                      h(
                        "a",
                        { href: libHref(col, { v4_errors: "1" }) },
                        t("打分器事件：deck_fault {fault}/{decks} · 重试 {retried}/{decks} · L3 丢弃 {dropped}/{decks}", {
                          fault: scorerEvents.deck_fault,
                          retried: scorerEvents.retried,
                          dropped: scorerEvents.L3_dropped,
                          decks: v4.decks,
                        })
                      )
                    )
                  : null,
              ]
      )
    )
  );

  return h(
    "section",
    { class: "panel stat-card behaviour-card" },
    h(
      "div",
      { class: "panel-head" },
      h("div", {}, h("h2", {}, t("行为与环境")), h("p", {}, t("自动探测的信号、交叉项、设计行为、长度分布与底层错误")))
    ),
    signalsTable,
    h("div", { class: "beh-two-col" }, crossCard, designCard),
    lengthCard,
    errorsCard
  );
}

/** Collection-vs-collection side-by-side comparison mode on the Stats page. */
async function renderCompareStats(root, ctx, other, sharedOnly, picker, still) {
  const labelA = ctx.collection || t("全部集合");
  const header = h(
    "header",
    { class: "page-head" },
    h("div", {}, h("span", { class: "eyebrow" }, t("集合对比")), h("h1", {}, labelA + " vs " + other)),
    h(
      "div",
      { class: "head-actions" },
      picker,
      h("a", { class: "button-like", href: "#/runs" }, t("训练 Run 视图 →"))
    )
  );
  const body = h("div", { class: "compare-body" }, empty(t("统计中…")));
  clear(root, header, body);

  const data = await api.statsCompare(ctx.collection, other, sharedOnly);
  if (!still()) return;

  const ov = data.overlap;
  const colA = data.a;
  const colB = data.b;
  const sa = data.stats_a;
  const sb = data.stats_b;
  const blind = ctx.blind;

  // Overlap banner
  const sharedToggle = ov.shared_tasks > 0
    ? h(
        "label",
        { class: "inline compare-shared-toggle" },
        h("input", {
          type: "checkbox",
          checked: data.shared_only,
          onchange: (event) => {
            const q = new URLSearchParams({ b: other });
            if (event.target.checked) q.set("shared_only", "1");
            ctx.navigate("#/stats?" + q.toString());
          },
        }),
        t("只看重合的 {n} 道题", { n: ov.shared_tasks })
      )
    : null;

  const overlapBanner = h(
    "section",
    { class: "panel overlap-banner" + (ov.shared_tasks === 0 ? " warn" : "") },
    h(
      "div",
      { class: "overlap-main" },
      h(
        "strong",
        {},
        t("{a}：{ta} 道题（{ea} 个 episode） · {b}：{tb} 道题（{eb} 个 episode） · 重合 {shared} 道题", {
          a: labelA,
          ta: ov.tasks_a,
          ea: ov.episodes_a,
          b: colB,
          tb: ov.tasks_b,
          eb: ov.episodes_b,
          shared: ov.shared_tasks,
        })
      ),
      ov.shared_tasks === 0
        ? h("p", {}, t("两边没有相同的题，只能看批次趋势"))
        : data.shared_only
          ? h("p", {}, t("当前只统计重合的 {n} 道题（{ea} vs {eb} 个 episode）", { n: ov.shared_tasks, ea: sa.total, eb: sb.total }))
          : h("p", {}, t("两边有 {n} 道重合题；勾选右侧开关可切换到严格同题对比。", { n: ov.shared_tasks }))
    ),
    sharedToggle
  );

  // Overview & v4 comparison
  const v4a = sa.v4;
  const v4b = sb.v4;
  const tierCount = (v4, tKey) => {
    if (!v4) return 0;
    if (tKey === "masked") return v4.masked;
    return (v4.tiers || []).filter((x) => String(x.tier) === String(tKey)).reduce((sum, x) => sum + (x.count || 0), 0);
  };
  const overviewRows = [
    [t("Episode 数"), String(sa.total), String(sb.total), fmtSigned(sb.total - sa.total, 0), ""],
    [t("题目数"), String(sa.tasks), String(sb.tasks), fmtSigned(sb.tasks - sa.tasks, 0), ""],
  ];
  if (!blind && (v4a || v4b)) {
    const shareTopA = v4a?.scored ? v4a.statuses.pass / v4a.scored : null;
    const shareTopB = v4b?.scored ? v4b.statuses.pass / v4b.scored : null;
    const cleanA = v4a?.decks ? v4a.clean / v4a.decks : null;
    const cleanB = v4b?.decks ? v4b.clean / v4b.decks : null;
    const maskedA = v4a?.decks ? v4a.masked / v4a.decks : null;
    const maskedB = v4b?.decks ? v4b.masked / v4b.decks : null;
    overviewRows.push(
      [t("R 均值"), v4a ? fmtNum(v4a.r_mean) + " (n=" + v4a.scored + ")" : "—", v4b ? fmtNum(v4b.r_mean) + " (n=" + v4b.scored + ")" : "—", v4a?.r_mean != null && v4b?.r_mean != null ? fmtSigned(v4b.r_mean - v4a.r_mean) : "—", ""],
      [t("R 中位数"), v4a ? fmtNum(v4a.r_median) : "—", v4b ? fmtNum(v4b.r_median) : "—", v4a?.r_median != null && v4b?.r_median != null ? fmtSigned(v4b.r_median - v4a.r_median) : "—", ""],
      [t("最高档（pass）deck"), v4a ? fmtRatio(v4a.statuses.pass, v4a.scored) : "—", v4b ? fmtRatio(v4b.statuses.pass, v4b.scored) : "—", fmtPpDelta(shareTopA, shareTopB), ""],
      [t("没有扣分项的 deck"), v4a ? fmtRatio(v4a.clean, v4a.decks) : "—", v4b ? fmtRatio(v4b.clean, v4b.decks) : "—", fmtPpDelta(cleanA, cleanB), ""],
      ["masked", v4a ? fmtRatio(v4a.masked, v4a.decks) : "—", v4b ? fmtRatio(v4b.masked, v4b.decks) : "—", fmtPpDelta(maskedA, maskedB), ""]
    );
    const maxTier = Math.max(v4a?.max_tier ?? 0, v4b?.max_tier ?? 0, 3);
    const tierKeys = [];
    for (let tk = maxTier; tk >= 0; tk -= 1) tierKeys.push(String(tk));
    for (const tk of tierKeys) {
      const ca = tierCount(v4a, tk);
      const cb = tierCount(v4b, tk);
      const da = v4a?.decks || 0;
      const db = v4b?.decks || 0;
      overviewRows.push([
        "tier " + tk,
        da ? fmtRatio(ca, da) : "—",
        db ? fmtRatio(cb, db) : "—",
        fmtPpDelta(da ? ca / da : null, db ? cb / db : null),
        "",
      ]);
    }
    for (const sk of ["a_L3", "m", "p", "q"]) {
      const x = v4a?.subscores?.[sk];
      const y = v4b?.subscores?.[sk];
      if (!x?.n && !y?.n) continue;
      overviewRows.push([
        t("子分 {key} 均值", { key: sk }),
        x?.n ? fmtNum(x.mean, 3) + " (n=" + x.n + ")" : "—",
        y?.n ? fmtNum(y.mean, 3) + " (n=" + y.n + ")" : "—",
        x?.mean != null && y?.mean != null ? fmtSigned(y.mean - x.mean, 3) : "—",
        "",
      ]);
    }
  }
  const overviewCard = h(
    "section",
    { class: "panel stat-card" },
    h("div", { class: "panel-head" }, h("div", {}, h("h2", {}, t("总览与 v4 奖励对比")), h("p", {}, t("所有比例均给出 n/N，便于结合样本量判断；差值为 B − A。")))),
    h(
      "div",
      { class: "table-scroll" },
      h(
        "table",
        { class: "stat-table" },
        h("tr", {}, h("th", {}, t("指标")), h("th", { class: "num" }, labelA), h("th", { class: "num" }, colB), h("th", { class: "num" }, t("差值 (B − A)"))),
        overviewRows.map(([name, va, vb, delta, tone]) =>
          h("tr", {}, h("td", {}, name), h("td", { class: "num" }, va), h("td", { class: "num" }, vb), h("td", { class: "num " + tone }, delta))
        )
      )
    )
  );

  // Behaviour signals comparison
  const sigMapA = new Map(sa.behaviour.signals.map((s) => [s.key, s]));
  const sigMapB = new Map(sb.behaviour.signals.map((s) => [s.key, s]));
  const cmpGroupRows = (groupKey) => {
    const items = sa.behaviour.signals.filter((s) => s.group === groupKey);
    return [
      h("tr", { class: "stat-group-row" }, h("td", { colspan: blind ? 4 : 6 }, GROUP_TITLES[groupKey] || groupKey)),
      ...items.map((aItem) => {
        const bItem = sigMapB.get(aItem.key);
        const fmtWith = (s) => (s?.with?.n ? fmtNum(s.with.r_mean) + " (n=" + s.with.n + ")" : "—");
        return h(
          "tr",
          {},
          h("td", {}, tb(aItem.label)),
          h("td", { class: "num" }, h("a", { href: libHref(colA, { flag: aItem.key }) }, fmtRatio(aItem.hits, aItem.applicable))),
          h("td", { class: "num" }, h("a", { href: libHref(colB, { flag: aItem.key }) }, fmtRatio(bItem?.hits || 0, bItem?.applicable || 0))),
          h("td", { class: "num" }, fmtPpDelta(aItem.share, bItem?.share)),
          blind ? null : h("td", { class: "num" }, fmtWith(aItem)),
          blind ? null : h("td", { class: "num" }, fmtWith(bItem))
        );
      }),
    ];
  };

  const crossMapB = new Map(sb.behaviour.cross_items.map((c) => [c.key, c]));
  const dA = sa.behaviour.design;
  const dB = sb.behaviour.design;

  const behCompareCard = h(
    "section",
    { class: "panel stat-card" },
    h("div", { class: "panel-head" }, h("div", {}, h("h2", {}, t("行为与环境对比")), h("p", {}, t("沙箱 Slides 适用：{na}/{ta} vs {nb}/{tb}；「看图」指转录里有看图调用且模型没有说看不到，不代表模型确实看懂了。", { na: sa.behaviour.sandbox_slides, ta: sa.total, nb: sb.behaviour.sandbox_slides, tb: sb.total })))),
    h(
      "div",
      { class: "table-scroll" },
      h(
        "table",
        { class: "stat-table" },
        h(
          "tr",
          {},
          h("th", {}, t("信号")),
          h("th", { class: "num" }, labelA),
          h("th", { class: "num" }, colB),
          h("th", { class: "num" }, t("差值 (B − A)")),
          blind ? null : h("th", { class: "num" }, t("A 命中组 R")),
          blind ? null : h("th", { class: "num" }, t("B 命中组 R"))
        ),
        cmpGroupRows("env"),
        cmpGroupRows("unpenalized"),
        cmpGroupRows("loop"),
        h("tr", { class: "stat-group-row" }, h("td", { colspan: blind ? 4 : 6 }, t("交叉项"))),
        sa.behaviour.cross_items.map((ca) => {
          const cb = crossMapB.get(ca.key);
          const hide = blind && (ca.key === "claim_passed_below_top" || ca.key === "claim_passed_below_t4");
          return h(
            "tr",
            {},
            h("td", {}, tb(ca.label)),
            h("td", { class: "num" }, hide ? "—" : h("a", { href: libHref(colA, ca.filter) }, fmtRatio(ca.hits, ca.applicable))),
            h("td", { class: "num" }, hide ? "—" : h("a", { href: libHref(colB, ca.filter) }, fmtRatio(cb?.hits || 0, cb?.applicable || 0))),
            h("td", { class: "num" }, hide ? "—" : fmtPpDelta(ca.share, cb?.share)),
            blind ? null : h("td", { class: "num muted" }, hide || !ca.subset_n ? "—" : ca.hits + "/" + ca.subset_n),
            blind ? null : h("td", { class: "num muted" }, hide || !cb?.subset_n ? "—" : cb.hits + "/" + cb.subset_n)
          );
        }),
        h("tr", { class: "stat-group-row" }, h("td", { colspan: blind ? 4 : 6 }, t("设计行为汇总"))),
        h(
          "tr",
          {},
          h("td", {}, t("从没看到过图")),
          h("td", { class: "num" }, fmtRatio(dA.never_looked, dA.applicable)),
          h("td", { class: "num" }, fmtRatio(dB.never_looked, dB.applicable)),
          h("td", { class: "num" }, fmtPpDelta(dA.never_looked_share, dB.never_looked_share)),
          blind ? null : h("td", { class: "num muted" }, "—"),
          blind ? null : h("td", { class: "num muted" }, "—")
        ),
        h(
          "tr",
          {},
          h("td", {}, t("最后一次看图之后又改了")),
          h("td", { class: "num" }, fmtRatio(dA.changed_after_last_look, dA.applicable)),
          h("td", { class: "num" }, fmtRatio(dB.changed_after_last_look, dB.applicable)),
          h("td", { class: "num" }, fmtPpDelta(dA.changed_after_last_look_share, dB.changed_after_last_look_share)),
          blind ? null : h("td", { class: "num muted" }, dA.looked ? dA.changed_after_last_look + "/" + dA.looked : "—"),
          blind ? null : h("td", { class: "num muted" }, dB.looked ? dB.changed_after_last_look + "/" + dB.looked : "—")
        ),
        h(
          "tr",
          {},
          h("td", {}, t("看图后再改轮数中位数")),
          h("td", { class: "num" }, dA.cycles_median == null ? "—" : String(dA.cycles_median)),
          h("td", { class: "num" }, dB.cycles_median == null ? "—" : String(dB.cycles_median)),
          h("td", { class: "num" }, dA.cycles_median != null && dB.cycles_median != null ? fmtSigned(dB.cycles_median - dA.cycles_median, 1) : "—"),
          blind ? null : h("td", { class: "num muted" }, "—"),
          blind ? null : h("td", { class: "num muted" }, "—")
        )
      )
    )
  );

  // Length & thinking comparison (strictly neutral styling!)
  const lenCompareTable = (splitKey, title) => {
    const la = sa.behaviour.length[splitKey];
    const lb = sb.behaviour.length[splitKey];
    return h(
      "div",
      { class: "beh-block" },
      h("h3", { class: "mini-title" }, title + " (" + la.episodes + " vs " + lb.episodes + ")"),
      h(
        "div",
        { class: "table-scroll" },
        h(
          "table",
          { class: "stat-table" },
          h(
            "tr",
            {},
            h("th", {}, t("指标")),
            h("th", { class: "num" }, t("A P50 / P90")),
            h("th", { class: "num" }, t("B P50 / P90")),
            h("th", { class: "num" }, t("P50 差值 (B − A)"))
          ),
          LENGTH_ROWS.map(([key, label, kind]) =>
            h(
              "tr",
              {},
              h("td", {}, label),
              h("td", { class: "num" }, fmtMetricPair(la.metrics[key], kind)),
              h("td", { class: "num" }, fmtMetricPair(lb.metrics[key], kind)),
              h("td", { class: "num" }, fmtMetricDelta(la.metrics[key]?.p50, lb.metrics[key]?.p50, kind))
            )
          )
        )
      )
    );
  };

  const lengthCompareCard = h(
    "section",
    { class: "panel stat-card" },
    h("div", { class: "panel-head" }, h("div", {}, h("h2", {}, t("长度与思考对比（P50 / P90）")), h("p", {}, t("Slides 任务里短轨迹常是跳过渲染看图或提前放弃，长度与思考占比只作中性描述，不代表短就是好。")))),
    lenCompareTable("all", t("全部")),
    blind ? null : h("div", { class: "beh-two-col" }, lenCompareTable("top_tier", t("最高档（pass）")), lenCompareTable("below_top", t("未达最高档")))
  );

  // Errors & masked comparison
  const errA = sa.behaviour.errors;
  const errB = sb.behaviour.errors;
  const allKinds = ["budget", "infra", "grader", "agent", "other"].filter(
    (k) => (errA.kind_counts[k] || 0) > 0 || (errB.kind_counts[k] || 0) > 0
  );
  const maskA = new Map((v4a?.masked_reasons || []).map((m) => [m.reason, m]));
  const maskB = new Map((v4b?.masked_reasons || []).map((m) => [m.reason, m]));
  const allMaskReasons = [...new Set([...maskA.keys(), ...maskB.keys()])].sort();

  const errorCompareCard = h(
    "section",
    { class: "panel stat-card" },
    h("div", { class: "panel-head" }, h("div", {}, h("h2", {}, t("错误对比：底层 trial 失败与 masked 原因")), h("p", {}, t("底层 trial 失败统计不被 v4 奖励覆盖。")))),
    h(
      "div",
      { class: "table-scroll" },
      h(
        "table",
        { class: "stat-table" },
        h("tr", {}, h("th", {}, t("类别")), h("th", { class: "num" }, labelA), h("th", { class: "num" }, colB), h("th", { class: "num" }, t("差值 (B − A)"))),
        h(
          "tr",
          {},
          h("td", {}, h("strong", {}, t("底层 trial 失败合计"))),
          h("td", { class: "num" }, h("a", { href: libHref(colA, { failure_kind: "any" }) }, fmtRatio(errA.trial_failure_total, errA.total))),
          h("td", { class: "num" }, h("a", { href: libHref(colB, { failure_kind: "any" }) }, fmtRatio(errB.trial_failure_total, errB.total))),
          h("td", { class: "num" }, fmtPpDelta(errA.trial_failure_share, errB.trial_failure_share))
        ),
        allKinds.map((k) => {
          const ca = errA.kind_counts[k] || 0;
          const cb = errB.kind_counts[k] || 0;
          return h(
            "tr",
            {},
            h("td", {}, tb(ctx.taxonomy?.failure_kinds?.[k] || k)),
            h("td", { class: "num" }, h("a", { href: libHref(colA, { failure_kind: k }) }, fmtRatio(ca, errA.total))),
            h("td", { class: "num" }, h("a", { href: libHref(colB, { failure_kind: k }) }, fmtRatio(cb, errB.total))),
            h("td", { class: "num" }, fmtPpDelta(errA.total ? ca / errA.total : null, errB.total ? cb / errB.total : null))
          );
        }),
        !blind && (v4a || v4b)
          ? [
              h("tr", { class: "stat-group-row" }, h("td", { colspan: 4 }, t("v4 masked 按原因细分（分母为有 v4 奖励的 deck 数）"))),
              ...(allMaskReasons.length
                ? allMaskReasons.map((reason) => {
                    const ca = maskA.get(reason)?.count || 0;
                    const cb = maskB.get(reason)?.count || 0;
                    const da = v4a?.decks || 0;
                    const db = v4b?.decks || 0;
                    return h(
                      "tr",
                      {},
                      h("td", {}, h("code", {}, reason)),
                      h("td", { class: "num" }, da ? h("a", { href: libHref(colA, { v4_masked_reason: reason }) }, fmtRatio(ca, da)) : "—"),
                      h("td", { class: "num" }, db ? h("a", { href: libHref(colB, { v4_masked_reason: reason }) }, fmtRatio(cb, db)) : "—"),
                      h("td", { class: "num" }, fmtPpDelta(da ? ca / da : null, db ? cb / db : null))
                    );
                  })
                : [h("tr", {}, h("td", { colspan: 4, class: "muted" }, t("两边均无 masked 轨迹")))]),
              h(
                "tr",
                {},
                h("td", {}, t("打分器事件：deck_fault")),
                h("td", { class: "num" }, v4a ? fmtRatio(v4a.scorer_events.deck_fault, v4a.decks) : "—"),
                h("td", { class: "num" }, v4b ? fmtRatio(v4b.scorer_events.deck_fault, v4b.decks) : "—"),
                h("td", { class: "num" }, fmtPpDelta(v4a?.decks ? v4a.scorer_events.deck_fault / v4a.decks : null, v4b?.decks ? v4b.scorer_events.deck_fault / v4b.decks : null))
              ),
              h(
                "tr",
                {},
                h("td", {}, t("打分器事件：L3 丢弃")),
                h("td", { class: "num" }, v4a ? fmtRatio(v4a.scorer_events.L3_dropped, v4a.decks) : "—"),
                h("td", { class: "num" }, v4b ? fmtRatio(v4b.scorer_events.L3_dropped, v4b.decks) : "—"),
                h("td", { class: "num" }, fmtPpDelta(v4a?.decks ? v4a.scorer_events.L3_dropped / v4a.decks : null, v4b?.decks ? v4b.scorer_events.L3_dropped / v4b.decks : null))
              ),
            ]
          : null
      )
    )
  );

  // v4 check failure rate deltas
  const checksCard = blind
    ? h("section", { class: "panel stat-card" }, h("span", { class: "chip muted" }, t("盲判模式：v4 奖励统计已隐藏")))
    : h(
        "section",
        { class: "panel stat-card" },
        h(
          "div",
          { class: "panel-head" },
          h("div", {}, h("h2", {}, t("v4 检查项失败率变化（按变化幅度排序）")), h("p", {}, t("负值（↓）表示 B 中该项失败率更低，正值（↑）表示更高；点数字跳到对应集合的轨迹库。")))
        ),
        data.check_deltas.length
          ? h(
              "div",
              { class: "table-scroll" },
              h(
                "table",
                { class: "stat-table" },
                h(
                  "tr",
                  {},
                  h("th", {}, t("检查项")),
                  h("th", {}, t("层")),
                  h("th", {}, t("严重程度")),
                  h("th", { class: "num" }, labelA),
                  h("th", { class: "num" }, colB),
                  h("th", { class: "num" }, t("变化 (B − A)"))
                ),
                data.check_deltas.map((row) => {
                  const tone = row.delta == null ? "" : row.delta < -0.005 ? "ok-text" : row.delta > 0.005 ? "bad-text" : "";
                  const arrow = row.delta == null ? "" : row.delta < -0.005 ? " ↓" : row.delta > 0.005 ? " ↑" : "";
                  return h(
                    "tr",
                    {},
                    h("td", {}, h("code", {}, row.id)),
                    h("td", {}, row.layer || "—"),
                    h("td", {}, row.severity ? h("span", { class: "chip " + (SEVERITY_TONE[row.severity] || "muted") }, row.severity) : "—"),
                    h("td", { class: "num" }, row.total_a ? h("a", { href: libHref(colA, { v4_check: row.id }) }, fmtRatio(row.decks_a, row.total_a)) : "—"),
                    h("td", { class: "num" }, row.total_b ? h("a", { href: libHref(colB, { v4_check: row.id }) }, fmtRatio(row.decks_b, row.total_b)) : "—"),
                    h("td", { class: "num " + tone }, fmtPpDelta(row.share_a, row.share_b) + arrow)
                  );
                })
              )
            )
          : empty(t("没有未通过的检查项"))
      );

  clear(body, overlapBanner, overviewCard, behCompareCard, checksCard, lengthCompareCard, errorCompareCard);
}

/**
 * What the v4 rewards of the collection say together: how R is spread, and for each reward
 * check, on how many decks it failed. A check links to the decks it failed on.
 */
function rewardCard(v4, ctx) {
  if (!v4) return null;
  if (ctx.blind) return h("section", { class: "panel stat-card" }, h("span", { class: "chip muted" }, t("盲判模式：v4 奖励统计已隐藏")));
  const number = (value) => (value === null || value === undefined ? "—" : Number(value).toFixed(2));
  const fact = (label, value, note) => h("div", { class: "metric" }, h("label", {}, label), h("b", {}, value), h("small", {}, note || ""));
  const peak = Math.max(1, ...v4.histogram);
  const severity = (row) => Object.entries(row.severities).sort((a, b) => b[1] - a[1])[0]?.[0] || "";
  const subscores = Object.entries(v4.subscores || {}).filter(([, item]) => item && item.n > 0);
  return h(
    "section",
    { class: "panel stat-card reward-card" },
    h(
      "div",
      { class: "panel-head" },
      h("div", {}, h("h2", {}, t("v4 奖励与扣分项")), h("p", {}, t("有 v4 奖励的 episode 以奖励为准（上面的通过 / 失败也是）。下表是每个检查项在多少份 deck 上没通过，点检查项看这些轨迹。")))
    ),
    h(
      "div",
      { class: "metrics reward-metrics" },
      fact(t("有奖励的 deck"), String(v4.decks), v4.masked ? t("{n} 份没打出分（masked）", { n: v4.masked }) : t("全部打出了分")),
      fact(t("R 均值"), number(v4.r_mean), t("中位数 {median}", { median: number(v4.r_median) })),
      fact(t("最高档（pass）deck"), v4.statuses.pass + " / " + v4.scored, t("按打分器口径达到最高档（pass）算完成；其余按 tier 看下面的分布")),
      fact(t("没有扣分项的 deck"), String(v4.clean), t("占 {share}", { share: percent(v4.decks ? v4.clean / v4.decks : null) }))
    ),
    subscores.length
      ? h(
          "div",
          { class: "reward-subscores" },
          h("h3", { class: "mini-title" }, t("v4 子分汇总")),
          h(
            "div",
            { class: "beh-kv-grid" },
            subscores.map(([key, item]) =>
              h(
                "div",
                { class: "beh-kv" },
                h("label", {}, key + " (n=" + item.n + ")"),
                h("b", {}, fmtNum(item.mean, 3)),
                h("small", {}, "P50 " + fmtNum(item.p50, 3) + " · P90 " + fmtNum(item.p90, 3))
              )
            )
          )
        )
      : null,
    h(
      "div",
      { class: "reward-spread" },
      h(
        "div",
        {},
        h("h3", { class: "mini-title" }, t("R 的分布")),
        h("div", { class: "histogram" }, v4.histogram.map((count, index) => h("span", { title: (index / 10).toFixed(1) + "–" + ((index + 1) / 10).toFixed(1) + ": " + count, style: { height: (count / peak) * 100 + "%" } }))),
        h("div", { class: "histogram-axis" }, h("span", {}, "0"), h("span", {}, "0.5"), h("span", {}, "1"))
      ),
      h(
        "div",
        {},
        h("h3", { class: "mini-title" }, "tier"),
        h("div", { class: "bar-list tier-bars" }, v4.tiers.map((item) => {
          const cls = item.tier === "masked"
            ? "tier-masked"
            : tierClass({ tier: item.tier, tier_name: item.name, R: 1, masked: false, is_top: item.is_top });
          const filter = item.tier === "masked" ? { v4_tier: "masked" } : item.is_top ? { v4_tier: "top" } : { v4_tier: item.tier };
          return h("div", { class: "tier-row " + cls }, barRow(item.tier === "masked" ? "masked" : "tier " + item.tier + (item.name ? " · " + item.name : ""), item.count, v4.decks, libHref(ctx.collection, filter)));
        }))
      )
    ),
    v4.checks.length
      ? h(
          "table",
          { class: "stat-table reward-checks" },
          h("tr", {}, h("th", {}, t("检查项")), h("th", {}, t("层")), h("th", {}, t("严重程度")), h("th", {}, t("没通过的 deck")), h("th", {}, ""), h("th", {}, t("涉及页数")), h("th", { title: t("没通过这一项的 deck 的 R 均值，和其余 deck 的 R 均值") }, t("R 均值：有 / 没有这一项"))),
          v4.checks.map((row) =>
            h(
              "tr",
              {},
              h("td", {}, h("a", { href: libHref(ctx.collection, { v4_check: row.id }) }, h("code", {}, row.id))),
              h("td", {}, row.layer || "—"),
              h("td", {}, severity(row) ? h("span", { class: "chip " + (SEVERITY_TONE[severity(row)] || "muted") }, severity(row)) : "—"),
              h("td", { class: "num" }, row.decks + " · " + percent(row.share)),
              h("td", {}, bar(row.share)),
              h("td", { class: "num" }, String(row.slides)),
              h("td", { class: "num" }, number(row.r_with) + " (n=" + row.n_with + ") / " + number(row.r_without) + " (n=" + row.n_without + ")")
            )
          )
        )
      : empty(t("没有未通过的检查项")),
    h("p", { class: "hint" }, t("两组 R 均值只是这个集合的描述，不是这一项扣了多少分：难题上更容易同时出现多个问题，n 小的时候差距也可能只是波动。"))
  );
}

function bar(value) {
  return h("div", { class: "bar" }, h("div", { class: "bar-fill", style: { width: Math.min(100, (value || 0) * 100) + "%" } }));
}

function barRow(label, count, total, href) {
  return h(
    "div",
    { class: "bar-row" },
    href ? h("a", { href }, label) : h("span", {}, label),
    bar(total ? count / total : 0),
    h("span", { class: "num" }, count + (total ? " · " + percent(count / total) : ""))
  );
}

function confusionTable(confusion) {
  const graders = ["pass", "partial", "fail", "error", "unknown"].filter((key) => confusion[key]);
  if (!graders.length) return empty(t("还没有人工判定"));
  const humans = Object.keys(HUMAN_LABELS);
  return h(
    "table",
    { class: "stat-table confusion" },
    h("tr", {}, h("th", {}, t("评分器 \\ 人工")), humans.map((key) => h("th", {}, HUMAN_LABELS[key]))),
    graders.map((grader) =>
      h(
        "tr",
        {},
        h("td", {}, OUTCOME_LABELS[grader] || grader),
        humans.map((human) => {
          const value = confusion[grader]?.[human] || 0;
          const off = (grader === "pass" && (human === "fail" || human === "partial")) || ((grader === "fail" || grader === "error") && human === "pass");
          return h("td", { class: "num" + (off && value ? " bad-cell" : "") }, String(value));
        })
      )
    )
  );
}

function batchButton(ctx, still) {
  const status = h("span", { class: "hint" });
  const button = h("button", { type: "button", class: "secondary" }, t("对本集合跑 Jev 分析"));
  let following = false;
  async function follow(job) {
    if (following) return;
    following = true;
    button.disabled = true;
    try {
      const done = await pollJob(job.id, (state) => { status.textContent = (state.done || 0) + " / " + (state.total ?? "…"); }, 700, still);
      if (done) status.textContent = done.status === "done" ? t("完成，刷新查看") : t("失败：{error}", { error: done.error });
    } catch (error) {
      status.textContent = t("失败：{error}", { error: error.message });
    } finally {
      following = false;
      button.disabled = false;
    }
  }
  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      await follow(await api.batchJev(ctx.collection || null, 200));
    } catch (error) {
      status.textContent = t("失败：{error}", { error: error.message });
    } finally {
      button.disabled = following;
    }
  });
  // A job started earlier (here or in the library) is still running: show it, do not offer a second.
  runningJob("jev", ctx.collection || "")
    .then((job) => {
      if (job && still()) follow(job);
    })
    .catch(() => {
      // Only a convenience: without it the button just stays as it is.
    });
  return h("div", { class: "inline" }, button, status);
}
