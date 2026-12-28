(() => {
  "use strict";
  const U = window.DrawpicUI, { state, $, e, icon, call } = U;
  const views = new Map();
  const previews = new Map();
  function getPreview(item, current) {
    const key = item.id + ":" + item.version;
    const existing = previews.get(key);
    if (existing) {
      existing.consumers?.add(current);
      return existing.request;
    }
    // 同一图片可同时出现在多个预设、图库和编辑框中，仅在所有视图都关闭后跳过排队中的读取。
    const entry = { consumers: new Set([current]) };
    const needed = () => [...entry.consumers].some(active => active());
    entry.request = call("query", "reference_image", { asset_id: item.id }, null, { current: needed }).then(result => {
      if (result && result.asset_version && result.asset_version !== item.version)
        throw new Error("图片已更新，请刷新图库");
      return result;
    }).finally(() => { entry.consumers = null; });
    previews.set(key, entry);
    if (previews.size > 12) previews.delete(previews.keys().next().value);
    const forget = () => { if (previews.get(key) === entry) previews.delete(key); };
    entry.request.then(result => { if (!result?.preview) forget(); }, forget);
    return entry.request;
  }
  function loadVisiblePreview(root, item) {
    // 只加载即将进入视口的图片。隐藏的分类和未选中的预设不占用桥接队列。
    const observer = new IntersectionObserver(async entries => {
      if (!entries.some(entry => entry.isIntersecting)) return;
      observer.disconnect();
      const current = () => root.isConnected;
      try {
        const result = await getPreview(item, current);
        if (!current()) return;
        if (!result) {
          loadVisiblePreview(root, item);
          return;
        }
        const img = $("img", root);
        img.src = result.preview;
        await img.decode();
        if (!current()) return;
        img.hidden = false;
        $("[data-loading]", root).hidden = true;
      } catch (error) {
        if (current()) $("[data-loading]", root).textContent = error.message;
      }
    }, { rootMargin: "160px" });
    observer.observe(root);
  }
  function observe(root, render) {
    for (const element of views.keys()) if (!element.isConnected) views.delete(element);
    views.set(root, render);
  }
  function refresh() {
    U.referenceUI.refreshPickers();
    for (const [root, render] of views) {
      if (root.isConnected) render();
      else views.delete(root);
    }
  }
  async function update(operation, item = {}, source = "") {
    const snapshot = await call("action", "reference_update", {
      operation, revision: state.data.reference_assets.revision,
      asset_json: JSON.stringify(item), source_id: source,
    });
    state.data.reference_assets = snapshot;
    refresh();
    return snapshot;
  }
  function toolbar({ kind, beforeUpload = () => {}, onAsset = () => {}, onChoose = null }) {
    const root = document.createElement("div");
    root.className = "reference-upload-toolbar";
    root.innerHTML = `<button type="button" class="button secondary compact" data-upload>${icon("upload")}上传图片</button>${onChoose ? `<button type="button" class="button ghost compact" data-choose>${icon("images")}选择已有图片</button>` : ""}<input type="file" accept="image/png,image/jpeg,image/webp" multiple hidden>`;
    const input = $('input', root), button = $('[data-upload]', root);
    button.onclick = () => input.click();
    input.oninput = event => event.stopPropagation();
    if (onChoose) $('[data-choose]', root).onclick = onChoose;
    input.onchange = () => U.buttonAction(button, async () => {
      const files = Array.from(input.files);
      try {
        beforeUpload(files);
        for (const file of files) {
          const upload = await call("upload", "source", {}, file);
          const snapshot = await update("save", { kind, name: file.name.slice(0, 80), tags: [], prompt: "" }, upload.source_id);
          onAsset(snapshot.assets.at(-1));
        }
        if (files.length) U.toast("图片已上传");
      } finally { input.value = ""; }
    });
    return root;
  }
  function card(item, { onEdit, onOpen = onEdit, onRemove = null, onDefault = null, onUp = null, isDefault = false, actionLabel = "编辑", prompt = item.prompt || "" } = {}) {
    const root = document.createElement("article");
    root.className = "reference-card";
    root.dataset.asset = item.id;
    root.innerHTML = `<button type="button" class="reference-card-open" aria-label="${e(actionLabel)}参考图片：${e(item.name)}"><div class="reference-thumbnail"><img alt="" hidden><span class="hint" data-loading>正在读取预览</span></div><strong>${e(item.name)}</strong>${prompt ? `<span class="reference-prompt">${e(prompt)}</span>` : ""}${item.kind === "self" && item.tags.length ? `<span class="hint reference-tags">${e(item.tags.join(" · "))}</span>` : ""}</button>${isDefault ? '<span class="pill">默认自我参考</span>' : ""}<div class="reference-card-actions"><button type="button" class="button secondary compact" data-edit>${e(actionLabel)}</button>${onDefault ? '<button type="button" class="button secondary compact" data-default>设为默认</button>' : ""}${onUp ? '<button type="button" class="icon-button" data-up aria-label="上移图片">↑</button>' : ""}${onRemove ? `<button type="button" class="icon-button" data-remove-image aria-label="移除图片">${icon("close")}</button>` : ""}</div>`;
    $('.reference-card-open', root).onclick = onOpen;
    $('[data-edit]', root).onclick = onEdit;
    if (onRemove) $('[data-remove-image]', root).onclick = onRemove;
    if (onDefault) $('[data-default]', root).onclick = onDefault;
    if (onUp) $('[data-up]', root).onclick = onUp;
    loadVisiblePreview(root, item);
    return root;
  }
  function editor(item, { legacyPrompt = "", onNote } = {}) {
    const dialog = document.createElement("dialog");
    dialog.className = "reference-confirm reference-image-editor";
    dialog.setAttribute("aria-label", "编辑参考图片");
    const fields = {
      prompt: { type: "string", default: "", label: "参考提示词（可选）", input_type: "textarea", rows: 3, hint: item.kind === "preset" ? "修改后会同步到所有使用这张图的预设。" : "填写希望保留的特征，也可以留空。" },
      ...(legacyPrompt ? { note: { type: "string", default: "", label: "本预设补充提示词", input_type: "textarea", rows: 2, hint: "仅用于当前预设，保存全部设置后生效。" } } : {}),
      name: { type: "string", default: "", label: "图片名称" },
      ...(item.kind === "self" ? { tags: { type: "array", item_type: "string", default: [], label: "图片标签" } } : {}),
    };
    const values = { prompt: item.prompt || "", ...(legacyPrompt ? { note: legacyPrompt } : {}), name: item.name, ...(item.kind === "self" ? { tags: item.tags } : {}) };
    const { prompt, note, ...metadata } = fields;
    dialog.innerHTML = `<form><div class="modal-header"><h2>编辑参考图片</h2><button type="button" class="icon-button" data-close aria-label="关闭弹窗">${icon("close")}</button></div><div class="reference-dialog-body"><div class="reference-editor-preview"></div><button type="button" class="button secondary compact" data-replace>${icon("upload")}替换图片</button><input type="file" accept="image/png,image/jpeg,image/webp" hidden data-file>${U.forms.html(note ? { prompt, note } : { prompt }, values)}<details class="reference-image-info"><summary>图片信息 ${icon("chevron")}</summary>${U.forms.html(metadata, values)}</details><div class="modal-footer"><button type="button" class="button secondary" data-cancel>取消</button><button type="submit" class="button">保存图片</button></div></div></form>`;
    document.body.append(dialog);
    const form = $('form', dialog), read = U.forms.bind(form, fields, values, { trackDirty: false });
    const file = $('[data-file]', dialog), preview = $('.reference-editor-preview', dialog);
    $('[data-input="prompt"]', form).maxLength = 500;
    if (note) $('[data-input="note"]', form).maxLength = 500;
    $('[data-input="name"]', form).required = true;
    $('[data-input="name"]', form).maxLength = 80;
    let localUrl = "";
    getPreview(item, () => dialog.open).then(result => {
      if (result && dialog.open && !file.files.length) preview.innerHTML = `<img src="${e(result.preview)}" alt="参考图片预览">`;
    }).catch(error => { if (dialog.isConnected && !file.files.length) preview.textContent = error.message; });
    $('[data-replace]', dialog).onclick = () => file.click();
    file.onchange = () => {
      if (localUrl) URL.revokeObjectURL(localUrl);
      localUrl = file.files.length ? URL.createObjectURL(file.files[0]) : "";
      if (localUrl) preview.innerHTML = `<img src="${e(localUrl)}" alt="替换图片预览">`;
    };
    $('[data-close]', dialog).onclick = $('[data-cancel]', dialog).onclick = () => dialog.close();
    form.onsubmit = event => {
      event.preventDefault();
      U.buttonAction($('[type="submit"]', form), async () => {
        const value = read();
        form.inert = true;
        try {
          const upload = file.files.length ? await call("upload", "source", {}, file.files[0]) : null;
          await update("save", { asset_id: item.id, kind: item.kind, name: value.name, prompt: value.prompt,
            tags: item.kind === "self" ? value.tags : item.tags }, upload?.source_id || "");
          if (note) onNote(value.note);
          dialog.close();
          U.toast("图片已保存");
        } finally { form.inert = false; }
      });
    };
    dialog.addEventListener("cancel", event => { if (form.inert) event.preventDefault(); });
    dialog.addEventListener("close", () => { if (localUrl) URL.revokeObjectURL(localUrl); U.motion.retire(dialog); }, { once: true });
    U.bindSubmit(form, { shortcutOnly: true });
    dialog.showModal();
    U.selects.refresh(dialog);
  }
  U.referenceComponents = { observe, refresh, update, toolbar, card, editor, clearPreviews: () => previews.clear() };
})();
