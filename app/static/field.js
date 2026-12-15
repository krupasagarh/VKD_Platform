(function () {
  function whatsappAppUrl(url) {
    if (!url) return "";
    if (url.indexOf("whatsapp://") === 0) return url;
    var phoneText = url.match(
      /^https?:\/\/(?:wa\.me|api\.whatsapp\.com\/send)\/(\d+)(?:\?text=([^#]*))?/i
    );
    if (!phoneText) {
      phoneText = url.match(
        /^https?:\/\/(?:www\.)?(?:api\.)?whatsapp\.com\/send\/?\?phone=(\d+)(?:&text=([^#]*))?/i
      );
    }
    if (phoneText) {
      return "whatsapp://send?phone=" + phoneText[1] +
        (phoneText[2] ? "&text=" + phoneText[2] : "");
    }
    var share = url.match(/^https?:\/\/wa\.me\/?\?text=([^#]*)/i);
    if (share) return "whatsapp://send?text=" + share[1];
    return "";
  }

  function openWhatsApp(url) {
    if (!url) return;
    var app = whatsappAppUrl(url) || (url.indexOf("whatsapp://") === 0 ? url : "");
    if (app) {
      window.location.href = app;
      return;
    }
    window.location.href = url;
  }

  window.vkOpenWhatsApp = openWhatsApp;

  document.addEventListener("click", function (event) {
    var a = event.target && event.target.closest ? event.target.closest("a[href]") : null;
    if (!a) return;
    var href = a.getAttribute("href") || "";
    if (
      href.indexOf("whatsapp://") !== 0 &&
      href.indexOf("wa.me") === -1 &&
      href.indexOf("whatsapp.com/send") === -1
    ) {
      return;
    }
    event.preventDefault();
    var mark = a.getAttribute("data-wa-mark");
    if (mark) {
      fetch(mark, {
        method: "POST",
        credentials: "same-origin",
        headers: { "X-Requested-With": "fetch", "Accept": "application/json" }
      }).catch(function () {});
    }
    openWhatsApp(href);
  }, true);

  function bootWhatsAppAutoOpen() {
    var url = window.VK_WA_OPEN;
    if (!url) return;
    try {
      var key = "vk-wa-open:" + url;
      if (sessionStorage.getItem(key)) return;
      sessionStorage.setItem(key, "1");
    } catch (err) {}
    setTimeout(function () { openWhatsApp(url); }, 250);
  }

  function postPing(lat, lng, accuracy, source) {
    var body = new URLSearchParams();
    body.set("lat", lat);
    body.set("lng", lng);
    if (accuracy) body.set("accuracy", accuracy);
    body.set("source", source || "ping");
    return fetch("/field/ping", {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: body,
      credentials: "same-origin",
    });
  }

  function fillForm(form, pos) {
    var lat = form.querySelector("[name=lat]");
    var lng = form.querySelector("[name=lng]");
    var acc = form.querySelector("[name=accuracy]");
    if (lat) lat.value = pos.coords.latitude.toFixed(6);
    if (lng) lng.value = pos.coords.longitude.toFixed(6);
    if (acc) acc.value = pos.coords.accuracy || "";
  }

  function watchForms() {
    document.querySelectorAll("form.js-geo").forEach(function (form) {
      if (form.getAttribute("data-geo-bound") === "1") return;
      form.setAttribute("data-geo-bound", "1");
      if (!form.querySelector("[name=lat]")) {
        ["lat", "lng", "accuracy"].forEach(function (name) {
          var input = document.createElement("input");
          input.type = "hidden";
          input.name = name;
          form.appendChild(input);
        });
      }
      if (navigator.geolocation) {
        navigator.geolocation.getCurrentPosition(
          function (pos) { fillForm(form, pos); },
          function () {},
          { enableHighAccuracy: true, timeout: 15000, maximumAge: 30000 }
        );
      }
      form.addEventListener("submit", function (event) {
        if (event.defaultPrevented) return;
        if (form.getAttribute("data-geo-ready") === "1") return;
        var onInput = form.querySelector("[name=on]");
        if (onInput && /^(0|off|false|no)$/i.test(onInput.value || "")) return;
        // Portal queue must not wait on GPS — that made Renew / Check status look dead.
        if (isPortalJobForm(form)) return;
        if (!navigator.geolocation) return;
        var lat = form.querySelector("[name=lat]");
        if (lat && lat.value) return;
        event.preventDefault();
        if (form.getAttribute("data-geo-wait") === "1") return;
        form.setAttribute("data-geo-wait", "1");
        var btn = form.querySelector("[type=submit], button:not([type]), button[type=submit]");
        var previous = btn ? btn.textContent : "";
        if (btn) {
          btn.disabled = true;
          btn.textContent = "Getting location…";
        }
        function finish() {
          form.setAttribute("data-geo-ready", "1");
          form.removeAttribute("data-geo-wait");
          if (btn) {
            btn.disabled = false;
            btn.textContent = previous;
          }
          if (typeof form.requestSubmit === "function") {
            form.requestSubmit();
          } else {
            form.submit();
          }
        }
        navigator.geolocation.getCurrentPosition(
          function (pos) {
            fillForm(form, pos);
            finish();
          },
          function () { finish(); },
          { enableHighAccuracy: true, timeout: 12000, maximumAge: 10000 }
        );
      });
    });
  }

  function dutyState() {
    return document.body.getAttribute("data-field-duty") || "";
  }

  function showDutyPrompt() {
    var existing = document.getElementById("field-duty-prompt");
    if (existing) {
      existing.hidden = false;
      return existing;
    }
    var box = document.createElement("div");
    box.id = "field-duty-prompt";
    box.className = "field-duty-prompt";
    box.innerHTML =
      "<div class=\"field-duty-prompt-card\">" +
      "<strong>Field login is off</strong>" +
      "<p>Turn it on first.</p>" +
      "<form class=\"js-geo field-duty-form\" method=\"post\" action=\"/field/duty\">" +
      "<input type=\"hidden\" name=\"on\" value=\"1\">" +
      "<input type=\"hidden\" name=\"next\" value=\"" + (location.pathname + location.search).replace(/"/g, "") + "\">" +
      "<button class=\"btn btn-primary\" type=\"submit\">Turn on</button>" +
      "<button class=\"btn\" type=\"button\" data-close-duty>Not now</button>" +
      "</form></div>";
    document.body.appendChild(box);
    box.addEventListener("click", function (event) {
      if (event.target === box || event.target.getAttribute("data-close-duty") !== null) {
        box.hidden = true;
      }
    });
    watchForms();
    return box;
  }

  var DUTY_FREE_HREF = /^\/(logout|v2\/switch|v2\/classic)(\/|\?|$)/;
  var ACTION_SELECTOR = "a, button, summary, label, select, input, textarea, [role=button], [onclick]";

  function isDutyFree(el) {
    if (el.closest(".field-duty-form, #field-duty-prompt, [data-duty-free]")) return true;
    if (el.tagName === "A") {
      var href = el.getAttribute("href") || "";
      if (DUTY_FREE_HREF.test(href)) return true;
    }
    return false;
  }

  function guardWorkForms() {
    if (dutyState() !== "off") return;
    document.addEventListener("click", function (event) {
      var el = event.target.closest && event.target.closest(ACTION_SELECTOR);
      if (!el || isDutyFree(el)) return;
      event.preventDefault();
      event.stopPropagation();
      if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
      showDutyPrompt();
    }, true);
    document.addEventListener("focusin", function (event) {
      var el = event.target;
      if (!el.matches || !el.matches("input, select, textarea") || isDutyFree(el)) return;
      el.blur();
    }, true);
    document.addEventListener("submit", function (event) {
      var form = event.target;
      if (!form || form.tagName !== "FORM") return;
      if (form.classList.contains("field-duty-form") || form.hasAttribute("data-duty-free")) return;
      event.preventDefault();
      showDutyPrompt();
    }, true);
  }

  function pingLoop() {
    // Only collectors with Field login on. Admin has no data-field-duty.
    if (dutyState() !== "on") return;
    if (!navigator.geolocation) return;
    function send() {
      navigator.geolocation.getCurrentPosition(
        function (pos) {
          postPing(
            pos.coords.latitude.toFixed(6),
            pos.coords.longitude.toFixed(6),
            pos.coords.accuracy || "",
            "ping"
          );
        },
        function () {},
        { enableHighAccuracy: true, timeout: 20000, maximumAge: 15000 }
      );
    }
    send();
    setInterval(send, 60000);
  }

  function copyFallback(text) {
    return new Promise(function (resolve, reject) {
      var area = document.createElement("textarea");
      area.value = text;
      area.setAttribute("readonly", "");
      area.style.position = "fixed";
      area.style.left = "-9999px";
      document.body.appendChild(area);
      area.select();
      try {
        document.execCommand("copy");
        resolve();
      } catch (err) {
        reject(err);
      } finally {
        document.body.removeChild(area);
      }
    });
  }

  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText && window.isSecureContext) {
      return navigator.clipboard.writeText(text).catch(function () {
        return copyFallback(text);
      });
    }
    return copyFallback(text);
  }

  function bindCopyIds() {
    document.addEventListener("click", function (event) {
      var btn = event.target.closest(".copy-id");
      if (!btn) return;
      event.preventDefault();
      var value = (btn.getAttribute("data-copy") || btn.textContent || "").trim();
      if (!value) return;
      copyText(value).then(function () {
        var previous = btn.textContent;
        btn.classList.add("copied");
        btn.textContent = "Copied";
        setTimeout(function () {
          btn.classList.remove("copied");
          btn.textContent = previous;
        }, 1200);
      }).catch(function () {});
    });
  }

  function bindCustomerGpsButtons() {
    document.addEventListener("click", function (event) {
      var btn = event.target.closest(".vk-gps-btn");
      if (!btn) return;
      event.preventDefault();
      var customerId = btn.getAttribute("data-customer-id");
      if (!customerId) return;
      if (!navigator.geolocation) {
        alert("This phone cannot read GPS. Open Tag on map, or save the pin from the customer page.");
        return;
      }
      btn.disabled = true;
      var previous = btn.textContent;
      btn.textContent = "Reading…";
      navigator.geolocation.getCurrentPosition(
        function (pos) {
          var form = document.createElement("form");
          form.method = "post";
          form.action = "/customers/" + customerId + "/location";
          form.style.display = "none";
          ["lat", "lng", "accuracy"].forEach(function (name) {
            var input = document.createElement("input");
            input.type = "hidden";
            input.name = name;
            form.appendChild(input);
          });
          form.querySelector("[name=lat]").value = pos.coords.latitude.toFixed(6);
          form.querySelector("[name=lng]").value = pos.coords.longitude.toFixed(6);
          form.querySelector("[name=accuracy]").value = pos.coords.accuracy || "";
          var next = btn.getAttribute("data-next");
          if (next) {
            var nextInput = document.createElement("input");
            nextInput.type = "hidden";
            nextInput.name = "next";
            nextInput.value = next;
            form.appendChild(nextInput);
          }
          document.body.appendChild(form);
          form.submit();
        },
        function () {
          btn.disabled = false;
          btn.textContent = previous;
          alert("Could not read GPS. Stand at the house, allow location, or use Tag on map.");
        },
        { enableHighAccuracy: true, timeout: 20000, maximumAge: 0 }
      );
    });
  }

  window.vkShareGps = function (formId) {
    var form = document.getElementById(formId);
    if (!form) return;
    if (!navigator.geolocation) {
      alert("This phone cannot read GPS. Paste a Google Maps pin instead.");
      return;
    }
    navigator.geolocation.getCurrentPosition(
      function (pos) {
        fillForm(form, pos);
        form.submit();
      },
      function () {
        alert("Could not read GPS. Allow location, or paste a Google Maps link.");
      },
      { enableHighAccuracy: true, timeout: 20000, maximumAge: 0 }
    );
  };

  function bindDetailsDismiss() {
    var selectors = ["details.wa-menu", "details.area-setter"];
    function closeOpen(except) {
      selectors.forEach(function (sel) {
        document.querySelectorAll(sel + "[open]").forEach(function (details) {
          if (except && details === except) return;
          details.removeAttribute("open");
        });
      });
    }
    function isInsideMenu(details, target) {
      if (!target) return false;
      var list = details.querySelector(".wa-menu-list, .area-setter-form");
      var toggle = details.querySelector("summary");
      if (toggle && (target === toggle || toggle.contains(target))) return true;
      if (list && (target === list || list.contains(target))) return true;
      return false;
    }
    document.addEventListener("pointerdown", function (event) {
      selectors.forEach(function (sel) {
        document.querySelectorAll(sel + "[open]").forEach(function (details) {
          if (!isInsideMenu(details, event.target)) {
            details.removeAttribute("open");
          }
        });
      });
    }, true);
    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape") closeOpen(null);
    });
  }

  function isPortalJobForm(form) {
    if (!form || form.tagName !== "FORM") return false;
    if ((form.method || "get").toLowerCase() === "get") return false;
    if (form.querySelector("input[type=file]")) return false;
    var path = (form.getAttribute("action") || "").split("?")[0];
    return (
      /\/connections\/\d+\/(action|collect-later)$/.test(path) ||
      /\/customers\/\d+\/check-all$/.test(path) ||
      /\/jobs\/\d+\/(confirm|cancel|retry|otp)$/.test(path) ||
      /\/providers\/[^/]+\/[^/]+$/.test(path) ||
      /\/ott\/sync$/.test(path)
    );
  }

  function portalFallbackUrl(form) {
    var path = (form.getAttribute("action") || "").split("?")[0];
    var job = path.match(/\/jobs\/(\d+)\/(confirm|cancel|retry|otp)$/);
    if (job) return "/jobs/" + job[1];
    var next = form.querySelector("[name=next]");
    var dest = ((next && next.value) || "").trim();
    if (dest.charAt(0) === "/" && dest.charAt(1) !== "/") return dest;
    return "";
  }

  function submitPortalJob(form) {
    if (form.getAttribute("data-job-sent") === "1") return;
    form.setAttribute("data-job-sent", "1");
    var btn = form.querySelector("[type=submit], button:not([type]), button[type=submit]");
    var previous = btn ? btn.textContent : "";
    if (btn) {
      btn.disabled = true;
      btn.textContent = "Queuing…";
    }
    var controller = new AbortController();
    var timer = setTimeout(function () { controller.abort(); }, 12000);
    function go(url) {
      if (!url) return false;
      window.location.replace(url);
      return true;
    }
    function recover() {
      // Never POST again — the first fetch often already queued the job.
      clearTimeout(timer);
      if (!go(portalFallbackUrl(form))) window.location.reload();
    }
    var postUrl = form.getAttribute("action") || window.location.href;
    fetch(postUrl, {
      method: (form.getAttribute("method") || "POST").toUpperCase(),
      body: new FormData(form),
      credentials: "same-origin",
      redirect: "manual",
      headers: { "X-Requested-With": "fetch", "Accept": "application/json" },
      signal: controller.signal
    }).then(function (res) {
      clearTimeout(timer);
      if (res.status === 403) {
        form.removeAttribute("data-job-sent");
        if (btn) {
          btn.disabled = false;
          btn.textContent = previous;
        }
        showDutyPrompt();
        return;
      }
      // 303 with redirect:manual is opaque — Location is hidden. Use the form dest.
      if (res.type === "opaqueredirect" || res.status === 0) {
        if (!go(portalFallbackUrl(form))) window.location.reload();
        return;
      }
      var loc = res.headers.get("Location");
      if (res.status >= 300 && res.status < 400 && loc) {
        go(loc);
        return;
      }
      var ctype = (res.headers.get("Content-Type") || "").toLowerCase();
      if (ctype.indexOf("json") !== -1) {
        return res.json().then(function (data) {
          if (data && data.redirect && go(data.redirect)) return;
          if (!go(portalFallbackUrl(form))) throw new Error("no-redirect");
        });
      }
      if (res.status === 502 || res.status === 503 || res.status === 504 || !res.ok) {
        throw new Error("bad-gateway");
      }
      if (!go(portalFallbackUrl(form))) go(res.url || window.location.href);
    }).catch(recover);
  }

  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!isPortalJobForm(form)) return;
    if (event.defaultPrevented) return;
    event.preventDefault();
    submitPortalJob(form);
  });

  function stripFlashParams() {
    try {
      var url = new URL(location.href);
      ["flash", "level", "wa", "wa_open"].forEach(function (key) {
        url.searchParams.delete(key);
      });
      var next = url.pathname + url.search + url.hash;
      if (next !== location.pathname + location.search + location.hash) {
        history.replaceState(null, "", next);
      }
    } catch (err) {}
  }

  function autoHideFlash() {
    var el = document.querySelector(".js-auto-flash");
    if (!el || el.getAttribute("data-flash-timer") === "1") return;
    el.setAttribute("data-flash-timer", "1");
    setTimeout(function () {
      el.classList.add("is-gone");
      stripFlashParams();
      setTimeout(function () {
        if (el && el.parentNode) el.parentNode.removeChild(el);
      }, 400);
    }, 5000);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () {
      watchForms();
      pingLoop();
      guardWorkForms();
      bindCopyIds();
      bindCustomerGpsButtons();
      bindDetailsDismiss();
      autoHideFlash();
      bootWhatsAppAutoOpen();
    });
  } else {
    watchForms();
    pingLoop();
    guardWorkForms();
    bindCopyIds();
    bindCustomerGpsButtons();
    bindDetailsDismiss();
    autoHideFlash();
    bootWhatsAppAutoOpen();
  }
})();
