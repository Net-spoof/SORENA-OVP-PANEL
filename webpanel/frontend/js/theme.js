/* SURENA theme: dark (default) / light, persisted per browser. */
(function () {
  var KEY = 'surena-theme';
  function getTheme() {
    try { return localStorage.getItem(KEY) === 'light' ? 'light' : 'dark'; }
    catch (_) { return 'dark'; }
  }
  function apply(theme) {
    document.documentElement.dataset.theme = theme;
    document.documentElement.style.colorScheme = theme;
    var fa = (document.documentElement.lang || '').toLowerCase().startsWith('fa');
    document.querySelectorAll('#irangate-theme-toggle button').forEach(function (b) {
      var active = b.dataset.themeValue === theme;
      b.setAttribute('aria-pressed', active ? 'true' : 'false');
      b.textContent = b.dataset.themeValue === 'light'
        ? '☀️ ' + (fa ? 'روشن' : 'Light')
        : '🌙 ' + (fa ? 'تیره' : 'Dark');
    });
  }
  function setTheme(theme) {
    try { localStorage.setItem(KEY, theme); } catch (_) {}
    apply(theme);
    window.dispatchEvent(new CustomEvent('surena:theme-changed', { detail: { theme: theme } }));
    if (window.Chart) {
      var cs = getComputedStyle(document.documentElement);
      Chart.defaults.color = cs.getPropertyValue('--text-secondary').trim();
      Chart.defaults.borderColor = cs.getPropertyValue('--border-color').trim();
      Object.values(Chart.instances || {}).forEach(function (c) { try { c.update(); } catch (_) {} });
    }
  }
  apply(getTheme());

  function ensureToggle() {
    if (!document.body) return;
    var box = document.getElementById('irangate-theme-toggle');
    if (!box) {
      box = document.createElement('div');
      box.id = 'irangate-theme-toggle';
      box.setAttribute('role', 'group');
      box.setAttribute('aria-label', 'Theme');
      ['light', 'dark'].forEach(function (value) {
        var b = document.createElement('button');
        b.type = 'button';
        b.dataset.themeValue = value;
        b.addEventListener('click', function () { setTheme(value); });
        box.appendChild(b);
      });
    }
    var footer = document.querySelector('.sidebar-footer');
    if (footer) {
      var logout = footer.querySelector('.logout-btn');
      if (box.parentElement !== footer) footer.insertBefore(box, logout || null);
      box.classList.remove('irangate-theme-floating');
    } else if (box.parentElement !== document.body) {
      document.body.appendChild(box);
      box.classList.add('irangate-theme-floating');
    }
    apply(getTheme());
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', ensureToggle);
  } else {
    ensureToggle();
  }
  document.addEventListener('DOMContentLoaded', function(){ new MutationObserver(ensureToggle).observe(document.body,{childList:true}); });
  window.addEventListener('irangate:language-changed', function () { apply(getTheme()); });
})();
