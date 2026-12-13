(() => {
  const page = document.querySelector('[data-page="ai-training"]');
  if (!page) return;
  const form = page.querySelector('[data-ai-training-form]');
  const slider = form?.querySelector('[data-accuracy-slider]');
  const accuracy = form?.querySelector('[data-accuracy-value]');
  const button = form?.querySelector('.ai-training-start');
  const label = form?.querySelector('[data-submit-label]');
  slider?.addEventListener('input', () => { if (accuracy) accuracy.textContent = `${slider.value}%`; });
  form?.addEventListener('submit', () => {
    if (!form.reportValidity() || !button) return;
    button.disabled = true;
    if (label) label.textContent = 'Submitting manual run…';
    button.setAttribute('aria-busy', 'true');
  });

  const statusUrl = page.dataset.statusUrl;
  const ring = page.querySelector('.ai-orbit-value');
  const percent = page.querySelector('[data-progress-percent]');
  const statusText = page.querySelector('[data-progress-status]');
  const detail = page.querySelector('[data-progress-detail]');
  const badge = page.querySelector('[data-progress-badge]');
  const trained = page.querySelector('[data-progress-trained]');
  const validation = page.querySelector('[data-progress-validation]');
  const registry = page.querySelector('[data-progress-registry]');
  let timer = null;
  const poll = async () => {
    if (!statusUrl) return;
    try {
      const response = await fetch(statusUrl, { credentials: 'same-origin', headers: { Accept: 'application/json' } });
      if (!response.ok) return;
      const state = await response.json();
      const value = Math.max(0, Math.min(100, Number(state.progress_percent) || 0));
      if (percent) percent.textContent = `${value}%`;
      if (ring) ring.style.strokeDashoffset = String(414 * (1 - value / 100));
      if (statusText) statusText.textContent = state.status === 'idle' ? 'Ready' : state.status.replaceAll('_', ' ').replace(/^./, c => c.toUpperCase());
      if (detail) detail.textContent = state.symbols_total ? `${state.completed_symbols} / ${state.symbols_total} instruments · ${state.trained} trained · ${state.skipped} skipped` : 'No training run recorded';
      if (badge) { badge.textContent = state.status === 'idle' ? 'Awaiting run' : state.status; badge.classList.toggle('is-success', state.status === 'completed'); badge.classList.toggle('is-danger', state.status === 'failed'); }
      if (trained && state.completed_symbols) trained.textContent = `${state.completed_symbols} instrument results recorded`;
      if (validation && state.status === 'completed') validation.textContent = 'Walk-forward validation finished';
      if (registry && state.status === 'completed') registry.textContent = 'Model registry updated';
      if (state.status === 'running' || state.status === 'pending') timer = window.setTimeout(poll, 2500);
    } catch (_) { timer = window.setTimeout(poll, 5000); }
  };
  poll();
  window.addEventListener('pagehide', () => { if (timer) window.clearTimeout(timer); }, { once: true });
})();
