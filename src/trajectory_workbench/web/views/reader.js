import { api } from "../api.js";
import { chip, clear, debounce, details, empty, h, persist, remember } from "../dom.js";
import {
  LAYER_LABELS,
  OUTCOME_LABELS,
  PHASE_LABELS,
  ROLE_LABELS,
  WORK_LABELS,
  formatBytes,
  formatClock,
  formatCount,
  formatDuration,
  outcomeTone,
  editDiff,
  claimConsistency,
  editView,
  foldText,
  lineDiff,
  railCells,
  tierClass,
  tierText,
  trackCells,
  v4Status,
} from "../presentation.mjs";
import { renderJevPanel } from "./jev.js";
import { createAnnotations } from "./annotations.js";
import { renderLedgerPanel } from "./ledgers.js";
import { highlighted } from "./search.js";
import { renderMohPanels } from "./moh.js";
import { renderReviewPanel } from "./review.js";
import { renderV4Reward } from "./v4reward.js";
import { createReplay } from "./replay.js";
import { t, tb } from "../i18n.mjs";

const TEXT_CLIP = 6000;
const THINKING_HEAD = 600;
const CHANGE_LABELS = { edit: t("改动"), write: t("写入"), patch: t("补丁") };
// foldText says what it hid in "行" (lines) or "字" (characters).
const UNIT_LABELS = { 行: t("行"), 字: t("字") };
// Step-bar colours without Jev phases: the legend and the cell tooltips use the same names.
const RAIL_LABELS = { user: t("用户"), assistant: t("模型回复"), tool: t("工具调用"), system: t("系统"), result: t("结果"), "layer-hook": "Hook" };
// Folded and clipped blocks, with their full text and how to open them (a search link opens the
// block that holds the searched term).
const expandable = new WeakMap();

