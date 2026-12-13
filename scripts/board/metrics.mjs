const billable = new Set(['GENERATION', 'EMBEDDING']);
export function usage(observations) {
  const leaves = observations.filter((o) => billable.has(o.type));
  const sum = (k) =>
    leaves.length && leaves.every((o) => Number.isFinite(o[k])) ? leaves.reduce((n, o) => n + o[k], 0) : null;
  return {
    cost: sum('cost'),
    input: sum('input'),
    output: sum('output'),
    priced: leaves.filter((o) => o.cost !== null).length,
    total: leaves.length,
  };
}

export function busy(intervals, from, to) {
  let last = from,
    ms = 0;
  for (const [start, end] of intervals
    .filter(([s, e]) => Number.isFinite(s) && Number.isFinite(e))
    .sort((a, b) => a[0] - b[0])) {
    ms += Math.max(0, Math.min(to, end) - Math.max(last, start));
    last = Math.max(last, end);
  }
  return ms;
}

export function performanceFor(cards, from, to) {
  let completed = 0,
    first = 0,
    known = 0,
    retries = 0;
  const cycles = [];
  for (const c of cards) {
    const seen = new Set();
    for (const e of c.entries) {
      const key = e.stage + ':' + e.agent,
        t = Date.parse(e.ts);
      if (t >= from && t <= to) {
        if (!seen.has(key)) {
          known++;
          if (e.status === 'PASS') first++;
        }
        if (e.stage === 'retry') retries++;
      }
      seen.add(key);
    }
    const end = Date.parse(c.entries.at(-1)?.ts),
      start = Date.parse(c.entries[0]?.ts);
    if (c.archived && end >= from && end <= to) {
      completed++;
      if (end > start) cycles.push(end - start);
    }
  }
  cycles.sort((a, b) => a - b);
  const mid = Math.floor(cycles.length / 2);
  return {
    completed,
    first,
    known,
    retries,
    median: cycles.length ? (cycles[mid] + cycles[Math.floor((cycles.length - 1) / 2)]) / 2 : null,
  };
}
