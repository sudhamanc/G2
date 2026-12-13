import { schedule } from './plan.mjs';
import { busy, usage, performanceFor, counters, categories, estimate } from './metrics.mjs';

const $ = (id) => document.getElementById(id),
  view = $('view');
const nav = {
  overview: 'Overview',
  kanban: 'Kanban',
  plan: 'Project plan',
  threads: 'Threads',
  agents: 'Agents',
  insights: 'Insights',
};
const esc = (value) => String(value ?? '').replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const enc = encodeURIComponent;
const title = (id) =>
  String(id || '')
    .replace(/^add-/, '')
    .replaceAll('-', ' ')
    .replace(/^./, (s) => s.toUpperCase());
const date = (t) => (t ? new Date(t).toLocaleString() : 'Unknown');
const duration = (n) =>
  !Number.isFinite(n)
    ? 'Unavailable'
    : n < 60000
      ? `${(n / 1000).toFixed(1)}s`
      : n < 3600000
        ? `${Math.round(n / 60000)}m`
        : `${(n / 3600000).toFixed(1)}h`;
const count = (n) => (Number.isFinite(n) ? n.toLocaleString() : 'Unavailable');
const money = (n) => (Number.isFinite(n) ? `$${n.toFixed(4)}` : 'Unavailable');
const link = (href, text, cls = 'btn') => `<a class="${cls}" href="#${esc(href)}">${text}</a>`;
const pill = (text, cls = '') => `<span class="pill ${cls}">${esc(text)}</span>`;
const heading = (label, side = '') => `<div class="spread mb"><h1>${esc(label)}</h1>${side}</div>`;
const box = (label, body, side = '') =>
  `<section class="box"><div class="hd"><h3>${esc(label)}</h3>${side}</div>${body || empty('No matching records.')}</section>`;
const empty = (text) => `<p class="pad">${esc(text)}</p>`;
const line = (to, label, sub = '', right = '') =>
  link(
    to,
    `<span class="grow"><b>${esc(label)}</b><small>${esc(sub)}</small></span>${right}<span class="chev">›</span>`,
    'line',
  );
const stats = (items) =>
  `<div class="metrics">${items
    .map(([label, n, to, color = '']) => {
      const html = `<small>${esc(label)}</small><strong class="${color}">${esc(n)}</strong>`;
      return to ? link(to, html, 'box') : `<div class="box">${html}</div>`;
    })
    .join('')}</div>`;
const tabs = (prefix, items, selected) =>
  `<div class="tabs">${items.map(([k, t]) => link(`${prefix}/${k}`, esc(t), `btn ${k === selected ? 'on' : ''}`)).join('')}</div>`;
const options = (value, list) =>
  list
    .map(([k, v]) => `<option value="${esc(k)}" ${String(k) === String(value) ? 'selected' : ''}>${esc(v)}</option>`)
    .join('');
const select = (key, label, list, value) =>
  `<label>${esc(label)} <select data-filter="${key}" id="${key}">${options(value, list)}</select></label>`;
const values = (list) => [...new Set(list.filter(Boolean))].sort().map((n) => [n, n]);
const bar = (n, max) => `<div class="track"><i style="width:${max ? (100 * n) / max : 0}%"></i></div>`;
const rail = (start, len, total, color) =>
  `<span class="rail"><i style="left:${(100 * start) / total}%;width:${(100 * len) / total}%;background:var(--${color})"></i></span>`;
const health = (text, bad = false) => {
  $('fresh').textContent = text;
  $('fresh').className = bad ? 'red' : 'green';
};
const token = document.querySelector('meta[name=session]').getAttribute('content');
let data,
  activity,
  activityTag,
  lastActivityCheck = 0,
  activityBusy = false,
  activityFailed = false,
  etag,
  route,
  id,
  section,
  filters,
  thread,
  trace,
  traceKey,
  loading = false,
  writing = false,
  epoch = 0;
const drafts = new Map(),
  positions = new Map(),
  cache = new Map();
const cards = () => data.cards;
const card = (k) => cards().find((c) => c.id === k);
const planned = () => cards().filter((c) => c.track);
const tracks = () =>
  [...new Set(planned().map((c) => c.track))].sort((a, b) => {
    const order = ['platform-foundations', 'order-walking-skeleton', 'full-platform'];
    return (order.indexOf(a) < 0 ? 3 : order.indexOf(a)) - (order.indexOf(b) < 0 ? 3 : order.indexOf(b));
  });
const runFor = (c) => data.runs.find((r) => r.change === c.id && !r.stale && r.state !== 'complete');
const label = (c) => (runFor(c)?.state === 'paused' ? 'Paused' : c.state);
const status = (c) =>
  pill(
    label(c),
    c.archived ? 'green' : c.state === 'Blocked' ? 'red' : c.issue || c.state === 'Verifying' ? 'amber' : 'blue',
  );
const change = (c, tab = 'summary') =>
  line(`change/${c.id}/${tab}`, title(c.id), c.track ? title(c.track) : 'Outside roadmaps', status(c));
const rootOptions = () => data.roots.map((r) => [r.key, r.label]);
const roleList = () =>
  values([
    ...cards().flatMap((c) => c.entries.map((e) => e.agent)),
    ...data.runs.map((r) => r.agent),
    ...sessions().map((s) => s.role),
  ]);
const threadRow = (t) =>
  line(
    `thread/${t.key}`,
    t.subject || t.id,
    `${t.id} · ${t.author} · ${t.wt} · ${t.count} replies`,
    (t.severity ? pill(t.severity, 'amber') : '') + pill(t.open ? 'Open' : t.kind, t.open ? 'amber' : ''),
  );
const changeList = (list) => list.map((c) => change(c)).join('');
const queryInput = () =>
  `<input type="search" id="q" aria-label="Search" value="${esc(filters.get('q'))}" placeholder="Search by name, ID or agent">`;
const matches = (...args) =>
  args
    .join(' ')
    .toLowerCase()
    .includes((filters.get('q') || '').toLowerCase());