export async function renderReader(root, trajectoryId, ctx, still, params = new URLSearchParams()) {
  clear(root, empty(t("读取轨迹…")));
  const [run, episode] = await Promise.all([api.trajectory(trajectoryId), api.episode(trajectoryId).catch(() => null)]);
  if (!still()) return;
  // Calls that launched a subagent in this episode, by call id.
  const spawned = new Map();
  (episode?.subagents || []).forEach((sub) => {
    if (sub.spawn?.trajectory_id === trajectoryId) spawned.set(sub.spawn.call_id, sub);
  });

  const state = {
    run,
    review: run.review,
    jev: run.jev,
    highlight: null, // {label, steps:Set}
    roles: new Set(["user", "assistant", "tool", "result"]),
    search: "",
    onlyHighlighted: false,
    revealed: !ctx.blind || Boolean(run.review?.predicted_status),
    compact: remember("reader.compact") === "1",
    // How much of the model's thinking a step shows: "head" (its opening), "full", "folded".
    thinking: remember("reader.thinking") || "head",
  };
  // What the run built (replayed file versions), its design behaviours, and the step
  // behind each failed reward check. Loaded after the page: it parses the whole run.
  const replay = createReplay({
    trajectoryId,
    jump: (step) => jumpTo(step),
    onLoaded: () => { if (still()) renderHeader(); },
  });

  const notes = createAnnotations({ ctx }, trajectoryId, () => {
    transcript.querySelectorAll("article.message").forEach((article) => notes.decorate(article.querySelector(".step-notes"), Number(article.dataset.step)));
    renderRail();
  });
  const header = h("header", { class: "reader-head panel" });
  const episodeStrip = renderEpisodeStrip(episode, trajectoryId, ctx);
  const taskCard = h("section", { class: "task-card panel" });
  const v4Slot = h("div", { class: "v4-slot" });
  const signalRow = h("section", { class: "signal-row" });
  const rail = h("div", { class: "step-rail", role: "list", "aria-label": t("步骤条") });
  const contextRow = h("div", { class: "track-row context-row", "aria-label": t("每步上下文大小") });
  const clockRow = h("div", { class: "track-row clock-row", "aria-label": t("每步耗时") });
  const trackLegend = h("div", { class: "track-legend" });
  // The three rows share one scroll box so their cells stay aligned on long runs.
  const railPanel = h(
    "section",
    { class: "rail-panel panel" },
    h("div", { class: "rail-legend" }),
    h("div", { class: "rail-scroll" }, rail, replay.lane, contextRow, clockRow),
    trackLegend,
    h("div", { class: "track-legend" }, replay.laneLegend)
  );
  const transcriptTools = h("div", { class: "transcript-tools" });
  const transcript = h("div", { class: "messages" });
  const more = h("div", { class: "pager" });
  const earlier = h("div", { class: "pager" });
  const side = h("aside", { class: "inspector" });
  const reviewSlot = h("div");
  const jevSlot = h("div");
  // Analysis first; the reading record is its own tab (first only when judging blind).
  const analysisPane = h("div", { class: "side-pane" });
  const reviewPane = h("div", { class: "side-pane" }, reviewSlot);
  const ledgerPane = h("div", { class: "side-pane" });
  const tabs = h("div", { class: "side-tabs" });
  let activeTab = ctx.blind && !run.review?.predicted_status ? "review" : "analysis";
  let ledgerPanel = null;
  function renderTabs() {
    clear(
      tabs,
      [["analysis", t("分析")], ["ledgers", t("台账")], ["review", t("阅读记录") + (state.review?.updated_at ? " ✓" : "")]].map(([key, label]) =>
        h("button", { type: "button", "aria-pressed": String(activeTab === key), onclick: () => { activeTab = key; renderTabs(); } }, label)
      )
    );
    analysisPane.classList.toggle("hidden", activeTab !== "analysis");
    ledgerPane.classList.toggle("hidden", activeTab !== "ledgers");
    reviewPane.classList.toggle("hidden", activeTab !== "review");
    if (activeTab === "ledgers") ledgerPanel?.open();
  }
  clear(
    root,
    header,
    episodeStrip,
    taskCard,
    v4Slot,
    replay.panel,
    signalRow,
    railPanel,
    h("div", { class: "work-grid" }, h("section", { class: "transcript panel" }, transcriptTools, earlier, transcript, more), side)
  );
  analysisPane.append(jevSlot);
  side.append(tabs, analysisPane, ledgerPane, reviewPane);

  let shownTurning = state.review?.turning_step ?? null;
  const api_ = {
    state,
    ctx,
    jump: (step) => jumpTo(step),
    highlight: (label, steps) => setHighlight(label, steps),
    setTurning: (step) => {
      activeTab = "review";
      renderTabs();
      review.setTurning(step);
    },
    reveal: () => {
      state.revealed = true;
      renderHeader();
      renderSignals();
      jevPanel?.refresh();
    },
    onJev: (jev) => {
      state.jev = jev;
      jevByStep = indexJev(jev);
      renderSignals();
      renderRail();
      renderTranscriptMarks();
      // The turning-point candidates come from the Jev summary.
      review.refresh();
    },
    onReview: (reviewValue) => {
      // Autosaves of typed text arrive here too: only a new turning point changes the step bar
      // and the step marks. (The review panel edits the saved object in place, so compare with
      // what was last drawn, not with state.review.)
      const turning = reviewValue?.turning_step ?? null;
      state.review = reviewValue;
      renderTabs();
      if (turning === shownTurning) return;
      shownTurning = turning;
      renderRail();
      renderTranscriptMarks();
    },
  };

  // ---- header & task --------------------------------------------------------------

  function renderHeader() {
    const outcome = run.outcome || {};
    const nav = ctx.queueNav;
    const position = nav ? nav.ids.indexOf(trajectoryId) : -1;
    const navButtons = nav && position >= 0
      ? h(
          "div",
          { class: "queue-nav" },
          h("button", { type: "button", disabled: position <= 0, onclick: () => ctx.navigate("#/t/" + encodeURIComponent(nav.ids[position - 1])) }, t("← 上一条")),
          h("span", {}, t("练习 {n} / {total}", { n: position + 1, total: nav.ids.length })),
          h("button", { type: "button", disabled: position >= nav.ids.length - 1, onclick: () => ctx.navigate("#/t/" + encodeURIComponent(nav.ids[position + 1])) }, t("下一条 →"))
        )
      : null;
    const meta = run.meta || {};
    const facts = [
      run.collection,
      run.adapter_id,
      meta.harness && meta.harness !== run.adapter_id ? meta.harness + (meta.harness_version ? " " + meta.harness_version : "") : null,
      meta.model || run.metrics.model,
      meta.group_role && meta.group_role !== "main" ? ROLE_LABELS[meta.group_role] + (meta.segment ? " #" + meta.segment : "") : null,
    ].filter(Boolean);
    let verdict;
    if (!state.revealed) {
      verdict = h("div", { class: "verdict hidden-verdict" }, h("strong", {}, t("评分已隐藏")), h("span", {}, t("在右侧先给出你的判断")));
    } else if (run.v4_reward) {
      // Judged by the v4 reward; the harness verifier's result is shown but does not count.
      verdict = h(
        "div",
        { class: "verdict " + tierClass(run.v4_reward) },
        h("small", { class: "verdict-source" }, t("v4 奖励（以此为准）")),
        h("strong", {}, tierText(run.v4_reward)),
        h("span", {}, t("评测脚本：{status}（不作数）", { status: OUTCOME_LABELS[outcome.status] || outcome.status || t("无评分") }))
      );
    } else {
      verdict = h(
        "div",
        { class: "verdict " + outcomeTone(outcome.status) },
        h("small", { class: "verdict-source" }, t("评测脚本 verifier，不是 RL reward")),
        h("strong", {}, OUTCOME_LABELS[outcome.status] || outcome.status || t("无评分")),
        h("span", {}, [outcome.score != null ? "score " + outcome.score : null, outcome.reason, outcome.source].filter(Boolean).join(" · ") || t("来源未提供评分")),
        outcome.infra_failure ? chip(t("疑似基础设施失败"), "warn") : null
      );
    }
    // The v4 reward is a score too: in blind mode it waits for the reader's own verdict.
    clear(v4Slot, run.v4_reward ? (state.revealed ? renderV4Reward(run.v4_reward, { checkNote: replay.checkNote }) : h("section", { class: "panel v4-reward hidden-verdict" }, h("strong", {}, t("v4 奖励已隐藏：先给出你的判断")))) : null);
    clear(
      header,
      h(
        "div",
        { class: "reader-identity" },
        h("span", { class: "eyebrow" }, facts.join(" · ")),
        h("h1", {}, run.title),
        h("code", {}, run.source_path + (meta.sample_id ? " # " + meta.sample_id : ""))
      ),
      h("div", { class: "reader-side" }, verdict, navButtons, compareButton())
    );
  }

  function compareButton() {
    const picked = ctx.compareSelection.includes(trajectoryId);
    const others = ctx.compareSelection.filter((item) => item !== trajectoryId);
    return h(
      "div",
      { class: "inline" },
      h("button", { type: "button", class: "secondary", onclick: () => { ctx.toggleCompare(trajectoryId); renderHeader(); } }, picked ? t("✓ 已加入对比") : t("加入对比")),
      others.length ? h("a", { class: "link-button", href: "#/pair/" + encodeURIComponent(others[0]) + "/" + encodeURIComponent(trajectoryId) }, t("与已选的对比 →")) : null
    );
  }

  function renderTask() {
    const task = run.task || {};
    const instruction = task.instruction || t("（来源里没有可识别的任务说明）");
    const metrics = run.metrics || {};
    const numbers = [
      [t("步"), run.step_index.length],
      [t("工具调用"), metrics.tool_calls],
      [t("工具报错"), metrics.tool_errors],
      [t("时长"), metrics.has_clock || metrics.wall_ms ? formatDuration(metrics.wall_ms ?? metrics.max_offset_ms) : "—"],
      ["tokens", formatCount(metrics.total_tokens)],
      // Sources that do not record cost store 0: show it as unknown, like null.
      [t("费用"), Number(metrics.total_cost_usd) ? "$" + Number(metrics.total_cost_usd).toFixed(2) : "—"],
    ];
    const body = h("div", { class: "task-text" }, instruction.length > 1200 ? instruction.slice(0, 1200) + "…" : instruction);
    const toggle = instruction.length > 1200
      ? h("button", { type: "button", class: "link-button", onclick: () => { body.textContent = instruction; toggle.remove(); } }, t("展开全文"))
      : null;
    clear(
      taskCard,
      h("div", { class: "task-main" }, h("span", { class: "eyebrow" }, t("任务") + (task.id ? " · " + task.id : "")), body, toggle, deliverableLinks(task)),
      h("dl", { class: "task-numbers" }, numbers.map(([label, value]) => h("div", {}, h("dt", {}, label), h("dd", {}, String(value ?? "—")))))
    );
  }

  /** What the run produced, served from the run directory (sandboxed origin). */
  function deliverableLinks(task) {
    const files = task.deliverables || [];
    if (!files.length) return null;
    return h(
      "div",
      { class: "task-files" },
      h("span", { class: "eyebrow" }, t("产出文件")),
      ...files.map((file) =>
        h(
          "a",
          { href: api.fileUrl(trajectoryId, file.path), target: "_blank", rel: "noopener noreferrer", title: file.path },
          file.path.split("/").pop() + (file.bytes != null ? " · " + formatBytes(file.bytes) : "")
        )
      )
    );
  }

  // ---- signals --------------------------------------------------------------------

  function renderSignals() {
    const chips = [];
    const suppressed = new Set(run.signals?.suppressed || []);
    const flags = (run.signals?.flags || []).filter((flag) => !suppressed.has(flag.key));
    (run.signals?.flags || []).filter((flag) => suppressed.has(flag.key)).forEach((flag) => {
      chips.push(h("span", { class: "signal muted", title: t("后面还有上下文分段，这条信号只看 episode 的最后一段") }, h("b", {}, tb(flag.label)), h("span", {}, t("后续分段继续，不计"))));
    });
    flags.forEach((flag) => {
      chips.push(
        h(
          "button",
          { type: "button", class: "signal " + flag.severity, title: tb(flag.detail), onclick: () => setHighlight(t("规则 · {label}", { label: tb(flag.label) }), flag.steps) },
          h("b", {}, tb(flag.label)),
          h("span", {}, tb(flag.detail))
        )
      );
    });
    const values = run.signals?.values || {};
    if (values.verified_after_last_change === true && values.verification) {
      chips.push(
        h(
          "button",
          { type: "button", class: "signal ok", onclick: () => setHighlight(t("最后改动后的检查"), [values.verification.step]) },
          h("b", {}, t("改完有检查")),
          h("span", {}, "#" + values.verification.step + " " + tb(values.verification.reason))
        )
      );
    }
    const summary = state.jev?.summary;
    if (summary) {
      Object.entries(summary.flagged || {}).forEach(([key, steps]) => {
        if (key === "notices_problem") return;
        chips.push(
          h(
            "button",
            { type: "button", class: "signal jev", onclick: () => setHighlight("Jev · " + jevLabel(key), steps) },
            h("b", {}, "Jev · " + jevLabel(key)),
            h("span", {}, t("{count} 步", { count: steps.length }))
          )
        );
      });
      if (summary.claims_done_unverified?.length) {
        chips.push(h("button", { type: "button", class: "signal jev warn", onclick: () => setHighlight(t("Jev · 未验证即宣称完成"), summary.claims_done_unverified) }, h("b", {}, t("Jev · 未验证即宣称完成")), h("span", {}, summary.claims_done_unverified.map((s) => "#" + s).join(" "))));
      }
      const consistency = claimConsistency(summary.final_claim, v4Status(run.v4_reward) || (run.outcome || {}).status);
      if (state.revealed && consistency === "overclaim") chips.push(h("span", { class: "signal bad" }, h("b", {}, t("声称完成但评分失败")), h("span", {}, t("对比最终汇报与评分"))));
      if (state.revealed && consistency === "underclaim") chips.push(h("span", { class: "signal warn" }, h("b", {}, t("自称未完成但评分通过")), h("span", {}, t("评分器可能太松"))));
    }
    const layers = values.layers || {};
    const layerText = Object.entries(layers).filter(([, count]) => count).map(([key, count]) => (LAYER_LABELS[key.replace("_events", "")] || key) + " " + count);
    clear(
      signalRow,
      chips.length ? chips : h("span", { class: "muted" }, t("规则信号没有触发")),
      layerText.length ? h("span", { class: "layer-summary", title: t("工具调用与事件按 harness 层归属") }, t("harness 层：{list}", { list: layerText.join(" · ") })) : null
    );
  }

  function setHighlight(label, steps) {
    state.highlight = steps && steps.length ? { label, steps: new Set(steps) } : null;
    renderRail();
    renderTranscriptMarks();
    renderTranscriptTools();
    if (state.onlyHighlighted) loadMessages();
    else if (steps?.length) jumpTo(steps[0]);
  }

  // ---- rail -----------------------------------------------------------------------

  // Mark on the rail which steps are on screen (the rail doubles as a minimap).
  const visible = new Set();
  const observer = new IntersectionObserver((entries) => {
    entries.forEach((entry) => {
      const step = Number(entry.target.dataset.step);
      if (entry.isIntersecting) visible.add(step);
      else visible.delete(step);
    });
    rail.querySelectorAll(".rail-cell.in-view").forEach((cell) => cell.classList.remove("in-view"));
    visible.forEach((step) => rail.children[step - 1]?.classList.add("in-view"));
  });

  function renderRail() {
    const noted = notes.steps();
    const cells = railCells(run.step_index, {
      jevSteps: state.jev?.steps?.steps || [],
      flaggedSteps: state.highlight?.steps || new Set(),
      turningStep: state.review?.turning_step ?? null,
    });
    clear(
      rail,
      cells.map((cell) =>
        h("button", {
          type: "button",
          class: ["rail-cell", "k-" + cell.kind, cell.error && "error", cell.flagged && "flagged", cell.turning && "turning", noted.has(cell.step) && "noted"].filter(Boolean).join(" "),
          title: "#" + cell.step + " · " + railLabel(cell.kind) + (cell.error ? " · " + t("工具报错") : ""),
          onclick: () => jumpTo(cell.step),
        })
      )
    );
    const hasPhase = Boolean(state.jev?.steps?.steps?.length);
    const legend = hasPhase
      ? Object.entries(PHASE_LABELS).map(([key, label]) => h("span", { class: "legend k-" + key }, label))
      : Object.entries(RAIL_LABELS).map(([key, label]) => h("span", { class: "legend k-" + key }, label));
    clear(
      railPanel.querySelector(".rail-legend"),
      h("strong", {}, hasPhase ? t("步骤条 · Jev 阶段") : t("步骤条")),
      legend,
      h("span", { class: "legend error" }, t("工具报错")),
      h("span", { class: "legend turning" }, t("转折点")),
      noted.size ? h("span", { class: "legend noted" }, t("批注 {count}", { count: noted.size })) : null,
      state.highlight ? h("span", { class: "legend flagged" }, t("高亮：{label}（{count}）", { label: state.highlight.label, count: state.highlight.steps.size })) : null
    );
      visible.forEach((step) => rail.children[step - 1]?.classList.add("in-view"));
  }

  function renderTracks() {
    const metrics = run.metrics || {};
    const cells = trackCells(run.step_index, metrics.context_window);
    const hasContext = cells.some((cell) => cell.context != null);
    const hasClock = cells.some((cell) => cell.duration_ms != null);
    const cell = (item, child, extraClass, title) =>
      h("button", { type: "button", class: "track-cell " + extraClass, title, onclick: () => jumpTo(item.step) }, child);
    contextRow.hidden = !hasContext;
    clockRow.hidden = !hasClock;
    clear(
      contextRow,
      cells.map((item) =>
        cell(
          item,
          h("span", { class: "context-bar" + (item.measured ? "" : " estimated"), style: { height: Math.max(item.context ? 4 : 0, item.ratio * 100) + "%" } }),
          item.compaction ? "compaction" : "",
          "#" + item.step + " · " + t("上下文 {value}", { value: item.context == null ? "—" : formatCount(item.context) + " tokens" + (item.measured ? "" : t("（估算）")) }) + (item.compaction ? " · " + t("压缩边界") : "")
        )
      )
    );
    clear(
      clockRow,
      cells.map((item) => cell(item, null, "heat-" + item.heat, "#" + item.step + " · " + (item.duration_ms == null ? t("无时间") : t("到下一步 {duration}", { duration: formatDuration(item.duration_ms) }))))
    );
    const measured = metrics.context_measured_steps > 0;
    const facts = [
      hasContext ? t("上下文峰值 {peak}", { peak: formatCount(metrics.context_peak) }) + (measured ? "" : t("（按字数估算）")) + (metrics.context_window ? " / " + t("窗口 {window}", { window: formatCount(metrics.context_window) }) : "") : null,
      metrics.compactions ? t("压缩 {count} 次", { count: metrics.compactions }) : null,
      metrics.longest_gap_ms != null ? t("最长停顿 {duration}", { duration: formatDuration(metrics.longest_gap_ms) }) : null,
    ].filter(Boolean);
    clear(
      trackLegend,
      facts.length ? h("span", {}, facts.join(" · ")) : null,
      hasContext ? h("span", { class: "legend context" }, t("上下文")) : null,
      hasContext && metrics.compactions ? h("span", { class: "legend compaction" }, t("压缩边界")) : null,
      hasClock ? [["fast", "<10s"], ["normal", "<1min"], ["slow", "<5min"], ["stall", "≥5min"]].map(([key, label]) => h("span", { class: "legend heat-" + key }, label)) : null
    );
  }

  // ---- transcript -----------------------------------------------------------------

  function renderTranscriptTools() {
    const roleButtons = [["user", t("用户")], ["assistant", t("模型")], ["system", t("系统/Hook")], ["result", t("结果")]].map(([role, label]) => {
      const pressed = role === "assistant" ? state.roles.has("assistant") : state.roles.has(role);
      return h(
        "button",
        {
          type: "button",
          "aria-pressed": String(pressed),
          onclick: () => {
            const roles = role === "assistant" ? ["assistant", "tool"] : [role];
            roles.forEach((item) => (pressed ? state.roles.delete(item) : state.roles.add(item)));
            renderTranscriptTools();
            loadMessages();
          },
        },
        label
      );
    });
    const search = h("input", { type: "search", placeholder: t("搜索消息、命令、输出"), value: state.search });
    search.addEventListener("input", debounce(() => { state.search = search.value.trim(); loadMessages(); }, 220));
    const only = state.highlight
      ? h("label", { class: "only-toggle" }, h("input", { type: "checkbox", checked: state.onlyHighlighted, onchange: (event) => { state.onlyHighlighted = event.target.checked; loadMessages(); } }), t("只看高亮步骤"))
      : null;
    const clearHighlight = state.highlight ? h("button", { type: "button", class: "link-button", onclick: () => setHighlight(null, null) }, t("清除高亮")) : null;
    const compact = h("button", { type: "button", "aria-pressed": String(Boolean(state.compact)), title: t("一步一行（c）"), onclick: () => setCompact(!state.compact) }, t("紧凑"));
    const thinking = h(
      "select",
      {
        "aria-label": t("思考内容显示多少"),
        title: t("思考内容显示多少"),
        onchange: (event) => {
          state.thinking = event.target.value;
          persist("reader.thinking", state.thinking);
          const at = focused ? Number(focused.dataset.step) : null;
          loadMessages(windowStart, "replace", Math.max(PAGE, windowEnd - windowStart)).then(() => { if (at) document.getElementById("step-" + at)?.scrollIntoView({ block: "center" }); });
        },
      },
      [["head", t("思考：显示开头")], ["full", t("思考：全部展开")], ["folded", t("思考：收起")]].map(([value, label]) => h("option", { value, selected: state.thinking === value }, label))
    );
    const training = h(
      "button",
      {
        type: "button",
        "aria-pressed": String(Boolean(state.training)),
        title: t("SFT 训练视角：模型自己的回合（被训练）高亮，上下文变淡"),
        onclick: () => {
          state.training = !state.training;
          transcript.classList.toggle("training-view", state.training);
          renderTranscriptTools();
        },
      },
      t("训练视角")
    );
    clear(transcriptTools, h("div", { class: "role-filters" }, roleButtons), search, only, clearHighlight, compact, thinking, training, exportPanel, shortcuts);
  }

  // The transcript shows a window [windowStart, windowEnd) of the (filtered) message list,
  // so a deep link can open at step 3000 without loading everything before it.
  let messageToken = 0;
  let windowStart = 0;
  let windowEnd = 0;
  const PAGE = 300;
  async function loadMessages(offset = 0, mode = "replace", limit = PAGE) {
    const token = ++messageToken;
    if (mode === "replace") clear(transcript, empty(t("读取消息…")));
    const onlyHighlighted = state.onlyHighlighted && state.highlight;
    // Highlighted steps page like the full list (the server returns at most 500 per request).
    const params = onlyHighlighted
      ? { steps: [...state.highlight.steps].join(","), offset, limit }
      : { roles: [...state.roles].join(","), search: state.search, offset, limit };
    const payload = await api.messages(trajectoryId, params);
    if (token !== messageToken || !still()) return;
    const nodes = payload.items.map((message) => renderMessage(message));
    if (mode === "prepend") {
      const anchor = transcript.firstElementChild;
      const before = anchor ? anchor.getBoundingClientRect().top : 0;
      transcript.prepend(...nodes);
      windowStart = payload.offset;
      const scroller = scrollParent(transcript);
      if (anchor && scroller) scroller.scrollTop += anchor.getBoundingClientRect().top - before;
    } else if (mode === "append") {
      transcript.append(...nodes);
      windowEnd = payload.offset + payload.items.length;
    } else {
      transcript.replaceChildren(...nodes);
      windowStart = payload.offset;
      windowEnd = payload.offset + payload.items.length;
      if (!payload.items.length) transcript.append(empty(t("没有符合筛选的消息")));
    }
    clear(
      earlier,
      windowStart > 0
        ? h("button", { type: "button", onclick: () => loadMessages(Math.max(0, windowStart - PAGE), "prepend", Math.min(PAGE, windowStart)) }, t("加载前面的（还有 {count} 条）", { count: windowStart }))
        : null
    );
    clear(
      more,
      windowEnd < payload.total
        ? h("button", { type: "button", onclick: () => loadMessages(windowEnd, "append") }, t("继续加载（到第 {end} 条，共 {total} 条）", { end: windowEnd, total: payload.total }))
        : h("span", { class: "muted" }, t("{count} 条消息", { count: payload.total }))
    );
    renderTranscriptMarks();
  }

  const tokensByStep = new Map(run.step_index.map((item) => [item.step, item.tokens || { trained: 0, context: 0 }]));
  const residueSteps = new Set((run.readiness?.issues || []).filter((issue) => issue.key === "residue_in_trained").flatMap((issue) => issue.steps));
  function trainingBadge(step) {
    const tokens = tokensByStep.get(step) || { trained: 0, context: 0 };
    return h(
      "span",
      { class: "training-badge" + (tokens.trained ? " trained" : "") },
      tokens.trained ? t("训练 {count}", { count: formatCount(tokens.trained) }) : t("上下文 {value}", { value: formatCount(tokens.context) }),
      residueSteps.has(step) ? " · " + t("含 harness 痕迹") : ""
    );
  }

  // Per-step lookups for the step marks, built once instead of searched for every step.
  const indexJev = (jev) => new Map((jev?.steps?.steps || []).map((item) => [item.step, item]));
  let jevByStep = indexJev(state.jev);
  const signalsByStep = new Map();
  {
    const suppressed = new Set(run.signals?.suppressed || []);
    (run.signals?.flags || []).forEach((flag) => {
      if (suppressed.has(flag.key)) return;
      new Set(flag.steps).forEach((step) => {
        if (!signalsByStep.has(step)) signalsByStep.set(step, []);
        signalsByStep.get(step).push([tb(flag.label), flag.severity]);
      });
    });
  }
  const jevThresholds = ctx.taxonomy.jev_thresholds || {};
  const jevUnvalidated = new Set(ctx.taxonomy.jev_unvalidated || []);

  function stepFlags(step) {
    const labels = [...(signalsByStep.get(step) || [])];
    const record = jevByStep.get(step);
    Object.entries(record?.p || {}).forEach(([key, p]) => {
      if (key === "notices_problem" || jevUnvalidated.has(key)) return;
      if (p >= (jevThresholds[key] ?? 0.5)) labels.push(["Jev · " + jevLabel(key) + " " + Math.round(p * 100) + "%", "jev"]);
    });
    if (record?.work && record.work !== "polish") labels.push([t("改动：{work}", { work: WORK_LABELS[record.work] || record.work }), "muted"]);
    return { labels, phase: record?.phase, problem: (record?.p?.notices_problem || 0) >= 0.5 };
  }

  function renderMessage(message) {
    const article = h("article", { class: "message " + message.role, id: "step-" + message.step, dataset: { step: message.step } });
    observer.observe(article);
    const marks = h("span", { class: "step-marks" });
    const head = h(
      "div",
      { class: "message-head" },
      h("span", { class: "step-no" }, "#" + message.step),
      h("span", { class: "message-role" }, message.layer ? LAYER_LABELS[message.layer] : message.role),
      message.offset_ms != null ? h("span", { class: "message-time" }, formatClock(message.offset_ms)) : null,
      message.sidechain ? chip("sidechain", "muted") : null,
      h("span", { class: "message-summary" }, compactSummary(message)),
      trainingBadge(message.step),
      marks,
      h("button", { type: "button", class: "turning-button", title: t("给这一步写批注（a）"), onclick: () => notes.edit(noteSlot, message.step) }, t("批注")),
      message.role === "assistant" || message.role === "tool"
        ? h("button", { type: "button", class: "turning-button", title: t("把这一步记为从正轨走偏的转折点"), onclick: () => api_.setTurning(message.step) }, t("设为转折点"))
        : null
    );
    const noteSlot = h("div", { class: "step-notes" });
    article.append(head, noteSlot);
    notes.decorate(noteSlot, message.step);
    article.addEventListener("click", (event) => {
      if (!state.compact || event.target.closest("button, a, summary, input, details[open] pre")) return;
      article.classList.toggle("expanded");
    });
    if (message.thinking) article.append(renderThinking(message.thinking));
    if (message.text) {
      // The first user turn usually repeats the task shown in the card above.
      const instruction = (run.task?.instruction || "").trim();
      const repeats = message.role === "user" && instruction.length > 200 && message.text.trim().slice(0, 200) === instruction.slice(0, 200);
      article.append(repeats ? h("details", { class: "repeat-task" }, h("summary", {}, t("与上方任务说明相同（{count} 字），点开看原文", { count: formatCount(message.text.length) })), clipped("div", "message-text", message.text)) : clipped("div", "message-text", message.text));
    }
    appendImages(article, message.images, t("消息图片"));
    message.tools.forEach((tool) => article.append(renderTool(tool)));
    if (message.native_result) article.append(details(t("原生 result 记录"), JSON.stringify(message.native_result, null, 2)));
    return article;
  }

  function renderTranscriptMarks() {
    transcript.querySelectorAll("article.message").forEach((article) => {
      const step = Number(article.dataset.step);
      const info = stepFlags(step);
      const marks = article.querySelector(".step-marks");
      if (!marks) return;
      clear(
        marks,
        info.phase ? chip(PHASE_LABELS[info.phase] || info.phase, "phase k-" + info.phase) : null,
        info.problem ? chip(t("Jev · 发现问题"), "jev-soft") : null,
        info.labels.map(([label, tone]) => chip(label, tone))
      );
      article.classList.toggle("highlighted", Boolean(state.highlight?.steps.has(step)));
      article.classList.toggle("turning", state.review?.turning_step === step);
    });
  }

  function renderTool(tool) {
    const result = tool.result;
    const box = h("div", { class: "tool-box" + (result?.is_error ? " error" : "") });
    box.append(
      h(
        "div",
        { class: "tool-head" },
        h(
          "div",
          { class: "tool-identity" },
          h("strong", {}, tool.name),
          tool.layer && tool.layer !== "base" ? chip(LAYER_LABELS[tool.layer], "layer") : null,
          tool.mutation ? chip(t("写操作"), "muted") : null,
          tool.raw_name && tool.raw_name !== tool.name ? h("code", { class: "tool-raw-name" }, tool.raw_name) : null
        ),
        h(
          "div",
          { class: "tool-call-status" + (result?.is_error ? " error" : "") },
          h(
            "span",
            result?.error_inferred ? { title: t("源数据没有报错标记，由返回文本推断（Exit code / tool_use_error / isError）") } : {},
            result ? (result.is_error ? (result.error_inferred ? t("报错（推断）") : t("报错")) : t("返回")) : t("无返回")
          ),
          h("code", {}, tool.id)
        )
      )
    );
    const input = typeof tool.input === "string" ? tool.input : JSON.stringify(tool.input, null, 2);
    const change = editView(tool.input);
    if (change) {
      box.append(details(CHANGE_LABELS[change.kind] + (change.path ? " · " + change.path : ""), changeBody(change), true));
      box.append(details(t("原始输入"), folded(input), false));
    } else {
      box.append(details(t("输入"), folded(input), false));
    }
    const output = result ? result.text : t("没有匹配的工具返回");
    box.append(details(result?.is_error ? t("返回 · 报错") : t("返回"), folded(output), Boolean(result?.is_error)));
    if (tool.repeat_of && result) box.append(repeatDiff(tool));
    replay.mark(box, tool);
    appendImages(box, result?.images || [], tool.name);
    const child = spawned.get(tool.id);
    if (child) {
      box.append(
        h(
          "a",
          { class: "spawn-link", href: "#/t/" + encodeURIComponent(child.id) },
          t("→ 打开子代理") + (child.subagent_type ? " " + child.subagent_type : "") + " · " + t("{count} 步", { count: child.steps ?? "?" }) + (child.tool_errors ? " · " + t("报错 {count}", { count: child.tool_errors }) : "")
        )
      );
    }
    return box;
  }

  function appendImages(target, images, label) {
    if (!images?.length) return;
    const gallery = h("div", { class: "tool-images" });
    images.forEach((image, index) => {
      const src = image.url || (image.data ? "data:" + image.media_type + ";base64," + image.data : null);
      if (!src) return;
      const element = h("img", { loading: "lazy", alt: label + " #" + (index + 1), src });
      element.addEventListener("click", () => ctx.openImage(src, element.alt));
      element.addEventListener("error", () => element.replaceWith(h("span", { class: "chip muted" }, t("图片不可读"))));
      gallery.append(element);
    });
    target.append(gallery);
  }

  /** Long text shows its head and tail; the middle opens on request. */
  function folded(text) {
    const fold = foldText(text);
    if (!fold.folded) return h("pre", {}, text);
    const pre = h("pre", {}, fold.head);
    const expand = () => { pre.textContent = text; button.remove(); tailPre.remove(); expandable.delete(block); };
    const button = h("button", { type: "button", class: "fold-button", onclick: expand }, t("… 展开中间 {count} {unit} …", { count: formatCount(fold.hidden), unit: UNIT_LABELS[fold.unit] || fold.unit }));
    const tailPre = h("pre", {}, fold.tail);
    const block = h("div", { class: "folded-output" }, pre, button, tailPre);
    expandable.set(block, { text, expand });
    return block;
  }

  function diffLines(lines) {
    return h("pre", { class: "diff" }, lines.map((line) =>
      h("span", { class: "diff-line " + (line.op === "+" ? "add" : line.op === "-" ? "del" : "same") }, line.op + " " + line.text + "\n")
    ));
  }

  /** A file-changing call as a diff (or the written text), instead of JSON with escaped newlines. */
  function changeBody(change) {
    if (change.kind === "write") return folded(change.content);
    if (change.kind === "patch") {
      const fold = foldText(change.text);
      if (fold.folded) return folded(change.text);
      return h("pre", { class: "diff" }, change.text.split("\n").map((line) =>
        h("span", { class: "diff-line " + (/^\+(?!\+\+ )/.test(line) ? "add" : /^-(?!-- )/.test(line) ? "del" : "same") }, line + "\n")
      ));
    }
    return h("div", { class: "change-hunks" }, change.hunks.map((hunk, index) => {
      const diff = editDiff(hunk.before, hunk.after);
      const label = change.hunks.length > 1 ? h("div", { class: "muted" }, t("第 {n} 处 / 共 {total} 处", { n: index + 1, total: change.hunks.length })) : null;
      if (!diff) return h("div", {}, label, h("div", { class: "muted" }, t("改动太长，不做逐行对比：先是原文，后是新文")), folded(hunk.before), folded(hunk.after));
      return h("div", {}, label, diffLines(diff.map((line) => ({ op: line.op === "=" ? " " : line.op, text: line.text }))));
    }));
  }

  /** "Same command as step N": diff this output against that earlier run. */
  function repeatDiff(tool) {
    const slot = h("div", { class: "repeat-diff" });
    const button = h(
      "button",
      {
        type: "button",
        class: "link-button",
        onclick: async () => {
          button.disabled = true;
          try {
            const page = await api.messages(trajectoryId, { steps: String(tool.repeat_of.step), limit: 5 });
            const earlier = page.items.flatMap((message) => message.tools).find((item) => item.id === tool.repeat_of.id);
            // Outputs are compared line by line unless a line is so long that the diff would
            // print it whole (minified JSON, base64), which is what folding exists to avoid.
            const before = earlier?.result?.text || "";
            const after = tool.result?.text || "";
            const wide = (text) => text.length > 200000 || text.split("\n").some((line) => line.length > 2000);
            const diff = wide(before) || wide(after) ? null : lineDiff(before, after);
            if (!diff) {
              clear(slot, h("span", { class: "muted" }, t("输出太长，不做逐行对比")));
            } else if (diff.every((line) => line.op === "=")) {
              clear(slot, h("span", { class: "muted" }, t("和 #{step} 的输出完全一样", { step: tool.repeat_of.step })));
            } else {
              const changed = diff.filter((line) => line.op !== "=").length;
              clear(
                slot,
                h("div", { class: "muted" }, t("与 #{step} 相比，{count} 行不同（- 那次 / + 这次）", { step: tool.repeat_of.step, count: changed })),
                h("pre", { class: "diff" }, diff.filter((line, index) => line.op !== "=" || diff.slice(Math.max(0, index - 2), index + 3).some((near) => near.op !== "=")).map((line) =>
                  h("span", { class: "diff-line " + (line.op === "+" ? "add" : line.op === "-" ? "del" : "same") }, line.op + " " + line.text + "\n")
                ))
              );
            }
          } catch (error) {
            clear(slot, h("span", { class: "muted" }, error.message));
          }
        },
      },
      t("同一命令在 #{step} 跑过 · 对比输出", { step: tool.repeat_of.step })
    );
    return h("div", { class: "repeat-row" }, button, slot);
  }

  /** A step's thinking. For some models it is nearly all they write, so its opening shows
   *  by default; the toolbar chooses between the opening, all of it, or one folded line. */
  function renderThinking(text) {
    if (state.thinking === "folded") {
      const preview = text.length > 280 ? text.slice(0, 280) + "…" : text;
      return h("details", { class: "thinking-detail" }, h("summary", {}, t("思考") + " · " + preview.replace(/\s+/g, " ")), clipped("div", "thinking-text", text));
    }
    const label = h("span", { class: "thinking-label" }, t("思考"));
    if (state.thinking === "full" || text.length <= THINKING_HEAD + 200) return h("div", { class: "thinking-block" }, label, clipped("div", "thinking-text", text));
    const body = h("div", { class: "thinking-text" }, text.slice(0, THINKING_HEAD) + "…");
    const more = h("button", { type: "button", class: "link-button", onclick: () => { body.replaceWith(clipped("div", "thinking-text", text)); more.remove(); } }, t("展开思考全文（共 {count} 字）", { count: formatCount(text.length) }));
    return h("div", { class: "thinking-block" }, label, body, more);
  }

  function clipped(tag, className, text) {
    const element = h(tag, { class: className });
    if (text.length <= TEXT_CLIP) {
      element.textContent = text;
      return element;
    }
    element.textContent = text.slice(0, TEXT_CLIP) + "\n…";
    const expand = () => { element.textContent = text; button.remove(); expandable.delete(block); };
    const button = h("button", { type: "button", class: "link-button", onclick: expand }, t("展开剩余 {count} 字", { count: formatCount(text.length - TEXT_CLIP) }));
    const block = h("div", {}, element, button);
    expandable.set(block, { text, expand });
    return block;
  }

  async function jumpTo(step, { smooth = true } = {}) {
    let target = document.getElementById("step-" + step);
    if (!target) {
      // Unfiltered, steps are numbered 1…N in order, so step k sits at offset k-1.
      state.roles = new Set(["user", "assistant", "tool", "system", "result"]);
      state.search = "";
      state.onlyHighlighted = false;
      renderTranscriptTools();
      await loadMessages(Math.max(0, step - 1 - 20), "replace");
      if (!still()) return;
      target = document.getElementById("step-" + step);
    }
    if (!target) return;
    focusStep(target, smooth);
    target.classList.remove("flash");
    void target.offsetWidth;
    target.classList.add("flash");
  }

  // ---- keyboard & compact view ------------------------------------------------------

  let focused = null;
  function focusStep(article, smooth = true) {
    focused?.classList.remove("focused");
    focused = article;
    article.classList.add("focused");
    article.scrollIntoView({ behavior: smooth ? "smooth" : "auto", block: "center" });
    // Keep the step in the address bar so the link can be shared (no re-render).
    history.replaceState(null, "", "#/t/" + encodeURIComponent(trajectoryId) + "?step=" + article.dataset.step);
  }

  let paging = false; // a held key must not start a page load per key press
  async function moveFocus(direction, predicate = () => true) {
    const articles = [...transcript.querySelectorAll("article.message")];
    if (!articles.length) return;
    let index = focused ? articles.indexOf(focused) : -1;
    for (;;) {
      index += direction;
      if (index >= articles.length) {
        if (!more.querySelector("button")) return;
        // A load dropped as stale (a second key press, or the view was left) adds nothing:
        // stop instead of asking for the same page again forever.
        if (paging) return;
        const before = windowEnd;
        paging = true;
        try {
          await loadMessages(windowEnd, "append");
        } finally {
          paging = false;
        }
        if (!still() || windowEnd === before) return;
        return moveFocus(direction, predicate);
      }
      if (index < 0) {
        if (!earlier.querySelector("button")) return;
        if (paging) return;
        const before = windowStart;
        paging = true;
        try {
          await loadMessages(Math.max(0, windowStart - PAGE), "prepend", Math.min(PAGE, windowStart));
        } finally {
          paging = false;
        }
        if (!still() || windowStart === before) return;
        return moveFocus(direction, predicate);
      }
      if (predicate(articles[index])) return focusStep(articles[index]);
    }
  }

  function nextMatching(direction, steps) {
    const sorted = [...steps].sort((a, b) => a - b);
    const current = focused ? Number(focused.dataset.step) : 0;
    const step = direction > 0 ? sorted.find((item) => item > current) : sorted.reverse().find((item) => item < current);
    if (step != null) jumpTo(step);
  }

  function setCompact(value) {
    state.compact = value;
    persist("reader.compact", value ? "1" : "");
    transcript.classList.toggle("compact", value);
    renderTranscriptTools();
    focused?.scrollIntoView({ block: "center" });
  }

  const errorSteps = run.step_index.filter((item) => item.error).map((item) => item.step);
  function onKey(event) {
    if (!still() || !document.body.contains(transcript)) {
      document.removeEventListener("keydown", onKey);
      return;
    }
    if (event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.target.closest?.("input, textarea, select, [contenteditable]")) return;
    const actions = {
      j: () => moveFocus(1),
      k: () => moveFocus(-1),
      J: () => moveFocus(1, (article) => article.classList.contains("assistant") || article.classList.contains("tool")),
      K: () => moveFocus(-1, (article) => article.classList.contains("assistant") || article.classList.contains("tool")),
      n: () => state.highlight && nextMatching(1, state.highlight.steps),
      p: () => state.highlight && nextMatching(-1, state.highlight.steps),
      e: () => nextMatching(1, errorSteps),
      E: () => nextMatching(-1, errorSteps),
      t: () => focused && api_.setTurning(Number(focused.dataset.step)),
      a: () => focused && notes.edit(focused.querySelector(".step-notes"), Number(focused.dataset.step)),
      c: () => setCompact(!state.compact),
      o: () => focused && focused.classList.toggle("expanded"),
      "/": () => transcriptTools.querySelector("input[type=search]")?.focus(),
      "[": () => ctx.queueNav && header.querySelector(".queue-nav button:first-child")?.click(),
      "]": () => ctx.queueNav && header.querySelector(".queue-nav button:last-child")?.click(),
      "?": () => shortcuts.toggleAttribute("open"),
    };
    const action = actions[event.key];
    if (!action) return;
    event.preventDefault();
    action();
  }
  document.addEventListener("keydown", onKey);
  const exportPanel = notes.exportPanel();
  const shortcuts = h(
    "details",
    { class: "shortcuts" },
    h("summary", {}, t("快捷键")),
    h(
      "dl",
      {},
      [
        ["j / k", t("下一步 / 上一步")],
        ["J / K", t("只在模型步骤间跳")],
        ["n / p", t("下一个 / 上一个高亮步骤")],
        ["e / E", t("下一个 / 上一个工具报错")],
        ["t", t("把当前步设为转折点")],
        ["a", t("给当前步写批注")],
        ["c", t("紧凑模式（一步一行）")],
        ["o", t("紧凑模式下展开当前步")],
        ["/", t("搜索消息")],
        ["[ / ]", t("练习队列上一条 / 下一条")],
      ].map(([key, text]) => h("div", {}, h("dt", {}, h("kbd", {}, key)), h("dd", {}, text)))
    )
  );

  // ---- side panels ----------------------------------------------------------------

  renderHeader();
  renderTask();
  renderSignals();
  renderRail();
  renderTracks();
  const initialStep = Number(params.get("step"));
  // Offsets count every step only when no role is filtered out (set before the toolbar is drawn,
  // so the role buttons show it).
  if (initialStep > 0) state.roles = new Set(["user", "assistant", "tool", "system", "result"]);
  renderTranscriptTools();
  const review = renderReviewPanel(reviewSlot, api_);
  const jevPanel = renderJevPanel(jevSlot, api_);
  ledgerPanel = renderLedgerPanel(ledgerPane, api_, episode);
  analysisPane.append(renderHarness(run, api_), renderReadiness(run, ctx, api_), renderRelated(run, ctx), renderToolCatalog(run));
  if (run.adapter_id === "moh-v1") renderMohPanels(analysisPane, run, trajectoryId, ctx);
  renderTabs();
  notes.load().catch(() => null);
  transcript.classList.toggle("compact", Boolean(state.compact));
  replay.load();
  await loadMessages(initialStep > 0 ? Math.max(0, initialStep - 1 - 20) : 0);
  if (initialStep > 0 && still()) {
    await jumpTo(initialStep, { smooth: false });
    const terms = (params.get("hl") || "").split(/\s+/).filter(Boolean);
    const target = document.getElementById("step-" + initialStep);
    if (target && terms.length) markTerms(target, terms);
  }
}

