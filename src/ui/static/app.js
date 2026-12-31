/* Minimal vanilla JS helpers for Image Factory Web UI */

window.IF = (function () {
  function esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function toast(msg, kind) {
    var wrap = document.getElementById("toast-wrap");
    if (!wrap) return;
    var el = document.createElement("div");
    el.className = "toast" + (kind ? " " + kind : "");
    el.textContent = msg;
    wrap.appendChild(el);
    setTimeout(function () {
      el.style.opacity = "0";
      setTimeout(function () { el.remove(); }, 200);
    }, 3000);
  }

  function copyText(text, label) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text)
        .then(function () { toast(label || "Copied", "success"); })
        .catch(function () { fallbackCopy(text, label); });
    } else {
      fallbackCopy(text, label);
    }
  }

  function fallbackCopy(text, label) {
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand("copy"); } catch (_) {}
    ta.remove();
    toast(label || "Copied", "success");
  }

  var pendingCancelId = null;

  function openCancelModal(itemId, label) {
    pendingCancelId = itemId;
    var target = document.getElementById("cancel-target");
    if (target) target.textContent = label || itemId;
    var modal = document.getElementById("cancel-modal");
    if (modal) modal.classList.remove("hidden");
  }

  function closeCancelModal() {
    pendingCancelId = null;
    var modal = document.getElementById("cancel-modal");
    if (modal) modal.classList.add("hidden");
  }

  function confirmCancel() {
    if (!pendingCancelId) return;
    var id = pendingCancelId;
    closeCancelModal();
    fetch("/api/items/" + encodeURIComponent(id) + "/cancel", { method: "POST" })
      .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, data: d }; }); })
      .then(function (res) {
        if (res.ok) {
          toast("Cancellation requested", "success");
          setTimeout(function () { window.location.reload(); }, 600);
        } else {
          toast((res.data && (res.data.detail || res.data.error)) || "Could not cancel build", "error");
        }
      })
      .catch(function () { toast("Network error while cancelling", "error"); });
  }

  function startValidate(filename) {
    fetch("/api/outputs/" + encodeURIComponent(filename) + "/validate", { method: "POST" })
      .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, data: d }; }); })
      .then(function (res) {
        if (res.ok && res.data.redirect) {
          window.location.href = res.data.redirect;
        } else {
          toast((res.data && (res.data.detail || res.data.error)) || "Could not start validation", "error");
        }
      })
      .catch(function () { toast("Network error while starting validation", "error"); });
  }

  var filterTimer = null;

  function triggerDashboardRefresh() {
    var form = document.getElementById("filter-form");
    if (form && window.htmx) {
      window.htmx.trigger(form, "change");
    }
  }

  function toggleHistory() {
    var input = document.getElementById("filter-history");
    if (!input) return;
    input.value = input.value === "1" ? "0" : "1";
    var statusInput = document.getElementById("filter-status");
    if (statusInput && statusInput.value === "failed" && input.value === "0") {
      statusInput.value = "all";
    }
    triggerDashboardRefresh();
  }

  function onReadyFilterInput(val) {
    var qInput = document.getElementById("filter-q");
    if (!qInput) return;
    qInput.value = val || "";
    if (filterTimer) clearTimeout(filterTimer);
    filterTimer = setTimeout(function () {
      triggerDashboardRefresh();
    }, 200);
  }

  function clearReadyFilter() {
    var searchBox = document.getElementById("images-search");
    var qInput = document.getElementById("filter-q");
    if (searchBox) searchBox.value = "";
    if (qInput) qInput.value = "";
    triggerDashboardRefresh();
  }

  return {
    esc: esc,
    toast: toast,
    copyText: copyText,
    openCancelModal: openCancelModal,
    closeCancelModal: closeCancelModal,
    confirmCancel: confirmCancel,
    startValidate: startValidate,
    toggleHistory: toggleHistory,
    onReadyFilterInput: onReadyFilterInput,
    clearReadyFilter: clearReadyFilter,
  };
})();