function lane(track) {
  const items = cards().filter((c) => c.track === track),
    done = items.filter((c) => c.archived).length;
  return link(
    `plan/roadmaps/${section === track ? '' : track}`,
    `<span class="grow"><b>${esc(title(track))}</b>${bar(done, items.length)}</span><small>${done} / ${items.length}</small><span class="chev">›</span>`,
    'line',
  );
}
function overview() {
  const needs = data.threads.filter((t) => t.human),
    blocked = cards().filter((c) => c.state === 'Blocked');
  const active = cards()
    .filter((c) => c.column === 'in-progress')
    .sort((a, b) => Number(!!runFor(b)) - Number(!!runFor(a)) || String(b.ts || '').localeCompare(a.ts || ''));
  const c = active[0],
    outside = cards().filter((c) => !c.track),
    p = planned();
  const hero = c
    ? `<section class="hero"><div class="spread"><span class="cap">Active work · ${active.length} changes</span>${status(c)}</div>
    <h1>${esc(title(c.id))}</h1><p>${esc(c.factoryLast?.subject?.replace(c.id + ': ', '') || c.next)}</p>
    <div class="stages">${['build', 'review', 'deploy', 'test', 'archive']
      .map((s, i) => {
        const e = c.entries.findLast((e) => e.stage.startsWith(s) && !(i === 3 && c.state === 'Verifying'));
        return `<span class="${e?.status === 'PASS' ? 'pass' : i === 3 && c.state === 'Verifying' ? 'now' : ''}">${['Build', 'Review', 'Deploy', 'Verify', 'Archive'][i]}${e?.status === 'PASS' ? ' ✓' : ''}</span>`;
      })
      .join(
        '',
      )}</div><div class="spread"><p>${esc(runFor(c)?.agent || `Last report: ${c.agent || 'Not recorded'}`)} · ${esc(c.next)}</p>
    ${link('change/' + c.id, 'Inspect change →')}</div></section>`
    : empty('No active changes reported.');
  return (
    heading(
      'Delivery overview',
      link(
        'threads/human',
        needs.length ? `${needs.length} need you` : 'No human requests',
        needs.length ? 'btn amber' : 'green',
      ),
    ) +
    (needs.length || blocked.length
      ? box('Needs attention', needs.slice(0, 3).map(threadRow).join('') + changeList(blocked))
      : '') +
    hero +
    stats([
      ['Blocked', blocked.length, 'kanban/blocked', 'red'],
      ['Ready to start', cards().filter((c) => c.state === 'Ready to start').length, 'kanban/ready', 'blue'],
      [
        'Waiting / check',
        cards().filter((c) => ['Waiting', 'Check evidence'].includes(c.state)).length,
        'kanban/waiting',
      ],
      ['Archived', cards().filter((c) => c.archived).length, 'kanban/done', 'green'],
    ]) +
    `<div class="grid">${box('Roadmap progress', tracks().map(lane).join('') + line('plan/outside', 'Outside roadmaps', `${outside.length} additional changes`), pill(`${p.filter((c) => c.archived).length} / ${p.length}`, 'green'))}
    ${box('Factory activity', changeList(active.slice(1, 3)) + data.threads.slice(0, 3).map(threadRow).join(''), link('threads', 'All threads ›', 'blue'))}</div>
    <div class="gap box">${line('plan/critical', 'What controls the finish date?', 'Explore dependencies and model delays')}${line('insights', 'Factory performance', 'Throughput, traces and spend')}</div>`
  );
}
function kanban() {
  const list = cards().filter(
    (c) =>
      (!filters.get('source') || c.sources.includes(filters.get('source'))) &&
      (!filters.get('agent') || [c.agent, runFor(c)?.agent].includes(filters.get('agent'))) &&
      matches(c.id, title(c.id), c.title),
  );
  const groups = [
    ['active', 'In progress', (c) => c.column === 'in-progress'],
    ['blocked', 'Blocked', (c) => c.column === 'blocked'],
    ['ready', 'Ready to start', (c) => c.state === 'Ready to start'],
    ['waiting', 'Waiting / check', (c) => ['Waiting', 'Check evidence'].includes(c.state)],
    ['done', 'Archived', (c) => c.archived],
  ];
  return (
    heading('Kanban', pill(`${list.length} changes`)) +
    `<div class="row">${queryInput()}${select('source', 'Source', [['', 'All worktrees'], ...rootOptions()], filters.get('source'))}${select('agent', 'Agent', [['', 'All'], ...roleList()], filters.get('agent'))}</div>` +
    tabs(
      'kanban',
      [['all', 'Board'], ...groups.map(([k, t, test]) => [k, `${t} · ${list.filter(test).length}`])],
      id || 'all',
    ) +
    `<div class="cols">${groups
      .filter(([k]) => (id && id !== 'all' ? k === id : k !== 'done'))
      .map(([, t, test]) => {
        const items = list.filter(test);
        return `<section class="col"><h3>${t} · ${items.length}</h3><div class="scroll">${
          items
            .map((c) =>
              link(
                'change/' + c.id,
                `${status(c)}<b>${esc(title(c.id))}</b>
        <small>${esc(
          c.issue ||
            c.deps
              .filter((k) => !card(k)?.archived)
              .map(title)
              .join(', ') ||
            c.next,
        )}</small>
        <p>${esc(runFor(c)?.agent || (c.agent ? `Last: ${c.agent}` : ''))}</p>`,
                'tile',
              ),
            )
            .join('') || empty('No changes')
        }</div></section>`;
      })
      .join('')}</div>`
  );
}
function plan() {
  const mode = id || 'roadmaps',
    p = planned(),
    n = p.filter((c) => c.archived).length;
  const top =
    heading('Project plan', pill(`${n} / ${p.length} archived`)) +
    tabs(
      'plan',
      [
        ['roadmaps', 'Roadmaps'],
        ['timeline', 'Timeline'],
        ['critical', 'Critical path'],
        ['forecast', 'Forecast'],
        ['outside', 'Outside roadmaps'],
      ],
      mode,
    );
  if (mode === 'outside') return top + box('Outside roadmaps', changeList(cards().filter((c) => !c.track)));
  if (mode === 'roadmaps')
    return (
      top +
      `<section class="box">${tracks()
        .map(
          (t) =>
            lane(t) +
            (section === t
              ? `<div class="scroll">${p
                  .filter((c) => c.track === t)
                  .map((c) => change(c, 'dependencies'))
                  .join('')}</div>`
              : ''),
        )
        .join('')}</section>` +
      box(
        'Review dependencies',
        p
          .filter((c) => c.issue)
          .map((c) => line(`change/${c.id}/dependencies`, title(c.id), c.issue, pill('Check', 'amber')))
          .join(''),
      )
    );
  const value = (key, fallback, choices) =>
    choices.includes(Number(filters.get(key))) && filters.has(key) ? Number(filters.get(key)) : fallback;
  const d = value('days', 2, [1, 2, 3, 5]),
    delay = value('delay', 0, [0, 2, 5, 10]),
    rate = value('capacity', 5, [1, 3, 5, 10, 15]);
  const target = filters.get('target') || 'add-fulfillment-simulators',
    m = schedule(p, d, target, delay, rate);
  const pick = (key, text, nums, val) =>
    select(
      key,
      text,
      nums.map((n) => [n, n]),
      val,
    );
  const controls = `<div class="row box pad">${pick('days', 'Days / change', [1, 2, 3, 5], d)}${pick('capacity', 'Changes / week', [1, 3, 5, 10, 15], rate)}
    ${select(
      'target',
      'Delay',
      m.ordered.map((r) => [r.id, title(r.id)]),
      target,
    )}${pick('delay', 'Extra days', [0, 2, 5, 10], delay)}</div>`;
  const warning = `<p class="note">What-if · parallel starts, five-day weeks, uniform durations. ${m.excluded} unresolved changes excluded. These are lower bounds for the modeled subset, not delivery dates.</p>`;
  const finish = (days) => {
    const dt = new Date();
    while (days > 0) {
      dt.setDate(dt.getDate() + 1);
      if (dt.getDay() % 6) days--;
    }
    return dt.toLocaleDateString();
  };
  if (mode === 'forecast')
    return (
      top +
      controls +
      stats([
        ['Modeled', m.ordered.length],
        ['Path', m.days + 'd'],
        ['Capacity', m.capacityDays + 'd'],
        ['Earliest', m.bound + 'd', null, 'blue'],
      ]) +
      box(
        'Earliest modeled finish',
        `<div class="pad"><h2>${finish(m.bound)}</h2><p>${m.capacityDays > m.days ? 'Capacity' : 'Dependency chain'} sets the lower bound. Uses the larger of path duration and remaining work divided by weekly throughput.</p></div>`,
      ) +
      warning
    );
  const items = m.ordered.filter((r) =>
    mode === 'timeline' ? !filters.get('track') || card(r.id).track === filters.get('track') : m.path.has(r.id),
  );
  return (
    top +
    controls +
    warning +
    `<section class="box gap pad"><div class="spread mb"><h2>${mode === 'timeline' ? 'Earliest starts' : 'Longest remaining chain'} · ${m.days} days</h2>
    ${mode === 'timeline' ? select('track', 'Track', [['', 'All'], ...tracks().map((t) => [t, title(t)])], filters.get('track')) : ''}</div>
    <div class="axis"><span>Start</span><span>${finish(m.days)}</span></div><div class="scroll">${items.map((r) => link(`change/${r.id}/dependencies`, `<span>${esc(title(r.id))}<small> · ${r.end - r.start}d</small></span>${rail(r.start, r.end - r.start, m.days, m.path.has(r.id) ? 'b' : 'm')}`, 'gantt')).join('') || empty('No remaining modeled changes.')}</div><p>Blue marks a critical path. Select a bar to inspect dependencies.</p></section>`
  );
}
function inspect() {
  const c = card(id);
  if (!c) return empty('Change unavailable');
  const t = section || 'summary';
  const top =
    heading(title(id), status(c)) +
    `<p>${esc(c.title)}</p><p class="mono">${esc(id)} · ${esc(c.wt || c.track)}</p>` +
    tabs(
      'change/' + id,
      [
        ['summary', 'Summary'],
        ['dependencies', 'Dependencies'],
        ['history', 'History'],
        ['evidence', 'Evidence'],
        ['traces', 'Traces'],
      ],
      t,
    );
  if (t === 'dependencies') {
    const nodes = (start, reverse = false) => {
      const seen = new Set([start.id]);
      function walk(c) {
        const list = reverse ? cards().filter((d) => d.deps.includes(c.id)) : c.deps.map(card);
        return list
          .filter(Boolean)
          .map((d) => {
            if (seen.has(d.id)) return change(d, 'dependencies');
            seen.add(d.id);
            const nested = walk(d);
            return (
              change(d, 'dependencies') +
              (nested ? `<details class="branch"><summary>Follow ${esc(title(d.id))}</summary>${nested}</details>` : '')
            );
          })
          .join('');
      }
      return walk(start);
    };
    return (
      top +
      `<p class="note">${esc(c.issue || c.depends || 'No dependencies recorded')}</p><div class="grid gap">${box('Prerequisites', nodes(c))}${box('Downstream', nodes(c, true))}</div>`
    );
  }
  if (t === 'history')
    return (
      top +
      box(
        'Stage reports',
        c.entries
          .slice()
          .reverse()
          .map((e) =>
            line(
              `change/${id}/traces?stage=${enc(e.stage)}`,
              `${e.stage} · ${e.agent}`,
              date(e.ts),
              pill(e.status, e.status === 'PASS' ? 'green' : 'amber'),
            ),
          )
          .join(''),
      )
    );
  if (t === 'evidence')
    return (
      top +
      box(
        'Related threads',
        data.threads
          .filter((t) => t.change === id)
          .map(threadRow)
          .join(''),
      )
    );
  if (t === 'traces') return top + traceList();
  const r = runFor(c);
  return (
    top +
    box(
      c.next,
      `<div class="pad"><p>${esc(c.issue || c.demo || '')}</p><b>${esc(c.stage || 'No stage')} · ${esc(c.status || 'No verdict')}</b><p>Last report: ${esc(c.agent || 'Unknown')} · ${date(c.ts)}</p>${c.derived ? pill('Inferred activity · verify log', 'amber') : ''}</div>` +
        (c.factoryLast ? line('thread/' + c.factoryLast.key, c.factoryLast.subject, 'Factory status') : '') +
        (r ? line('run/' + r.run, r.agent, r.state) : empty('No live runner attached. Controls unavailable.')),
    )
  );
}

