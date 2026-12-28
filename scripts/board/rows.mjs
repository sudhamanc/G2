// Pure row markup for the local board views. No DOM or data access so the
// same builders run in the browser and in Node tests.
export const esc = (value) => String(value ?? '').replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
export const title = (id) =>
  String(id || '')
    .replace(/^add-/, '')
    .replaceAll('-', ' ')
    .replace(/^./, (s) => s.toUpperCase());
export const date = (t) => (t ? new Date(t).toLocaleString() : 'Unknown');
export const pill = (text, cls = '') => `<span class="pill ${cls}">${esc(text)}</span>`;
export const link = (href, text, cls = 'btn') => `<a class="${cls}" href="#${esc(href)}">${text}</a>`;
export const line = (to, label, sub = '', right = '') =>
  link(
    to,
    `<span class="grow"><b>${esc(label)}</b><small>${esc(sub)}</small></span>${right}<span class="chev">›</span>`,
    'line',
  );

// Every view that names a change also shows its state (Verifying, Blocked,
// Archived, ...) so a deploy PASS with final tests outstanding is not hidden in
// Threads, Agents or Insights.
export function stateOf(card, run) {
  if (!card) return null;
  const text = run?.state === 'paused' ? 'Paused' : card.state;
  const cls = card.archived
    ? 'green'
    : card.state === 'Blocked'
      ? 'red'
      : card.issue || card.state === 'Verifying'
        ? 'amber'
        : 'blue';
  return { text, cls };
}
export const statePill = (card, run) => {
  const state = stateOf(card, run);
  return state ? pill(state.text, state.cls) : '';
};

export const threadRow = (t, card, run) =>
  line(
    `thread/${t.key}`,
    t.subject || t.id,
    `${t.id} · ${t.author} · ${t.wt} · ${t.count} replies`,
    (t.severity ? pill(t.severity, 'amber') : '') +
      pill(t.open ? 'Open' : t.kind, t.open ? 'amber' : '') +
      statePill(card, run),
  );

export const runRow = (r, card, run) =>
  line(
    'run/' + r.run,
    `${title(r.change)} · ${r.agent}`,
    `${r.stage} · attempt ${r.attempt} · ${date(r.time)}`,
    (r.stale ? pill('Unknown', 'amber') : pill(r.state, 'blue')) + statePill(card, run),
  );

export const changeLink = (id, card, run) =>
  card ? link('change/' + id, esc(title(id)), 'blue') + statePill(card, run) : '';
