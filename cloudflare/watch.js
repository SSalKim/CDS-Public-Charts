// Stall alert for the site owner: late charts, stalled observations, refused R2 writes -> one Discord
// channel. A Worker of its own, so pasting it can never break the scheduler (worker.js), and on
// Cloudflare, so it still speaks when GitHub Actions does not. Setup: README.md, "Stall alert".
//
// It reads only small public status files on R2 and holds no model knowledge: which cycles are due,
// by when and with how many charts comes from the coordinator heartbeat (public_charts/watch_targets.py).
// One KV value keeps what is already reported, so a problem is told once and its end is told once.
const VERSION = "20261222-watch-v1";
const BASE = "https://cds.uzo1o1.party/";
const STATE_KEY = "state";
const MINUTE = 60 * 1000;
const HOUR = 60 * MINUTE;
// Runs follow each other within a minute. The scheduler cancels a silent run at 8-12 minutes, so a
// longer silence is one that did not heal by itself.
const PRODUCTION_SILENT_MS = 20 * MINUTE;
// ASOS arrives hourly at :15. Two missed fetches, or answers that stopped growing.
const OBS_FETCH_MS = 150 * MINUTE;
const OBS_COVERAGE_MS = 270 * MINUTE;
// A refusal has ended when no status file names it for this long (verify's full batch runs every 6 h).
const REFUSED_QUIET_MS = { charts: 2 * HOUR, guidance: 2 * HOUR, verify: 7 * HOUR, ingest: 13 * HOUR };
// The ingest stages a lead about every 34 s once KMA starts publishing a cycle.
const INGEST_STALL_MS = 45 * MINUTE;
const UNREADABLE_TICKS = 2;
const MAX_MESSAGE = 1900;
const WEBHOOK = /^https:\/\/(?:\w+\.)?discord(?:app)?\.com\/api\/webhooks\/\d+\/[\w-]+$/;
const JOBS = { charts: "일기도", guidance: "가이던스", verify: "검증·관측", ingest: "ECMWF 수신기" };

const time = value => { const at = Date.parse(value ?? ""); return Number.isFinite(at) ? at : null; };
const kst = at => new Date(at + 9 * HOUR).toISOString().slice(11, 16);
function duration(ms) {
  const minutes = Math.max(1, Math.round(ms / MINUTE));
  const hours = Math.floor(minutes / 60);
  return hours ? `${hours}시간${minutes % 60 ? ` ${minutes % 60}분` : ""}` : `${minutes}분`;
}
function runName(run) {
  const [model, cycle] = run.split("/");
  return `${model.toUpperCase()} ${Number(cycle.slice(4, 6))}/${Number(cycle.slice(6, 8))} ${cycle.slice(8)}Z`;
}

