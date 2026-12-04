import { api } from "../api.js";
import { clear, empty, h, persist, remember } from "../dom.js";
import { formatCount, formatDuration, percent } from "../presentation.mjs";
import { t, tb } from "../i18n.mjs";

const SVG_NS = "http://www.w3.org/2000/svg";

function svgEl(tag, attrs = {}, ...children) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    el.setAttribute(k, String(v));
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

function libHref(collection, params = {}) {
  const q = new URLSearchParams();
  if (collection) q.set("collection", collection);
  Object.entries(params).forEach(([k, v]) => {
    if (v !== undefined && v !== null && v !== "") q.set(k, String(v));
  });
  return "#/library?" + q.toString();
}

function fmtNum(v, digits = 2) {
  return v == null || !Number.isFinite(Number(v)) ? "—" : Number(v).toFixed(digits);
}

function fmtCellRatio(n, denom, digits = 0) {
  if (!denom) return "—";
  return percent(n / denom, digits) + " (" + n + "/" + denom + ")";
}

/** Compact inline SVG sparkline for a metric row (handles 1, 2 or N steps cleanly). */
function sparkline(values, { min = null, max = null, color = "#3f5fa8", unit = "" } = {}) {
  const w = 88;
  const hgt = 22;
  const padX = 5;
  const padY = 4;
  const nums = values.filter((v) => v != null && Number.isFinite(Number(v))).map(Number);
  if (!nums.length) return h("span", { class: "muted" }, "—");
  const lo = min != null ? min : Math.min(...nums);
  const hi = max != null ? max : Math.max(...nums);
  const span = hi - lo || 1;
  const n = values.length;
  const xOf = (i) => (n <= 1 ? w / 2 : padX + (i / (n - 1)) * (w - padX * 2));
  const yOf = (v) => padY + (1 - Math.max(0, Math.min(1, (v - lo) / span))) * (hgt - padY * 2);

  const pts = [];
  const dots = [];
  values.forEach((raw, i) => {
    if (raw == null || !Number.isFinite(Number(raw))) return;
    const x = xOf(i);
    const y = yOf(Number(raw));
    pts.push(x.toFixed(1) + "," + y.toFixed(1));
    dots.push(
      svgEl(
        "circle",
        { cx: x.toFixed(1), cy: y.toFixed(1), r: n <= 3 ? 2.6 : 2, fill: color },
        svgEl("title", {}, (unit === "%" ? percent(raw, 1) : fmtNum(raw, 2)))
      )
    );
  });
  return svgEl(
    "svg",
    { class: "run-spark", viewBox: "0 0 " + w + " " + hgt, width: w, height: hgt, role: "img", "aria-label": t("趋势") },
    pts.length >= 2
      ? svgEl("polyline", { fill: "none", stroke: color, "stroke-width": 1.6, "stroke-linecap": "round", "stroke-linejoin": "round", points: pts.join(" ") })
      : null,
    dots
  );
}