function threads() {
  const mode = id || 'all',
    source = filters.get('source'),
    to = filters.get('to'),
    by = filters.get('group');
  if (mode === 'post') return heading('New thread') + compose();
  const list = data.threads.filter(
    (t) =>
      (!source || t.sources.includes(source)) &&
      (!to || t.targets.includes(to)) &&
      (mode === 'all' || (mode === 'open' && t.open) || (mode === 'human' && t.human) || mode === t.kind) &&
      matches(t.subject, t.id, t.author, t.change, t.kind, t.targets),
  );
  const groups = Map.groupBy(list, (t) => (by ? t[by] || 'Unassigned' : 'Threads'));
  return (
    heading('Threads', link('threads/post', 'New thread', 'btn primary')) +
    `<div class="row">${queryInput()}${select('source', 'Source', [['', 'All worktrees'], ...rootOptions()], source)}
    ${select('to', 'To', [['', 'All'], ...values(data.threads.flatMap((t) => t.targets))], to)}
    ${select(
      'group',
      'Group',
      [
        ['', 'None'],
        ['change', 'Change'],
        ['author', 'Author'],
        ['severity', 'Severity'],
        ['kind', 'Kind'],
      ],
      by,
    )}</div>` +
    tabs(
      'threads',
      [
        ['all', 'All'],
        ['human', 'Needs me'],
        ['open', 'Open'],
        ['review-request', 'Reviews'],
        ['red-flag', 'Findings'],
        ['question', 'Questions'],
        ['challenge', 'Challenges'],
        ['decision', 'Decisions'],
        ['status', 'Status'],
      ],
      mode,
    ) +
    `<div class="scroll">${[...groups].map(([group, records]) => box(`${group} · ${records.length}`, records.map(threadRow).join(''))).join('') || empty('No matching threads.')}</div>`
  );
}
function compose(t) {
  const draft = drafts.get(t?.key || 'post') || {};
  return `<form class="box pad gap" id="compose"><div class="row mb">
    ${select(
      'source',
      'Worktree',
      rootOptions().filter(([key]) => !t || t.sources.includes(key)),
      draft.source || t?.source,
    )}
    ${
      t
        ? ''
        : select(
            'kind',
            'Kind',
            values(['message', 'challenge', 'question', 'red-flag', 'review-request', 'decision']),
            draft.kind || 'message',
          ) +
          select('change', 'Change', [['', 'Unassigned'], ...cards().map((c) => [c.id, title(c.id)])], draft.change) +
          `<input id="subject" aria-label="Subject" placeholder="@agent: subject" value="${esc(draft.subject)}" maxlength="300" required>`
    }
    </div><textarea id="body" required maxlength="24000" placeholder="Write as human…" aria-label="Message">${esc(draft.body)}</textarea>
    <div class="spread gap"><small>Human · ${t ? 'Reply to ' + esc(t.id) : 'New conversation'}</small><button class="primary">${t ? 'Reply' : 'Post'}</button></div></form>`;
}
function discussion() {
  if (thread?.key !== id) return empty('Loading conversation…');
  return (
    heading(thread.subject || thread.id, pill(thread.status)) +
    `<p class="mb">${esc(thread.wt)} · ${esc(thread.id)} · ${esc(thread.targets.join(', '))}</p>` +
    (card(thread.change) ? change(card(thread.change)) : '') +
    thread.items
      .map(
        (
          m,
        ) => `<section class="box pad"><div class="spread"><b>${esc(m.author)} · ${esc(m.kind)}</b><small>${date(m.ts)} · ${esc(m.id)}</small></div>
      <div class="text">${esc(m.body)}</div><p class="mono">${esc(m.refs?.join(' · '))}</p><div class="row gap">${pill(m.status)}
      ${m.actions.map((a) => `<button data-transition="${a}" data-id="${esc(m.id)}">${title(a)}</button>`).join('')}</div></section>`,
      )
      .join('') +
    compose(thread)
  );
}
function search() {
  return (
    heading('Search workspace') +
    queryInput() +
    `<div class="box scroll gap">${
      changeList(cards().filter((c) => matches(c.id, title(c.id), c.title))) +
        roleList()
          .filter(([r]) => matches(r))
          .map(([r]) => line('agents/' + enc(r), r, 'Agent'))
          .join('') +
        data.threads
          .filter((t) => matches(t.id, t.subject, t.author, t.change))
          .map(threadRow)
          .join('') || empty('No matching records.')
    }</div>`
  );
}
const days = () => ([1, 7, 30].includes(+filters.get('window')) ? +filters.get('window') : 7);
const windowSelect = () =>
  select(
    'window',
    'Period',
    [
      ['1', '24 hours'],
      ['7', '7 days'],
      ['30', '30 days'],
    ],
    days(),
  );
