/* Forecasts for people who signed in (12-23, user): serves the WeatherNext 3 objects of the PRIVATE bucket.

   Google's terms do not allow these forecasts to be published, so this Worker sits behind a Cloudflare Access
   application that lists the allowed e-mail addresses. It checks Access's signed token itself as well: without a
   valid one, or with a setting missing, every request is refused, also at an address Access does not cover.

   GET /weathernext/index.json      {"cycles": {"2026122300": {"grid": true}, ...}}
   GET /weathernext/{cycle}.json    station pack       (state/verify/weathernext/{cycle}.json.gz)
   GET /weathernext/{cycle}.bin     Korea-box grid, Range allowed (state/meteogram/weathernext/{cycle}.bin)
   GET /weathernext/charts/index.json                   {"cycles": {"2026122300": {"6": ["gph500_asia", ...], ...}},
                                                         "times": {"2026122300": {"first": ISO time, "last": ISO time}}}
        times: when the list first had charts of the run, and when it had them all (absent while drawing,
        and for runs drawn before 12-24)
        from cycle 2026122406 the list holds whole file names: "wn3_asia_gph500_s006_2026122412_0123456789abcdef"
   GET /weathernext/charts/{cycle}/{name}.webp          (state/charts/weathernext/{cycle}/{name}.webp)
        name: as in the list, or {lead}_{chart} for earlier cycles
   GET /login?back=URL              Access asks for the sign-in, then this returns to the viewer

   Bindings: PRIVATE (R2, the private bucket). Variables: ACCESS_TEAM (https://NAME.cloudflareaccess.com),
   ACCESS_AUD (the application's audience tag). Read only: nothing here writes or lists anything else. */
const VERSION = '20261224-private-v5';
const VIEWERS = ['https://cds3.uzo1o1.party'];
const PACKS = 'state/verify/weathernext/';
const GRIDS = 'state/meteogram/weathernext/';
const CHARTS = 'state/charts/weathernext/';
const CHART = /^\/weathernext\/charts\/(\d{10}\/(?:\d{3}_[a-z0-9]+_(?:asia|hkor)|wn3_(?:asia|hkor)_[a-z0-9]+_s\d{3}_\d{10}_[a-f0-9]{16})\.webp)$/;
const OBJECT = /^\/weathernext\/(\d{10})\.(json|bin)$/;
const KEYS_TTL_MS = 3600e3;
let keys = { at: 0, team: '', list: [] };

const decode = text => Uint8Array.from(atob(text.replace(/-/g, '+').replace(/_/g, '/')), c => c.charCodeAt(0));
const json = text => JSON.parse(new TextDecoder().decode(decode(text)));

async function signingKey(team, kid, now) {
  const known = () => keys.team === team && keys.list.find(key => key.kid === kid);
  // An unknown key id is asked for at most once a minute.
  if (keys.team !== team || now - keys.at > KEYS_TTL_MS || (!known() && now - keys.at > 60e3)) {
    const response = await fetch(`${team}/cdn-cgi/access/certs`);
    if (!response.ok) throw new Error('certs');
    keys = { at: now, team, list: (await response.json()).keys || [] };
  }
  return known();
}

