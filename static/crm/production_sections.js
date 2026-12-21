(() => {
  'use strict';
  const requests = new Map();
  async function load(details) {
    const body = details.querySelector('[data-production-section-body]');
    const url = details.dataset.sectionUrl;
    if (details.dataset.loaded || body.getAttribute('aria-busy') === 'true') return;
    body.setAttribute('aria-busy', 'true');
    body.innerHTML = '<p class="production-empty-inline" role="status">Loading details…</p>';
    if (!requests.has(url)) requests.set(url, fetch(url, {credentials: 'same-origin', headers: {'X-Requested-With': 'XMLHttpRequest'}})
      .then(response => {if (!response.ok || response.redirected) throw new Error('Unavailable'); return response.text();})
      .catch(error => {requests.delete(url); throw error;}));
    try {
      body.innerHTML = await requests.get(url);
      details.dataset.loaded = 'true';
      document.dispatchEvent(new CustomEvent('production-section-loaded', {detail: {root: body}}));
    } catch (_) {
      body.innerHTML = '<p class="production-empty-inline" role="alert">This section could not load. Your other production controls are still available.</p><button type="button" class="production-btn production-btn--ghost" data-production-retry>Try again</button>';
    } finally { body.setAttribute('aria-busy', 'false'); }
  }
  document.querySelectorAll('[data-production-section]').forEach(details => {
    details.addEventListener('toggle', () => {if (details.open) load(details);});
    details.addEventListener('click', event => {if (event.target.closest('[data-production-retry]')) load(details);});
  });
  function openAnchor(hash) {
    if (!hash || !hash.startsWith('#')) return;
    const target = document.getElementById(hash.slice(1));
    if (target && target.matches('[data-production-section]')) target.open = true;
  }
  document.addEventListener('click', event => {const link=event.target.closest('a[href^="#"]');if(link)openAnchor(link.getAttribute('href'));});
  openAnchor(location.hash);
})();