const traceNote = () =>
  trace?.error
    ? empty('Langfuse unavailable. Local evidence is still available.')
    : !trace
      ? empty('Loading factory telemetry…')
      : `<p class="note">${trace.partial ? 'Partial coverage · ' : ''}Langfuse · ${trace.observations.length} observations · ${date(trace.asOf)}</p>`;
const observations = () => trace?.observations || [];
const traceHref = (o) => `trace/${enc(o.trace)}?window=${days()}&change=${enc(o.change)}`;
function reportedUsage(items) {
  const reported = items.filter((o) => o.sessionUsage).sort((a, b) => b.start - a.start);
  if (!reported.length) return '';
  return box(
    'Reported session usage',
    `<p class="pad">Snapshots can overlap. They are not added to per-call totals. A reported $0 does not establish that the provider charged nothing.</p>` +
      reported
        .map((o) =>
          line(
            `trace/${enc(o.trace)}/${enc(o.id)}?window=${days()}&change=${enc(o.change)}`,
            `${count(o.sessionUsage.input)} input · ${count(o.sessionUsage.output)} output`,
            `${title(o.change)} · ${date(o.start)}`,
            pill(money(o.sessionUsage.cost)),
          ),
        )
        .join(''),
  );
}
function traceList() {
  const stage = filters.get('stage'),
    groups = Map.groupBy(
      observations().filter((o) => !stage || o.stage === stage),
      (o) => o.trace,
    );
  return `<div class="row gap">${windowSelect()}${stage ? pill(stage) : ''}</div>${traceNote()}<div class="gap">${box('Factory traces', [...groups.values()].map((items) => line(traceHref(items[0]), `${title(items[0].change)} · ${items[0].stage}`, `${items.length} observations · ${date(items[0].start)}`, pill(money(usage(items).cost)))).join(''))}</div>`;
}
function traceDetail() {
  const items = observations()
    .filter((o) => o.trace === id)
    .sort((a, b) => a.start - b.start);
  if (!items.length) return traceNote() + empty('No correlated spans for this window.');
  const start = Math.min(...items.map((o) => o.start)),
    end = Math.max(...items.map((o) => o.end || o.start)),
    u = usage(items);
  const picked = items.find((o) => o.id === section) || items[0];
  const level = (o) => {
    let n = 0;
    while (o?.parent && n < 6) {
      o = items.find((p) => p.id === o.parent);
      n++;
    }
    return n;
  };
  return (
    heading('Langfuse trace explorer', pill(picked.stage)) +
    (card(picked.change) ? change(card(picked.change)) : empty('No matching local change.')) +
    stats([
      ['Observed span', duration(end - start)],
      ['Input', count(u.input)],
      ['Output', count(u.output)],
      ['Cost USD', money(u.cost)],
    ]) +
    box(
      'Observation waterfall',
      `<div class="pad"><div class="axis"><span>0s</span><span>${duration(end - start)}</span></div>
    ${items.map((o) => link(`trace/${enc(id)}/${enc(o.id)}?${filters}`, `<span>${'↳ '.repeat(level(o))}${esc(o.name)} · ${o.end ? duration(o.end - o.start) : 'No end'}</span>${rail(o.start - start, Math.max(1, (o.end || o.start) - o.start), Math.max(1, end - start), o === picked ? 'g' : 'b')}`, `gantt ${o === picked ? 'selected' : ''}`)).join('')}</div>`,
    ) +
    `<section class="box pad"><h2>${esc(picked.name)} · ${esc(picked.type)}</h2><p class="mono">${esc(picked.id)}</p><p>${date(picked.start)} · ${money(picked.cost)} · ${count(picked.input)} input / ${count(picked.output)} output</p></section>` +
    reportedUsage([picked])
  );
}
function sessions() {
  const since = Date.now() - days() * 86400000;
  return (activity?.sessions || []).filter((s) => s.updated >= since || s.state === 'Running');
}
function activityNote() {
  if (activityFailed)
    return `<p class="note amber">OpenCode service unavailable. ${activity ? 'Last read ' + date(activity.asOf) + ' · live state unknown.' : 'No local session records available.'}</p>`;
  if (!activity) return `<p class="note">Checking OpenCode sessions…</p>`;
  return `<p class="note">${activity.partial ? 'Partial history · ' : ''}OpenCode · ${date(activity.asOf)} · ${activity.live ? 'Activity checked' : 'Live state unavailable'}. Session lifetime counters for sessions updated in the selected period. Specialist sessions outside a factory supervisor are listed separately.</p>`;
}
const rateNames = {
  input: 'Input',
  output: 'Output',
  reasoning: 'Reasoning',
  read: 'Cache read',
  write: 'Cache write',
};
const rateKey = (model) => 'factory-rates:' + model;
function rates(model) {
  try {
    return JSON.parse(localStorage.getItem(rateKey(model))) || {};
  } catch {
    return {};
  }
}
function modelUsage(model, rows) {
  const totals = counters(rows),
    prices = rates(model),
    predicted = estimate(totals, prices);
  return `<div class="pad"><div class="spread"><b>${esc(model)}</b>${pill(`${rows.length} sessions`)}</div>
    <div class="row">${categories.map((k) => `<small>${rateNames[k]} <b>${count(totals[k])}</b></small>`).join('')}</div>
    <p>Reported ${money(totals.cost)} · ${predicted === null ? 'No rate estimate' : `Estimated ${money(predicted)}`}</p>
    <details><summary class="blue">Set estimate rates · USD / million tokens</summary>
    <form data-rates="${esc(model)}" class="row">
    ${categories.map((k) => `<label>${rateNames[k]} <input type="number" min="0" max="1000000" step="any" name="${k}" value="${esc(prices[k])}" placeholder="Unset"></label>`).join('')}
    <button>Save estimate</button></form><p>Enter incremental rates only. Use 0 for categories included in another price. Blank rates on used categories suppress the estimate. Stored in this browser.</p></details></div>`;
}
function localUsage() {
  const all = sessions();
  const scope = filters.get('scope') || 'all';
  const list = all.filter(
    (s) => scope === 'all' || (scope === 'factory' && s.scope !== 'Specialist') || s.scope === scope,
  );
  const totals = counters(list);
  const models = [...Map.groupBy(list, (s) => s.model)];
  const estimated = models.map(([m, rows]) => estimate(counters(rows), rates(m)));
  const estimateTotal =
    estimated.length && estimated.every(Number.isFinite)
      ? money(estimated.reduce((a, b) => a + b, 0))
      : 'Set model rates';
  return (
    activityNote() +
    (!activity
      ? ''
      : `<div class="spread gap"><h2>OpenCode usage · ${list.length} sessions</h2>
    ${select(
      'scope',
      'Scope',
      [
        ['all', 'All factory roles'],
        ['factory', 'Factory tree'],
        ['Supervisor', 'Supervisor'],
        ['Factory child', 'Factory children'],
        ['Specialist', 'Other specialist sessions'],
      ],
      scope,
    )}</div>` +
        stats([
          ['Input', count(totals.input)],
          ['Output', count(totals.output)],
          ['Reasoning', count(totals.reasoning)],
          ['Reported USD', money(totals.cost)],
        ]) +
        `<div class="box pad"><div class="spread"><span>Cache read <b>${count(totals.read)}</b> · write <b>${count(totals.write)}</b></span><span>Estimate <b>${estimateTotal}</b></span></div>
    <p>OpenCode counters are not invoices. A reported $0 may mean pricing is not configured. Estimates use each session’s recorded model and your rates.</p></div>` +
        `<div class="gap">${box('By model', models.map(([m, rows]) => modelUsage(m, rows)).join(''))}</div>` +
        box(
          'By agent',
          [...Map.groupBy(list, (s) => s.role)]
            .sort((a, b) => b[1].length - a[1].length)
            .map(([role, rows]) => {
              const t = counters(rows);
              return line(
                `agents/${enc(role)}?window=${days()}`,
                title(role),
                `${rows.length} sessions · ${count(t.input)} in · ${count(t.output)} out · ${count(t.reasoning)} reasoning`,
                pill(money(t.cost)),
              );
            })
            .join(''),
        ))
  );
}
function insights() {
  const t = id || 'performance',
    now = Date.now(),
    from = now - days() * 86400000;
  const top =
    heading('Factory insights', t === 'traces' ? '' : windowSelect()) +
    tabs(
      'insights',
      [
        ['performance', 'Performance'],
        ['cost', 'Tokens & cost'],
        ['traces', 'Traces'],
      ],
      t,
    );
  if (t === 'traces') return top + traceList();
  if (t === 'cost') {
    const u = usage(observations());
    return (
      top +
      localUsage() +
      `<h2 class="gap">Langfuse · separate trace evidence</h2><p>Not added to OpenCode usage.</p>` +
      traceNote() +
      reportedUsage(observations()) +
      stats([
        ['Input', count(u.input)],
        ['Output', count(u.output)],
        ['Spend USD', money(u.cost)],
        ['Priced', `${u.priced} / ${u.total}`],
      ]) +
      box(
        'Usage by change',
        [...Map.groupBy(observations(), (o) => o.change)]
          .filter(([k]) => card(k))
          .map(([k, a]) =>
            line(
              `change/${k}/traces?window=${days()}`,
              title(k),
              `${usage(a).total} generation / embedding observations`,
              pill(money(usage(a).cost)),
            ),
          )
          .join(''),
      ) +
      `<p class="note">Missing usage or pricing is unavailable, not zero. Totals cover returned factory observations only.</p>`
    );
  }
  const p = performanceFor(cards(), from, now);
  const retries = data.receipts.filter(
    (r) => r.action === 'retry' && r.status === 'dispatched' && r.time >= from,
  ).length;
  return (
    top +
    stats([
      ['Archived', p.completed, 'kanban/done'],
      ['Median cycle', duration(p.median)],
      ['First pass', p.known ? `${Math.round((100 * p.first) / p.known)}%` : 'Unknown'],
      ['Gate retries', retries],
    ]) +
    box(
      'Stage results',
      [
        ...Map.groupBy(
          cards()
            .flatMap((c) => c.entries)
            .filter((e) => Date.parse(e.ts) >= from),
          (e) => e.stage,
        ),
      ]
        .map(([s, a]) => {
          const n = a.filter((e) => e.status === 'PASS').length;
          return `<div class="line"><span class="grow">${esc(title(s))}${bar(n, a.length)}</span><small>${n}/${a.length} passed</small></div>`;
        })
        .join(''),
    ) +
    `<p class="note">Archive timing uses the last recorded report. Cycle time spans first to last report. First pass counts the first recorded verdict per change, stage and role. Gate retries count confirmed redispatches only.</p>`
  );
}
const runRow = (r) =>
  line(
    'run/' + r.run,
    `${title(r.change)} · ${r.agent}`,
    `${r.stage} · attempt ${r.attempt} · ${date(r.time)}`,
    pill(r.stale ? 'Unknown' : r.state, r.stale ? 'amber' : 'blue'),
  );
