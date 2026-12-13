const safe = (s) => typeof s === 'string' && /^[\w.:/-]{1,120}$/.test(s) && !/(?:pk|sk)-lf-/i.test(s);
const number = (n) => (Number.isFinite(n) && n >= 0 ? n : null);
const numeric = (value) => number(typeof value === 'string' && /^\d+(\.\d+)?$/.test(value) ? Number(value) : value);

function observation(o, change, stage) {
  const meta = o.metadata || {};
  const input = numeric(meta['usage.tokens.input']);
  const output = numeric(meta['usage.tokens.output']);
  const cost = numeric(meta['usage.cost']);
  return {
    trace: o.traceId,
    id: o.id,
    change,
    stage,
    parent: safe(o.parentObservationId) ? o.parentObservationId : null,
    name: safe(o.name) || /^[a-z][a-z-]+#\d+$/.test(o.name) ? o.name : o.type,
    type: o.type,
    start: Date.parse(o.startTime),
    end: Date.parse(o.endTime),
    input: number(o.usageDetails?.input),
    output: number(o.usageDetails?.output),
    cost: number(o.costDetails?.total ?? o.totalCost),
    // Session events may be cumulative. Never count them as per-call billing.
    sessionUsage:
      o.type === 'GENERATION' && [input, output, cost].some(Number.isFinite) ? { input, output, cost } : undefined,
  };
}

export async function query(days, change, read) {
  const tags = ['source=factory'];
  if (change) tags.push('change=' + change);
  const params = new URLSearchParams({
    fields: 'core,basic,usage,trace_context',
    limit: '500',
    fromStartTime: new Date(Date.now() - days * 86400000).toISOString(),
    filter: JSON.stringify([{ type: 'arrayOptions', column: 'tags', operator: 'all of', value: tags }]),
  });
  const records = new Map(),
    roots = new Map();
  let cursor;
  let budget = 8;
  while (budget > 0) {
    budget--;
    if (cursor) params.set('cursor', cursor);
    let data;
    try {
      data = await read(params);
    } catch (e) {
      if (records.size) break;
      throw e;
    }
    for (const o of data.data) {
      if (!tags.every((t) => o.tags?.includes(t)) || !safe(o.traceId) || !safe(o.id)) continue;
      const tag = (k) => o.tags.find((t) => t.startsWith(`${k}=`))?.slice(k.length + 1);
      const stage = tag('stage'),
        id = tag('change');
      if (!safe(stage) || !safe(id) || !safe(o.type)) continue;
      records.set(o.traceId + ':' + o.id, observation(o, id, stage));
      if (o.type === 'SPAN' && o.name === `factory-stage:${id}:${stage}`) {
        if (!roots.has(o.traceId)) roots.set(o.traceId, new Map());
        roots.get(o.traceId).set(o.id, { change: id, stage });
      }
    }
    cursor = data.meta?.cursor;
    if (!cursor) break;
  }
  // Tags belong to stage roots, not their child observations. A deterministic
  // trace ID can contain multiple roots: verify ancestry, not just the ID.
  let partial = !!cursor;
  for (const [traceId, parents] of roots) {
    const children = new Map();
    const scoped = new URLSearchParams({
      traceId,
      fields: 'core,basic,usage,metadata,trace_context',
      limit: '500',
      fromStartTime: params.get('fromStartTime'),
    });
    do {
      if (!budget) {
        partial = true;
        break;
      }
      budget--;
      let page;
      try {
        page = await read(scoped);
      } catch {
        partial = true;
        break;
      }
      for (const o of page.data) {
        if (o.traceId !== traceId || parents.has(o.id) || !safe(o.id) || !safe(o.type) || !safe(o.parentObservationId))
          continue;
        if (o.tags?.some((t) => t.startsWith('source=') && t !== 'source=factory')) continue;
        children.set(o.id, observation(o, null, null));
      }
      cursor = page.meta?.cursor;
      if (cursor) scoped.set('cursor', cursor);
    } while (cursor);
    for (const child of children.values()) {
      let parent = child.parent;
      const seen = new Set();
      while (children.has(parent) && !seen.has(parent)) {
        seen.add(parent);
        parent = children.get(parent).parent;
      }
      if (parents.has(parent)) records.set(traceId + ':' + child.id, { ...child, ...parents.get(parent) });
    }
  }
  return { observations: [...records.values()], partial, asOf: Date.now() };
}

export function provider() {
  const cache = new Map();
  async function load(days, change) {
    process.env.AWS_PROFILE = 'aws-toolkit';
    const { resolveCredentials } = await import('../../.opencode/plugins/galaxy-factory-tracing/credentials.ts');
    const keys = await resolveCredentials();
    if (!keys) throw Error('unavailable');
    const authorization = 'Basic ' + Buffer.from(`${keys.publicKey}:${keys.secretKey}`).toString('base64');
    const signal = AbortSignal.timeout(10000);
    return query(days, change, async (params) => {
      const response = await fetch(`https://us.cloud.langfuse.com/api/public/v2/observations?${params}`, {
        headers: { authorization },
        signal,
        redirect: 'error',
      });
      if (!response.ok) throw Error('unavailable');
      return response.json();
    });
  }
  return (days, change) => {
    const k = days + ':' + change;
    if (!cache.has(k) || Date.now() - cache.get(k).ts > 60000)
      cache.set(k, { ts: Date.now(), value: load(days, change) });
    return cache.get(k).value;
  };
}
