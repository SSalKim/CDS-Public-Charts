import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const source = await readFile(new URL("../cloudflare/worker.js", import.meta.url), "utf8");
const { createDispatcher, inEnsembleWindow, weathernextTargets } = await import(`data:text/javascript;base64,${Buffer.from(source).toString("base64")}`);
const env = { GITHUB_TOKEN: "private-github-token", MANUAL_TRIGGER_TOKEN: "private-trigger-token" };

function fixture(handler = () => null) {
  const calls = [];
  const dispatcher = createDispatcher(async (url, options) => {
    calls.push({ url, ...options });
    const response = handler(url, options, calls.length);
    return response ?? (options.method === "POST" ? new Response(null, { status: 204 })
      : Response.json({ workflow_runs: [] }));
  });
  return { dispatcher, calls };
}

test("chart dispatch uses the new repo, real production and no fixed cycle", async () => {
  const { dispatcher, calls } = fixture();
  const result = await dispatcher.runTarget("charts", env);
  assert.equal(result.ok, true);
  assert.equal(calls.filter(call => call.method === "GET").length, 6);
  const post = calls.at(-1);
  assert.match(post.url, /SSalKim\/CDS-Public-Charts\/actions\/workflows\/public_charts.yml\/dispatches$/);
  assert.deepEqual(JSON.parse(post.body), { ref: "main", inputs: {
    dry_run: false, runner_mode: "auto", model: "all", max_leads: "2", force: false
  } });
  assert.equal(post.headers["Content-Type"], "application/json");
});

for (const status of ["in_progress", "queued", "waiting", "pending", "requested"]) {
  test(`chart ${status} run prevents duplicate dispatch`, async () => {
    const { dispatcher, calls } = fixture(url => new URL(url).searchParams.get("status") === status
      ? Response.json({ workflow_runs: [{ id: 42, status }] }) : null);
    const result = await dispatcher.runTarget("charts", env);
    assert.equal(result.ok, true);
    assert.equal(result.skipped, true);
    assert.equal(result.run_status, status);
    assert(!calls.some(call => call.method === "POST"));
  });
}

const NOW = Date.UTC(2026, 10, 24, 8, 30);
function handoffFixture(runs, recent = []) {
  const calls = [];
  const dispatcher = createDispatcher(async (url, options) => {
    calls.push({ url, ...options });
    if (options.method === "POST") return new Response(null, { status: 204 });
    const status = new URL(url).searchParams.get("status");
    if (!status) return Response.json({ workflow_runs: recent });
    return Response.json({ workflow_runs: runs[status] ? [runs[status]] : [] });
  }, () => NOW);
  return { dispatcher, calls };
}
const startedMinutesAgo = minutes => new Date(NOW - minutes * 60000).toISOString();

test("a run going for fifteen minutes gets the next run queued behind it", async () => {
  const { dispatcher, calls } = handoffFixture({
    in_progress: { id: 42, status: "in_progress", run_started_at: startedMinutesAgo(16) } });
  const result = await dispatcher.runTarget("charts", env);
  assert.equal(result.ok, true);
  assert.equal(result.skipped, false);
  assert.equal(result.behind_run_id, 42);
  assert.equal(calls.filter(call => call.method === "GET").length, 6);
  assert.equal(calls.filter(call => call.method === "POST").length, 1);
});

test("a young run, an unreadable start time or an already waiting run prevents the handoff", async () => {
  for (const runs of [
    { in_progress: { id: 42, status: "in_progress", run_started_at: startedMinutesAgo(14) } },
    { in_progress: { id: 42, status: "in_progress" } },
    { in_progress: { id: 42, status: "in_progress", run_started_at: "not a time" } },
    { in_progress: { id: 42, status: "in_progress", run_started_at: startedMinutesAgo(30) },
      pending: { id: 43, status: "pending" } },
    { in_progress: { id: 42, status: "in_progress", run_started_at: startedMinutesAgo(30) },
      queued: { id: 44, status: "queued" } }]) {
    const { dispatcher, calls } = handoffFixture(runs);
    const result = await dispatcher.runTarget("charts", env);
    assert.equal(result.skipped, true, JSON.stringify(runs));
    assert(!calls.some(call => call.method === "POST"));
  }
});

