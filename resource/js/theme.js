/* 配置编辑器与说明文档共用的亮/暗主题脚本（本地离线，不依赖第三方库）。 */
(function () {
  "use strict";

  var STORAGE_KEY = "config_editor_theme";
  var root = document.documentElement;
  var current = "light";

  function normalize(value) {
    return value === "dark" ? "dark" : "light";
  }

  function readCookie() {
    try {
      var cookies = document.cookie ? document.cookie.split("; ") : [];
      for (var index = 0; index < cookies.length; index += 1) {
        var pair = cookies[index].split("=");
        if (pair[0] === STORAGE_KEY) {
          return normalize(decodeURIComponent(pair.slice(1).join("=")));
        }
      }
    } catch (error) {
      // 忽略无法读取 Cookie 的环境。
    }
    return null;
  }

  function readStored() {
    try {
      var saved = window.localStorage.getItem(STORAGE_KEY);
      if (saved === "dark" || saved === "light") {
        return normalize(saved);
      }
    } catch (error) {
      // 浏览器禁用 localStorage 时继续尝试 Cookie。
    }
    var cookieTheme = readCookie();
    return cookieTheme === null ? "light" : cookieTheme;
  }

  function writeStored(theme) {
    try {
      window.localStorage.setItem(STORAGE_KEY, theme);
    } catch (error) {
      // 浏览器禁用 localStorage 时仍允许当前页面切换主题。
    }
    try {
      // Cookie 不按端口隔离，默认随机端口重启后也能恢复主题偏好。
      document.cookie =
        STORAGE_KEY + "=" + encodeURIComponent(theme) +
        "; Path=/; Max-Age=31536000; SameSite=Lax";
    } catch (error) {
      // Cookie 不可用时仅保留同源 localStorage。
    }
  }

  function updateButtons(theme) {
    var buttons = document.querySelectorAll("[data-ce-theme-toggle]");
    for (var index = 0; index < buttons.length; index += 1) {
      var button = buttons[index];
      var label = theme === "dark" ? "切换到亮色" : "切换到暗色";
      button.textContent = label;
      button.setAttribute("aria-label", label);
      button.setAttribute("aria-pressed", theme === "dark" ? "true" : "false");
      button.disabled = false;
      button.removeAttribute("disabled");
      button.removeAttribute("aria-disabled");
    }
  }

  function hideOfflineBackLinks() {
    if (window.location.protocol !== "file:") {
      return;
    }
    var links = document.querySelectorAll(".ce-doc-back");
    for (var index = 0; index < links.length; index += 1) {
      links[index].hidden = true;
      links[index].style.display = "none";
    }
  }

  function emitThemeEvent(theme) {
    var detail = { dark: theme === "dark" };
    window.dispatchEvent(new CustomEvent("ce-theme-change", { detail: detail }));
    if (typeof window.emitEvent === "function") {
      try {
        window.emitEvent("ce_theme", detail);
      } catch (error) {
        // 独立说明文档或 NiceGUI 尚未挂载时忽略。
      }
    }
  }

  function apply(theme) {
    current = normalize(theme);
    root.setAttribute("data-ce-theme", current);
    if (document.body) {
      document.body.classList.toggle("body--dark", current === "dark");
      document.body.classList.toggle("body--light", current !== "dark");
    }
    updateButtons(current);
    return current;
  }

  function set(theme) {
    current = normalize(theme);
    writeStored(current);
    apply(current);
    emitThemeEvent(current);
    return current;
  }

  function toggle() {
    return set(current === "dark" ? "light" : "dark");
  }

  function bindButtons() {
    updateButtons(current);
    var buttons = document.querySelectorAll("[data-ce-theme-toggle]");
    for (var index = 0; index < buttons.length; index += 1) {
      var button = buttons[index];
      if (button.hasAttribute("data-ce-theme-bound")) {
        continue;
      }
      button.setAttribute("data-ce-theme-bound", "1");
      button.addEventListener("click", function () {
        toggle();
      });
    }
  }

  apply(readStored());

  if (document.readyState === "loading") {
    document.addEventListener(
      "DOMContentLoaded",
      function () {
        apply(current);
        bindButtons();
        hideOfflineBackLinks();
      },
      { once: true }
    );
  } else {
    bindButtons();
    hideOfflineBackLinks();
  }

  window.addEventListener("storage", function (event) {
    if (event.key !== STORAGE_KEY) {
      return;
    }
    var next = normalize(event.newValue);
    apply(next);
    emitThemeEvent(next);
  });

  window.ceTheme = {
    STORAGE_KEY: STORAGE_KEY,
    get: function () {
      return current;
    },
    isDark: function () {
      return current === "dark";
    },
    set: set,
    toggle: toggle,
    apply: apply,
    read: readStored
  };
})();
