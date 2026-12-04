import { api } from "../api.js";
import { chip, clear, empty, h } from "../dom.js";
import { formatCount, formatReward, percent, tierClass, tierText } from "../presentation.mjs";
import { t, tb } from "../i18n.mjs";

function fmtNum(v, digits = 3) {
  return v == null || !Number.isFinite(Number(v)) ? "—" : Number(v).toFixed(digits);
}

/** Per-task rollout groups view: color swatches by R, group dispersion & zero-signal markers. */
export async function renderGroups(root, ctx, params, still) {
  const sort = params.get("sort") || "spread";
  const zeroSignalOnly = params.get("zero_signal") === "1";
  let searchText = params.get("q") || "";
  const title = ctx.collection || t("全部集合");

  function update(changes) {
    const next = {
      sort: changes.sort !== undefined ? changes.sort : sort,
      zero_signal: changes.zero_signal !== undefined ? changes.zero_signal : zeroSignalOnly,
      q: changes.q !== undefined ? changes.q : searchText,
    };
    const q = new URLSearchParams();
    if (ctx.collection) q.set("collection", ctx.collection);
    if (next.sort && next.sort !== "spread") q.set("sort", next.sort);
    if (next.zero_signal) q.set("zero_signal", "1");
    if (next.q) q.set("q", next.q);
    ctx.navigate("#/groups" + (q.toString() ? "?" + q.toString() : ""));
  }

  const header = h(
    "header",
    { class: "page-head" },
    h("div", {}, h("span", { class: "eyebrow" }, t("同题组视图")), h("h1", {}, title)),
    h(
      "div",
      { class: "head-actions" },
      h("a", { class: "button-like", href: "#/library" }, t("返回轨迹库")),
      h("a", { class: "button-like", href: "#/runs" }, t("训练 Run 视图 →"))
    )
  );
  const body = h("div", { class: "groups-body" }, empty(t("读取中…")));
  clear(root, header, body);

  if (!ctx.collections.length) {
    clear(body, h("div", { class: "panel" }, empty(t("左下角导入一个目录或文件开始"))));
    return;
  }

  const effectiveSort = ctx.blind && sort !== "title" ? "title" : sort;
  const effectiveZero = ctx.blind ? false : zeroSignalOnly;
  const payload = await api.groups({
    collection: ctx.collection,
    sort: effectiveSort,
    zero_signal: effectiveZero ? "1" : "",
  });
  if (!still()) return;

  const summary = payload.summary || {};
  const blind = ctx.blind;

  // KPI strip
  const kpi = (label, value, note, tone = "") =>
    h("div", { class: "metric " + tone }, h("label", {}, label), h("b", {}, value), h("small", {}, note));
  const zeroDetail = summary.has_v4 && summary.multi_rollout_tasks
    ? t("全 masked {m} · 同 R {r}（占 {share}）", {
        m: summary.zero_signal_all_masked ?? 0,
        r: summary.zero_signal_same_r ?? 0,
        share: percent(summary.zero_signal_share, 1),
      })
    : payload.single_rollout_only
      ? t("每题只有一条，不适用")
      : t("无多 rollout 组或无 v4 奖励");
  const kpis = h(
    "section",
    { class: "metrics panel group-kpis" },
    kpi(t("题目数"), formatCount(summary.tasks || 0), t("其中多 rollout 组 {n} 道", { n: summary.multi_rollout_tasks || 0 })),
    kpi(t("Rollout 总数"), formatCount(summary.total_rollouts || 0), payload.unkeyed ? t("另有 {n} 条无任务键", { n: payload.unkeyed }) : t("全部按题归组")),
    kpi(
      t("已打分 / masked"),
      blind ? "—" : (summary.total_scored || 0) + " / " + (summary.total_masked || 0),
      blind ? t("盲判模式已隐藏") : t("最高档（pass）{n} 条", { n: summary.total_top_tier || 0 })
    ),
    kpi(
      t("无训练信号的组"),
      blind || !summary.has_v4 || !summary.multi_rollout_tasks ? "—" : (summary.zero_signal_tasks ?? 0) + " / " + summary.multi_rollout_tasks,
      blind ? t("盲判模式已隐藏") : zeroDetail,
      !blind && summary.zero_signal_tasks ? "alert" : ""
    )
  );

  // Notice for single-rollout collections or collections without v4 rewards
  let notice = null;
  if (payload.single_rollout_only) {
    notice = h(
      "section",
      { class: "panel overlap-banner warn" },
      h(
        "div",
        { class: "overlap-main" },
        h("strong", {}, t("当前集合每题只有一条 rollout（类似固定评测集）")),
        h("p", {}, t("同题组视图用于观察每题多条 rollout 的组内分布；每题只有一条时不判定无信号组。"))
      )
    );
  } else if (!payload.has_v4 && payload.groups.length) {
    notice = h(
      "section",
      { class: "panel overlap-banner" },
      h(
        "div",
        { class: "overlap-main" },
        h("strong", {}, t("当前集合还没有 v4 奖励数据")),
        h("p", {}, t("导入 v4 reward 后这里会显示每组色块、R 均值/标准差/极差和无信号标记。"))
      )
    );
  }

  // Controls
  const sortSelect = h(
    "select",
    {
      "aria-label": t("排序"),
      onchange: () => update({ sort: sortSelect.value }),
    },
    ...(blind
      ? [h("option", { value: "title" }, t("按题名"))]
      : [
          h("option", { value: "spread" }, t("R 极差 高→低")),
          h("option", { value: "spread_asc" }, t("R 极差 低→高")),
          h("option", { value: "r_mean" }, t("R 均值 高→低")),
          h("option", { value: "r_mean_asc" }, t("R 均值 低→高")),
          h("option", { value: "title" }, t("按题名")),
        ])
  );
  sortSelect.value = effectiveSort;

  const zeroBox = h("input", {
    type: "checkbox",
    checked: effectiveZero,
    disabled: blind || payload.single_rollout_only || !payload.has_v4,
    onchange: () => update({ zero_signal: zeroBox.checked }),
  });

  const filterInput = h("input", {
    type: "search",
    placeholder: t("筛选题名 / task id"),
    value: searchText,
  });

  const shownCount = h("span", { class: "muted" });
  const controls = h(
    "div",
    { class: "filters panel" },
    filterInput,
    sortSelect,
    blind
      ? h("span", { class: "chip muted" }, t("盲判模式：隐藏评分"))
      : h("label", { class: "inline matrix-toggle" }, zeroBox, t("只看无训练信号的组")),
    shownCount
  );

  // Legend
  const legend = !blind && payload.has_v4
    ? h(
        "div",
        { class: "group-legend" },
        h("span", { class: "muted" }, t("色块按 R 从高到低排列（悬停看详情，点击进阅读器）：")),
        [
          ["tier-4", t("最高档（pass）")],
          ["tier-3", "tier 3"],
          ["tier-2", "tier 2"],
          ["tier-1", "tier 1"],
          ["tier-0", "tier 0"],
          ["tier-masked", "masked"],
          ["tier-unscored", t("未打分")],
        ].map(([cls, label]) =>
          h("span", { class: "group-legend-item" }, h("i", { class: "group-swatch-dot " + cls }), label)
        )
      )
    : null;

  const tableWrap = h("section", { class: "panel stat-card groups-table-wrap" });

  function drawTable() {
    const q = searchText.trim().toLowerCase();
    const visible = q
      ? payload.groups.filter((g) => (g.title || "").toLowerCase().includes(q) || (g.task_id || "").toLowerCase().includes(q) || (g.task_key || "").toLowerCase().includes(q))
      : payload.groups;
    shownCount.textContent = t("显示 {shown} / {total} 组", { shown: visible.length, total: payload.groups.length });
    if (!visible.length) {
      clear(
        tableWrap,
        legend,
        empty(effectiveZero ? t("当前集合没有无训练信号的组") : t("没有符合条件的题目组"))
      );
      return;
    }
    const table = h(
      "table",
      { class: "stat-table groups-table" },
      h(
        "thead",
        {},
        h(
          "tr",
          {},
          h("th", { class: "group-col-task" }, t("题目")),
          h("th", { class: "group-col-swatches" }, t("Rollouts（按 R 高→低）")),
          h("th", { class: "num" }, t("条数")),
          blind ? null : h("th", { class: "num", title: t("已打分数 / masked 数") }, t("打分/M")),
          blind ? null : h("th", { class: "num" }, t("R 均值")),
          blind ? null : h("th", { class: "num", title: t("组内已打分 R 的总体标准差") }, t("R 标准差")),
          blind ? null : h("th", { class: "num", title: t("最高 R 减最低 R") }, t("R 极差")),
          blind ? null : h("th", { class: "num" }, t("最高档")),
          blind ? null : h("th", { class: "group-col-action" }, t("对比"))
        )
      ),
      h("tbody", {}, visible.map((group) => groupRow(group, ctx, blind)))
    );
    clear(tableWrap, legend, h("div", { class: "table-scroll" }, table));
  }

  filterInput.addEventListener("input", () => {
    searchText = filterInput.value;
    drawTable();
  });

  drawTable();
  clear(body, kpis, notice, controls, tableWrap);
}