test("a run dispatched moments ago that the status lists do not show yet prevents another", async () => {
  const active = { in_progress: { id: 42, status: "in_progress", run_started_at: startedMinutesAgo(30) } };
  const created = minutes => new Date(NOW - minutes * 60000).toISOString();
  for (const [recent, dispatched] of [
    [[{ id: 43, status: "pending", created_at: created(1) }], false],
    [[{ id: 43, status: "queued", created_at: created(2.5) }], false],
    [[{ id: 43, status: "pending", created_at: created(4) }], true],
    [[{ id: 41, status: "completed", created_at: created(1) }], true],
    [[{ id: 42, status: "in_progress", created_at: created(1) }], true]]) {
    const { dispatcher, calls } = handoffFixture(active, recent);
    const result = await dispatcher.runTarget("charts", env);
    assert.equal(calls.some(call => call.method === "POST"), dispatched, JSON.stringify(recent));
    if (!dispatched) assert.equal(result.reason, "A chart run was dispatched moments ago");
  }
});

test("an unreadable recent-run list fails closed", async () => {
  const { dispatcher, calls } = fixture(url => new URL(url).searchParams.get("status") ? null
    : new Response("private upstream error", { status: 500 }));
  const result = await dispatcher.runTarget("charts", env);
  assert.equal(result.skipped, true);
  assert(!calls.some(call => call.method === "POST"));
  assert(!JSON.stringify(result).includes("private"));
});

for (const code of [401, 403, 404, 429, 500, 503]) {
  test(`status HTTP ${code} fails closed`, async () => {
    const { dispatcher, calls } = fixture(() => new Response("private upstream error", { status: code }));
    const result = await dispatcher.runTarget("charts", env);
    assert.equal(result.ok, false);
    assert.equal(result.skipped, true);
    assert.equal(calls.length, code >= 500 ? 2 : 1);
    assert(!calls.some(call => call.method === "POST"));
    assert(!JSON.stringify(result).includes("private"));
  });
}

test("only the verified empty queued benchmark record is ignored", async () => {
  const { dispatcher, calls } = fixture(url => new URL(url).searchParams.get("status") === "queued"
    ? Response.json({ workflow_runs: [{ id: 43883299059, status: "queued" }] }) : null);
  assert.equal((await dispatcher.runTarget("charts", env)).skipped, false);
  assert(calls.some(call => call.method === "POST"));
});

test("a real queued run behind the empty record still prevents dispatch", async () => {
  const { dispatcher, calls } = fixture(url => new URL(url).searchParams.get("status") === "queued"
    ? Response.json({ workflow_runs: [{ id: 43883299059 }, { id: 43 }] }) : null);
  const result = await dispatcher.runTarget("charts", env);
  assert.equal(result.skipped, true);
  assert.equal(result.run_id, 43);
  assert(!calls.some(call => call.method === "POST"));
  assert.equal(new URL(calls.at(-1).url).searchParams.get("per_page"), "2");
});

test("the same benchmark ID is not ignored if it actually starts", async () => {
  const { dispatcher, calls } = fixture(url => new URL(url).searchParams.get("status") === "in_progress"
    ? Response.json({ workflow_runs: [{ id: 43883299059, status: "in_progress" }] }) : null);
  assert.equal((await dispatcher.runTarget("charts", env)).skipped, true);
  assert(!calls.some(call => call.method === "POST"));
});

test("malformed JSON and transport errors never trigger charts", async () => {
  for (const failure of [() => new Response("not json"), () => Response.json({}),
    () => { throw new Error("private transport detail"); }]) {
    const { dispatcher, calls } = fixture(failure);
    const result = await dispatcher.runTarget("charts", env);
    assert.equal(result.ok, false);
    assert(!calls.some(call => call.method === "POST"));
    assert(!JSON.stringify(result).includes("private"));
  }
});

test("one transient GET failure can recover", async () => {
  const { dispatcher, calls } = fixture((url, options, count) => count === 1
    ? new Response("Unavailable", { status: 503 }) : null);
  assert.equal((await dispatcher.runTarget("charts", env)).ok, true);
  assert.equal(calls.length, 8);
});

