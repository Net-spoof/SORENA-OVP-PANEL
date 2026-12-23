// Legacy colour themes disabled: SURENA uses PasarGuard-style light/dark
// via js/theme.js (html[data-theme]). This loader previously added
// .theme-eye-of-sea to <body> and every added node, whose dark variables
// overrode the light theme on all descendants. Keep it a no-op that
// strips any legacy classes.
(function () {
  var legacy = ['theme-eye-of-sea','theme-capitan','theme-dragon','theme-ocean','theme-forest'];
  function strip() {
    legacy.forEach(function (c) {
      document.documentElement.classList.remove(c);
      if (document.body) document.body.classList.remove(c);
    });
    document.querySelectorAll(legacy.map(function(c){return '.'+c;}).join(','))
      .forEach(function (el) { legacy.forEach(function(c){ el.classList.remove(c); }); });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', strip);
  else strip();
  window.applySelectedTheme = function () { strip(); };
  window.loadTheme = function () { strip(); };
})();
