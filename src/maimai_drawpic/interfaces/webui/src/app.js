(() => {
  "use strict";
  const paths = {
    tasks:
      '<rect x="4" y="5" width="16" height="16" rx="3"/><rect x="9" y="3" width="6" height="4" rx="1" fill="var(--surface)"/><path d="M8 12h8m-8 4h5"/>',
    pen:
      '<path d="m4 16 12-12a2.8 2.8 0 0 1 4 4L8 20l-5 1 1-5Zm10-10 4 4m-5 11h8"/>',
    sparkles:
      '<path d="m12 3 2.5 6.5L21 12l-6.5 2.5L12 21l-2.5-6.5L3 12l6.5-2.5L12 3Z"/><path d="m20 2 .7 1.3L22 4l-1.3.7L20 6l-.7-1.3L18 4l1.3-.7Z"/>',
    images:
      '<rect x="4" y="4" width="16" height="16" rx="3"/><circle cx="9" cy="9" r="1.5"/><path d="m5 18 5-5 3 3 3-4 4 5"/>',
    layers:
      '<path d="m12 3 10 5-10 5L2 8l10-5Z"/><path d="m2 12 10 5 10-5M2 16l10 5 10-5"/>',
    sliders:
      '<path d="M4 7h16M4 17h16"/><circle cx="8" cy="7" r="2" fill="currentColor"/><circle cx="16" cy="17" r="2" fill="currentColor"/>',
    terminal:
      '<rect x="3" y="4" width="18" height="16" rx="3"/><path d="m7 9 3 3-3 3m6 0h4"/>',
    refresh: '<path d="M20 8a8 8 0 1 0 1 6M20 3v5h-5"/>',
    reset: '<path d="M3 10a9 9 0 1 1 2.7 8.3M3 4v6h6"/>',
    search: '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 4.5 4.5"/>',
    info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v6m0-10v1"/>',
    chevron: '<path d="m6 9 6 6 6-6"/>',
    plus: '<path d="M12 5v14M5 12h14"/>',
    arrow: '<path d="M5 12h14m-5-5 5 5-5 5"/>',
    upload: '<path d="M12 16V3m-5 5 5-5 5 5M4 16v4h16v-4"/>',
    clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    trash: '<path d="M3 6h18M9 6V3h6v3M5 6l1 14a1 1 0 0 0 1 1h10a1 1 0 0 0 1-1l1-14M10 10v7m4-7v7"/>',
    select: '<rect x="3" y="3" width="18" height="18" rx="4"/><path d="m7.5 12 3 3 6-6"/>',
    check: '<path d="m5 12 4 4L19 6"/>',
    save: '<path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h12l4 4v12a2 2 0 0 1-2 2Z"/><path d="M7 3v6h10V3M7 21v-8h10v8"/>',
    close: '<path d="m6 6 12 12M6 18 18 6"/>',
    download: '<path d="M12 3v12m-5-5 5 5 5-5M4 17v4h16v-4"/>',
    eye: '<path d="M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12Z"/><circle cx="12" cy="12" r="3"/>',
  };
  const state = {
    view: "studio",
    data: null,
    dirty: false,
    busy: 0,
    taskPage: 1,
    taskStatus: "",
    taskSearch: "",
    sources: [],
    lastTask: null,
    requestId: null,
  };
  const views = {};
  const titles = {
    studio: "开始创作",
    tasks: "绘图任务",
    library: "预设参考",
    platforms: "绘图平台",
    settings: "插件设置",
    logs: "运行日志",
  };
  const $ = (selector, root = document) => root.querySelector(selector);
  const e = (value) =>
    String(value ?? "").replace(
      /[&<>"']/g,
      (ch) =>
        ({
          "&": "&amp;",
          "<": "&lt;",
          ">": "&gt;",
          '"': "&quot;",
          "'": "&#39;",
        })[ch],
    );
  const icon = (name) =>
    `<svg viewBox="0 0 24 24" aria-hidden="true">${paths[name] || paths.plus}</svg>`;
  const uid = () =>
    Array.from(crypto.getRandomValues(new Uint8Array(12)), (n) =>
      n.toString(16).padStart(2, "0"),
    ).join("");
  let queue = Promise.resolve(),
    toastTimer,
    modalCleanup;
  async function call(kind, name, args = {}, file = null, options = {}) {
    const operation = queue.then(async () => {
      // 宿主桥接串行处理请求。未发出的页面查询离开后即可丢弃，写操作必须保留。
      if (kind === "query" && options.current && !options.current()) return null;
      state.busy++;
      try {
        if (!window.maibot)
          throw new Error("请在 MaiBot 的插件扩展页面打开工作台");
        await window.maibot.ready;
        if (kind === "action" && name === "submit") {
          const encoder = new TextEncoder();
          if (encoder.encode(args.request_json).length > 60 * 1024 || encoder.encode(JSON.stringify(args)).length > 65536)
            throw Object.assign(new Error("绘图内容过长，请缩短画面描述或反向提示词"), { workspaceRejected: true });
        }
        const result =
          kind === "upload"
            ? await window.maibot.upload(name, file, args, options)
            : await window.maibot[kind](name, args);
        if (typeof result?.__workspace_error__ === "string")
          throw Object.assign(new Error(result.__workspace_error__), { workspaceRejected: true });
        return result;
      } finally {
        state.busy--;
      }
    });
    queue = operation.catch(() => {});
    return operation;
  }
  function toast(message, duration = 2700) {
    const node = $("#toast");
    dismissToast();
    node.textContent = message;
    node.hidden = false;
    // 原生模态框位于顶层，普通固定定位消息会被遮罩盖住。
    node.showPopover?.();
    toastTimer = setTimeout(dismissToast, duration);
  }
  function dismissToast() {
    clearTimeout(toastTimer);
    const node = $("#toast");
    if (!node.hidden) {
      node.hidePopover?.();
      node.hidden = true;
    }
  }
  function error(error) {
    toast(error.message || String(error), 5600);
  }
  async function buttonAction(button, operation) {
    if (button.disabled) return;
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    try {
      return await operation();
    } catch (err) {
      // 宿主确认框的取消结果无需作为执行错误显示。
      if (!/^(Error: )?Action cancelled$/.test(err?.message || "")) error(err);
    } finally {
      button.removeAttribute("aria-busy");
      if (button.isConnected) button.disabled = false;
    }
  }
  function modal(title, html, cleanup = null) {
    state.modalVersion = (state.modalVersion || 0) + 1;
    if (modalCleanup) modalCleanup();
    modalCleanup = cleanup;
    $("#modal-title").textContent = title;
    $("#modal-content").innerHTML = html;
    if (!$("#modal").open) $("#modal").showModal();
    return $("#modal-content");
  }
  async function confirmDiscard() {
    if ($("#provider-form[aria-busy=true], #save-settings[aria-busy=true]")) {
      toast("正在保存，请稍候");
      return false;
    }
    if ($("#settings-form [data-upload][aria-busy=true]")) {
      toast("图片正在上传，请稍候");
      return false;
    }
    if (!state.dirty) return true;
    return window.DrawpicUI.confirmAction(
      "放弃未保存的修改？", "离开后，这次编辑的内容不会保存。", "", "放弃修改", true, "继续编辑",
    );
  }
  async function closeModal(force = false) {
    const dialog = $("#modal");
    if (!force && dialog.open && $("#provider-form") && !(await confirmDiscard())) return;
    // 立即使首次详情请求失效；不等待排队的 close 事件，以免清掉下一次打开的内容。
    state.modalVersion = (state.modalVersion || 0) + 1;
    if (!dialog.open) return;
    if ($("#provider-form")) state.dirty = false;
    dialog.close();
    if (modalCleanup) modalCleanup();
    modalCleanup = null;
    window.DrawpicUI.motion.retire(dialog, () => $("#modal-content").replaceChildren());
  }
  $("#modal").addEventListener("cancel", (event) => {
    event.preventDefault();
    closeModal();
  });
  $("#modal-close").onclick = () => closeModal();
  async function bootstrap() {
    state.data = await call("query", "bootstrap");
    window.DrawpicUI.referenceComponents?.clearPreviews();
    $("#connection").textContent = "已连接";
    const notice = state.data.config_update_pending
      ? "设置仍在生效中，请稍后刷新，无需重复保存。"
      : state.data.runtime_refresh_pending
        ? "设置已保存，请重新加载插件后生效。页面刷新只重新查询状态。"
        : "";
    const issues = [notice, ...(state.data.configuration_warnings || [])].filter(Boolean).join(" ");
    $("#load-error").textContent = issues;
    $("#load-error").hidden = !issues;
    return state.data;
  }
  function savedNotice(result, message, refreshError = null) {
    const warning =
      result?.warning ||
      (result?.recovery_pending || result?.runtime_refresh_pending
        ? "配置已保存，但恢复或运行配置刷新尚未完成。"
        : "");
    const notice = [
      warning,
      refreshError
        ? `${message}，但工作台刷新失败：${refreshError.message || String(refreshError)}。请点击刷新，无需重复提交。`
        : "",
    ].filter(Boolean).join("\n");
    if (notice) {
      $("#load-error").textContent = notice;
      $("#load-error").hidden = false;
    }
    toast(notice || message, notice ? 5600 : 2400);
  }
  function updatePageHeader() {
    const editable = Boolean(state.data) && ["settings", "library"].includes(state.view);
    $("#save-settings").hidden = !editable;
    $("#settings-unsaved").hidden = !editable || !state.dirty;
    $("#page-title").textContent = titles[state.view];
    document.querySelectorAll("[data-view]").forEach((node) => {
      node.classList.toggle("active", node.dataset.view === state.view);
      node.setAttribute(
        "aria-current",
        node.dataset.view === state.view ? "page" : "false",
      );
    });
    updateNavigationIndicator();
  }
  async function render() {
    state.renderVersion = (state.renderVersion || 0) + 1;
    const version = state.renderVersion, content = $("#workspace-content");
    const changed = state.renderedView !== state.view;
    content.inert = false;
    updatePageHeader();
    window.DrawpicUI.motion.loading(content, true);
    try {
      // 视图同步挂载框架，数据稍后填入，避免慢请求结束时整页再次淡入。
      const ready = views[state.view]();
      state.renderedView = state.view;
      if (changed) window.DrawpicUI.motion.enter(content);
      await ready;
    } catch (err) {
      if (version === state.renderVersion) throw err;
    } finally {
      if (version === state.renderVersion) window.DrawpicUI.motion.loading(content, false);
    }
  }
  function updateNavigationIndicator() {
    const nav = $("#navigation"),
      active = $("[data-view].active", nav);
    if (!active) return;
    let indicator = $("#navigation-indicator", nav);
    if (!indicator) {
      indicator = document.createElement("span");
      indicator.id = "navigation-indicator";
      indicator.setAttribute("aria-hidden", "true");
      nav.prepend(indicator);
      indicator.style.transition = "none";
      requestAnimationFrame(() => {
        indicator.style.transition = "";
      });
    }
    indicator.style.width = active.offsetWidth + "px";
    indicator.style.height = active.offsetHeight + "px";
    indicator.style.transform = `translate(${active.offsetLeft}px, ${active.offsetTop}px)`;
    nav.classList.add("navigation-ready");
  }
  new ResizeObserver(updateNavigationIndicator).observe($("#navigation"));
  function replaceViewHash(view) {
    // srcdoc 的相对 URL 基于父页；使用自身绝对 URL，避免重载隔离 iframe。
    const url = new URL(window.location.href);
    url.hash = view;
    window.history.replaceState(null, "", url.href);
  }
  async function navigate(view) {
    if (!Object.hasOwn(views, view)) {
      replaceViewHash(state.view);
      return;
    }
    if (view === state.view) {
      if (window.location.hash !== `#${view}`) replaceViewHash(view);
      return;
    }
    if (!(await confirmDiscard())) {
      if (window.location.hash !== `#${state.view}`)
        replaceViewHash(state.view);
      return;
    }
    state.dirty = false;
    dismissToast();
    await closeModal(true);
    state.view = view;
    if (window.location.hash !== `#${view}`) window.location.hash = view;
    if (!state.data) {
      updatePageHeader();
      return;
    }
    const ready = render();
    window.scrollTo({ top: 0, behavior: "instant" });
    await ready;
  }
  window.addEventListener("hashchange", () => {
    const view = window.location.hash.slice(1) || "studio";
    if (view !== state.view) navigate(view).catch(error);
  });
  function empty(title, description, button = "") {
    return `<div class="panel empty">${icon("sparkles")}<h2>${e(title)}</h2><p>${e(description)}</p>${button}</div>`;
  }
  function statusLabel(status, deliveryUnconfirmed = false) {
    if (status === "completed" && deliveryUnconfirmed) return "已生成，送达未确认";
    if (status === "cancelled" && deliveryUnconfirmed) return "已取消等待，送达未确认";
    return (
      {
        pending: "等待执行",
        running: "正在绘图",
        completed: "已完成",
        failed: "执行失败",
        rejected: "审核未通过",
        unconfirmed: "生成状态未确认",
        cancelled: "已取消",
      }[status] || status
    );
  }
  function date(value) {
    return value
      ? new Date(value).toLocaleString("zh-CN", {
          month: "2-digit",
          day: "2-digit",
          hour: "2-digit",
          minute: "2-digit",
        })
      : "—";
  }
  function bindDirty(root) {
    root.addEventListener("input", () => {
      state.dirty = true;
      const n = $("[data-unsaved]", root);
      if (n) n.hidden = false;
    });
  }
  function submitForm(form) {
    if (form.reportValidity()) {
      form.dispatchEvent(
        new Event("submit", { bubbles: true, cancelable: true }),
      );
    }
  }
  function bindSubmit(form, { shortcutOnly = false } = {}) {
    // 在隔离页内先校验再派发事件，避免表单导航重载工作台。
    form.querySelectorAll('[type="submit"]').forEach((button) => {
      button.onclick = (event) => {
        event.preventDefault();
        submitForm(form);
      };
    });
    form.addEventListener("keydown", (event) => {
      if (event.defaultPrevented || event.key !== "Enter" || event.isComposing) return;
      if (event.ctrlKey || event.metaKey) {
        event.preventDefault();
        submitForm(form);
      } else if (event.target.tagName === "INPUT") {
        event.preventDefault();
        if (!shortcutOnly) submitForm(form);
      }
    });
  }
  window.DrawpicUI = {
    state,
    views,
    $,
    e,
    icon,
    uid,
    call,
    toast,
    error,
    buttonAction,
    modal,
    closeModal,
    bootstrap,
    savedNotice,
    render,
    updatePageHeader,
    navigate,
    replaceViewHash,
    empty,
    statusLabel,
    date,
    bindDirty,
    bindSubmit,
    submitForm,
  };
  document.querySelectorAll("[data-icon]").forEach((node) => {
    node.innerHTML = icon(node.dataset.icon);
  });
  document.querySelectorAll("[data-view]").forEach((node) => {
    node.onclick = () => navigate(node.dataset.view).catch(error);
  });
  $(".brand").onclick = (event) => {
    event.preventDefault();
    navigate("studio").catch(error);
  };
  $("#refresh").onclick = async () => {
    if (!(await confirmDiscard())) return;
    const version = state.renderVersion, content = $("#workspace-content");
    const refresh = () =>
      buttonAction($("#refresh"), async () => {
        content.inert = true;
        try {
          await bootstrap();
        } finally {
          if (version === state.renderVersion) content.inert = false;
        }
        if (version !== state.renderVersion) return;
        state.dirty = false;
        await closeModal(true);
        await render();
        toast("已刷新");
      });
    return refresh();
  };
})();
