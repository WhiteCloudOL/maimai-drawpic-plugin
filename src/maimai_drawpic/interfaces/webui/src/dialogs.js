(() => {
  "use strict";
  const U = window.DrawpicUI, { $, e } = U;
  function confirmAction(title, message, detail, confirmText, danger = false, cancelText = "取消") {
    const dialog = document.createElement("dialog");
    dialog.className = "reference-confirm";
    dialog.setAttribute("aria-label", title);
    dialog.innerHTML = `<div class="modal-header"><h2>${e(title)}</h2></div><div class="reference-dialog-body"><p>${e(message)}</p>${detail ? `<p class="hint">${e(detail)}</p>` : ""}<div class="modal-footer"><button type="button" class="button secondary" data-cancel>${e(cancelText)}</button><button type="button" class="button ${danger ? "danger" : ""}" data-confirm>${e(confirmText)}</button></div></div>`;
    document.body.append(dialog);
    return new Promise(resolve => {
      let accepted = false;
      $("[data-cancel]", dialog).onclick = () => dialog.close();
      $("[data-confirm]", dialog).onclick = () => { accepted = true; dialog.close(); };
      dialog.addEventListener("close", () => { U.motion.retire(dialog); resolve(accepted); }, { once: true });
      dialog.showModal();
    });
  }
  U.confirmAction = confirmAction;
})();
