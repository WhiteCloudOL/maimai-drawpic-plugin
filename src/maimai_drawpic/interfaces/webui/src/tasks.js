(() => {
  "use strict";
  const U = window.DrawpicUI,
    { state, $, e, icon, call, buttonAction, toast } = U;
  let timer, listVersion = 0, queryFailed = false;
  const selected = new Set();
  let choosing = false, deleting = false, selectionVersion;
  function stopSelection() {
    choosing = false;
    selected.clear();
  }
  async function removeTasks(ids, scope = "") {
    if (deleting || !ids.length) return;
    deleting = true;
    const view = state.view, version = state.renderVersion, modal = state.modalVersion;
    const current = () => view === state.view && version === state.renderVersion;
    try {
      const confirmed = await U.confirmAction(
        scope ? `清空${scope}？` : `删除 ${ids.length} 个任务？`,
        `将永久删除 ${ids.length} 条任务记录及其生成的原图、预览图和缩略图。`,
        scope ? "进行中的任务会保留。删除后无法恢复。" : "删除后无法恢复。",
        scope ? "确认清空" : "确认删除", true,
      );
      if (!confirmed || !current() || modal !== state.modalVersion) return;
      const result = await call("action", "tasks_delete", { task_ids_json: JSON.stringify(ids) });
      const removed = new Set(result.deleted);
      if (removed.has(state.lastTask)) state.lastTask = null;
      removed.forEach(id => selected.delete(id));
      toast(result.pending_cleanup
        ? "记录已删除，部分图片被占用，稍后将自动清理"
        : `已删除 ${removed.size} 个任务及其生成图片`);
      if (!current()) return;
      if (modal === state.modalVersion && $("#modal").open) await U.closeModal(true);
      stopSelection();
      if (view === "tasks") {
        document.querySelectorAll("[data-task]").forEach(card => {
          if (removed.has(card.dataset.task)) card.classList.add("task-removing");
        });
        await renderTasks();
      } else if (view === "studio" && !state.lastTask) {
        await U.render();
      }
    } finally {
      deleting = false;
    }
  }
  function manageTasks(result) {
    const eligible = new Set(result.deletable_ids);
    const page = result.items.map(item => item.task_id).filter(id => eligible.has(id));
    const cards = document.querySelectorAll("[data-task]");
    const toggle = $("#task-manage"), clear = $("#task-clear"), bar = $("#task-selection");
    const all = $("#task-all"), remove = $("#task-remove");
    const filtered = Boolean(state.taskStatus || state.taskSearch);
    selected.forEach(id => { if (!eligible.has(id)) selected.delete(id); });
    if (!eligible.size) stopSelection();
    const sync = () => {
      toggle.disabled = !eligible.size;
      clear.disabled = !eligible.size || (state.taskSearchDraft ?? state.taskSearch) !== state.taskSearch;
      toggle.innerHTML = choosing ? icon("close") + "取消多选" : icon("select") + "多选";
      toggle.setAttribute("aria-pressed", String(choosing));
      clear.hidden = choosing;
      bar.hidden = !choosing;
      all.disabled = !page.length;
      all.textContent = page.length && page.every(id => selected.has(id)) ? "取消全选本页" : "全选本页";
      $("#task-selected-count").textContent = `已选 ${selected.size} 项`;
      remove.disabled = !selected.size;
      cards.forEach(card => {
        const id = card.dataset.task, enabled = eligible.has(id);
        card.disabled = choosing && !enabled;
        card.classList.toggle("selectable", choosing && enabled);
        if (choosing) card.setAttribute("aria-pressed", String(selected.has(id)));
        else card.removeAttribute("aria-pressed");
        card.setAttribute("aria-label", `${choosing ? "选择" : "查看"}任务 ${id}`);
      });
    };
    toggle.onclick = () => {
      if (choosing) stopSelection();
      else choosing = true;
      sync();
      if (choosing) U.motion.enter(bar);
    };
    all.onclick = () => {
      const reset = page.every(id => selected.has(id));
      page.forEach(id => reset ? selected.delete(id) : selected.add(id));
      sync();
    };
    remove.onclick = () => buttonAction(remove, () => removeTasks([...selected]));
    clear.innerHTML = icon("trash") + (filtered ? "清空筛选结果" : "清空已结束");
    clear.onclick = () => buttonAction(clear, () => removeTasks([...eligible], filtered ? "筛选结果中的已结束任务" : "全部已结束任务"));
    cards.forEach(card => {
      card.onclick = () => {
        if (!choosing) return openTask(card.dataset.task).catch(U.error);
        const id = card.dataset.task;
        if (selected.has(id)) selected.delete(id);
        else if (eligible.has(id)) selected.add(id);
        sync();
      };
    });
    sync();
  }
  async function original(taskId, index, button) {
    const modalVersion = state.modalVersion;
    const current = () =>
      modalVersion === state.modalVersion &&
      button.isConnected &&
      $("#modal").open;
    let offset = 0,
      info,
      parts = [];
    do {
      if (!current()) return;
      info = await call("query", "original", {
        task_id: taskId,
        index,
        offset,
      });
      if (!current()) return;
      const decoded = atob(info.data);
      const bytes = Uint8Array.from(decoded, (ch) => ch.charCodeAt(0));
      parts.push(bytes);
      offset = info.next_offset;
      button.textContent = `读取原图 ${Math.round((offset / info.size) * 100)}%`;
    } while (!info.done);
    const url = URL.createObjectURL(new Blob(parts, { type: info.mime }));
    const node = U.modal(
      "原图预览",
      `<img class="detail-image" src="${e(url)}" alt="生成的原图"><p class="hint">${e(info.filename)} · ${(info.size / 1024 / 1024).toFixed(2)} MiB</p>`,
      () => URL.revokeObjectURL(url),
    );
    node.scrollTop = 0;
  }
  async function openTask(taskId, index = 0) {
    // 必须在首个 await 之前登记；关闭、导航或较新的任务请求都会使它失效。
    const requestVersion = (state.modalVersion || 0) + 1;
    state.modalVersion = requestVersion;
    const view = state.view;
    const current = () =>
      requestVersion === state.modalVersion && state.view === view;
    let data;
    try {
      data = await call("query", "task", { task_id: taskId });
    } catch (error) {
      if (current()) throw error;
      return;
    }
    if (!current()) return;
    const node = U.modal(
      "绘图任务详情",
      `<div class="toolbar"><div class="actions"><span class="pill ${e(data.status)}">${e(U.statusLabel(data.status, data.delivery_unconfirmed))}</span><span class="pill">${e(data.model)}</span></div><button id="detail-refresh" class="button secondary compact">${icon("refresh")}刷新</button></div><div id="detail-preview">${data.images.length ? '<div class="loading"><span class="spinner"></span>加载图片…</div>' : U.empty("暂无图片结果", data.status === "completed" ? "图片已清理或此历史任务未保存结果。新图片可在保留期内预览。" : data.message)}</div><div class="image-selector">${data.images.map((image, i) => `<button class="button ${i === index ? "" : "secondary"} compact" data-image-index="${i}">第 ${i + 1} 张</button>`).join("")}</div><div class="actions" style="margin-top:15px">${data.images.length ? `<button id="view-original" class="button secondary compact">${icon("eye")}查看原图</button>` : ""}${["pending", "running"].includes(data.status) ? '<button id="cancel-task" class="button danger compact">取消任务</button>' : data.persistence_pending ? "" : `<button id="delete-task" class="button secondary compact remove-action">${icon("trash")}删除任务</button>`}<button id="task-log" class="button ghost compact">查看任务日志</button></div><p class="hint" style="margin-top:20px">${e(data.message)}<br>任务 ${e(taskId)} · ${e(U.date(data.created_at))}</p>${data.prompt ? `<details style="margin-top:15px"><summary class="muted">本次提示词</summary><p class="hint" style="white-space:pre-wrap">${e(data.prompt)}</p></details>` : ""}`,
    );
    const modalVersion = state.modalVersion;
    $("#detail-refresh", node).onclick = () =>
      openTask(taskId, index).catch(U.error);
    node.querySelectorAll("[data-image-index]").forEach((button) => {
      button.onclick = () =>
        openTask(taskId, Number(button.dataset.imageIndex)).catch(U.error);
    });
    $("#task-log", node).onclick = () => {
      state.logTask = taskId;
      U.closeModal();
      U.navigate("logs").catch(U.error);
    };
    if ($("#delete-task", node))
      $("#delete-task", node).onclick = (event) =>
        buttonAction(event.currentTarget, () => removeTasks([taskId]));
    if ($("#cancel-task", node))
      $("#cancel-task", node).onclick = (event) =>
        buttonAction(event.currentTarget, async () => {
          await call("action", "cancel", { task_id: taskId });
          toast("已取消任务");
          if (modalVersion === state.modalVersion && $("#modal").open)
            await openTask(taskId, index);
        });
    if (data.images.length) {
      const image = await call("query", "image", { task_id: taskId, index });
      if (
        modalVersion !== state.modalVersion ||
        !$("#modal").open ||
        !$("#detail-preview", node)
      )
        return;
      $("#detail-preview", node).innerHTML =
        `<img class="detail-image" src="${e(image.data_url)}" alt="任务生成图片 ${index + 1}"><p class="hint">${image.width} × ${image.height} · ${(image.size / 1024 / 1024).toFixed(2)} MiB</p>`;
      $("#view-original", node).onclick = (event) =>
        buttonAction(event.currentTarget, () =>
          original(taskId, index, event.currentTarget),
        );
    }
  }
  function editingFilters() {
    return $("#task-search")?.contains(document.activeElement);
  }
  async function renderTasks(polling = false) {
    clearTimeout(timer);
    if (state.renderVersion !== selectionVersion) {
      stopSelection();
      selectionVersion = state.renderVersion;
    }
    const version = ++listVersion, pageVersion = state.renderVersion;
    const current = () => state.view === "tasks" &&
      version === listVersion && pageVersion === state.renderVersion;
    const schedule = () => {
      if (!current()) return;
      clearTimeout(timer);
      timer = setTimeout(() => {
        if (!current()) return;
        if (document.hidden || $("#modal").open || state.busy || deleting || choosing || editingFilters()) {
          schedule();
          return;
        }
        renderTasks(true).catch(U.error);
      }, 5000);
    };
    let result;
    try {
      result = await call("query", "tasks", {
        page: state.taskPage,
        status: state.taskStatus,
        search: state.taskSearch,
      });
    } catch (error) {
      if (!current()) return;
      if (!queryFailed) U.error(error);
      queryFailed = true;
      schedule();
      return;
    }
    if (!current()) return;
    queryFailed = false;
    if (polling && (editingFilters() || $("#modal").open || deleting || choosing)) {
      schedule();
      return;
    }
    const lastPage = Math.max(1, Math.ceil(result.total / result.page_size));
    if (state.taskPage > lastPage) {
      state.taskPage = lastPage;
      return renderTasks();
    }
    const active = result.counts.pending + result.counts.running;
    $("#active-count").hidden = !active;
    $("#active-count").textContent = active;
    $("#workspace-content").innerHTML =
      `<div class="stat-row"><div class="stat"><div class="stat-label">全部任务</div><div class="stat-value">${Object.values(result.counts).reduce((a, b) => a + b, 0)}</div></div><div class="stat"><div class="stat-label">进行中</div><div class="stat-value">${active}</div></div><div class="stat"><div class="stat-label">已完成</div><div class="stat-value">${result.counts.completed}</div></div><div class="stat"><div class="stat-label">失败 / 未通过</div><div class="stat-value">${result.counts.failed + result.counts.rejected}</div></div></div><form id="task-search" class="toolbar"><div class="actions"><select id="task-status" class="search-input" aria-label="筛选任务状态">${[
        ["", "全部状态"],
        ["pending", "等待执行"],
        ["running", "正在绘图"],
        ["completed", "已完成"],
        ["failed", "失败"],
        ["rejected", "审核未通过"],
      ]
        .map(
          ([value, label]) =>
            `<option value="${value}" ${value === state.taskStatus ? "selected" : ""}>${label}</option>`,
        )
        .join(
          "",
        )}</select><input id="task-search-text" class="search-input" value="${e(state.taskSearch)}" placeholder="搜索模型、任务 ID 或失败原因" aria-label="搜索任务"><button type="submit" class="button secondary">搜索</button></div>
        <div class="task-tools">
          <button type="button" class="button secondary" id="task-manage">多选</button>
          <button type="button" class="button ghost remove-action" id="task-clear">清空已结束</button>
        </div>
      </form>
      <div class="task-selection" id="task-selection" hidden>
        <span id="task-selected-count" aria-live="polite"></span>
        <button type="button" class="button ghost compact" id="task-all">全选本页</button>
        <button type="button" class="button danger compact" id="task-remove">${icon("trash")}删除所选</button>
      </div>
      ${result.items.length ? `<div class="card-grid">${result.items.map((item) => `<button class="panel task-card" data-task="${e(item.task_id)}" aria-label="查看 ${e(item.model)} 任务详情"><span class="task-check" aria-hidden="true">${icon("check")}</span>${item.thumbnail ? `<img class="task-art" src="${e(item.thumbnail)}" alt="绘图任务缩略图">` : `<div class="task-no-image">${icon(["pending", "running"].includes(item.status) ? "clock" : "images")}<span>${e(U.statusLabel(item.status, item.delivery_unconfirmed))}</span></div>`}<div class="task-body"><span class="pill ${e(item.status)}">${e(U.statusLabel(item.status, item.delivery_unconfirmed))}</span><h3>${e(item.model)}</h3><p class="task-message">${e(item.message)}</p><div class="task-bottom"><span>${{ webui: "网页创作", plugin: "插件联动", chat: "聊天绘图" }[item.origin] || "绘图任务"} · ${item.image_count} 张</span><span>${e(U.date(item.created_at))}</span></div></div></button>`).join("")}</div>` : U.empty("这里还没有任务", "开始一幅新的作品，或者调整搜索和筛选条件。")}<div class="actions pagination"><button id="previous-page" class="button secondary compact" ${state.taskPage <= 1 ? "disabled" : ""}>上一页</button><span class="muted">${state.taskPage} / ${Math.max(1, Math.ceil(result.total / result.page_size))}</span><button id="next-page" class="button secondary compact" ${state.taskPage * result.page_size >= result.total ? "disabled" : ""}>下一页</button></div>`;
    manageTasks(result);
    U.bindSubmit($("#task-search"));
    $("#task-search-text").value = state.taskSearchDraft ?? state.taskSearch;
    $("#task-search-text").oninput = (event) => {
      state.taskSearchDraft = event.currentTarget.value;
      $("#task-clear").disabled = !result.deletable_ids.length || state.taskSearchDraft !== state.taskSearch;
    };
    $("#task-search").onsubmit = (event) => {
      event.preventDefault();
      stopSelection();
      state.taskSearch = $("#task-search-text").value;
      state.taskStatus = $("#task-status").value;
      state.taskPage = 1;
      renderTasks().catch(U.error);
    };
    $("#task-status").onchange = () => U.submitForm($("#task-search"));
    $("#previous-page").onclick = () => {
      state.taskPage--;
      renderTasks().catch(U.error);
    };
    $("#next-page").onclick = () => {
      state.taskPage++;
      renderTasks().catch(U.error);
    };
    if (active) schedule();
  }
  U.views.tasks = renderTasks;
  U.openTask = openTask;
})();