/** Wrap occurrences of the terms inside an element's text in <mark> (text nodes only). */
function markTerms(root, terms) {
  const wanted = terms.map((term) => term.toLowerCase());
  // A term in the hidden middle of a folded output (or after a clip) is not in the page yet:
  // open those blocks first.
  root.querySelectorAll("div").forEach((block) => {
    const entry = expandable.get(block);
    if (!entry) return;
    const lower = entry.text.toLowerCase();
    if (wanted.some((term) => lower.includes(term))) entry.expand();
  });
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const nodes = [];
  while (walker.nextNode()) nodes.push(walker.currentNode);
  nodes.forEach((node) => {
    const parts = highlighted(node.nodeValue, wanted);
    if (parts.length > 1) node.replaceWith(...parts);
  });
  root.querySelectorAll("details").forEach((block) => {
    if (block.querySelector("mark")) block.open = true;
  });
}

/** One line for compact mode: what the step says or thinks, then its calls. */
function compactSummary(message) {
  const words = (message.text || message.thinking || "").replace(/\s+/g, " ").trim();
  const calls = message.tools
    .map((tool) => {
      const input = tool.input && typeof tool.input === "object" ? tool.input : {};
      const target = input.command || input.file_path || input.path || input.pattern || input.url || input.description || "";
      return tool.name + (target ? "(" + String(target).replace(/\s+/g, " ").slice(0, 60) + ")" : "") + (tool.result?.is_error ? " ✗" : "");
    })
    .join(" · ");
  return [words.slice(0, 160) + (words.length > 160 ? "…" : ""), calls ? "▸ " + calls : ""].filter(Boolean).join("  ");
}