/** Inline SVG dual-line chart for R mean & R median across steps. */
function rewardTrendChart(steps) {
  const w = 320;
  const hgt = 128;
  const left = 30;
  const right = 14;
  const top = 12;
  const bottom = 26;
  const plotW = w - left - right;
  const plotH = hgt - top - bottom;
  const n = steps.length;
  const xOf = (i) => (n <= 1 ? left + plotW / 2 : left + (i / (n - 1)) * plotW);
  const yOf = (v) => top + (1 - Math.max(0, Math.min(1, v))) * plotH;

  const grid = [0, 0.5, 1].map((tick) => {
    const y = yOf(tick).toFixed(1);
    return [
      svgEl("line", { x1: left, y1: y, x2: w - right, y2: y, stroke: "#e5e9f0", "stroke-width": 1 }),
      svgEl("text", { x: left - 5, y: Number(y) + 3, "text-anchor": "end", fill: "#667085", "font-size": 9 }, tick.toFixed(1)),
    ];
  });

  const series = (getter, color, dashed = false) => {
    const pts = [];
    const marks = [];
    steps.forEach((step, i) => {
      const val = getter(step);
      if (val == null) return;
      const x = xOf(i);
      const y = yOf(val);
      pts.push(x.toFixed(1) + "," + y.toFixed(1));
      marks.push(
        svgEl(
          "circle",
          { cx: x.toFixed(1), cy: y.toFixed(1), r: 3.2, fill: color },
          svgEl("title", {}, step.collection + ": " + fmtNum(val))
        )
      );
    });
    return [
      pts.length >= 2
        ? svgEl("polyline", {
            fill: "none",
            stroke: color,
            "stroke-width": 2,
            "stroke-dasharray": dashed ? "4 3" : null,
            points: pts.join(" "),
          })
        : null,
      marks,
    ];
  };

  const xLabels = steps.map((step, i) => {
    if (n > 7 && i > 0 && i < n - 1 && i % Math.ceil(n / 6) !== 0) return null;
    const short = step.rl_step != null ? "s" + step.rl_step : step.collection.slice(0, 10);
    return svgEl(
      "text",
      { x: xOf(i).toFixed(1), y: hgt - 7, "text-anchor": "middle", fill: "#667085", "font-size": 9 },
      short
    );
  });

  return svgEl(
    "svg",
    { class: "run-chart-svg", viewBox: "0 0 " + w + " " + hgt, role: "img", "aria-label": t("R 均值与中位数趋势") },
    grid,
    series((s) => s.v4?.r_median, "#26768b", true),
    series((s) => s.v4?.r_mean, "#3f5fa8", false),
    xLabels
  );
}

const TIER_COLORS = {
  "4": "#3f7a52",
  "3": "#26768b",
  "2": "#d49b35",
  "1": "#d97343",
  "0": "#b94b47",
  masked: "#b8c1cf",
};

function activeTierOrder(steps) {
  const hasTier4 = steps.some((s) => (s.v4?.tiers?.["4"] || 0) > 0 || (s.v4?.max_tier ?? 0) >= 4);
  return hasTier4 ? ["4", "3", "2", "1", "0", "masked"] : ["3", "2", "1", "0", "masked"];
}

function tierColorFor(tk, step) {
  if (tk === "masked") return TIER_COLORS.masked;
  if (step?.v4 && Number(tk) === (step.v4.max_tier ?? 4)) return TIER_COLORS["4"];
  return TIER_COLORS[tk] || "#667085";
}

/** Inline SVG stacked bar chart for tier + masked distribution per step. */
function tierStackChart(steps) {
  const w = 320;
  const hgt = 128;
  const left = 12;
  const right = 12;
  const top = 10;
  const bottom = 26;
  const plotW = w - left - right;
  const plotH = hgt - top - bottom;
  const n = Math.max(1, steps.length);
  const slot = plotW / n;
  const barW = Math.min(34, Math.max(8, slot * 0.62));
  const order = activeTierOrder(steps);

  const bars = steps.map((step, i) => {
    const cx = left + slot * (i + 0.5);
    const x = cx - barW / 2;
    const total = step.v4?.decks || 0;
    const rects = [];
    if (total > 0) {
      let y = top;
      for (const tk of order) {
        const count = step.v4.tiers?.[tk] || 0;
        if (!count) continue;
        const bh = (count / total) * plotH;
        rects.push(
          svgEl(
            "rect",
            { x: x.toFixed(1), y: y.toFixed(1), width: barW.toFixed(1), height: Math.max(1, bh).toFixed(1), fill: tierColorFor(tk, step) },
            svgEl("title", {}, step.collection + " · " + (tk === "masked" ? "masked" : "tier " + tk) + ": " + count + "/" + total)
          )
        );
        y += bh;
      }
    } else {
      rects.push(svgEl("rect", { x: x.toFixed(1), y: top, width: barW.toFixed(1), height: plotH, fill: "#edf1f4" }));
    }
    const short = step.rl_step != null ? "s" + step.rl_step : step.collection.slice(0, 10);
    const label = n <= 8 || i === 0 || i === n - 1 || i % Math.ceil(n / 6) === 0
      ? svgEl("text", { x: cx.toFixed(1), y: hgt - 7, "text-anchor": "middle", fill: "#667085", "font-size": 9 }, short)
      : null;
    return [rects, label];
  });

  return svgEl(
    "svg",
    { class: "run-chart-svg", viewBox: "0 0 " + w + " " + hgt, role: "img", "aria-label": t("Tier 与 Masked 分布") },
    bars
  );
}