/** Problems visible in the status files: Map id -> {text, ended, quiet}. `ended` is the closing line. */
export function findProblems({ beat, manifest, verify, guidance, ingest }, now) {
  const problems = new Map();
  const loopAt = time(beat?.loop_at);
  const silent = loopAt !== null && now - loopAt >= PRODUCTION_SILENT_MS;
  if (silent) {
    problems.set("production", { text: `일기도 생산이 ${kst(loopAt)}부터 멈춰 있어요.`, ended: "일기도 생산이 다시 돌아요." });
  }
  for (const item of beat?.due ?? []) {
    const isIngest = item.run.startsWith("ingest/");
    const source = isIngest ? ingest?.[item.run.slice(7)] : manifest;
    if (source === undefined) continue;   // not read this time
    const done = isIngest ? (source?.leads?.length ?? 0) : (source?.runs?.[item.run]?.count ?? 0);
    const complete = isIngest ? source?.complete === true : done >= item.count;
    if (complete) continue;
    const progress = isIngest && done ? time(source.progress) : null;
    if (progress !== null && now - progress >= INGEST_STALL_MS) {
      const text = `ECMWF ${runName(item.run).slice(7)} 원자료 수신이`;
      problems.set(`late:${item.run}`, { text: `${text} ${kst(progress)}부터 멈춰 있어요. API허브 한도를 다 썼을 수도 있어요.`,
        ended: `${text} 다시 움직여요.` });
      continue;
    }
    const by = done === 0 && now >= time(item.first_by) ? item.first_by : now >= time(item.complete_by) ? item.complete_by : null;
    if (!by) continue;
    const name = isIngest ? `ECMWF ${runName(item.run).slice(7)} 원자료` : `${runName(item.run)} 일기도`;
    const amount = isIngest ? "" : ` (${item.count}장 중 ${done}장)`;
    problems.set(`late:${item.run}`, {
      text: done === 0 ? `${name}가 아직 하나도 없어요. 보통 늦어도 ${kst(time(by))}에는 시작해요.`
        : `${name}가 다 나오지 않았어요${amount}. 보통 늦어도 ${kst(time(by))}에는 끝나요.`,
      ended: done === 0 ? `${name}가 나오기 시작했어요.` : `${name}가 다 나왔어요.` });
  }
  const asos = Object.entries(verify?.obs?.asos ?? {}).sort(([a], [b]) => a < b ? 1 : -1)[0];
  if (asos) {
    const [day, record] = asos;
    const covered = Date.UTC(+day.slice(0, 4), +day.slice(4, 6) - 1, +day.slice(6, 8), record.hours - 1);
    const fetched = time(record.fetched_at);
    if (now - fetched >= OBS_FETCH_MS || now - covered >= OBS_COVERAGE_MS) {
      problems.set("obs", { text: `관측(ASOS)이 ${kst(covered)} 자료에서 멈춰 있어요.`, ended: "관측(ASOS)이 다시 들어와요." });
    }
  }
  const newestIngest = Object.entries(ingest ?? {}).sort(([a], [b]) => a < b ? 1 : -1)[0]?.[1];
  for (const [job, record] of Object.entries({ charts: beat, guidance, verify, ingest: newestIngest })) {
    for (const item of record?.refused ?? []) {
      const why = item.reason === "rule" ? "저장 규칙에 없는 이름이거나 너무 큰 파일" : `R2 응답: ${item.reason}`;
      problems.set(`refused:${job}:${item.family}`, { quiet: REFUSED_QUIET_MS[job],
        text: `${JOBS[job]} 작업이 R2에 ${item.family} 저장을 거절당했어요 (${why}).`,
        ended: `${item.family} 저장 거절이 ${duration(REFUSED_QUIET_MS[job])} 동안 없었어요.` });
    }
  }
  return { problems, silent };
}

/** Whether the files read this time can show that a reported problem ended. */
function judged(id, files) {
  const [kind, name] = id.split(":");
  if (kind === "production") return Boolean(files.beat);
  if (kind === "obs") return Boolean(files.verify);
  if (kind === "refused") return name === "ingest" || Boolean({ charts: files.beat, ...files }[name]);
  if (kind === "late") {
    if (!files.beat?.due) return false;
    return name.startsWith("ingest/") ? files.ingest?.[name.slice(7)] !== undefined || !files.beat.due.some(item => item.run === name)
      : Boolean(files.manifest);
  }
  return true;
}

/** Compare with what is already reported. Returns the next state and the lines to send. */
export function advance(previous, { problems, silent, files }, now) {
  const due = new Set((files.beat?.due ?? []).map(item => item.run));
  const open = {};
  const started = [], ended = [], dropped = [];
  for (const [id, problem] of problems) {
    const known = previous.open[id];
    // While production is silent every model turns late for the same reason: one line is enough.
    if (!known && silent && id.startsWith("late:")) continue;
    if (!known) started.push(problem.text);
    open[id] = { since: known?.since ?? now, seen: now, ended: problem.ended, ...(problem.quiet ? { quiet: problem.quiet } : {}) };
  }
  for (const [id, known] of Object.entries(previous.open)) {
    if (open[id]) continue;
    if (!judged(id, files) || (known.quiet && now - known.seen < known.quiet)) { open[id] = known; continue; }
    if (id.startsWith("late:") && !due.has(id.slice(5))) {
      dropped.push(`${runName(id.slice(5).replace("ingest/", "ecmwf/"))} 일기도는 끝내 다 채워지지 않았어요.`);
    } else {
      ended.push(`${known.ended} (${duration(now - known.since)} 만)`);
    }
  }
  return { state: { ...previous, open, tick: now }, started, ended, dropped };
}