function scrollParent(element) {
  for (let node = element.parentElement; node; node = node.parentElement) {
    const style = getComputedStyle(node);
    if (/(auto|scroll)/.test(style.overflowY) && node.scrollHeight > node.clientHeight) return node;
  }
  return document.scrollingElement;
}

/** Main trajectory, context segments and subagents of this attempt, in reading order. */
function renderEpisodeStrip(episode, currentId, ctx) {
  const members = (episode?.threads?.length || 0) + (episode?.subagents?.length || 0);
  if (!episode || members <= 1) return null;
  const tone = (item) => (ctx.blind ? "muted" : outcomeTone(item.outcome_status));
  const lane = (item) => {
    if (item.missing) return h("span", { class: "episode-node missing", title: t("这一段没有在导入的数据里") }, t("第 {n} 段缺失", { n: item.segment }));
    const label = item.role === "main" ? t("主轨迹") : t("第 {n} 段", { n: item.segment ?? "?" });
    return h(
      "a",
      { class: "episode-node" + (item.current ? " current" : ""), href: "#/t/" + encodeURIComponent(item.id), title: item.context_reason ? t("分段原因：{reason}", { reason: item.context_reason }) : "" },
      h("span", { class: "dot " + tone(item) }),
      h("b", {}, label),
      h("span", {}, t("{count} 步", { count: item.steps }) + (item.tool_errors ? " · " + t("报错 {count}", { count: item.tool_errors }) : "") + (item.reviewed ? " · " + t("已读") : ""))
    );
  };
  const threads = [];
  episode.threads.forEach((item, index) => {
    if (index) threads.push(h("span", { class: "episode-arrow", "aria-hidden": "true" }, "→"));
    threads.push(lane(item));
  });
  const subagents = episode.subagents.map((sub) =>
    h(
      "div",
      { class: "episode-sub" + (sub.current ? " current" : "") },
      h("a", { href: "#/t/" + encodeURIComponent(sub.id) }, h("span", { class: "dot " + tone(sub) }), h("b", {}, sub.subagent_type || t("子代理")), " ", sub.description || sub.run_id),
      h("span", { class: "muted" }, t("{count} 步", { count: sub.steps }) + (sub.tool_errors ? " · " + t("报错 {count}", { count: sub.tool_errors }) : "")),
      sub.spawn
        ? h("a", { class: "link-button", href: "#/t/" + encodeURIComponent(sub.spawn.trajectory_id) + "?step=" + sub.spawn.step }, t("← 由 {tool} #{step} 派出", { tool: sub.spawn.tool, step: sub.spawn.step }))
        : h("span", { class: "muted" }, t("派出位置未知"))
    )
  );
  const summary = episode.summary || {};
  return h(
    "section",
    { class: "episode-strip panel" },
    h(
      "div",
      { class: "episode-head" },
      h("span", { class: "eyebrow" }, "Episode"),
      h("span", { class: "muted" }, [summary.steps != null ? t("共 {count} 步", { count: summary.steps }) : null, summary.tool_errors ? t("工具报错 {count}", { count: summary.tool_errors }) : null, episode.head_missing ? t("主轨迹未导入") : null].filter(Boolean).join(" · "))
    ),
    h("div", { class: "episode-lanes" }, threads),
    subagents.length ? h("div", { class: "episode-subs" }, subagents) : null
  );
}

