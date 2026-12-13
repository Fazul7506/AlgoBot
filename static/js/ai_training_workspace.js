(() => {
  const form = document.querySelector('[data-ai-training-form]');
  if (!form) return;
  const slider = form.querySelector('[data-accuracy-slider]');
  const accuracy = form.querySelector('[data-accuracy-value]');
  const button = form.querySelector('.ai-training-start');
  const label = form.querySelector('[data-submit-label]');
  slider?.addEventListener('input', () => {
    if (accuracy) accuracy.textContent = `${slider.value}%`;
  });
  form.addEventListener('submit', () => {
    if (!form.reportValidity() || !button) return;
    button.disabled = true;
    if (label) label.textContent = 'Training in progress…';
    button.setAttribute('aria-busy', 'true');
  });
})();