function audit(run) {
  return box(
    'Operator log',
    data.receipts
      .filter((a) => !run || a.run === run)
      .map((a) =>
        line(
          'run/' + a.run,
          `${a.operator} · ${a.action} · ${a.change}`,
          `${date(a.time)} · attempt ${a.attempt} · ${a.reason || a.reference || a.requestId}`,
          pill(a.status),
        ),
      )
      .join(''),
  );
}
function agents() {
  const top = heading('Agent workload', windowSelect()),
    now = Date.now(),
    from = now - days() * 86400000;
  const runs = data.runs.filter((r) => !id || r.agent === id),
    spans = observations().filter((o) => o.type === 'AGENT');
  const local = sessions().filter((s) => !id || s.role === id);
  const running = activityFailed ? [] : local.filter((s) => s.state === 'Running');
  const totals = counters(local);
  const summary =
    activityNote() +
    (activity
      ? stats([
          ['Sessions', local.length],
          ['Running', activity.live && !activityFailed ? running.length : 'Unknown', null, 'green'],
          ['Input tokens', count(totals.input)],
          ['Output tokens', count(totals.output)],
        ])
      : '');
  const records = local
    .map(
      (s) => `<div class="line"><span class="grow"><b>${esc(title(s.role))} · ${esc(s.scope)}</b>
    <small>${esc(s.model)} · ${date(s.updated)} · ${esc(s.key.slice(0, 8))}</small>
    <small>${count(s.input)} in · ${count(s.output)} out · ${count(s.reasoning)} reasoning · ${money(s.cost)} reported</small>
    ${card(s.change) ? link('change/' + s.change, esc(title(s.change)), 'blue') : ''}</span>${pill(activityFailed ? 'Stale' : s.state, s.state === 'Running' ? 'green' : '')}</div>`,
    )
    .join('');
  const history = records ? box('Session history', `<div class="scroll">${records}</div>`) : '';
  if (id)
    return (
      top +
      `<h2>${esc(title(id))}</h2>` +
      summary +
      history +
      (runs.length ? box('Runner controls', runs.map(runRow).join('')) : '') +
      traceNote() +
      box(
        'Agent observations',
        spans
          .filter((o) => o.name.includes(id))
          .map((o) => line(traceHref(o), o.name, date(o.start)))
          .join(''),
      ) +
      box('Reported changes', changeList(cards().filter((c) => c.entries.some((e) => e.agent === id))))
    );
  return (
    top +
    summary +
    (running.length
      ? box(
          'Live OpenCode sessions',
          running
            .map((s) =>
              line(`agents/${enc(s.role)}?window=${days()}`, title(s.role), s.model, pill('Running', 'green')),
            )
            .join(''),
        )
      : '') +
    box(
      'Runner activity',
      runs
        .filter((r) => r.state !== 'complete')
        .map(runRow)
        .join('') || empty('No runner attached for pause or retry. OpenCode activity is read-only.'),
    ) +
    box(
      'Recorded workload',
      roleList()
        .map(([role]) => {
          const r = runs.find((r) => r.agent === role && !r.stale && r.state !== 'complete');
          const rows = local.filter((s) => s.role === role);
          const roleTokens = counters(rows);
          const intervals = rows
            .filter((s) => s.busy && (s.idle >= s.busy || running.includes(s)))
            .map((s) => [s.busy, running.includes(s) ? now : s.idle]);
          const active = busy(intervals, from, now);
          const latest = rows[0];
          const state = r?.state || (activityFailed ? 'Stale' : latest?.state) || 'No session';
          return line(
            'agents/' + enc(role) + '?window=' + days(),
            title(role),
            rows.length
              ? `${rows.length} sessions · ${count(roleTokens.input)} in · ${count(roleTokens.output)} out${intervals.length ? ` · ${duration(active)} observed (${((100 * active) / (now - from)).toFixed(2)}%)` : ''}`
              : 'No local sessions in this window',
            pill(state, state === 'Running' ? 'green' : ''),
          );
        })
        .join(''),
    ) +
    `<p class="note">Observed time uses each session’s most recent busy interval, merging overlaps. Earlier turns are not included.</p>` +
    history +
    traceNote() +
    box(
      'Observed agent executions',
      spans
        .map((o) =>
          line(
            traceHref(o),
            o.name,
            `${title(o.change)} · ${o.stage} · ${date(o.start)}`,
            pill(o.end ? duration(o.end - o.start) : 'No end'),
          ),
        )
        .join('') || empty('No agent spans in this period.'),
    ) +
    audit()
  );
}
function run() {
  const r = data.runs.find((a) => a.run === id);
  if (!r) return empty('Runner unavailable');
  return (
    heading(title(r.agent), pill(r.stale ? 'Unknown' : r.state)) +
    box(
      `Attempt ${r.attempt} · ${r.stage}`,
      `<div class="pad"><p>${esc(r.run)} · Last contact ${date(r.time)}</p><div class="row gap">
    ${r.actions.map((a) => `<button data-action="${a}">${title(a)}</button>`).join('') || empty(r.pending ? 'Awaiting acknowledgement' : 'No eligible action')}</div></div>`,
    ) +
    (card(r.change) ? change(card(r.change)) : '') +
    audit(id)
  );
}

