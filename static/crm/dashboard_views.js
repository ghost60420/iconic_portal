(() => {
  'use strict';
  const menu = document.querySelector('.step4-nav-toggle');
  if (menu) menu.addEventListener('click', () => {
    const open = menu.getAttribute('aria-expanded') !== 'true';
    menu.setAttribute('aria-expanded', String(open));
    document.getElementById('step4-module-nav').classList.toggle('step4-nav-open', open);
  });
  const root = document.getElementById('step4-workspace');
  if (!root) return;
  // Per-page promises coalesce repeated opens; successful HTML is reused.
  const requests = new Map();
  async function loadWidget(details, suffix = '') {
    const body = details.querySelector('.step4-widget-body');
    const url = details.dataset.widgetUrl + suffix;
    body.setAttribute('aria-busy', 'true');
    body.innerHTML = '<p class="step4-loading" role="status">Loading current details…</p>';
    details.dataset.currentUrl = url;
    if (!requests.has(url)) {
      requests.set(url, fetch(url, {credentials: 'same-origin', headers: {'X-Requested-With': 'XMLHttpRequest'}})
        .then(response => {
          if (!response.ok || response.redirected) throw new Error('Unavailable');
          return response.text();
        }).catch(error => { requests.delete(url); throw error; }));
    }
    try {
      const html = await requests.get(url);
      if (details.dataset.currentUrl !== url) return;
      body.innerHTML = html;
      details.dataset.loaded = 'true';
    } catch (_) {
      if (details.dataset.currentUrl !== url) return;
      body.innerHTML = '<p role="alert">This widget could not load. Your other CRM work is still available.</p><button type="button" data-widget-retry>Try again</button>';
    } finally {
      if (details.dataset.currentUrl === url) body.setAttribute('aria-busy', 'false');
    }
  }
  root.querySelectorAll('.step4-lazy').forEach(details => {
    details.addEventListener('toggle', () => {
      if (details.open && !details.dataset.loaded && !details.dataset.currentUrl) loadWidget(details);
    });
    details.addEventListener('click', event => {
      const tab = event.target.closest('[data-personal-tab]');
      if (tab) loadWidget(details, '&records=' + encodeURIComponent(tab.dataset.personalTab));
      if (event.target.closest('[data-widget-retry]')) loadWidget(details);
    });
  });
})();