function railLabel(kind) {
  return PHASE_LABELS[kind] || RAIL_LABELS[kind] || (kind.startsWith("layer-") ? LAYER_LABELS[kind.slice("layer-".length)] : null) || kind;
}

function jevLabel(key) {
  return {
    notices_problem: t("发现问题"),
    ignores_error: t("忽略报错"),
    misreads_observation: t("误读工具返回"),
    thought_action_mismatch: t("思行不一"),
    claims_done: t("宣称完成"),
    harness_reliance: t("依赖 harness"),
    filler: t("空转/道歉"),
    polish: t("打磨"),
    violates_constraint: t("违反题目约束"),
  }[key] || key;
}

const READINESS_TONE = { block: "bad", warn: "warn", info: "muted" };

/** Would this trajectory train cleanly as an SFT sample? */
function renderReadiness(run, ctx, reader) {
  const result = run.readiness;
  if (!result) return null;
  const labels = ctx.taxonomy.readiness_issues || {};
  const trained = result.residue?.trained || {};
  return h(
    "section",
    { class: "panel inspector-card" },
    h(
      "div",
      { class: "panel-head" },
      h(
        "div",
        {},
        h("h2", {}, t("训练就绪") + " · " + (result.ready ? t("可直接训练") : t("有阻断问题"))),
        h("p", {}, t("约 {tokens} tokens（上限 {max}）· 训练 token 占 {share}% · 图片 {images}", { tokens: formatCount(result.tokens), max: formatCount(result.max_seq_len), share: Math.round((result.trained_share || 0) * 100), images: result.images }))
      )
    ),
    result.issues.length
      ? h(
          "div",
          { class: "ledger-list" },
          result.issues.map((issue) =>
            h(
              "div",
              { class: "ledger-row" },
              h("div", { class: "ledger-meta" }, chip(tb(labels[issue.key]) || issue.key, READINESS_TONE[issue.severity] || "muted"), issue.continued ? h("small", {}, t("（后面还有分段，不算问题）")) : null),
              h("div", { class: "ledger-text" }, tb(issue.detail), " ", ...(issue.steps || []).slice(0, 8).map((step) => h("button", { type: "button", class: "step-link", onclick: () => reader.jump(step) }, "#" + step)))
            )
          )
        )
      : h("p", { class: "muted" }, t("没有发现问题")),
    Object.keys(trained).length
      ? h(
          "p",
          { class: "hint" },
          t("训练 token 里用到 harness 组件：{list}（组件和逐步位置见上方「Harness 增加的组件」）", { list: Object.entries(trained).map(([key, steps]) => t("{label} {count} 步", { label: USE_LABELS[key] || key, count: steps.length })).join(t("、")) })
        )
      : null
  );
}