async function api(path, body, tag) {
  const headers = { 'X-Board-Session': token };
  if (tag) headers['If-None-Match'] = tag;
  if (body) headers['Content-Type'] = 'application/json';
  const response = await fetch('/api/' + path, {
    headers,
    method: body ? 'POST' : 'GET',
    body: body ? JSON.stringify(body) : undefined,
    signal: AbortSignal.timeout(18000),
  });
  if (response.status === 304) {
    if (path === 'activity' && activity)
      activity.asOf = Number(response.headers.get('X-Activity-As-Of')) || activity.asOf;
    return null;
  }
  const result = await response.json();
  if (!response.ok) throw Error(result.error || 'Source unavailable');
  return { result, tag: response.headers.get('etag') };
}
const screens = {
  overview,
  kanban,
  plan,
  change: inspect,
  threads,
  thread: discussion,
  agents,
  insights,
  run,
  trace: traceDetail,
  search,
};
function remember() {
  return {
    top: scrollY,
    scroll: [...view.querySelectorAll('.scroll')].map((s) => s.scrollTop),
    open: [...view.querySelectorAll('details')].map((d) => d.open),
  };
}
function render(previous = remember()) {
  if (!data) return;
  const focus = document.activeElement;
  if (route === 'insights' && id === 'cost' && focus.closest('form[data-rates]')) return;
  const selected = focus.id,
    range =
      focus instanceof HTMLInputElement || focus instanceof HTMLTextAreaElement
        ? [focus.selectionStart, focus.selectionEnd]
        : [];
  const active = { thread: 'threads', run: 'agents', trace: 'insights', change: 'kanban' }[route] || route;
  document.querySelector('nav').innerHTML = Object.entries(nav)
    .map(([k, label]) => `<a href="#${k}" ${k === active ? 'aria-current="page"' : ''}>${label}</a>`)
    .join('');
  view.innerHTML =
    (['change', 'thread', 'trace', 'run', 'search'].includes(route)
      ? '<button class="mb" data-back>← Back</button>'
      : '') +
    (screens[route] || overview)() +
    (data.warnings.length
      ? `<details class="note"><summary>Source warnings · ${data.warnings.length}</summary>${data.warnings.map(esc).join('<br>')}</details>`
      : '');
  view.querySelectorAll('details').forEach((d, i) => (d.open = previous?.open[i] || false));
  view.querySelectorAll('.scroll').forEach((s, i) => (s.scrollTop = previous?.scroll[i] || 0));
  if (selected && $(selected)) {
    $(selected).focus({ preventScroll: true });
    const el = $(selected);
    if (range[0] != null && (el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement))
      el.setSelectionRange(range[0], range[1]);
  }
  window.scrollTo(0, previous?.top || 0);
}
async function loadActivity() {
  if (activityBusy || Date.now() - lastActivityCheck < 15000) return;
  activityBusy = true;
  try {
    const result = await api('activity', null, activityTag);
    if (result) {
      activity = result.result;
      activityTag = result.tag;
    }
    activityFailed = false;
  } catch {
    activityFailed = true;
  } finally {
    lastActivityCheck = Date.now();
    activityBusy = false;
    if ((route === 'agents' || route === 'insights') && !document.activeElement.closest('form[data-rates]')) render();
  }
}
async function details(refresh = false) {
  const n = epoch;
  if (route === 'agents' || (route === 'insights' && id === 'cost')) void loadActivity();
  if (route === 'thread') {
    const t = data.threads.find((t) => t.key === id);
    if (!t) {
      view.innerHTML = empty('Thread unavailable. Return to Threads.');
      return;
    }
    if (thread?.version !== t.version || thread.key !== id) {
      const { result } = await api('thread?key=' + enc(id));
      if (n === epoch) {
        thread = result;
        render();
      }
    }
  }
  if (!traceKey) return;
  const key = traceKey,
    old = cache.get(key);
  if (old && Date.now() - old.time < 60000) {
    if (trace !== old.value) {
      trace = old.value;
      render();
    }
    return;
  }
  if (refresh && !old) return;
  let value;
  try {
    value = (await api(key)).result;
  } catch {
    value = { error: true };
  }
  cache.set(key, { time: Date.now(), value });
  if (n === epoch) {
    trace = value;
    render();
  }
}
async function refresh(force = false) {
  if (loading && !force) return;
  loading = true;
  try {
    const response = await api('snapshot', null, force ? null : etag);
    if (response) {
      data = response.result;
      etag = response.tag;
      render();
    }
    health(`● ${data.roots.length} worktrees · ${new Date().toLocaleTimeString()}`);
    await details(true);
  } catch (e) {
    health('Stale · ' + e.message, true);
  } finally {
    loading = false;
  }
}
function parseRoute() {
  const [path, query] = location.hash.slice(1).split('?');
  const parts = path.split('/').map((p) => {
    try {
      return decodeURIComponent(p);
    } catch {
      return '';
    }
  });
  [route, id = '', section = ''] = parts;
  if (!Object.hasOwn(screens, route)) route = 'overview';
  filters = new URLSearchParams(query);
  const change = route === 'change' ? id : filters.get('change');
  const key =
    route === 'trace' ||
    route === 'agents' ||
    (route === 'change' && section === 'traces') ||
    (route === 'insights' && ['traces', 'cost'].includes(id))
      ? `traces?days=${days()}${change ? '&change=' + enc(change) : ''}`
      : '';
  if (traceKey !== key) trace = null;
  traceKey = key;
}
let last = location.hash;
function navigate() {
  epoch++;
  positions.set(last, remember());
  last = location.hash;
  parseRoute();
  $('alert').textContent = '';
  render(positions.get(last) || null);
  (route === 'search' ? $('q') : view)?.focus({ preventScroll: true });
  if (data) details().catch((e) => ($('alert').textContent = e.message));
}
function filter(key, value) {
  if (value) filters.set(key, value);
  else filters.delete(key);
  last = location.hash.split('?')[0] + '?' + filters;
  history.replaceState(null, '', last);
  parseRoute();
  render();
  details().catch((e) => ($('alert').textContent = e.message));
}
function draftKey() {
  return route === 'thread' ? id : 'post';
}
function draft() {
  const fields = Object.fromEntries(
    [...$('compose').querySelectorAll('input,textarea,select')].filter(isField).map((el) => [el.id, el.value]),
  );
  drafts.set(draftKey(), fields);
  return fields;
}
async function send(path, body, clear = false) {
  if (writing) return;
  writing = true;
  const key = draftKey();
  try {
    await api(path, body);
    if (clear) drafts.delete(key);
    $('alert').textContent = '';
    if (path === 'post') location.hash = 'threads';
    await refresh(true);
  } catch (e) {
    $('alert').textContent = e.message;
  } finally {
    writing = false;
  }
}
const isField = (el) =>
  el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement || el instanceof HTMLSelectElement;