test("VTG keeps original CDS dispatch without new busy filtering", async () => {
  const { dispatcher, calls } = fixture();
  assert.equal((await dispatcher.runTarget("vtg", env)).ok, true);
  assert.equal(calls.length, 1);
  assert.match(calls[0].url, /SSalKim\/CDS\/actions\/workflows\/vtg.yml\/dispatches$/);
  assert.deepEqual(JSON.parse(calls[0].body), { ref: "main" });
});

test("numeric workflow inputs are serialized as strings accepted by GitHub", async () => {
  const { dispatcher, calls } = fixture((url, options) => {
    if (options.method !== "POST") return null;
    const input = JSON.parse(options.body).inputs.max_leads;
    return typeof input === "string" ? new Response(null, { status: 204 })
      : Response.json({ message: "Invalid value for input 'max_leads'" }, { status: 422 });
  });
  assert.equal((await dispatcher.runTarget("charts", env)).ok, true);
  assert.equal(JSON.parse(calls.at(-1).body).inputs.max_leads, "2");
});

test("failed or ambiguous POSTs are never retried", async () => {
  for (const failure of [() => new Response("private", { status: 503 }),
    () => { throw new Error("private"); }]) {
    const { dispatcher, calls } = fixture(failure);
    const result = await dispatcher.runTarget("vtg", env);
    assert.equal(result.ok, false);
    assert.equal(calls.length, 1);
    assert(!JSON.stringify(result).includes("private"));
  }
});

test("charts run every minute and VTG retains six independent hourly ticks", async () => {
  for (let minute = 0; minute < 60; minute += 1) {
    const { dispatcher, calls } = fixture();
    const pending = [];
    dispatcher.scheduled({ scheduledTime: Date.UTC(2026, 10, 17, 0, minute), cron: "* * * * *" },
      env, { waitUntil: task => pending.push(task) });
    if (minute % 10 === 9) {
      dispatcher.scheduled({ scheduledTime: Date.UTC(2026, 10, 17, 0, minute), cron: "9,19,29,39,49,59 * * * *" },
        env, { waitUntil: task => pending.push(task) });
    }
    await Promise.all(pending);
    const posts = calls.filter(call => call.method === "POST");
    assert.equal(posts.filter(call=>call.url.includes("/CDS-Public-Charts/")).length,1);
    assert.equal(posts.filter(call=>call.url.includes("/CDS/")).length,minute % 10 === 9 ? 1 : 0);
    assert(!calls.some(call => call.url.includes("/GDM/") || call.url.includes("dmdw")));
  }
});

test("old chart trigger remains usable during code-first deployment", async () => {
  const { dispatcher, calls } = fixture();
  const pending = [];
  dispatcher.scheduled({scheduledTime:Date.UTC(2026,10,17,0,3),cron:"3,13,23,33,43,53 * * * *"},
    env,{waitUntil:task=>pending.push(task)});
  await Promise.all(pending);
  assert.equal(calls.filter(call=>call.method==="POST").length,1);
  assert(calls.at(-1).url.includes("/CDS-Public-Charts/"));
});

for (const cron of ["*/1 * * * *", "0-59 * * * *", "0-59/1 * * * *", "  */1   * *\t* *  "]) {
  test(`equivalent every-minute expression routes charts: ${JSON.stringify(cron)}`, async () => {
    const { dispatcher, calls } = fixture();
    const pending = [];
    dispatcher.scheduled({scheduledTime:Date.UTC(2026,10,17,0,9),cron},env,
      {waitUntil:task=>pending.push(task)});
    await Promise.all(pending);
    assert.equal(calls.filter(call=>call.method==="POST").length,1);
    assert(calls.at(-1).url.includes("/CDS-Public-Charts/"));
    assert(!calls.some(call=>call.url.includes("/CDS/")));
  });
}

test("step-one minute expression also respects duplicate-run protection", async () => {
  const {dispatcher,calls}=fixture(()=>Response.json({workflow_runs:[{id:42,status:"in_progress"}]}));
  const pending=[];
  dispatcher.scheduled({scheduledTime:Date.UTC(2026,10,17,0,9),cron:"*/1 * * * *"},env,
    {waitUntil:task=>pending.push(task)});
  await Promise.all(pending);
  assert.equal(calls.length,1);
  assert.equal(calls[0].method,"GET");
});

