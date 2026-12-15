/* Canonical monetary display. Use the currency supplied by the authoritative
 * broker snapshot. Unknown currency is rendered without a currency symbol;
 * never infer USD or convert values.
 */
(() => {
  'use strict';
  if (window.__algoBotMoneyDisplay) return;
  window.__algoBotMoneyDisplay = true;
  const DEFAULT_CURRENCY = '';
  const numberFor = value => {
    if (value == null || value === '' || typeof value === 'boolean') return 0;
    const number = Number(value);
    return Number.isFinite(number) ? number : 0;
  };
  const symbolFor = currency => {
    const code = String(currency || '').trim().toUpperCase();
    if (!/^[A-Z]{3}$/.test(code)) return '';
    try {
      const parts = new Intl.NumberFormat(undefined, {style: 'currency', currency: code}).formatToParts(0);
      return parts.find(part => part.type === 'currency')?.value || code;
    } catch (_) {
      return code + ' ';
    }
  };
  const format = (value, currency = DEFAULT_CURRENCY) => {
    const amount = numberFor(value);
    const code = String(currency || '').trim().toUpperCase();
    if (/^[A-Z]{3}$/.test(code)) {
      try {
        return new Intl.NumberFormat(undefined, {style: 'currency', currency: code, minimumFractionDigits: 2, maximumFractionDigits: 2}).format(amount);
      } catch (_) {
        return code + ' ' + amount.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});
      }
    }
    return amount.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});
  };
  // Normalize bare numeric text in monetary UI containers after both initial
  // render and asynchronous DOM updates. This is presentation-only; provider
  // payloads and stored account currency metadata are never changed.
  const bareMoney = /^\s*-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?\s*$/;
  const decorate = node => {
    if (!node || node.nodeType !== 3) return;
    const parent = node.parentElement;
    if (!parent || !parent.closest?.('.money-value')) return;
    const raw = node.nodeValue || '';
    if (bareMoney.test(raw)) node.nodeValue = format(raw);
  };
  const normalize = root => {
    if (!root) return;
    const targets = root.matches?.('.money-value') ? [root] : Array.from(root.querySelectorAll?.('.money-value') || []);
    targets.forEach(element => {
      element.childNodes.forEach(node => {
        if (node.nodeType === 1) normalize(node);
        else if (node.nodeType === Node.TEXT_NODE) decorate(node);
      });
    });
    if (root.nodeType === 3) decorate(root);
  };
  const startNormalization = () => {
    normalize(document);
    if (typeof MutationObserver !== 'undefined' && document.documentElement) {
      const observer = new MutationObserver(records => records.forEach(record => {
        if (record.type === 'characterData') decorate(record.target);
        record.addedNodes?.forEach(node => normalize(node));
      }));
      observer.observe(document.documentElement, {subtree: true, childList: true, characterData: true});
    }
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', startNormalization, {once: true});
  else startNormalization();

  window.AlgoBotMoney = Object.freeze({
    currency: DEFAULT_CURRENCY,
    symbol: '',
    symbolFor,
    format,
    formatUSD: value => format(value, 'USD'),
    numberFor,
    isValid: value => value != null && value !== '' && typeof value !== 'boolean' && Number.isFinite(Number(value))
  });
})();