view.addEventListener('input', ({ target }) => {
  if (!isField(target)) return;
  if (target.closest('form[data-rates]')) return;
  if (target.closest('form')) draft();
  else if (target.id === 'q') filter('q', target.value);
});
view.addEventListener('change', ({ target }) => {
  if (!isField(target)) return;
  if (target.closest('form[data-rates]')) return;
  if (target.closest('form')) draft();
  else if (target.dataset.filter) filter(target.dataset.filter, target.value);
});
view.addEventListener('submit', (event) => {
  event.preventDefault();
  if (event.target instanceof HTMLFormElement && event.target.dataset.rates) {
    const values = Object.fromEntries(
      [...new FormData(event.target)].filter(([, v]) => v !== '').map(([k, v]) => [k, Number(v)]),
    );
    localStorage.setItem(rateKey(event.target.dataset.rates), JSON.stringify(values));
    if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
    render();
    return;
  }
  const body = draft();
  if (route === 'thread') Object.assign(body, { key: id, version: thread.version });
  send(route === 'thread' ? 'reply' : 'post', body, true);
});
view.addEventListener('click', (event) => {
  if (!(event.target instanceof Element)) return;
  const button = event.target.closest('button');
  if (!button) return;
  const { transition, action, back, id: messageId } = button.dataset;
  if (back !== undefined) {
    if (positions.size > 1) history.back();
    else location.hash = 'overview';
  }
  if (transition)
    send('lifecycle', {
      action: transition,
      id: messageId,
      source: document.querySelector('select').value,
      key: id,
      version: thread.version,
    });
  if (action) {
    const r = data.runs.find((r) => r.run === id);
    if (confirm(`${title(action)} ${r.change} / ${r.stage} attempt ${r.attempt} at the next safe boundary?`)) {
      send('controls', {
        run: r.run,
        change: r.change,
        stage: r.stage,
        attempt: r.attempt,
        revision: r.revision,
        action,
        requestId: crypto.randomUUID(),
      });
    }
  }
});
const dark = localStorage.getItem('factory-theme');
document.documentElement.classList.toggle(
  'dark',
  dark ? dark === 'dark' : matchMedia('(prefers-color-scheme:dark)').matches,
);
$('theme').onclick = () =>
  localStorage.setItem('factory-theme', document.documentElement.classList.toggle('dark') ? 'dark' : 'light');
history.scrollRestoration = 'manual';
window.addEventListener('hashchange', navigate);
window.addEventListener('keydown', (e) => {
  if (!(e.target instanceof Element)) return;
  if (e.key === '/' && !e.target.matches('input,textarea,select')) {
    e.preventDefault();
    location.hash = 'search';
  }
  if (e.key === 'Enter' && (e.metaKey || e.ctrlKey) && e.target.matches('textarea'))
    document.querySelector('form').requestSubmit();
});
parseRoute();
await refresh();
if (traceKey) details().catch((e) => ($('alert').textContent = e.message));
setInterval(() => {
  if (!document.hidden && !writing) refresh();
}, 4000);