test("unrecognized expressions leave a diagnostic without credentials", () => {
  const {dispatcher,calls}=fixture();
  const logs=[];
  const original=console.warn;
  try {
    console.warn=line=>logs.push(JSON.parse(line));
    dispatcher.scheduled({scheduledTime:Date.UTC(2026,10,17,0,9),cron:"unknown"},env,{waitUntil(){}});
  } finally { console.warn=original; }
  assert.equal(calls.length,0);
  assert.equal(logs.length,1);
  assert.equal(logs[0].reason,"Unrecognized cron expression");
  assert(!JSON.stringify(logs).includes(env.GITHUB_TOKEN));
});

test("unknown and retired trigger expressions never dispatch", async () => {
  const {dispatcher,calls}=fixture();
  const pending=[];
  for(const cron of ["test","5,15,25,35,45,55 * * * *","3-53/10,5-55/10,9-59/10 * * * *"]){
    dispatcher.scheduled({scheduledTime:Date.UTC(2026,10,17,0,9),cron},env,{waitUntil:task=>pending.push(task)});
  }
  await Promise.all(pending);
  assert.equal(calls.length,0);
});

test("a full hour of one-minute ticks with active production never creates another run", async () => {
  const {dispatcher,calls}=fixture(()=>Response.json({workflow_runs:[{id:42,status:"in_progress"}]}));
  for(let minute=0;minute<60;minute++){
    const pending=[];
    dispatcher.scheduled({scheduledTime:Date.UTC(2026,10,17,0,minute),cron:"* * * * *"},
      env,{waitUntil:task=>pending.push(task)});
    await Promise.all(pending);
  }
  assert.equal(calls.length,60);
  assert(!calls.some(call=>call.method==="POST"));
});

test("scheduled errors are visible without credentials in logs", async () => {
  const { dispatcher } = fixture(() => new Response("private", { status: 403 }));
  const pending = [];
  dispatcher.scheduled({ scheduledTime: Date.UTC(2026, 10, 16, 0, 3), cron: "* * * * *" },
    env, { waitUntil: task => pending.push(task) });
  await assert.rejects(pending[0], error => {
    assert.match(error.message, /\[charts\] HTTP 403: Workflow status unavailable/);
    assert(!error.message.includes(env.GITHUB_TOKEN));
    assert(!error.message.includes(env.MANUAL_TRIGGER_TOKEN));
    assert(!error.message.includes("private"));
    return true;
  });
});

test("scheduled dispatch failures identify the VTG target and HTTP code", async () => {
  const { dispatcher } = fixture(() => new Response("private upstream detail", { status: 404 }));
  const pending = [];
  dispatcher.scheduled({ scheduledTime: Date.UTC(2026, 10, 16, 0, 9), cron: "9,19,29,39,49,59 * * * *" },
    env, { waitUntil: task => pending.push(task) });
  await assert.rejects(pending[0], /\[vtg\] HTTP 404: GitHub dispatch failed/);
});

test("scheduled missing-secret error is distinguishable without making a request", async () => {
  const { dispatcher, calls } = fixture();
  const pending = [];
  dispatcher.scheduled({ scheduledTime: Date.UTC(2026, 10, 16, 0, 3), cron: "* * * * *" },
    {}, { waitUntil: task => pending.push(task) });
  await assert.rejects(pending[0], /\[charts\] no HTTP request sent: Missing GITHUB_TOKEN secret/);
  assert.equal(calls.length, 0);
});

test("scheduled transport errors never expose raw exceptions", async () => {
  const { dispatcher } = fixture(() => { throw new Error("private transport detail"); });
  const pending = [];
  dispatcher.scheduled({ scheduledTime: Date.UTC(2026, 10, 16, 0, 3), cron: "* * * * *" },
    env, { waitUntil: task => pending.push(task) });
  await assert.rejects(pending[0], error => {
    assert.match(error.message, /\[charts\] network\/response error/);
    assert(!error.message.includes("private"));
    return true;
  });
});

test("health endpoint and retired manual URLs never call GitHub", async () => {
  const { dispatcher, calls } = fixture();
  const health = await dispatcher.fetch(new Request("https://worker.example/"), env);
  assert.equal(health.status, 200);
  const status=await health.json();
  assert.equal(status.version, "20261229-ensemble-v10");
  assert.deepEqual(status.crons,{charts:"*/1 * * * *",vtg:"9,19,29,39,49,59 * * * *",meteogram:"4,14,24,34,44,54 * * * *"});
  for (const target of ["gdm", "gdm-check", "dmdw"]) {
    assert.equal((await dispatcher.fetch(new Request(`https://worker.example/?target=${target}`), env)).status, 410);
  }
  assert.equal(calls.length, 0);
});