const KEY_SIGNAL_SERIES = [
  ["image_blind", "#b94b47"],
  ["missing_attachments", "#d97343"],
  ["write_to_input", "#7659a6"],
  ["claim_all_passed", "#3f5fa8"],
  ["thinking_loop", "#26768b"],
];

/** Inline SVG multi-line chart for headline behaviour signals across steps. */
function signalTrendChart(steps, taxonomy) {
  const w = 320;
  const hgt = 128;
  const left = 32;
  const right = 14;
  const top = 12;
  const bottom = 26;
  const plotW = w - left - right;
  const plotH = hgt - top - bottom;
  const n = steps.length;
  const xOf = (i) => (n <= 1 ? left + plotW / 2 : left + (i / (n - 1)) * plotW);
  const yOf = (v) => top + (1 - Math.max(0, Math.min(1, v))) * plotH;

  const grid = [0, 0.5, 1].map((tick) => {
    const y = yOf(tick).toFixed(1);
    return [
      svgEl("line", { x1: left, y1: y, x2: w - right, y2: y, stroke: "#e5e9f0", "stroke-width": 1 }),
      svgEl("text", { x: left - 5, y: Number(y) + 3, "text-anchor": "end", fill: "#667085", "font-size": 9 }, Math.round(tick * 100) + "%"),
    ];
  });

  const active = KEY_SIGNAL_SERIES.filter(([key]) => steps.some((s) => (s.signals?.[key]?.hits || 0) > 0));
  const drawn = (active.length ? active : KEY_SIGNAL_SERIES.slice(0, 3)).map(([key, color]) => {
    const label = tb(taxonomy?.flags?.[key] || key);
    const pts = [];
    const dots = [];
    steps.forEach((step, i) => {
      const val = step.signals?.[key]?.share;
      if (val == null) return;
      const x = xOf(i);
      const y = yOf(val);
      pts.push(x.toFixed(1) + "," + y.toFixed(1));
      dots.push(svgEl("circle", { cx: x.toFixed(1), cy: y.toFixed(1), r: 2.8, fill: color }, svgEl("title", {}, step.collection + " · " + label + ": " + percent(val, 1))));
    });
    return [
      pts.length >= 2 ? svgEl("polyline", { fill: "none", stroke: color, "stroke-width": 1.8, points: pts.join(" ") }) : null,
      dots,
    ];
  });

  const xLabels = steps.map((step, i) => {
    if (n > 7 && i > 0 && i < n - 1 && i % Math.ceil(n / 6) !== 0) return null;
    const short = step.rl_step != null ? "s" + step.rl_step : step.collection.slice(0, 10);
    return svgEl("text", { x: xOf(i).toFixed(1), y: hgt - 7, "text-anchor": "middle", fill: "#667085", "font-size": 9 }, short);
  });

  const legend = (active.length ? active : KEY_SIGNAL_SERIES.slice(0, 3)).map(([key, color]) =>
    h("span", { class: "run-legend-item" }, h("i", { style: { background: color } }), tb(taxonomy?.flags?.[key] || key))
  );

  return h(
    "div",
    { class: "run-chart-card" },
    h("h3", { class: "mini-title" }, t("关键行为信号趋势")),
    svgEl("svg", { class: "run-chart-svg", viewBox: "0 0 " + w + " " + hgt, role: "img", "aria-label": t("关键行为信号趋势") }, grid, drawn, xLabels),
    h("div", { class: "run-legend" }, legend)
  );
}

