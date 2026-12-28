(() => {
  "use strict";
  const U = window.DrawpicUI, { state, $, call } = U;
  const tagList = value => value.split(/[,，]/).map(tag => tag.trim()).filter(Boolean);

  // 预览只读当前保存的配置。模型判断、历史读取和网络搜索留到用户提交以后。
  function bindPreview(mode) {
    const form = $("#draw-form"), prompt = $("#draw-prompt"), style = $("#draw-style");
    const reference = mode === "edit_image" ? $("#reference-self") : null;
    const tags = reference ? $("#reference-tags") : null;
    const label = $("#studio-preset-description"), gallery = reference ? $("#studio-gallery-selection") : null;
    let timer, pending, signature;
    const active = () => state.view === "studio" && form.isConnected && form === $("#draw-form");
    const options = () => ({
      task_type: mode, prompt: prompt.value, style: style.value,
      self_reference: reference?.value || "off",
      tags: tags && reference.value !== "off" ? tagList(tags.value) : [],
    });
    const show = (node, text) => {
      if (!node) return;
      node.hidden = !text;
      node.textContent = text;
    };
    const hasPresets = state.data.presets.some(item => item.enabled && (
      mode === "draw" ? item.preset_type === "text_to_image"
        : state.data.settings.style.image_edit_presets_enabled && (item.preset_type === "image_to_image" || item.apply_to_image_edit)
    ));
    function load(input) {
      const request_json = JSON.stringify(input);
      if (signature !== request_json) {
        signature = request_json;
        pending = call("query", "reference_preview", { request_json }, null, { current: active });
        const started = pending;
        started.catch(() => { if (pending === started) signature = null; });
      }
      return pending;
    }
    function schedule() {
      clearTimeout(timer);
      const input = options();
      const selected = state.data.presets.find(item => item.name === input.style);
      show(label, selected?.description || "");
      show(gallery, "");
      if (!input.prompt.trim() || ((!hasPresets || input.style === "none") && input.self_reference === "off")) return;
      timer = setTimeout(async () => {
        if (!active()) return;
        const current = () => active() && JSON.stringify(options()) === JSON.stringify(input);
        try {
          const result = await load(input);
          if (!current()) return;
          if (result.preset) {
            const detail = input.style ? selected?.description
              : result.matched_tags.length ? `命中 ${result.matched_tags.join("、")}` : "默认预设";
            const parts = [input.style ? "" : result.preset, detail, result.preset_images ? `${result.preset_images} 张预设图` : ""];
            show(label, parts.filter(Boolean).join(" · "));
          } else if (!input.style && hasPresets) show(label, "未匹配到预设");
          if (input.self_reference !== "off") {
            if (result.self_mode === "off") {
              show(gallery, input.tags.length ? "当前描述未提及机器人。要使用所选标签，请选择“明确描绘机器人自身”。" : "");
            } else {
              const title = (result.self_mode || input.self_reference) === "auto" ? "描绘机器人时使用" : "将使用";
              show(gallery, result.self_images.length ? title + "「" + result.self_images.join("、") + "」" : "还没有自我参考图");
            }
          }
        } catch (error) {
          if (current()) show(label, error.message);
        }
      }, 450);
    }
    prompt.addEventListener("input", schedule);
    style.addEventListener("change", schedule);
    tags?.addEventListener("input", schedule);
    reference?.addEventListener("change", schedule);
    schedule();

    async function confirm(request, values) {
      if (!request.source_ids.length && !values.material_sources.length && values.self_reference === "off") return true;
      if (!hasPresets && values.self_reference === "off") return true;
      const snapshot = () => JSON.stringify([
        options(), $("#draw-model").value, $("#draw-negative").value, $("#draw-delivery").value,
        $("#draw-stream").value, $("#reference-chat").checked, $("#reference-web").checked,
        state.sources.map(item => item.source_id),
      ]);
      const submitted = snapshot();
      function current() {
        if (!active()) return false;
        if (submitted === snapshot()) return true;
        U.toast("绘图设置已更改，请重新确认");
        return false;
      }
      const preview = await load({ task_type: request.task_type, prompt: request.prompt, style: request.style,
        self_reference: values.self_reference, tags: values.self_reference_tags });
      if (!current()) return false;
      const possible = request.source_ids.length + preview.preset_images + preview.self_images.length
        + Number(values.material_sources.length > 0);
      if (possible > 1 && ((preview.preset_images && !preview.preset_confirmed) ||
        (preview.self_images.length && !preview.self_confirmed))) {
        if (!(await U.referenceUI.confirmMultiple(request.model)) || !current()) return false;
        values.multi_reference_confirmed = true;
      }
      return true;
    }
    return { confirm, tagList };
  }

  U.bindReferencePreview = bindPreview;
})();