const USE_LABELS = { calls: t("调用"), files: t("参数里"), mentions: t("提到"), outputs: t("用到其产出") };
const KIND_LABELS = { mcp: "MCP", tool: t("工具"), skill: "Skill", subagent: t("子代理类型"), hook: "Hook", instruction: t("指令"), file: t("harness 文件") };
const BASE_LABELS = { "claude-code": "Claude Code", codex: "Codex", pi: "pi" };

/** What the harness added on top of the stock agent, and which trained steps use it. */
function renderHarness(run, reader) {
  const trace = run.harness;
  if (!trace) return null;
  const used = (item) => ["calls", "files", "mentions", "outputs"].flatMap((key) => item[key] || []);
  const components = [...trace.components].sort((a, b) => used(b).length - used(a).length);
  const base = BASE_LABELS[trace.base];
  const jevButton = h("button", { type: "button", class: "link-button" }, t("高亮 Jev 判为依赖 harness 的步骤"));
  jevButton.addEventListener("click", () => {
    const steps = reader.state.jev?.steps?.summary?.flagged?.harness_reliance || [];
    if (steps.length) reader.highlight(t("Jev · 依赖 harness"), steps);
    else jevButton.textContent = reader.state.jev?.steps ? t("Jev 没有标出依赖 harness 的步骤") : t("先在「Jev 逐步分析」里运行 Jev");
  });
  return h(
    "section",
    { class: "panel inspector-card" },
    h(
      "div",
      { class: "panel-head" },
      h(
        "div",
        {},
        h("h2", {}, t("Harness 增加的组件")),
        h(
          "p",
          {},
          base
            ? t("相对原生 {base} 多出来的工具、MCP、Skill、Hook、指令段落和 harness 提供的文件；步号是模型自己的回合（训练 token）里用到它的地方", { base })
            : t("认不出基座 agent，只按 MCP、Skill、Hook 和注入的指令判断")
        )
      )
    ),
    components.length
      ? h(
          "div",
          { class: "ledger-list" },
          components.slice(0, 60).map((item) => {
            const steps = [...new Set(used(item))].sort((a, b) => a - b);
            return h(
              "div",
              { class: "ledger-row" },
              h("div", { class: "ledger-meta" }, chip(KIND_LABELS[item.kind] || item.kind, steps.length ? "warn" : "muted"), h("strong", {}, item.name)),
              h(
                "div",
                { class: "ledger-text" },
                steps.length
                  ? [
                      ["calls", "files", "mentions", "outputs"].filter((key) => item[key]?.length).map((key) => t("{label} {count} 步", { label: USE_LABELS[key], count: item[key].length })).join(" · "),
                      " ",
                      h("button", { type: "button", class: "link-button", onclick: () => reader.highlight(KIND_LABELS[item.kind] + " · " + item.name, steps) }, t("高亮")),
                      ...steps.slice(0, 8).map((step) => h("button", { type: "button", class: "step-link", onclick: () => reader.jump(step) }, "#" + step)),
                    ]
                  : h("span", { class: "muted" }, item.kind === "instruction" ? t("引用指令要靠语义判断（Jev）") : item.agent_output ? t("agent 自己写的产物文件：harness 只规定了名字（命名约定），不算依赖") : t("模型回合里没有用到")),
                item.topics?.length ? h("small", { class: "muted", style: { display: "block" } }, item.topics.join(" · ")) : null
              )
            );
          })
        )
      : h("p", { class: "muted" }, base ? t("和原生 {base} 相比没有发现额外组件", { base }) : t("没有发现额外组件")),
    components.length ? h("p", { class: "hint" }, t("规则只看调用和字面提到；推理里是否真的依赖（打算用、解读输出、拿 harness 指令当理由）由 Jev 逐步判断。"), jevButton) : null
  );
}