export function compose(started, ended = [], dropped = []) {
  const part = (title, lines) => lines.length ? `${title}\n${lines.map(line => `- ${line}`).join("\n")}` : "";
  const text = [part("🔴 **CDS에 문제가 생겼어요**", started), part("🟢 **풀렸어요**", ended),
    part("⚪ **30시간이 지나 그만 지켜봐요**", dropped)].filter(Boolean).join("\n\n");
  return text.length > MAX_MESSAGE ? `${text.slice(0, MAX_MESSAGE)}\n…` : text;
}

export function createWatch(fetcher = (...args) => fetch(...args), now = () => Date.now()) {
  // undefined: could not be read; null: the object does not exist.
  async function read(key) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 8000);
    try {
      const response = await fetcher(`${BASE}${key}?cb=${now()}`, { signal: controller.signal,
        headers: { "User-Agent": "cds-cloudflare-watch", "Cache-Control": "no-cache" } });
      if (response.status === 404) return null;
      return response.ok ? JSON.parse(await response.text()) : undefined;
    } catch {
      return undefined;
    } finally {
      clearTimeout(timer);
    }
  }

  async function send(env, text, quiet) {
    // The URL is the secret: it never reaches a log line or an error message.
    let status = 0;
    try {
      const response = await fetcher(env.DISCORD_WEBHOOK_URL, { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content: text, allowed_mentions: { parse: [] }, ...(quiet ? { flags: 4096 } : {}) }) });
      status = response.status;
    } catch { /* status 0 */ }
    if (status < 200 || status > 299) throw new Error(`Discord did not accept the alert (HTTP ${status})`);
  }

  async function tick(env) {
    if (!env.WATCH_KV) throw new Error("Missing KV binding WATCH_KV");
    if (!WEBHOOK.test(env.DISCORD_WEBHOOK_URL ?? "")) throw new Error("DISCORD_WEBHOOK_URL is missing or not a Discord webhook");
    const at = now();
    const saved = await env.WATCH_KV.get(STATE_KEY, "json");
    const previous = { open: {}, unreadable: 0, ...saved };
    const [beat, manifest, verify, guidance] = await Promise.all(
      ["status/coordinator.json", "manifest/index.json", "verify/index.json", "meteogram/index.json"].map(read));
    const ingest = {};
    for (const item of beat?.due ?? []) {
      // Before its first limit there is nothing to judge.
      if (!item.run.startsWith("ingest/") || at < time(item.first_by)) continue;
      ingest[item.run.slice(7)] = await read(`stage/ecmwf/${item.run.slice(7)}/done.json`);
    }
    const files = { beat, manifest, verify, guidance, ingest };
    const { problems, silent } = findProblems(files, at);
    const unreadable = !beat || !manifest ? previous.unreadable + 1 : 0;
    if (unreadable >= UNREADABLE_TICKS) {
      problems.set("unreadable", { text: "R2에 있는 상태 파일을 읽지 못하고 있어요. 사이트 그림도 안 보일 수 있어요.",
        ended: "R2 상태 파일을 다시 읽을 수 있어요." });
    }
    const { state, started, ended, dropped } = advance({ ...previous, unreadable }, { problems, silent, files }, at);
    if (!saved) {
      const text = started.length ? compose(started) : "";
      await send(env, `CDS 알림이 연결됐어요.${text ? `\n\n${text}` : " 지금은 문제가 없어요."}`, false);
    } else if (started.length || ended.length || dropped.length) {
      await send(env, compose(started, ended, dropped), !started.length);
    }
    // Saved only after Discord accepted, so a failed send is tried again at the next tick.
    await env.WATCH_KV.put(STATE_KEY, JSON.stringify(state));
    return { started: started.length, ended: ended.length, open: Object.keys(state.open).length };
  }

  return {
    tick,
    async fetch(request, env) {
      const state = await env.WATCH_KV?.get(STATE_KEY, "json");
      return Response.json({ service: "cds-watch", version: VERSION,
        last_tick: state?.tick ? new Date(state.tick).toISOString() : null, open: Object.keys(state?.open ?? {}).length });
    },
    async scheduled(event, env) {
      const result = await tick(env);
      console.log(JSON.stringify({ event: "watch_tick", version: VERSION, ...result }));
    }
  };
}

const watch = createWatch();
export default { fetch: watch.fetch, scheduled: watch.scheduled };
