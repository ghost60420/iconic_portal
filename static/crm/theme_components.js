/* Shared presentation only: no requests, storage, form submissions or permissions.
 * Existing templates are reused; this adapter handles late-loaded legacy widgets. */
(() => {
  'use strict';
  const root = document.documentElement;
  const statusSelector = '.badge,.ops-state,.status-badge,.status-pill,.production-status-badge,.production-stage-pill,.production-priority-badge,.lead-source-badge,[data-list-status],[data-outbound]';
  const tones = {
    green: ['new','completed','complete','converted','paid','received','approved','verified','accountant verified','ceo approved','active','ready'],
    blue: ['in progress','working','draft','draft saved','submitted','in production','processing','inbound'],
    orange: ['follow up','follow-up','nurturing','outreach follow up'],
    purple: ['qualified','outbound'],
    amber: ['pending','pending review','pending approval','on hold','awaiting approval','partially paid'],
    red: ['overdue','cancelled','canceled','rejected','lost','unqualified','requires attention','error'],
    grey: ['archived','unassigned','not started','inactive','missing','not applicable']
  };
  const toneByLabel = new Map(Object.entries(tones).flatMap(([tone, labels]) => labels.map(label => [label, tone])));
  const normalize = value => value.trim().toLowerCase().replace(/[_\s]+/g, ' ');
  function present(scope) {
    if (!(scope instanceof Element || scope instanceof Document)) return;
    const select = selector => [...(scope instanceof Element && scope.matches(selector) ? [scope] : []), ...scope.querySelectorAll(selector)];
    for (const badge of select(statusSelector)) {
      const tone = toneByLabel.get(normalize(badge.textContent));
      if (tone) badge.dataset.uiTone = tone;
      else delete badge.dataset.uiTone;
    }
    for (const action of select('button,a.btn,a.fc-btn,a.production-btn,a.lead-btn')) {
      if (/^(delete|delete record|delete selected|permanently delete|remove payment)$/i.test(action.textContent.trim())) action.dataset.uiAction = 'danger';
    }
    for (const table of select('.crm-wrapper table')) {
      if (table.closest('.crm-table-scroll,.table-wrap,.table-responsive,.fc-table-wrap,.step4-table-wrap')) continue;
      // Keep the original table and handlers. Only provide a bounded scroll parent.
      const wrapper = document.createElement('div');
      wrapper.className = 'crm-table-scroll';
      wrapper.setAttribute('role', 'region');
      wrapper.setAttribute('aria-label', table.caption?.textContent.trim() || 'Scrollable data table');
      table.before(wrapper);
      wrapper.append(table);
    }
    for (const wrapper of select('.crm-table-scroll,.table-wrap,.table-responsive,.fc-table-wrap,.step4-table-wrap')) {
      if (!wrapper.dataset.uiScrollObserved) {
        wrapper.dataset.uiScrollObserved = 'true';
        scrollObserver?.observe(wrapper);
      }
    }
  }
  const scrollObserver = typeof ResizeObserver === 'function' ? new ResizeObserver(entries => {
    for (const {target} of entries) {
      if (target.scrollWidth > target.clientWidth + 1) {
        if (!target.hasAttribute('tabindex')) { target.tabIndex = 0; target.dataset.uiScrollTab = 'true'; }
      } else if (target.dataset.uiScrollTab) {
        target.removeAttribute('tabindex'); delete target.dataset.uiScrollTab;
      }
    }
  }) : null;
  function chartColors(chart) {
    const style = getComputedStyle(root), text = style.getPropertyValue('--theme-text').trim(), muted = style.getPropertyValue('--theme-muted').trim(), border = style.getPropertyValue('--theme-border').trim();
    const options = chart.options;
    options.color = text;
    options.font = {...options.font, size:Math.max(13, options.font?.size || 13)};
    if (options.plugins?.legend?.labels) { options.plugins.legend.labels.color = text; options.plugins.legend.labels.font = {...options.plugins.legend.labels.font, size:13}; }
    if (options.plugins?.title) options.plugins.title.color = text;
    for (const scale of Object.values(options.scales || {})) {
      if (scale.ticks) { scale.ticks.color = muted; scale.ticks.font = {...scale.ticks.font, size:13}; }
      if (scale.title) scale.title.color = text;
      if (scale.grid) scale.grid.color = border;
      if (scale.border) scale.border.color = border;
    }
  }
  function refreshCharts() {
    const Chart = window.Chart;
    if (!Chart?.register || !Chart.instances) return;
    if (!Chart.__iconicSharedTheme) { Chart.register({id:'iconicSharedTheme', beforeUpdate:chartColors}); Chart.__iconicSharedTheme = true; }
    for (const chart of Object.values(Chart.instances)) { chartColors(chart); chart.update('none'); }
  }
  // Reposition existing dropdowns; their original open/close and permission logic stays in place.
  let menuFrame = 0;
  function positionMenus() {
    cancelAnimationFrame(menuFrame);
    menuFrame = requestAnimationFrame(() => {
      const width = root.clientWidth;
      for (const menu of document.querySelectorAll('.crm-dropdown-menu,.crm-submenu-panel')) {
        menu.style.setProperty('--ui-menu-shift', '0px');
        const style = getComputedStyle(menu);
        if (style.display === 'none' || style.visibility !== 'visible') continue;
        if (menu.matches('.crm-dropdown-menu')) {
          const anchor = menu.parentElement.querySelector('.crm-nav-item');
          const top = Math.max(8, (anchor?.getBoundingClientRect().bottom || 80) + 8);
          menu.style.setProperty('--ui-menu-top', `${top}px`);
        }
        if (style.position === 'static' || width <= 1024) continue;
        const bounds = menu.getBoundingClientRect();
        const shift = Math.max(8 - bounds.left, Math.min(0, width - 8 - bounds.right));
        menu.style.setProperty('--ui-menu-shift', `${shift}px`);
      }
    });
  }
  function start() {
    present(document);
    for (const name of ['pointerover', 'click', 'focusin']) document.addEventListener(name, event => {
      if (event.target instanceof Element && event.target.closest('.crm-dropdown')) positionMenus();
    }, true);
    window.addEventListener('resize', positionMenus);
    positionMenus();
    const pending = new Set(); let scheduled = false;
    new MutationObserver(records => {
      for (const record of records) {
        if (record.type === 'characterData') { const badge = record.target.parentElement?.closest(statusSelector); if (badge) pending.add(badge); }
        for (const node of record.addedNodes) if (node instanceof Element) pending.add(node);
      }
      if (!pending.size || scheduled) return;
      scheduled = true;
      requestAnimationFrame(() => { scheduled = false; const scopes = [...pending]; pending.clear(); scopes.forEach(present); });
    }).observe(document.body, {childList:true, subtree:true, characterData:true});
    new MutationObserver(refreshCharts).observe(root, {attributes:true, attributeFilter:['data-theme']});
    window.addEventListener('load', refreshCharts, {once:true});
    refreshCharts();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, {once:true}); else start();
})();
