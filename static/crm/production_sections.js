(() => {
  'use strict';
  const requests = new Map();
  async function load(details, targetUrl) {
    const body = details.querySelector('[data-production-section-body], [data-section-body]');
    const url = targetUrl || details.dataset.sectionUrl;
    if ((!targetUrl && details.dataset.loaded) || body.getAttribute('aria-busy') === 'true') return;
    body.setAttribute('aria-busy', 'true');
    body.innerHTML = '<p class="production-empty-inline" role="status">Loading details…</p>';
    if (!requests.has(url)) requests.set(url, fetch(url, {credentials: 'same-origin', headers: {'X-Requested-With': 'XMLHttpRequest'}})
      .then(response => {if (!response.ok || response.redirected) throw new Error('Unavailable'); return response.text();})
      .catch(error => {requests.delete(url); throw error;}));
    try {
      body.innerHTML = await requests.get(url);
      details.dataset.loaded = 'true';
      delete details.dataset.failedUrl;
      document.dispatchEvent(new CustomEvent(details.hasAttribute('data-finance-section') ? 'finance-section-loaded' : 'production-section-loaded', {detail: {root: body}}));
    } catch (_) {
      details.dataset.failedUrl = url;
      body.innerHTML = '<p class="production-empty-inline" role="alert">This section could not load. Other controls on this page are still available.</p><button type="button" class="production-btn production-btn--ghost" data-production-retry>Try again</button>';
    } finally { body.setAttribute('aria-busy', 'false'); }
  }
  document.querySelectorAll('[data-production-section], [data-finance-section]').forEach(details => {
    details.addEventListener('toggle', () => {if (details.open) load(details);});
    details.addEventListener('click', event => {
      if (event.target.closest('[data-production-retry]')) load(details, details.dataset.failedUrl);
      const link = event.target.closest('[data-finance-load], [data-production-load]');
      if (link && (details.hasAttribute('data-finance-section') || link.hasAttribute('data-production-load'))) {event.preventDefault(); load(details, link.href);}
    });
    details.addEventListener('submit', event => {
      if (!event.target.matches('[data-finance-filter]')) return;
      event.preventDefault();
      load(details, location.pathname + '?' + new URLSearchParams(new FormData(event.target)));
    });
  });
  document.addEventListener('production-reference-saved', async event => {
    const details=event.detail.root.closest('[data-production-section]');
    if(!details)return;
    for(const url of requests.keys()){const parsed=new URL(url,location.href);if(parsed.pathname===location.pathname && parsed.searchParams.get('production_panel')==='files')requests.delete(url);}
    delete details.dataset.loaded;
    await load(details);
    const status=details.querySelector('[data-reference-status]');if(status)status.textContent=event.detail.message;
  });
  function openAnchor(hash) {
    if (!hash || !hash.startsWith('#')) return;
    const target = document.getElementById(hash.slice(1));
    if (target && target.matches('[data-production-section], .step6-bd details')) target.open = true;
  }
  document.addEventListener('click', event => {const link=event.target.closest('a[href^="#"]');if(link)openAnchor(link.getAttribute('href'));});
  openAnchor(location.hash);
})();