function groupRow(group, ctx, blind) {
  let zeroBadge = null;
  if (!blind && group.zero_signal === "all_masked") {
    zeroBadge = chip(t("无信号 · 全部 masked"), "bad");
  } else if (!blind && group.zero_signal === "same_r") {
    zeroBadge = chip(t("无信号 · 已打分 R 全相同"), "warn");
  }
  const swatches = h(
    "div",
    { class: "group-swatches" },
    group.rollouts.map((item) => swatch(item, ctx, blind))
  );
  const scoredCell = group.scored_count + " / " + group.masked_count + (group.unscored_count ? " (+" + group.unscored_count + ")" : "");
  const pairCell = group.pair_high_low
    ? h(
        "a",
        {
          class: "link-button group-pair-btn",
          href: "#/pair/" + encodeURIComponent(group.pair_high_low[0]) + "/" + encodeURIComponent(group.pair_high_low[1]),
        },
        t("对比最高与最低")
      )
    : h("span", { class: "muted" }, "—");

  return h(
    "tr",
    { class: !blind && group.zero_signal ? "group-row zero-signal" : "group-row" },
    h(
      "td",
      { class: "group-col-task" },
      h("div", { class: "group-task-title" }, h("strong", { title: group.title }, group.title), zeroBadge),
      group.task_id && group.task_id !== group.title ? h("small", { class: "muted" }, group.task_id) : null
    ),
    h("td", { class: "group-col-swatches" }, swatches),
    h("td", { class: "num" }, String(group.rollout_count)),
    blind ? null : h("td", { class: "num", title: group.unscored_count ? t("另有 {n} 条无 reward 记录", { n: group.unscored_count }) : "" }, scoredCell),
    blind ? null : h("td", { class: "num" }, fmtNum(group.r_mean, 3)),
    blind ? null : h("td", { class: "num" }, fmtNum(group.r_std, 3)),
    blind ? null : h("td", { class: "num" }, fmtNum(group.r_spread, 3)),
    blind ? null : h("td", { class: "num" }, String(group.top_tier_count)),
    blind ? null : h("td", { class: "group-col-action" }, pairCell)
  );
}

function swatch(item, ctx, blind) {
  const reward = item.reward;
  let cls = "tier-unscored";
  let text = "—";
  if (blind) {
    cls = "tier-unscored";
    text = "•";
  } else if (reward) {
    cls = tierClass(reward);
    text = reward.masked ? "M" : formatReward(reward.R, false);
  }
  const flagNames = (item.flags || [])
    .slice(0, 4)
    .map((key) => tb(ctx.taxonomy?.flags?.[key] || key));
  const tipLines = [item.rollout_name];
  if (!blind) {
    if (reward) {
      tipLines.push(tierText(reward) + (reward.masked && reward.masked_reason ? " (" + reward.masked_reason + ")" : ""));
    } else {
      tipLines.push(t("未打分"));
    }
  }
  if (item.steps != null) tipLines.push(t("{n} 步", { n: item.steps }));
  if (flagNames.length) tipLines.push(t("信号：{list}", { list: flagNames.join(t("、")) }));
  return h(
    "a",
    {
      class: "group-swatch " + cls,
      href: "#/t/" + encodeURIComponent(item.id),
      title: tipLines.join("\n"),
    },
    text
  );
}
