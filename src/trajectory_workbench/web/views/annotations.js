import { api } from "../api.js";
import { h } from "../dom.js";
import { t, tb } from "../i18n.mjs";

/**
 * Step annotations in the reader: notes under a step, an inline editor, and the Markdown
 * excerpt of annotated steps.
 */
export function createAnnotations(reader, trajectoryId, onChange) {
  const { ctx } = reader;
  let items = [];

  async function load() {
    items = (await api.annotations(trajectoryId)).items;
    onChange();
  }

  const steps = () => new Set(items.map((item) => item.step));

  function labelSelect(value) {
    const select = h(
      "select",
      { "aria-label": t("标签（可选）") },
      h("option", { value: "" }, t("不加标签")),
      (ctx.taxonomy?.labels || []).map((label) => h("option", { value: label.key }, tb(label.label)))
    );
    select.value = value || "";
    return select;
  }

  function labelText(key) {
    const found = (ctx.taxonomy?.labels || []).find((label) => label.key === key);
    return found ? tb(found.label) : key;
  }

  /** Notes of one step, rendered into the slot that sits under the message head. */
  function decorate(slot, step) {
    const nodes = items
      .filter((item) => item.step === step)
      .map((note) => {
        const status = h("span", { class: "save-status" });
        const isAgent = typeof note.reviewer === "string" && note.reviewer.startsWith("agent:");
        const agentName = isAgent ? note.reviewer.slice(6) : "";
        return h(
          "div",
          { class: isAgent ? "step-note agent-note" : "step-note" },
          h(
            "span",
            { class: "step-note-text" },
            isAgent ? h("span", { class: "step-note-agent" }, t("Agent 批注 · {name}", { name: agentName })) : null,
            note.label ? h("b", {}, labelText(note.label) + " · ") : null,
            note.note
          ),
          h(
            "span",
            { class: "step-note-actions" },
            isAgent ? null : h("button", { type: "button", class: "link-button", onclick: () => edit(slot, step, note) }, t("改")),
            h(
              "button",
              {
                type: "button",
                class: "link-button",
                onclick: async () => {
                  try {
                    await api.deleteAnnotation(trajectoryId, note.id);
                    await load();
                  } catch (error) {
                    status.textContent = error.message;
                  }
                },
              },
              t("删")
            ),
            status
          )
        );
      });
    // Replace the notes but leave an open editor where it is: moving it would drop the
    // keyboard focus of whoever is typing in it.
    const editor = slot.querySelector("form.step-note-editor");
    [...slot.children].forEach((child) => { if (child !== editor) child.remove(); });
    if (editor) editor.before(...nodes);
    else slot.append(...nodes);
  }

  function edit(slot, step, note = null) {
    slot.querySelector("form.step-note-editor")?.remove();
    // In compact mode the step is collapsed and its notes hidden: open it first.
    slot.closest("article")?.classList.add("expanded");
    const text = h("textarea", { rows: 3, placeholder: t("这一步哪里好、哪里走偏、为什么") });
    text.value = note?.note || "";
    const label = labelSelect(note?.label);
    const status = h("span", { class: "save-status" });
    const form = h(
      "form",
      {
        class: "step-note-editor",
        onsubmit: async (event) => {
          event.preventDefault();
          if (!text.value.trim()) return;
          try {
            await api.saveAnnotation(trajectoryId, { id: note?.id, step, note: text.value, label: label.value || null });
            form.remove();
            await load();
          } catch (error) {
            status.textContent = error.message;
          }
        },
      },
      text,
      h("div", { class: "inline" }, label, h("button", { type: "submit", class: "primary" }, t("保存批注")), h("button", { type: "button", class: "link-button", onclick: () => form.remove() }, t("取消")), status)
    );
    slot.append(form);
    text.focus();
  }

  function exportPanel() {
    const range = h("input", { type: "text", placeholder: t("步骤，如 3-9, 15（留空=批注过的步骤+转折点）") });
    const hide = h("input", { type: "checkbox", checked: ctx.blind });
    const status = h("span", { class: "save-status" });
    async function fetchText() {
      const response = await fetch(api.excerptUrl(trajectoryId, range.value.trim(), hide.checked));
      const body = await response.text();
      if (!response.ok) {
        let message = body;
        try {
          message = JSON.parse(body).error || body;
        } catch (_) {
          // plain text error
        }
        throw new Error(message);
      }
      return body;
    }
    const copy = h("button", { type: "button" }, t("复制 Markdown"));
    copy.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(await fetchText());
        status.textContent = t("已复制");
      } catch (error) {
        status.textContent = error.message;
      }
    });
    const download = h("button", { type: "button" }, t("下载 .md"));
    download.addEventListener("click", async () => {
      try {
        const blob = new Blob([await fetchText()], { type: "text/markdown" });
        const link = h("a", { href: URL.createObjectURL(blob), download: "trajectory-" + trajectoryId + ".md" });
        document.body.append(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(link.href), 1000);
        status.textContent = "";
      } catch (error) {
        status.textContent = error.message;
      }
    });
    return h(
      "details",
      { class: "export-excerpt" },
      h("summary", {}, t("导出片段")),
      h("div", { class: "export-excerpt-body" }, range, h("label", { class: "only-toggle" }, hide, t("不写评分")), h("div", { class: "inline" }, copy, download, status))
    );
  }

  return { load, steps, decorate, edit, exportPanel };
}
