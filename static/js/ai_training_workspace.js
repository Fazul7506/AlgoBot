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
  // The mission-control matrix is a read-only projection of persisted broker
  // observations. It never derives prices, confidence, spreads or regimes.
  const missionPanel = page.querySelector('[data-mission-control]');
  const missionUrl = page.dataset.missionControlUrl;
  const controlUrl = page.dataset.controlUrl;
  if (missionPanel && missionUrl) {
    const cell = (row, value, className) => {
      const td = document.createElement('td');
      td.textContent = value === null || value === undefined || value === '' ? '—' : String(value);
      if (className) td.className = className;
      row.appendChild(td);
    };
    const marketsNode = missionPanel.querySelector('[data-mc-markets]');
    const modelsNode = missionPanel.querySelector('[data-mc-models]');
    const tapeNode = missionPanel.querySelector('[data-mc-decision-tape]');
    const setMetric = (selector, value) => {
      const node = missionPanel.querySelector(selector);
      if (node) node.textContent = value === null || value === undefined ? '—' : String(value);
    };
    const controlInputs = [...missionPanel.querySelectorAll('[data-control]')];
    const controlsStatus = missionPanel.querySelector('[data-mc-controls-status]');
    const reasonInput = missionPanel.querySelector('[data-control-reason]');
    const renderControls = controls => {
      controlInputs.forEach(input => {
        if (Object.prototype.hasOwnProperty.call(controls || {}, input.dataset.control)) {
          input.checked = Boolean(controls[input.dataset.control]);
        }
      });
      if (controlsStatus) {
        const active = [];
        if (controls?.shadow_mode) active.push('Shadow mode');
        if (controls?.pause_new_entries) active.push('Entries paused');
        if (controls?.emergency_kill_switch) active.push('Emergency stop active');
        controlsStatus.textContent = active.length ? active.join(' · ') : 'Normal operator state';
      }
    };
    const csrfToken = () => {
      const match = document.cookie.match(/(?:^|; )csrftoken=([^;]+)/);
      return match ? decodeURIComponent(match[1]) : '';
    };
    controlInputs.forEach(input => input.addEventListener('change', async () => {
      if (!controlUrl) return;
      const key = input.dataset.control;
      const desired = input.checked;
      if (key === 'emergency_kill_switch' && desired && !window.confirm('Enable the emergency kill switch? All new orders will be blocked. Existing broker contracts will remain open.')) {
        input.checked = false;
        return;
      }
      controlInputs.forEach(item => { item.disabled = true; });
      if (controlsStatus) controlsStatus.textContent = 'Saving server-side control…';
      try {
        const response = await fetch(controlUrl, {
          method: 'POST', credentials: 'same-origin',
          headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrfToken(), Accept: 'application/json'},
          body: JSON.stringify({controls: {[key]: desired}, reason: reasonInput?.value || ''})
        });
        const result = await response.json();
        if (!response.ok || result.status !== 'saved') throw new Error(result.detail || 'Control update failed');
        renderControls(result.controls);
        if (controlsStatus) controlsStatus.textContent = 'Saved and enforced by the server';
      } catch (error) {
        input.checked = !desired;
        if (controlsStatus) controlsStatus.textContent = error.message || 'Control update failed; previous state retained';
      } finally {
        controlInputs.forEach(item => { item.disabled = false; });
      }
    }));
    let missionTimer = null;
    const refreshMission = async () => {
      try {
        const response = await fetch(missionUrl, { credentials: 'same-origin', headers: { Accept: 'application/json' } });
        if (!response.ok) throw new Error(`Mission control returned ${response.status}`);
        const snapshot = await response.json();
        setMetric('[data-mc-total]', snapshot.market_count);
        setMetric('[data-mc-live]', snapshot.live_count);
        setMetric('[data-mc-stale]', snapshot.stale_count);
        setMetric('[data-mc-missing]', snapshot.no_tick_count);
        renderControls(snapshot.execution_controls || {});
        if (marketsNode) {
          const fragment = document.createDocumentFragment();
          (snapshot.markets || []).forEach((market) => {
            const tr = document.createElement('tr');
            cell(tr, market.symbol);
            const stateClass = market.feed_state === 'LIVE' ? 'ai-mission-feed is-live' : market.feed_state === 'STALE' ? 'ai-mission-feed is-stale' : 'ai-mission-feed is-missing';
            cell(tr, market.feed_state, stateClass);
            cell(tr, market.last_price);
            cell(tr, market.tick_velocity_per_minute);
            cell(tr, market.spread === null ? 'Unavailable' : market.spread);
            cell(tr, market.prediction);
            cell(tr, market.prediction_confidence === null ? null : `${market.prediction_confidence}%`);
            const headSummary = Object.entries(market.prediction_heads || {}).map(([name, head]) => `${name.replaceAll('_', ' ')} ${Number(head.probability * 100).toFixed(1)}%`).join(' · ');
            cell(tr, headSummary || 'No independently trained heads');
            cell(tr, market.regime);
            cell(tr, market.anomaly ? `${market.anomaly} (${market.anomaly_score})` : 'None recorded');
            fragment.appendChild(tr);
          });
          marketsNode.replaceChildren(fragment);
          if (!snapshot.markets?.length) {
            const tr = document.createElement('tr');
            cell(tr, 'No active tradable instruments in the canonical broker catalogue.');
            marketsNode.replaceChildren(tr);
          }
        }
        if (tapeNode) {
          const fragment = document.createDocumentFragment();
          (snapshot.decision_tape || []).forEach((event) => {
            const tr = document.createElement('tr');
            cell(tr, event.created_at ? new Date(event.created_at).toLocaleTimeString() : '—');
            cell(tr, event.event_type);
            cell(tr, event.decision || '—');
            cell(tr, event.status);
            cell(tr, event.reason || '—');
            cell(tr, event.broker_order_id || event.execution_order_id || event.correlation_id);
            cell(tr, event.broker_latency_ms === null ? '—' : `${event.broker_latency_ms} ms`);
            fragment.appendChild(tr);
          });
          tapeNode.replaceChildren(fragment);
          if (!snapshot.decision_tape?.length) {
            const tr = document.createElement('tr');
            cell(tr, 'No signal or execution events have been recorded for this user yet.');
            tapeNode.replaceChildren(tr);
          }
        }
        if (modelsNode) {
          const fragment = document.createDocumentFragment();
          (snapshot.models || []).forEach((model) => {
            const chip = document.createElement('span');
            chip.className = 'ai-mission-model-chip';
            const name = document.createElement('strong');
            name.textContent = `${model.algorithm} · ${model.status}`;
            const detail = document.createElement('small');
            detail.textContent = `${model.target_head} · ${model.accuracy}% registry accuracy · drift ${model.drift_status} · ${model.execution_eligible ? 'execution candidate' : 'advisory only'}`;
            chip.append(name, detail);
            fragment.appendChild(chip);
          });
          modelsNode.replaceChildren(fragment);
          if (!snapshot.models?.length) modelsNode.textContent = 'No active or champion models are currently registered.';
        }
        const refreshLabel = missionPanel.querySelector('[data-mission-refresh]');
        if (refreshLabel) refreshLabel.textContent = `Updated ${new Date(snapshot.generated_at).toLocaleTimeString()}`;
      } catch (_) {
        const refreshLabel = missionPanel.querySelector('[data-mission-refresh]');
        if (refreshLabel) refreshLabel.textContent = 'Telemetry unavailable';
      }
      missionTimer = window.setTimeout(refreshMission, 5000);
    };
    refreshMission();
    window.addEventListener('pagehide', () => { if (missionTimer) window.clearTimeout(missionTimer); }, { once: true });
  }
})();
