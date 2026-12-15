(function () {
  var FETCH_HEADERS = {
    "X-Requested-With": "fetch",
    Accept: "application/json",
  };

  function postForm(form) {
    var body = new FormData(form);
    return fetch(form.getAttribute("action") || location.href, {
      method: "POST",
      body: body,
      credentials: "same-origin",
      headers: FETCH_HEADERS,
    }).then(function (res) {
      return res.json().then(function (data) {
        if (!res.ok || data.ok === false) {
          throw new Error((data && data.error) || "Could not save.");
        }
        return data;
      });
    });
  }

  function go(data) {
    var dest = (data && data.redirect) || location.pathname + location.search;
    var nextPath = dest.split("#")[0];
    var here = location.pathname + location.search;
    location.href = dest;
    if (nextPath === here || nextPath === location.pathname) {
      location.reload();
    }
  }

  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!form || !form.getAttribute) return;
    var action = form.getAttribute("action") || "";
    if (action.indexOf("/v2/todo") !== 0) return;
    event.preventDefault();
    postForm(form).then(go).catch(function (err) {
      alert(err.message || "Could not save.");
    });
  });

  function setOpen(item, on) {
    if (!item) return;
    item.classList.toggle("is-open", on);
    var detail = item.querySelector(".todo-detail");
    var openBtn = item.querySelector(".todo-open");
    if (detail) detail.hidden = !on;
    if (openBtn) openBtn.setAttribute("aria-expanded", on ? "true" : "false");
  }

  document.querySelectorAll(".todo-open").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var item = btn.closest(".todo-item");
      var next = !(item && item.classList.contains("is-open"));
      document.querySelectorAll(".todo-item.is-open").forEach(function (other) {
        if (other !== item) setOpen(other, false);
      });
      setOpen(item, next);
      if (next && item) {
        history.replaceState(null, "", "#todo-" + item.getAttribute("data-todo-id"));
        item.scrollIntoView({ block: "nearest" });
      } else if (location.hash.indexOf("#todo-") === 0) {
        history.replaceState(null, "", location.pathname + location.search);
      }
    });
  });

  (function restoreOpen() {
    var match = (location.hash || "").match(/^#todo-(\d+)$/);
    if (!match) return;
    var item = document.getElementById("todo-" + match[1]);
    if (item) setOpen(item, true);
  })();

  function readJson(id) {
    var el = document.getElementById(id);
    if (!el) return "";
    try { return JSON.parse(el.textContent || "\"\""); }
    catch (err) { return ""; }
  }

  function waDigits(phone) {
    var digits = String(phone || "").replace(/\D/g, "");
    if (digits.length === 10) return "91" + digits;
    if (digits.length === 11 && digits.charAt(0) === "0") return "91" + digits.slice(1);
    return digits;
  }

  function openWhatsApp(text, phone) {
    var body = String(text || "").trim();
    if (!body) {
      alert("Nothing to send.");
      return;
    }
    var digits = waDigits(phone);
    var appUrl = digits
      ? "whatsapp://send?phone=" + digits + "&text=" + encodeURIComponent(body)
      : "whatsapp://send?text=" + encodeURIComponent(body);
    var webUrl = digits
      ? "https://wa.me/" + digits + "?text=" + encodeURIComponent(body)
      : "https://wa.me/?text=" + encodeURIComponent(body);
    window.location.href = appUrl;
    setTimeout(function () {
      if (document.hidden || document.visibilityState === "hidden") return;
      window.open(webUrl, "_blank", "noopener");
    }, 800);
  }

  var addToggle = document.getElementById("todo-add-toggle");
  var addPanel = document.getElementById("todo-add-panel");
  function setAddOpen(on) {
    if (!addToggle || !addPanel) return;
    addPanel.hidden = !on;
    addToggle.setAttribute("aria-expanded", on ? "true" : "false");
    addToggle.classList.toggle("is-open", on);
    addToggle.textContent = on ? "Close" : "Add ToDo";
    if (on) {
      addPanel.scrollIntoView({ block: "nearest" });
      var titleEl = document.getElementById("todo-title");
      if (titleEl) titleEl.focus();
    }
  }
  if (addToggle) {
    addToggle.addEventListener("click", function () {
      setAddOpen(addPanel ? addPanel.hidden : true);
    });
  }

  var shareBtn = document.getElementById("todo-share-btn");
  var sharePhone = document.getElementById("todo-share-phone");
  if (shareBtn) {
    shareBtn.addEventListener("click", function () {
      openWhatsApp(readJson("todo-share-json"), sharePhone ? sharePhone.value : "");
    });
  }
  document.querySelectorAll(".todo-share-one").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var id = btn.getAttribute("data-todo-id");
      openWhatsApp(readJson("todo-share-" + id), sharePhone ? sharePhone.value : "");
    });
  });

  document.querySelectorAll(".todo-edit-toggle").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var panel = document.getElementById(btn.getAttribute("aria-controls"));
      if (!panel) return;
      var on = panel.hidden;
      panel.hidden = !on;
      btn.setAttribute("aria-expanded", on ? "true" : "false");
      btn.textContent = on ? "Close" : "Edit";
    });
  });

  document.querySelectorAll(".todo-file-form input[type=file]").forEach(function (input) {
    input.addEventListener("change", function () {
      var form = input.closest(".todo-file-form");
      var label = form ? form.querySelector(".todo-file-name") : null;
      var file = input.files && input.files[0];
      if (label) label.textContent = file ? file.name : "No file chosen";
    });
  });

  var title = document.getElementById("todo-title");
  var matchBox = document.getElementById("todo-match");
  var matchQ = document.getElementById("todo-match-q");
  var matchList = document.getElementById("todo-match-list");
  var skipBtn = document.getElementById("todo-match-skip");
  var idsInput = document.getElementById("todo-customer-ids");
  var pending = document.getElementById("todo-pending-tags");
  var dismissed = {};
  var tagged = {};
  var timer = null;

  function taggedIds() {
    return Object.keys(tagged);
  }

  function renderPending() {
    if (!pending || !idsInput) return;
    pending.innerHTML = "";
    taggedIds().forEach(function (id) {
      var c = tagged[id];
      var chip = document.createElement("span");
      chip.className = "todo-tag";
      var a = document.createElement("a");
      a.href = "/customers/" + id;
      a.textContent = c.name;
      var btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = "×";
      btn.addEventListener("click", function () {
        delete tagged[id];
        renderPending();
      });
      chip.appendChild(a);
      chip.appendChild(btn);
      pending.appendChild(chip);
    });
    idsInput.value = taggedIds().join(",");
  }

  function hideMatch() {
    if (matchBox) matchBox.hidden = true;
  }

  function showMatch(token, customers) {
    if (!matchBox || !matchList || !matchQ) return;
    var label = token ? token.charAt(0).toUpperCase() + token.slice(1) : "this name";
    matchQ.textContent = "Is " + label + " from the VK customer list?";
    matchList.innerHTML = "";
    customers.forEach(function (c) {
      if (tagged[String(c.id)]) return;
      var row = document.createElement("button");
      row.type = "button";
      row.className = "todo-match-item";
      var bits = [c.name];
      if (c.phone) bits.push(c.phone);
      if (c.area) bits.push(c.area);
      row.textContent = bits.join(" · ");
      row.addEventListener("click", function () {
        tagged[String(c.id)] = c;
        dismissed[token] = true;
        renderPending();
        hideMatch();
      });
      matchList.appendChild(row);
    });
    if (!matchList.children.length) {
      hideMatch();
      return;
    }
    matchBox.hidden = false;
    matchBox.dataset.token = token;
  }

  function lookupTitle() {
    if (!title) return;
    var text = title.value || "";
    fetch("/v2/todo/customers?text=" + encodeURIComponent(text), {
      credentials: "same-origin",
      headers: { Accept: "application/json" },
    })
      .then(function (res) { return res.json(); })
      .then(function (data) {
        var token = (data && data.token) || "";
        var customers = (data && data.customers) || [];
        if (!token || dismissed[token] || !customers.length) {
          hideMatch();
          return;
        }
        showMatch(token, customers);
      })
      .catch(function () { hideMatch(); });
  }

  if (title) {
    title.addEventListener("input", function () {
      clearTimeout(timer);
      timer = setTimeout(lookupTitle, 280);
    });
  }
  if (skipBtn) {
    skipBtn.addEventListener("click", function () {
      var token = (matchBox && matchBox.dataset.token) || "";
      if (token) dismissed[token] = true;
      hideMatch();
    });
  }

  var dragId = null;
  document.querySelectorAll(".todo-item[draggable=true]").forEach(function (item) {
    item.addEventListener("dragstart", function (e) {
      dragId = item.getAttribute("data-todo-id");
      item.classList.add("is-dragging");
      if (e.dataTransfer) {
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", dragId);
      }
    });
    item.addEventListener("dragend", function () {
      item.classList.remove("is-dragging");
      dragId = null;
    });
  });

  document.querySelectorAll(".todo-list[data-group-id]").forEach(function (list) {
    list.addEventListener("dragover", function (e) {
      e.preventDefault();
      var over = e.target.closest(".todo-item");
      if (!over || !dragId) return;
      var dragging = document.querySelector('.todo-item[data-todo-id="' + dragId + '"]');
      if (!dragging || over === dragging) return;
      var rect = over.getBoundingClientRect();
      var before = e.clientY < rect.top + rect.height / 2;
      list.insertBefore(dragging, before ? over : over.nextSibling);
    });
    list.addEventListener("drop", function (e) {
      e.preventDefault();
      if (!dragId) return;
      var ids = [];
      list.querySelectorAll(".todo-item[data-todo-id]").forEach(function (el) {
        ids.push(el.getAttribute("data-todo-id"));
      });
      var body = new URLSearchParams();
      body.set("group_id", list.getAttribute("data-group-id"));
      body.set("ids", ids.join(","));
      fetch("/v2/todo/reorder", {
        method: "POST",
        body: body,
        credentials: "same-origin",
        headers: Object.assign(
          { "Content-Type": "application/x-www-form-urlencoded" },
          FETCH_HEADERS
        ),
      })
        .then(function (res) { return res.json(); })
        .then(go)
        .catch(function () { location.reload(); });
    });
  });
})();