const SIGNAL_GROUPS = [
  ["env", t("环境问题（沙箱 Slides 适用）"), ["image_blind", "missing_attachments", "output_truncated", "no_deliverable"]],
  ["unpenalized", t("Reward 未惩罚的行为（沙箱 Slides 适用）"), ["external_network_cmd", "external_network_deck", "write_to_input", "write_outside_output", "claim_all_passed", "dismiss_false_positive", "blind_undisclosed"]],
  ["loop", t("打转信号（全部轨迹适用）"), ["near_duplicate_loop", "failed_edit_streak", "thinking_loop"]],
];

export async function renderRuns(root, ctx, params, still) {
  const known = ctx.collections.map((item) => item.collection);
  const rawParam = params?.get("collections");
  let picked = null;
  if (rawParam) {
    picked = rawParam.split(",").map((s) => s.trim()).filter((s) => s && known.includes(s));
    if (!picked.length) picked = null;
  } else {
    const saved = remember("runs-collections", null);
    if (Array.isArray(saved)) {
      const valid = saved.filter((name) => known.includes(name));
      if (valid.length) picked = valid;
    }
  }

  const header = h(
    "header",
    { class: "page-head" },
    h("div", {}, h("span", { class: "eyebrow" }, t("训练 Run 视图")), h("h1", {}, t("跨 step / checkpoint 指标趋势"))),
    h("div", { class: "head-actions" }, h("a", { class: "button-like", href: "#/stats" }, t("返回单集合统计")))
  );
  const body = h("div", { class: "runs-body" }, empty(t("统计中…")));
  clear(root, header, body);

  if (!known.length) {
    clear(body, h("div", { class: "panel" }, empty(t("左下角导入一个目录或文件开始"))));
    return;
  }

  const payload = await api.runs(picked);
  if (!still()) return;

  const steps = payload.steps || [];
  const selectedNames = steps.map((s) => s.collection);

  const applySelection = (nextList) => {
    persist("runs-collections", nextList);
    if (nextList && nextList.length) {
      ctx.navigate("#/runs?collections=" + nextList.map(encodeURIComponent).join(","));
    } else {
      ctx.navigate("#/runs");
    }
  };

  // Picker & ordering bar
  const remaining = payload.all_collections.filter((name) => !selectedNames.includes(name));
  const addSelect = h(
    "select",
    {
      "aria-label": t("添加集合"),
      onchange: () => {
        if (!addSelect.value) return;
        applySelection([...selectedNames, addSelect.value]);
      },
    },
    h("option", { value: "" }, t("＋ 添加集合…")),
    remaining.map((name) => h("option", { value: name }, name))
  );

  const chips = selectedNames.map((name, idx) =>
    h(
      "span",
      { class: "run-order-chip" },
      h("span", { class: "run-order-name", title: name }, name),
      idx > 0
        ? h(
            "button",
            {
              type: "button",
              class: "run-order-btn",
              title: t("左移"),
              "aria-label": t("左移"),
              onclick: () => {
                const copy = [...selectedNames];
                [copy[idx - 1], copy[idx]] = [copy[idx], copy[idx - 1]];
                applySelection(copy);
              },
            },
            "←"
          )
        : null,
      idx < selectedNames.length - 1
        ? h(
            "button",
            {
              type: "button",
              class: "run-order-btn",
              title: t("右移"),
              "aria-label": t("右移"),
              onclick: () => {
                const copy = [...selectedNames];
                [copy[idx], copy[idx + 1]] = [copy[idx + 1], copy[idx]];
                applySelection(copy);
              },
            },
            "→"
          )
        : null,
      selectedNames.length > 1
        ? h(
            "button",
            {
              type: "button",
              class: "run-order-btn",
              title: t("移出"),
              "aria-label": t("移出"),
              onclick: () => applySelection(selectedNames.filter((item) => item !== name)),
            },
            "×"
          )
        : null
    )
  );

  const detectedButtons = (payload.detected_runs || []).map((run) =>
    h(
      "button",
      {
        type: "button",
        class: "secondary",
        onclick: () => applySelection(run.collections.map((c) => c.collection)),
      },
      t("RL run：{name}（{n} 步）", { name: run.name, n: run.collections.length })
    )
  );

  const pickerPanel = h(
    "section",
    { class: "panel run-picker" },
    h(
      "div",
      { class: "run-picker-row" },
      h("strong", {}, t("有序集合（列）")),
      h("div", { class: "run-order-list" }, chips),
      remaining.length ? addSelect : null,
      payload.rule === "given"
        ? h("button", { type: "button", class: "secondary", onclick: () => applySelection(null) }, t("恢复自动识别"))
        : null
    ),
    detectedButtons.length
      ? h("div", { class: "run-picker-row" }, h("small", { class: "muted" }, t("已自动识别的 RL run：")), detectedButtons)
      : h("small", { class: "muted" }, t("未检测到带 rl_step 的 RL run；可手动添加并调整任意集合（如固定评测集上的多个 checkpoint）的顺序。"))
  );

  if (!steps.length) {
    clear(body, pickerPanel, h("div", { class: "panel" }, empty(t("至少选择一个集合。"))));
    return;
  }

  // Overlap / batch-trend notice
  const ov = payload.overlap_summary || {};
  let overlapMsg = null;
  if (steps.length === 1) {
    overlapMsg = t("当前仅 1 个集合（{name}，{tasks} 道题，{episodes} 个 episode）；添加更多集合可观察趋势。", {
      name: steps[0].collection,
      tasks: steps[0].tasks,
      episodes: steps[0].episodes,
    });
  } else if (ov.all_disjoint) {
    overlapMsg = t("相邻 step 之间没有相同的题（重合题数为 0），以下展示批次趋势，不是同题比较。");
  } else if (ov.all_same_tasks) {
    overlapMsg = t("相邻集合的题集完全一致（同题比较）。");
  } else if (ov.adjacent?.length) {
    overlapMsg = t("相邻集合重合题数：{detail}。", {
      detail: ov.adjacent.map((p) => p.a + " ↔ " + p.b + "：" + p.shared + "/" + p.tasks_a).join(" · "),
    });
  }
  const notice = overlapMsg
    ? h("section", { class: "panel overlap-banner" + (ov.all_disjoint ? " warn" : "") }, h("div", { class: "overlap-main" }, h("strong", {}, overlapMsg)))
    : null;

  // Top inline SVG trend strip
  const blind = ctx.blind;
  const hasAnyV4 = steps.some((s) => s.v4);
  const trendStrip = h(
    "section",
    { class: "panel stat-card run-charts-grid" },
    !blind && hasAnyV4
      ? h(
          "div",
          { class: "run-chart-card" },
          h("h3", { class: "mini-title" }, t("R 均值与中位数趋势")),
          rewardTrendChart(steps),
          h(
            "div",
            { class: "run-legend" },
            h("span", { class: "run-legend-item" }, h("i", { style: { background: "#3f5fa8" } }), t("R 均值")),
            h("span", { class: "run-legend-item" }, h("i", { style: { background: "#26768b" } }), t("R 中位数"))
          )
        )
      : null,
    !blind && hasAnyV4
      ? h(
          "div",
          { class: "run-chart-card" },
          h("h3", { class: "mini-title" }, t("Tier 与 Masked 分布")),
          tierStackChart(steps),
          h(
            "div",
            { class: "run-legend" },
            activeTierOrder(steps).map((tk) =>
              h("span", { class: "run-legend-item" }, h("i", { style: { background: tk === "3" && !activeTierOrder(steps).includes("4") ? TIER_COLORS["4"] : TIER_COLORS[tk] } }), tk === "masked" ? "masked" : "T" + tk)
            )
          )
        )
      : null,
    signalTrendChart(steps, ctx.taxonomy)
  );

  // Metrics x Steps main table
  const colSpan = steps.length + 2;
  const groupHead = (title) => h("tr", { class: "stat-group-row" }, h("td", { colspan: colSpan }, title));
  const metricRow = (label, cells, sparkValues, sparkOpts = {}) =>
    h(
      "tr",
      {},
      h("th", { class: "run-metric-col", scope: "row" }, label),
      cells.map((cell) => h("td", { class: "num run-val-cell" }, cell)),
      h("td", { class: "run-spark-cell" }, sparkValues ? sparkline(sparkValues, sparkOpts) : h("span", { class: "muted" }, "—"))
    );

  const rows = [];

  // 1. Reward & group signal strength
  if (!blind && hasAnyV4) {
    rows.push(groupHead(t("奖励分布与同题组信号强度")));
    rows.push(
      metricRow(
        t("R 均值"),
        steps.map((s) => (s.v4 ? h("a", { href: libHref(s.collection, { sort: "v4_r" }) }, fmtNum(s.v4.r_mean)) : "—")),
        steps.map((s) => s.v4?.r_mean),
        { min: 0, max: 1, color: "#3f5fa8" }
      )
    );
    rows.push(
      metricRow(
        t("R 中位数"),
        steps.map((s) => (s.v4 ? h("a", { href: libHref(s.collection, { sort: "v4_r" }) }, fmtNum(s.v4.r_median)) : "—")),
        steps.map((s) => s.v4?.r_median),
        { min: 0, max: 1, color: "#26768b" }
      )
    );
    rows.push(
      metricRow(
        t("最高档（pass）"),
        steps.map((s) => {
          if (!s.v4 || !s.v4.scored) return "—";
          const top = s.v4.top_tier ?? s.v4.tier4 ?? 0;
          return h("a", { href: libHref(s.collection, { v4_tier: "top" }) }, fmtCellRatio(top, s.v4.scored, 0));
        }),
        steps.map((s) => s.v4?.top_tier_share ?? s.v4?.tier4_share),
        { min: 0, max: 1, color: TIER_COLORS["4"], unit: "%" }
      )
    );
    const tierOrder = activeTierOrder(steps);
    for (const tk of tierOrder) {
      rows.push(
        metricRow(
          tk === "masked" ? "masked" : "tier " + tk,
          steps.map((s) => {
            if (!s.v4 || !s.v4.decks) return "—";
            const count = s.v4.tiers?.[tk] || 0;
            return h("a", { href: libHref(s.collection, { v4_tier: tk }) }, fmtCellRatio(count, s.v4.decks, 0));
          }),
          steps.map((s) => (s.v4?.decks ? (s.v4.tiers?.[tk] || 0) / s.v4.decks : null)),
          { min: 0, max: 1, color: tk === "3" && !tierOrder.includes("4") ? TIER_COLORS["4"] : TIER_COLORS[tk], unit: "%" }
        )
      );
    }
    rows.push(
      metricRow(
        t("同题组无训练信号（同题 R 全相同或全 masked）"),
        steps.map((s) => {
          const gs = s.group_signal;
          if (!gs?.has_v4 || !gs.multi_rollout_tasks) return "—";
          return h(
            "a",
            {
              href: "#/groups?collection=" + encodeURIComponent(s.collection) + "&zero_signal=1",
              title: t("全 masked：{m} · 同 R：{r}", { m: gs.zero_signal_all_masked, r: gs.zero_signal_same_r }),
            },
            gs.zero_signal_tasks + "/" + gs.multi_rollout_tasks + " (" + percent(gs.zero_signal_share, 0) + ")"
          );
        }),
        steps.map((s) => s.group_signal?.zero_signal_share),
        { min: 0, max: 1, color: "#a46a17", unit: "%" }
      )
    );
    for (const sk of ["a_L3", "m", "p", "q"]) {
      if (!steps.some((s) => (s.v4?.subscores?.[sk]?.n || 0) > 0)) continue;
      rows.push(
        metricRow(
          t("子分 {key} 均值", { key: sk }),
          steps.map((s) => {
            const sub = s.v4?.subscores?.[sk];
            return sub?.n ? h("a", { href: libHref(s.collection, { sort: "v4_r" }) }, fmtNum(sub.mean, 3) + " (n=" + sub.n + ")") : "—";
          }),
          steps.map((s) => s.v4?.subscores?.[sk]?.mean),
          { min: 0, max: 1, color: "#7659a6" }
        )
      );
    }
  }

  // 2. Underlying trial failures
  rows.push(groupHead(t("底层 trial 失败种类（不被 v4 覆盖）")));
  rows.push(
    metricRow(
      t("底层 trial 失败合计"),
      steps.map((s) => h("a", { href: libHref(s.collection, { failure_kind: "any" }) }, fmtCellRatio(s.trial_failures.trial_failure_total, s.trial_failures.total, 1))),
      steps.map((s) => s.trial_failures.trial_failure_share),
      { min: 0, max: 1, color: "#b94b47", unit: "%" }
    )
  );
  for (const kind of ["budget", "infra", "grader", "agent", "other"]) {
    if (!steps.some((s) => (s.trial_failures.kind_counts?.[kind] || 0) > 0)) continue;
    rows.push(
      metricRow(
        tb(ctx.taxonomy?.failure_kinds?.[kind] || kind),
        steps.map((s) => {
          const c = s.trial_failures.kind_counts?.[kind] || 0;
          return h("a", { href: libHref(s.collection, { failure_kind: kind }) }, fmtCellRatio(c, s.trial_failures.total, 1));
        }),
        steps.map((s) => (s.trial_failures.total ? (s.trial_failures.kind_counts?.[kind] || 0) / s.trial_failures.total : null)),
        { min: 0, max: 1, color: "#b94b47", unit: "%" }
      )
    );
  }

  // 3. Medians: steps, tokens, completion_tokens, duration, thinking_ratio, loop_step_ratio (neutral color!)
  rows.push(groupHead(t("长度、思考与打转中位数（中性指标）")));
  const medianSpecs = [
    ["steps", t("步数中位数"), (v) => (v == null ? "—" : Number.isInteger(v) ? String(v) : Number(v).toFixed(1)), "steps", {}],
    ["tokens", t("总 token 中位数"), (v) => (v == null ? "—" : formatCount(Math.round(v))), "tokens", {}],
    ["completion_tokens", t("生成 token 中位数"), (v) => (v == null ? "—" : formatCount(Math.round(v))), "completion_tokens", {}],
    ["duration_ms", t("时长中位数"), (v) => (v == null ? "—" : formatDuration(v)), "duration", {}],
    ["thinking_ratio", t("思考占比中位数"), (v) => (v == null ? "—" : percent(v, 1)), "thinking_ratio", { min: 0, max: 1, unit: "%" }],
    ["loop_step_ratio", t("打转步数占比中位数"), (v) => (v == null ? "—" : percent(v, 1)), "", { min: 0, max: 1, unit: "%" }],
  ];
  for (const [key, label, fmt, sortKey, opts] of medianSpecs) {
    rows.push(
      metricRow(
        label,
        steps.map((s) => {
          const v = s.medians?.[key];
          return v == null ? "—" : h("a", { href: libHref(s.collection, sortKey ? { sort: sortKey } : {}) }, fmt(v));
        }),
        steps.map((s) => s.medians?.[key]),
        { color: "#667085", ...opts }
      )
    );
  }

  // 4. Part 1 D1 signals
  for (const [, title, keys] of SIGNAL_GROUPS) {
    rows.push(groupHead(title));
    for (const key of keys) {
      const label = tb(ctx.taxonomy?.flags?.[key] || key);
      rows.push(
        metricRow(
          label,
          steps.map((s) => {
            const entry = s.signals?.[key];
            if (!entry || !entry.applicable) return "—";
            return h("a", { href: libHref(s.collection, { flag: key }) }, fmtCellRatio(entry.hits, entry.applicable, 1));
          }),
          steps.map((s) => s.signals?.[key]?.share),
          { min: 0, max: 1, color: "#3f5fa8", unit: "%" }
        )
      );
    }
  }

  // 5. Design behaviour
  rows.push(groupHead(t("设计行为（「看图」指有看图调用且模型未说看不到）")));
  rows.push(
    metricRow(
      t("从没看到过图"),
      steps.map((s) => (s.design?.applicable ? h("a", { href: libHref(s.collection) }, fmtCellRatio(s.design.never_looked, s.design.applicable, 1)) : "—")),
      steps.map((s) => s.design?.never_looked_share),
      { min: 0, max: 1, color: "#667085", unit: "%" }
    )
  );
  rows.push(
    metricRow(
      t("最后一次看图之后又改了"),
      steps.map((s) => (s.design?.applicable ? h("a", { href: libHref(s.collection) }, fmtCellRatio(s.design.changed_after_last_look, s.design.applicable, 1)) : "—")),
      steps.map((s) => s.design?.changed_after_last_look_share),
      { min: 0, max: 1, color: "#667085", unit: "%" }
    )
  );
  rows.push(
    metricRow(
      t("看图后再改轮数中位数"),
      steps.map((s) => (s.design?.cycles_median != null ? h("a", { href: libHref(s.collection) }, String(s.design.cycles_median)) : "—")),
      steps.map((s) => s.design?.cycles_median),
      { color: "#667085" }
    )
  );

  // 6. Top changing v4 checks
  if (!blind && (payload.top_checks || []).length) {
    rows.push(groupHead(t("失败率变化最大的 v4 检查项")));
    for (const chk of payload.top_checks) {
      const deltaNote = chk.delta == null ? "" : " (" + (chk.delta > 0 ? "+" : "") + (chk.delta * 100).toFixed(1) + "pp)";
      rows.push(
        metricRow(
          h("span", {}, h("code", {}, chk.id), deltaNote ? h("small", { class: "muted" }, deltaNote) : null),
          steps.map((s) => {
            if (!s.v4 || !s.v4.decks) return "—";
            const entry = s.checks?.[chk.id];
            const d = entry?.decks || 0;
            return h("a", { href: libHref(s.collection, { v4_check: chk.id }) }, fmtCellRatio(d, s.v4.decks, 0));
          }),
          steps.map((s) => (s.v4?.decks ? (s.checks?.[chk.id]?.decks || 0) / s.v4.decks : null)),
          { min: 0, max: 1, color: chk.delta != null && chk.delta < 0 ? "#3f7a52" : chk.delta != null && chk.delta > 0 ? "#b94b47" : "#3f5fa8", unit: "%" }
        )
      );
    }
  }

  const mainTable = h(
    "section",
    { class: "panel stat-card run-table-wrap" },
    h(
      "div",
      { class: "panel-head" },
      h("div", {}, h("h2", {}, t("指标 × Step 总表")), h("p", {}, t("点击任意单元格跳到对应集合与筛选条件的轨迹库；所有比例均带 n/N。")))
    ),
    h(
      "div",
      { class: "table-scroll" },
      h(
        "table",
        { class: "stat-table run-table" },
        h(
          "thead",
          {},
          h(
            "tr",
            {},
            h("th", { class: "run-metric-col" }, t("指标")),
            steps.map((s) =>
              h(
                "th",
                { class: "num run-step-head" },
                h("a", { href: libHref(s.collection), title: s.collection }, s.collection),
                h(
                  "small",
                  {},
                  (s.rl_step != null ? "step " + s.rl_step + " · " : "") + t("{n} 题 / {e} 条", { n: s.tasks, e: s.episodes })
                )
              )
            ),
            h("th", { class: "run-spark-cell" }, t("趋势"))
          )
        ),
        h("tbody", {}, rows)
      )
    )
  );

  clear(body, pickerPanel, notice, trendStrip, mainTable);
}