test("manual dispatch requires POST and a separate secret", async () => {
  const { dispatcher, calls } = fixture();
  const url = "https://worker.example/?target=charts";
  assert.equal((await dispatcher.fetch(new Request(url), env)).status, 405);
  assert.equal((await dispatcher.fetch(new Request(url, { method: "POST" }), { GITHUB_TOKEN: env.GITHUB_TOKEN })).status, 503);
  assert.equal((await dispatcher.fetch(new Request(url, { method: "POST" }), env)).status, 401);
  assert.equal(calls.length, 0);
});

test("manual cds alias and both/all route only to the two active workflows", async () => {
  for (const [target, count] of [["cds", 1], ["vtg", 1], ["charts", 1], ["both", 2], ["all", 2]]) {
    const { dispatcher, calls } = fixture();
    const request = new Request(`https://worker.example/?target=${target}`, {
      method: "POST", headers: { Authorization: `Bearer ${env.MANUAL_TRIGGER_TOKEN}` }
    });
    assert.equal((await dispatcher.fetch(request, env)).status, 200);
    assert.equal(calls.filter(call => call.method === "POST").length, count);
    assert(!JSON.stringify(calls).includes("/GDM/"));
  }
});

test("missing GitHub token and unknown targets never make requests", async () => {
  const { dispatcher, calls } = fixture();
  assert.equal((await dispatcher.runTarget("charts", {})).ok, false);
  assert.equal((await dispatcher.runTarget("vtg", {})).ok, false);
  assert.equal((await dispatcher.runTarget("gdm", env)).ok, false);
  assert.equal((await dispatcher.fetch(new Request("https://worker.example/?target=unknown"), env)).status, 400);
  assert.equal(calls.length, 0);
});

test("a queued run stuck for hours no longer blocks dispatch", async () => {
  const { dispatcher } = fixture(url => new URL(url).searchParams.get("status") === "queued"
    ? Response.json({ workflow_runs: [{ id: 44, status: "queued",
      created_at: new Date(Date.now() - 3 * 60 * 60 * 1000).toISOString() }] }) : null);
  assert.equal((await dispatcher.runTarget("charts", env)).skipped, false);
});

function watchdogFixture({ startedMinutes = 20, beat, beatStatus = 200, attempt = 1, waiting = null }) {
  const calls = [];
  const run = { id: 42, status: "in_progress", run_attempt: attempt, run_started_at: startedMinutesAgo(startedMinutes) };
  const dispatcher = createDispatcher(async (url, options) => {
    calls.push({ url, ...options });
    if (url.startsWith("https://cds.uzo1o1.party/")) {
      if (beat === undefined) return new Response("missing", { status: 404 });
      return new Response(typeof beat === "string" ? beat : JSON.stringify(beat), { status: beatStatus });
    }
    if (options.method === "POST") return new Response(null, { status: /cancel$/.test(url) ? 202 : 204 });
    const status = new URL(url).searchParams.get("status");
    if (!status) return Response.json({ workflow_runs: [] });
    if (status === "in_progress") return Response.json({ workflow_runs: [run] });
    if (waiting && status === waiting.status) return Response.json({ workflow_runs: [waiting] });
    return Response.json({ workflow_runs: [] });
  }, () => NOW);
  return { dispatcher, calls };
}
const beatMinutesAgo = (minutes, extra = {}) => ({ schema: 1, run_id: 42, attempt: 1,
  loop_at: new Date(NOW - minutes * 60000).toISOString(), ...extra });

test("a run whose heartbeat stopped eight minutes ago is cancelled instead of dispatched behind", async () => {
  const { dispatcher, calls } = watchdogFixture({ beat: beatMinutesAgo(9) });
  const result = await dispatcher.runTarget("charts", env);
  assert.equal(result.ok, true);
  assert.equal(result.watchdog, "cancel");
  assert.equal(result.heartbeat_age_seconds, 540);
  const posts = calls.filter(call => call.method === "POST");
  assert.equal(posts.length, 1);
  assert.match(posts[0].url, /SSalKim\/CDS-Public-Charts\/actions\/runs\/42\/cancel$/);
  const probe = calls.find(call => call.url.startsWith("https://cds.uzo1o1.party/"));
  assert.match(probe.url, /^https:\/\/cds\.uzo1o1\.party\/status\/coordinator\.json\?cb=\d+$/);
  assert.equal(probe.headers.Authorization, undefined);
});

