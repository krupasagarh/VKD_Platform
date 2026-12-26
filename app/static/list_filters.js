(function () {
  function compact() {
    return document.body.classList.contains("ui-v2")
      || window.matchMedia("(max-width: 767px)").matches;
  }
  if (!compact()) return;

  function visible(el) {
    return !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
  }

  function labelFor(group) {
    var named = group.getAttribute("data-filter-label") || group.getAttribute("aria-label");
    if (named) return named;
    if (group.classList.contains("tabs-dealers")) return "Railtel dealer";
    if (group.closest(".settings-tabs")) return "Settings";
    var first = group.querySelector("a");
    var href = first ? (first.getAttribute("href") || "") : "";
    if (href.indexOf("/providers") === 0) return "Page";
    return "Show";
  }

  function collapse(group) {
    if (!group || group.getAttribute("data-filters-ready")) return;
    if (group.closest(".cust-desk-only") || group.classList.contains("cust-mob-main")) return;
    if (!visible(group)) return;
    var links = Array.prototype.slice.call(group.querySelectorAll("a"));
    if (links.length < 5) return;
    group.setAttribute("data-filters-ready", "1");

    var wrap = document.createElement("label");
    wrap.className = group.classList.contains("v2-chips") || group.classList.contains("v2-cust-row")
      ? "v2-filter-pick"
      : "tabs-pick";
    var title = document.createElement("span");
    title.textContent = labelFor(group);
    var sel = document.createElement("select");
    sel.setAttribute("aria-label", title.textContent);
    links.forEach(function (a) {
      var opt = document.createElement("option");
      opt.value = a.href;
      opt.textContent = (a.textContent || "").replace(/\s+/g, " ").trim();
      if (a.classList.contains("on")) opt.selected = true;
      sel.appendChild(opt);
    });
    if (!sel.value && links[0]) sel.value = links[0].href;
    sel.addEventListener("change", function () {
      if (sel.value) location.href = sel.value;
    });
    wrap.appendChild(title);
    wrap.appendChild(sel);
    group.classList.add("tabs-collapsed");
    group.insertAdjacentElement("afterend", wrap);
  }

  function run() {
    document.querySelectorAll(".tabs, .v2-chips, .v2-cust-row").forEach(collapse);
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", run);
  } else {
    run();
  }
})();
