const safe = (s) => typeof s === 'string' && /^[\w.:/-]{1,120}$/.test(s) && !/(?:pk|sk)-lf-/i.test(s);
const number = (n) => (Number.isFinite(n) && n >= 0 ? n : null);
export async function query(days, change, read) {
  const tags = ['source=factory'];
  if (change) tags.push('change=' + change);
  const params = new URLSearchParams({
    fields: 'core,basic,usage,trace_context',
    limit: '500',
    fromStartTime: new Date(Date.now() - days * 86400000).toISOString(),
    filter: JSON.stringify([{ type: 'arrayOptions', column: 'tags', operator: 'all of', value: tags }]),
  });
  const records = new Map();
  let cursor;
  for (let page = 0; page < 8; page++) {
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
      const tokens = o.usageDetails || {};
      records.set(o.traceId + ':' + o.id, {
        trace: o.traceId,
        id: o.id,
        change: id,
        stage,
        parent: safe(o.parentObservationId) ? o.parentObservationId : null,
        name: safe(o.name) ? o.name : o.type,
        type: o.type,
        start: Date.parse(o.startTime),
        end: Date.parse(o.endTime),
        input: number(tokens.input),
        output: number(tokens.output),
        cost: number(o.costDetails?.total ?? o.totalCost),
      });
    }
    cursor = data.meta?.cursor;
    if (!cursor) break;
  }
  return { observations: [...records.values()], partial: !!cursor, asOf: Date.now() };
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
