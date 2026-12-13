export function rows(text, track) {
  return text.split('\n').flatMap((line) => {
    const [, n, id, title, capabilities, depends, demo, status] = line.split('|').map((s) => s.trim());
    if (!/^\d+[a-z]?$/.test(n) || !/^[a-z][a-z0-9-]+$/.test(id) || !status) return [];
    return [{ n, id, title, capabilities, depends, demo, status, track }];
  });
}

// Resolve a scoped list before interpreting the next comma. Never infer the
// scope of a trailing bare number following a foreign reference.
export function dependencies(tracks) {
  const index = new Map(tracks.map((t) => [t.name, t.changes]));
  const aliases = new Map([
    ['skeleton', 'order-walking-skeleton'],
    ['foundations', 'platform-foundations'],
  ]);
  const all = tracks.flatMap((t) => t.changes);
  const ids = new Map(all.map((c) => [c.id, c]));
  for (const c of all) {
    const refs = new Set();
    const issue = (reason) => {
      c.issue ||= `${reason}: ${c.depends}`;
    };
    if (ids.get(c.id) !== c) ids.get(c.id).issue = c.issue = 'Duplicate roadmap change';
    let foreign = false;
    function add(scope, item) {
      const list = index.get(aliases.get(scope) || scope) || [];
      const range = /^(\d+)-(\d+)$/.exec(item);
      if (range) {
        const start = Number(range[1]),
          end = Number(range[2]);
        if (end < start || end - start >= list.length) return issue('Invalid range');
        for (let i = start; i <= end; i++) add(scope, String(i));
        for (const r of list) if (parseInt(r.n) >= start && parseInt(r.n) <= end) refs.add(r.id);
        return;
      }
      const matches = list.filter((r) => r.n === item || r.id === item || r.id === `add-${item}`);
      if (matches.length !== 1) issue('Unresolved reference');
      else refs.add(matches[0].id);
    }
    const text = c.depends
      .replace(/–/g, '-')
      .replace(/\s*\((?:in-progress|`[^`]+`)\)/g, '')
      .replace('incl. 8b', ',8b')
      .replace('sequenced after wire-demo (9)', 'skeleton 9')
      .replace('; re-run after ', ', local ')
      .replace(' and ', ', local ');
    if (text !== '-' && !text.endsWith('(independent)')) {
      for (const raw of text.split(/,(?![^()]*\))/)) {
        const item = raw.trim();
        const scoped = /^([\w-]+)\s+(?:\(([^)]+)\)|(\d+[a-z]?))$/.exec(item);
        if (scoped?.[1] === 'local') {
          foreign = false;
          add(c.track, scoped[3]);
        } else if (scoped) {
          foreign = true;
          for (const n of (scoped[2] || scoped[3]).split(',')) add(scoped[1], n.trim());
        } else if (item === 'foundations' && index.has('platform-foundations')) {
          for (const r of index.get('platform-foundations')) refs.add(r.id);
        } else if (ids.has(item)) refs.add(item);
        else if (item === 'identity-access') add('foundations', item);
        else if (foreign) issue('Ambiguous scope');
        else add(c.track, item);
      }
    }
    c.deps = [...refs];
  }
  const visiting = new Set(),
    seen = new Set();
  function visit(c) {
    if (seen.has(c)) return;
    if (visiting.has(c)) {
      c.issue = 'Dependency cycle';
      return;
    }
    visiting.add(c);
    for (const id of c.deps) {
      const parent = ids.get(id);
      visit(parent);
      if (parent.issue) c.issue ||= `Check prerequisite ${id}`;
    }
    visiting.delete(c);
    seen.add(c);
  }
  all.forEach(visit);
}

export function schedule(cards, duration, delayId, delay, capacity) {
  const map = new Map(cards.map((c) => [c.id, c])),
    results = new Map();
  function compute(c) {
    if (!c || c.archived || c.issue || !c.track) return null;
    if (results.has(c.id)) return results.get(c.id);
    const parents = c.deps
      .map((id) => compute(map.get(id)))
      .filter(Boolean)
      .sort((a, b) => b.end - a.end);
    const start = parents[0]?.end || 0;
    const item = { id: c.id, start, end: start + duration + (c.id === delayId ? delay : 0), previous: parents[0] };
    results.set(c.id, item);
    return item;
  }
  cards.forEach(compute);
  const ordered = [...results.values()].sort((a, b) => a.start - b.start);
  const last = ordered.reduce((a, b) => (a.end > b.end ? a : b), { end: 0 });
  const path = new Set();
  for (let at = last; at?.id; at = at.previous) path.add(at.id);
  const capacityDays = Math.ceil((ordered.length * 5) / capacity);
  return {
    ordered,
    path,
    days: last.end,
    capacityDays,
    bound: Math.max(last.end, capacityDays),
    excluded: cards.filter((c) => !c.archived && c.track && c.issue).length,
  };
}