test("after twelve silent minutes the run is force-cancelled", async () => {
  // A later attempt of the same run, with the next run already waiting behind it.
  const { dispatcher, calls } = watchdogFixture({ beat: beatMinutesAgo(13, { attempt: 2 }), attempt: 2,
    waiting: { id: 43, status: "pending" } });
  const result = await dispatcher.runTarget("charts", env);
  assert.equal(result.watchdog, "force-cancel");
  const posts = calls.filter(call => call.method === "POST");
  assert.equal(posts.length, 1);
  assert.match(posts[0].url, /\/actions\/runs\/42\/force-cancel$/);
});

test("a fresh, foreign, missing or unreadable heartbeat or a young run never cancels", async () => {
  for (const options of [
    { beat: beatMinutesAgo(7) },
    { beat: beatMinutesAgo(30, { run_id: 41 }) },
    { beat: beatMinutesAgo(30, { attempt: 2 }) },
    { beat: beatMinutesAgo(30, { loop_at: "not a time" }) },
    { beat: "not json" },
    { beat: beatMinutesAgo(30), beatStatus: 500 },
    {},
    { beat: beatMinutesAgo(30), startedMinutes: 9 }]) {
    const { dispatcher, calls } = watchdogFixture(options);
    const result = await dispatcher.runTarget("charts", env);
    assert.equal(result.watchdog, undefined, JSON.stringify(options));
    assert(!calls.some(call => call.method === "POST" && /cancel$/.test(call.url)), JSON.stringify(options));
  }
});

test("a failed cancel request is reported", async () => {
  const calls = [];
  const run = { id: 42, status: "in_progress", run_attempt: 1, run_started_at: startedMinutesAgo(20) };
  const dispatcher = createDispatcher(async (url, options) => {
    calls.push({ url, ...options });
    if (url.startsWith("https://cds.uzo1o1.party/")) return Response.json(beatMinutesAgo(9));
    if (options.method === "POST") return new Response("no", { status: 403 });
    const status = new URL(url).searchParams.get("status");
    return Response.json({ workflow_runs: status === "in_progress" ? [run] : [] });
  }, () => NOW);
  const result = await dispatcher.runTarget("charts", env);
  assert.equal(result.ok, false);
  assert.equal(result.status, 403);
  assert.equal(result.reason, "Silent chart run: cancel failed");
});

test("meteogram collect dispatches on its own ten-minute trigger", async () => {
  const { dispatcher, calls } = fixture();
  const pending = [];
  dispatcher.scheduled({ cron: "4,14,24,34,44,54 * * * *" }, env, { waitUntil: task => pending.push(task) });
  await Promise.all(pending);
  const posts = calls.filter(call => call.method === "POST");
  assert.equal(posts.length, 1);
  assert.match(posts[0].url, /CDS-Public-Charts\/actions\/workflows\/meteogram.yml\/dispatches$/);
  assert.deepEqual(JSON.parse(posts[0].body), { ref: "main", inputs: { command: "collect", dry_run: false } });
});

test("a waiting meteogram run, on any branch, prevents another dispatch", async () => {
  for (const status of ["queued", "pending", "waiting", "requested"]) {
    const { dispatcher, calls } = fixture((url, options) => options.method === "POST" ? null
      : Response.json({ workflow_runs: [
        { id: 6, status: "in_progress", head_branch: "main", created_at: new Date().toISOString() },
        { id: 7, status, head_branch: "claude/x", created_at: new Date().toISOString() }] }));
    const result = await dispatcher.runTarget("meteogram", env);
    assert.equal(result.skipped, true, status);
    assert.equal(result.run_id, 7);
    assert(!calls.some(call => call.method === "POST"));
  }
});

