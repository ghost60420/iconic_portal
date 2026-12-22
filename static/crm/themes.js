/* Appearance only: a per-account browser preference, with no permissions or requests. */
(() => {
  'use strict';
  const root = document.documentElement;
  const key = root.dataset.themeKey;
  const themes = new Set(['luxury', 'corporate', 'professional']);
  let selected = 'luxury';
  try { const saved = localStorage.getItem(key); if (themes.has(saved)) selected = saved; } catch (_) {}
  root.dataset.theme = selected;
  document.addEventListener('DOMContentLoaded', () => {
    const select = document.getElementById('step6-theme-select');
    const status = document.getElementById('step6-theme-status');
    if (!select || !key) return;
    select.value = selected;
    select.addEventListener('change', () => {
      if (!themes.has(select.value)) return;
      root.dataset.theme = select.value;
      try {
        localStorage.setItem(key, select.value);
        status.textContent = 'Theme saved for your account on this browser.';
      } catch (_) { status.textContent = 'Theme applied. Browser storage is unavailable; this choice cannot be saved.'; }
    });
    window.addEventListener('storage', event => {
      if (event.key !== key) return;
      root.dataset.theme = themes.has(event.newValue) ? event.newValue : 'luxury';
      select.value = root.dataset.theme;
    });
  });
})();