function renderRelated(run, ctx) {
  const card = h("section", { class: "panel inspector-card" });
  const sameTask = run.same_task || [];
  if (!sameTask.length) return card.appendChild(h("div", { class: "panel-head" }, h("div", {}, h("h2", {}, t("同一道题的其他尝试")), h("p", {}, t("没有找到（按任务 id 或题面开头匹配）"))))) && card;
  const item = (entry, pairable) => {
    const rewarded = !ctx.blind && entry.v4_label;
    const dotClass = ctx.blind ? "muted" : rewarded ? tierClass(entry) : outcomeTone(entry.outcome_status);
    const labelParts = [
      entry.group_role && entry.group_role !== "main" ? ROLE_LABELS[entry.group_role] + (entry.segment ? " " + entry.segment : "") : null,
      entry.rollout_name || entry.model || entry.collection || entry.run_id || entry.id,
      entry.collection && entry.collection !== run.collection ? entry.collection : null,
      !entry.rollout_name && entry.model ? entry.model : null,
      t("{count} 步", { count: entry.steps }),
    ].filter(Boolean);
    return h(
      "div",
      { class: "related-row" },
      h("span", { class: "dot " + dotClass }),
      h("a", { href: "#/t/" + encodeURIComponent(entry.id) }, labelParts.join(" · ")),
      rewarded ? chip(tierText(entry), "v4-badge " + tierClass(entry)) : null,
      pairable ? h("a", { class: "link-button", href: "#/pair/" + encodeURIComponent(run.id) + "/" + encodeURIComponent(entry.id) }, t("对照读")) : null
    );
  };
  card.append(h("div", { class: "panel-head" }, h("div", {}, h("h2", {}, t("同一道题的其他尝试（{count}）", { count: sameTask.length })), h("p", {}, t("每行一个 episode；分段和子代理在顶部 Episode 条")))));
  card.append(...sameTask.slice(0, 30).map((entry) => item(entry, true)));
  return card;
}