test("a running meteogram run with none waiting gets one more run queued behind it", async () => {
  const { dispatcher, calls } = fixture((url, options) => options.method === "POST" ? null
    : Response.json({ workflow_runs: [{ id: 9, status: "in_progress", created_at: new Date().toISOString() }] }));
  const result = await dispatcher.runTarget("meteogram", env);
  assert.equal(result.skipped, false);
  assert.equal(result.behind_run_id, 9);
  assert.equal(calls.filter(call => call.method === "POST").length, 1);
});

test("a meteogram run stuck unstarted for hours or an unreadable list behave like charts", async () => {
  const old = new Date(Date.now() - 3 * 60 * 60 * 1000).toISOString();
  let { dispatcher, calls } = fixture((url, options) => options.method === "POST" ? null
    : Response.json({ workflow_runs: [{ id: 8, status: "queued", created_at: old }] }));
  assert.equal((await dispatcher.runTarget("meteogram", env)).skipped, false);
  ({ dispatcher, calls } = fixture((url, options) => options.method === "POST" ? null
    : new Response("x", { status: 500 })));
  const result = await dispatcher.runTarget("meteogram", env);
  assert.equal(result.ok, false);
  assert(!calls.some(call => call.method === "POST"));
});

test("verify obs rides the meteogram trigger once an hour, at minute 14", async () => {
  for (const [minute, expected] of [[14, ["meteogram.yml", "verify.yml"]], [24, ["meteogram.yml"]]]) {
    const { dispatcher, calls } = fixture();
    const pending = [];
    dispatcher.scheduled({ cron: "4,14,24,34,44,54 * * * *", scheduledTime: Date.UTC(2026, 11, 19, 5, minute) },
      env, { waitUntil: task => pending.push(task) });
    await Promise.all(pending);
    const posts = calls.filter(call => call.method === "POST" && !call.body.includes("weathernext")
      && !call.url.includes("ensemble.yml"));
    assert.deepEqual(posts.map(post => post.url.match(/workflows\/([^/]+)\/dispatches$/)[1]), expected);
    if (minute === 14) {
      assert.deepEqual(JSON.parse(posts[1].body), { ref: "main", inputs: { command: "obs", dry_run: false } });
    }
  }
});

test("any unfinished verify run prevents a verify obs dispatch", async () => {
  const { dispatcher, calls } = fixture((url, options) => options.method === "POST" ? null
    : Response.json({ workflow_runs: [{ id: 9, status: "queued", created_at: new Date().toISOString() }] }));
  const result = await dispatcher.runTarget("verify-obs", env);
  assert.equal(result.skipped, true);
  assert.equal(result.reason, "A verify run is already active or waiting");
  assert.match(calls[0].url, /verify.yml\/runs/);
  assert(!calls.some(call => call.method === "POST"));
});

test("ecmwf ingest rides the meteogram trigger only in the APIHUB publication windows", async () => {
  for (const [hour, minute, expected] of [[5, 24, ["meteogram.yml"]], [5, 34, ["meteogram.yml", "ecmwf_ingest.yml"]],
    [8, 24, ["meteogram.yml", "ecmwf_ingest.yml"]], [8, 34, ["meteogram.yml"]],
    [17, 44, ["meteogram.yml", "ecmwf_ingest.yml"]], [12, 4, ["meteogram.yml"]]]) {
    const { dispatcher, calls } = fixture();
    const pending = [];
    dispatcher.scheduled({ cron: "4,14,24,34,44,54 * * * *", scheduledTime: Date.UTC(2026, 11, 19, hour, minute) },
      env, { waitUntil: task => pending.push(task) });
    await Promise.all(pending);
    const posts = calls.filter(call => call.method === "POST" && !call.body.includes("weathernext")
      && !call.url.includes("ensemble.yml"));
    assert.deepEqual(posts.map(post => post.url.match(/workflows\/([^/]+)\/dispatches$/)[1]), expected, `${hour}:${minute}`);
    if (expected.length > 1) {
      assert.deepEqual(JSON.parse(posts[1].body), { ref: "main", inputs: { dry_run: false, minutes: "55" } });
    }
  }
});

