(() => {
  'use strict';
  let busy = false;
  async function refresh() {
    if (busy || document.hidden) return;
    busy = true;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 10000);
    try {
      const response = await fetch('/equipment-debtors/status', {
        credentials: 'same-origin', headers: {'Accept': 'application/json'}, signal: controller.signal
      });
      if (!response.ok || response.redirected) return;
      const state = await response.json();
      document.querySelectorAll('[data-equipment-debt-badge]').forEach(badge => {
        badge.querySelector('[data-equipment-debt-label]').textContent = state.label;
        badge.title = state.title;
        badge.classList.toggle('has-debt', Boolean(state.pulse));
      });
      const list = document.querySelector('[data-debt-fragment-url]');
      // Do not collapse the equipment list while the operator is reading it.
      if (list && !list.querySelector('details[open]')) {
        const fragment = await fetch(list.dataset.debtFragmentUrl, {
          credentials: 'same-origin', signal: controller.signal
        });
        if (fragment.ok && !fragment.redirected) list.innerHTML = await fragment.text();
      }
    } catch (_error) {
      // Keep the last visible result and retry; browser/network errors are not zero debt.
    } finally {
      clearTimeout(timeout);
      busy = false;
    }
  }
  setInterval(refresh, 60000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
})();