function renderToolCatalog(run) {
  const entries = [...run.tool_catalog].sort((a, b) => b.call_count - a.call_count || a.name.localeCompare(b.name));
  const max = entries.length ? Math.max(1, entries[0].call_count) : 1;
  const layerOf = new Map(run.tool_index.map((tool) => [tool.name, tool.layer]));
  const errorsOf = new Map();
  run.tool_index.forEach((tool) => { if (tool.is_error) errorsOf.set(tool.name, (errorsOf.get(tool.name) || 0) + 1); });
  return h(
    "section",
    { class: "panel inspector-card" },
    h("div", { class: "panel-head" }, h("div", {}, h("h2", {}, t("工具目录")), h("p", {}, t("{observed} 个实调 · {declared} 个声明可用", { observed: entries.filter((entry) => entry.observed).length, declared: entries.filter((entry) => entry.available_in_session).length })))),
    h(
      "div",
      { class: "tool-bars" },
      entries.map((tool) =>
        h(
          "div",
          { class: "tool-bar" },
          h(
            "div",
            { class: "tool-label" },
            h("strong", {}, tool.name),
            h("span", {}, [LAYER_LABELS[layerOf.get(tool.name) || (tool.name.startsWith("mcp__") ? "mcp" : "base")], tool.observed ? null : t("未调用"), errorsOf.get(tool.name) ? t("报错 {count}", { count: errorsOf.get(tool.name) }) : null].filter(Boolean).join(" · "))
          ),
          h("div", { class: "tool-track" }, h("div", { class: "tool-fill", style: { width: (tool.call_count / max) * 100 + "%" } })),
          h("span", { class: "tool-value" }, String(tool.call_count))
        )
      )
    )
  );
}