test("a waiting ecmwf ingest run prevents another and a running one gets one queued behind it", async () => {
  let { dispatcher, calls } = fixture((url, options) => options.method === "POST" ? null
    : Response.json({ workflow_runs: [{ id: 3, status: "queued", created_at: new Date().toISOString() }] }));
  let result = await dispatcher.runTarget("ecmwf-ingest", env);
  assert.equal(result.skipped, true);
  assert.match(calls[0].url, /ecmwf_ingest.yml\/runs/);
  ({ dispatcher, calls } = fixture((url, options) => options.method === "POST" ? null
    : Response.json({ workflow_runs: [{ id: 4, status: "in_progress", created_at: new Date().toISOString() }] })));
  result = await dispatcher.runTarget("ecmwf-ingest", env);
  assert.equal(result.skipped, false);
  assert.equal(result.behind_run_id, 4);
});

test("the ensemble charts ride the meteogram trigger from 5 h 50 to 10 h after 00/12 UTC", async () => {
  for (const [hour, minute, expected] of [[5, 44, false], [5, 54, true], [9, 54, true], [10, 4, false], [17, 44, false],
    [17, 54, true], [21, 54, true], [22, 4, false], [0, 14, false]]) {
    assert.equal(inEnsembleWindow(Date.UTC(2026, 11, 29, hour, minute)), expected, `${hour}:${minute}`);
    const { dispatcher, calls } = fixture();
    const pending = [];
    dispatcher.scheduled({ cron: "4,14,24,34,44,54 * * * *", scheduledTime: Date.UTC(2026, 11, 29, hour, minute) },
      env, { waitUntil: task => pending.push(task) });
    await Promise.all(pending);
    const posts = calls.filter(call => call.method === "POST" && call.url.includes("ensemble.yml"));
    assert.deepEqual(posts.map(post => JSON.parse(post.body)), expected ? [{ ref: "main", inputs: { dry_run: false } }] : []);
  }
  assert.equal(inEnsembleWindow(undefined), false);
});

test("an unfinished ensemble run prevents another", async () => {
  const { dispatcher, calls } = fixture((url, options) => options.method === "POST" ? null
    : Response.json({ workflow_runs: [{ id: 8, status: "in_progress", created_at: new Date().toISOString() }] }));
  const result = await dispatcher.runTarget("ensemble", env);
  assert.equal(result.reason, "An ensemble run is already active or waiting");
  assert(!calls.some(call => call.method === "POST"));
});

test("weathernext rides every meteogram tick while a run is due and one an hour otherwise", async () => {
  const both = ["weathernext", "weathernext-daily"];
  for (const [hour, minute, expected] of [[6, 24, []], [6, 34, both], [7, 4, both], [9, 54, both], [10, 4, []],
    [10, 34, both], [12, 44, ["weathernext"]], [15, 54, ["weathernext"]], [16, 4, []], [18, 24, []],
    [18, 44, both], [21, 54, both], [22, 4, []], [0, 44, ["weathernext"]], [3, 54, ["weathernext"]], [4, 4, []]]) {
    assert.deepEqual(weathernextTargets(Date.UTC(2026, 11, 24, hour, minute)), expected, `${hour}:${minute}`);
  }
  assert.deepEqual(weathernextTargets(undefined), []);
  const { dispatcher, calls } = fixture();
  const pending = [];
  dispatcher.scheduled({ cron: "4,14,24,34,44,54 * * * *", scheduledTime: Date.UTC(2026, 11, 24, 9, 4) },
    env, { waitUntil: task => pending.push(task) });
  await Promise.all(pending);
  const bodies = calls.filter(call => call.method === "POST" && !call.url.includes("ensemble.yml")).map(call => JSON.parse(call.body).inputs);
  assert.deepEqual(bodies, [{ command: "collect", dry_run: false },
    ...both.map(command => ({ command, dry_run: false, minutes: "50" }))]);
});

test("each weathernext command waits only for its own run, and the collector for neither", async () => {
  const run = { id: 5, status: "in_progress", display_title: "Meteogram weathernext-daily", created_at: new Date().toISOString() };
  const queued = { ...run, id: 6, status: "queued" };
  for (const [target, skipped] of [["weathernext-daily", true], ["weathernext", false], ["meteogram", false]]) {
    const { dispatcher, calls } = fixture((url, options) => options.method === "POST" ? null
      : Response.json({ workflow_runs: [queued, run] }));
    const result = await dispatcher.runTarget(target, env);
    assert.equal(result.skipped, skipped, target);
    assert.equal(result.behind_run_id, undefined);
    assert.equal(calls.some(call => call.method === "POST"), !skipped);
  }
});