export async function signedIn(request, env, now = Date.now()) {
  if (!/^https:\/\/[a-z0-9-]+\.cloudflareaccess\.com$/.test(env.ACCESS_TEAM || '') || !env.ACCESS_AUD) return false;
  const token = request.headers.get('Cf-Access-Jwt-Assertion') || '';
  try {
    const [head, body, signature] = token.split('.');
    const { alg, kid } = json(head);
    const claims = json(body);
    if (alg !== 'RS256' || claims.iss !== env.ACCESS_TEAM || !(claims.exp * 1000 > now) || claims.nbf * 1000 > now + 60e3) return false;
    if (![].concat(claims.aud).includes(env.ACCESS_AUD) || !claims.email) return false;
    const jwk = await signingKey(env.ACCESS_TEAM, kid, now);
    if (!jwk) return false;
    const algorithm = { name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256' };
    const key = await crypto.subtle.importKey('jwk', jwk, algorithm, false, ['verify']);
    return await crypto.subtle.verify(algorithm, key, decode(signature), new TextEncoder().encode(`${head}.${body}`));
  } catch {
    return false;
  }
}

function headers(request, extra = {}) {
  const origin = request.headers.get('Origin');
  return {
    'Cache-Control': 'private, no-store', 'X-Robots-Tag': 'noindex', 'X-Content-Type-Options': 'nosniff', Vary: 'Origin',
    ...(VIEWERS.includes(origin) ? { 'Access-Control-Allow-Origin': origin, 'Access-Control-Allow-Credentials': 'true' } : {}),
    ...extra,
  };
}

async function cyclesOf(bucket, prefix, suffix) {
  const found = [];
  let cursor;
  do {
    const page = await bucket.list({ prefix, cursor });
    for (const { key } of page.objects) {
      const name = key.slice(prefix.length);
      if (/^\d{10}$/.test(name.slice(0, 10)) && name.slice(10) === suffix) found.push(name.slice(0, 10));
    }
    cursor = page.truncated ? page.cursor : undefined;
  } while (cursor);
  return found;
}

function range(text) {
  const match = /^bytes=(\d+)-(\d+)$/.exec(text || '');
  if (!match || Number(match[2]) < Number(match[1])) return null;
  return { offset: Number(match[1]), length: Number(match[2]) - Number(match[1]) + 1 };
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const answer = (status, value) => new Response(JSON.stringify(value), {
      status, headers: headers(request, { 'Content-Type': 'application/json; charset=utf-8' }) });
    if (request.method !== 'GET') return answer(405, { error: 'method' });
    if (!await signedIn(request, env)) return answer(403, { error: 'sign-in', version: VERSION });
    if (url.pathname === '/login') {
      // wn3=1 is what makes a browser ask for the forecasts at all; without it the viewer shows no trace of them.
      let back = null;
      try { back = new URL(url.searchParams.get('back')); } catch {}
      if (!back || !VIEWERS.includes(back.origin)) back = new URL(VIEWERS[0]);
      back.searchParams.set('wn3', '1');
      return Response.redirect(back.href, 302);
    }
    if (url.pathname === '/weathernext/index.json') {
      const [packs, grids] = await Promise.all([cyclesOf(env.PRIVATE, PACKS, '.json.gz'), cyclesOf(env.PRIVATE, GRIDS, '.bin')]);
      return answer(200, { version: VERSION, cycles: Object.fromEntries(packs.sort().map(cycle => [cycle, { grid: grids.includes(cycle) }])) });
    }
    if (url.pathname === '/weathernext/charts/index.json') {
      const object = await env.PRIVATE.get(`${CHARTS}index.json`);
      const { cycles } = object ? await object.json() : { cycles: {} };
      const drawn = Object.entries(cycles).filter(([, entry]) => Object.keys(entry.charts).length);
      return answer(200, { version: VERSION, cycles: Object.fromEntries(drawn.map(([cycle, entry]) => [cycle, entry.charts])),
        times: Object.fromEntries(drawn.filter(([, entry]) => entry.first_at)
          .map(([cycle, entry]) => [cycle, { first: entry.first_at, last: entry.last_at }])) });
    }
    const chart = CHART.exec(url.pathname);
    if (chart) {
      const object = await env.PRIVATE.get(CHARTS + chart[1]);
      if (!object) return answer(404, { error: 'chart' });
      // The browser of the person who signed in may keep a chart for a day; nothing in between may.
      return new Response(object.body, { headers: headers(request, {
        'Content-Type': 'image/webp', 'Content-Length': String(object.size), 'Cache-Control': 'private, max-age=86400' }) });
    }
    const match = OBJECT.exec(url.pathname);
    if (!match) return answer(404, { error: 'path' });
    const [, cycle, kind] = match;
    if (kind === 'json') {
      const object = await env.PRIVATE.get(`${PACKS}${cycle}.json.gz`);
      if (!object) return answer(404, { error: 'cycle' });
      return new Response(object.body.pipeThrough(new DecompressionStream('gzip')), {
        headers: headers(request, { 'Content-Type': 'application/json; charset=utf-8' }) });
    }
    const part = range(request.headers.get('Range'));
    if (request.headers.has('Range') && !part) return answer(416, { error: 'range' });
    const object = await env.PRIVATE.get(`${GRIDS}${cycle}.bin`, part ? { range: part } : {});
    if (!object) return answer(404, { error: 'cycle' });
    const binary = { 'Content-Type': 'application/octet-stream', 'Accept-Ranges': 'bytes' };
    if (!part) return new Response(object.body, { headers: headers(request, { ...binary, 'Content-Length': String(object.size) }) });
    const end = Math.min(part.offset + part.length, object.size);
    return new Response(object.body, { status: 206, headers: headers(request, {
      ...binary, 'Content-Range': `bytes ${part.offset}-${end - 1}/${object.size}`, 'Content-Length': String(end - part.offset) }) });
  },
};
