import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const source = await readFile(new URL("../cloudflare/watch.js", import.meta.url), "utf8");
const { createWatch } = await import(`data:text/javascript;base64,${Buffer.from(source).toString("base64")}`);

const MINUTE = 60000;
const WEBHOOK = "https://discord.com/api/webhooks/123/private-token";
const START = Date.UTC(2026, 11, 22, 4, 0);
const iso = at => new Date(at).toISOString();

function world({ saved = { open: {}, unreadable: 0 } } = {}) {
  const w = { now: START, files: {}, broken: new Set(), sent: [], discord: 204, store: saved && JSON.stringify(saved) };
  const watch = createWatch(async (url, options = {}) => {
    if (url === WEBHOOK) {
      if (w.discord < 300) w.sent.push(JSON.parse(options.body));
      return new Response(null, { status: w.discord });
    }
    const key = new URL(url).pathname.slice(1);
    if (w.broken.has(key)) return new Response("", { status: 503 });
    return key in w.files ? Response.json(w.files[key]) : new Response("", { status: 404 });
  }, () => w.now);
  w.env = { DISCORD_WEBHOOK_URL: WEBHOOK, WATCH_KV: {
    get: async () => w.store && JSON.parse(w.store), put: async (key, value) => { w.store = value; } } };
  w.watch = watch;
  w.healthy = () => {
    const day = iso(w.now).slice(0, 10).replaceAll("-", "");
    w.files["status/coordinator.json"] = { loop_at: iso(w.now), due: w.due ?? [], ...(w.refused ? { refused: w.refused } : {}) };
    w.files["manifest/index.json"] = { runs: w.runs ?? {} };
    w.files["verify/index.json"] = { obs: { asos: { [day]: { hours: new Date(w.now).getUTCHours() + 1, fetched_at: iso(w.now) } } } };
    w.files["meteogram/index.json"] = {};
  };
  w.step = async (minutes = 10, healthy = true) => {
    w.now += minutes * MINUTE;
    if (healthy) w.healthy();
    const before = w.sent.length;
    await watch.tick(w.env);
    return w.sent.slice(before).map(body => body.content);
  };
  return w;
}
const gfs = { run: "gfs/2026122200", first_by: iso(START + 20 * MINUTE), complete_by: iso(START + 60 * MINUTE), count: 10 };

test("a late cycle is told once, then its start, then an unfinished cycle and its end", async () => {
  const w = world();
  w.due = [gfs];
  assert.deepEqual(await w.step(), []);
  const [late] = await w.step();
  assert.match(late, /GFS 12\/22 00Z 일기도가 아직 하나도 없어요. 보통 늦어도 13:20에는 시작해요/);
  assert.deepEqual(await w.step(), []);
  w.runs = { "gfs/2026122200": { count: 4 } };
  const [began] = await w.step();
  assert.match(began, /풀렸어요[^]*나오기 시작했어요. \(20분 만\)/);
  assert.equal(w.sent.at(-1).flags, 4096, "good news does not ring");
  await w.step();
  const [short] = await w.step();
  assert.match(short, /10장 중 4장/);
  assert.equal(w.sent.at(-1).flags, undefined);
  w.runs = { "gfs/2026122200": { count: 10 } };
  assert.match((await w.step())[0], /다 나왔어요/);
  assert.deepEqual(await w.step(), []);
});

test("silent production is one alert, not one per model", async () => {
  const w = world();
  const later = { first_by: iso(START + 30 * MINUTE) };
  w.due = [{ ...gfs, ...later }, { ...gfs, ...later, run: "icon/2026122200" }];
  await w.step();
  assert.deepEqual(await w.step(10, false), []);
  const [text] = await w.step(10, false);
  assert.match(text, /일기도 생산이 13:10부터 멈춰/);
  assert(!text.includes("GFS"));
  w.runs = { "gfs/2026122200": { count: 10 }, "icon/2026122200": { count: 10 } };
  assert.match((await w.step())[0], /생산이 다시 돌아요/);
});

test("observations stop when two hourly fetches are missed, or answers stop growing", async () => {
  const w = world();
  await w.step();
  const verify = w.files["verify/index.json"];
  const hold = async minutes => { w.now += minutes * MINUTE; w.healthy(); w.files["verify/index.json"] = verify; const n = w.sent.length;
    await w.watch.tick(w.env); return w.sent.slice(n).map(body => body.content); };
  assert.deepEqual(await hold(140), []);
  assert.match((await hold(10))[0], /관측\(ASOS\)이 13:00 자료에서 멈춰/);
  assert.match((await w.step())[0], /다시 들어와요/);
  const stuck = { obs: { asos: { 20261222: { hours: 5, fetched_at: "" } } } };
  stuck.obs.asos["20261222"].fetched_at = iso(START + 400 * MINUTE);
  w.now = START + 400 * MINUTE; w.healthy(); w.files["verify/index.json"] = stuck;
  await w.watch.tick(w.env);
  assert.match(w.sent.at(-1).content, /13:00 자료에서 멈춰/);
});

test("a refused write is told once per place and closes only after a quiet period", async () => {
  const w = world();
  w.refused = [{ family: "status/schedule.json", reason: "rule", count: 7, last: iso(START) }];
  assert.match((await w.step())[0], /일기도 작업이 R2에 status\/schedule.json 저장을 거절당했어요/);
  assert.deepEqual(await w.step(), []);
  w.refused = null;           // the next run starts with a clean list, and refuses again later
  assert.deepEqual(await w.step(60), []);
  w.refused = [{ family: "status/schedule.json", reason: "rule", count: 1, last: iso(START) }];
  assert.deepEqual(await w.step(), []);
  w.refused = null;
  assert.deepEqual(await w.step(110), []);
  assert.match((await w.step(10))[0], /거절이 2시간 동안 없었어요/);
});

test("the ECMWF ingest: a stall, then completion, under one alert", async () => {
  const w = world();
  w.due = [{ run: "ingest/2026122200", first_by: iso(START), complete_by: iso(START + 120 * MINUTE), count: 0 }];
  const key = "stage/ecmwf/2026122200/done.json";
  w.files[key] = { leads: [0, 1], complete: false, progress: iso(START) };
  assert.deepEqual(await w.step(40), []);
  assert.match((await w.step())[0], /ECMWF 12\/22 00Z 원자료 수신이 13:00부터 멈춰/);
  assert.deepEqual(await w.step(90), []);
  w.files[key] = { leads: [0, 1, 2], complete: false, progress: iso(w.now) };
  assert.deepEqual(await w.step(), [], "still unfinished past its limit: the same alert stays open");
  w.files[key].complete = true;
  assert.match((await w.step())[0], /다 나왔어요/);
});

test("a file that cannot be read ends nothing; two unreadable ticks are an alert", async () => {
  const w = world();
  w.due = [gfs];
  await w.step(20);
  assert.equal(w.sent.length, 1);
  w.broken.add("manifest/index.json");
  assert.deepEqual(await w.step(), []);
  assert.match((await w.step())[0], /상태 파일을 읽지 못하고/);
  w.broken.clear();
  const [text] = await w.step();
  assert.match(text, /다시 읽을 수 있어요/);
  assert(!text.includes("GFS"));
});

test("a heartbeat without a due list (before the producer sends one) raises no chart alert", async () => {
  const w = world();
  w.now += 60 * MINUTE; w.healthy();
  delete w.files["status/coordinator.json"].due;
  await w.watch.tick(w.env);
  assert.equal(w.sent.length, 0);
});

test("a cycle that leaves the list unfinished is closed as such", async () => {
  const w = world();
  w.due = [gfs];
  await w.step(20);
  w.due = [];
  assert.match((await w.step())[0], /그만 지켜봐요[^]*GFS 12\/22 00Z 일기도는 끝내/);
});

test("a rejected alert is tried again at the next tick", async () => {
  const w = world();
  w.due = [gfs];
  w.discord = 500;
  await assert.rejects(w.step(20), error => /HTTP 500/.test(error.message) && !error.message.includes("private-token"));
  w.discord = 204;
  assert.match((await w.step())[0], /GFS/);
});

test("the first tick says the alert is connected", async () => {
  const w = world({ saved: null });
  assert.match((await w.step())[0], /연결됐어요. 지금은 문제가 없어요/);
  assert.deepEqual(await w.step(), []);
});

test("setup errors and the health page never show the webhook", async () => {
  const w = world();
  await assert.rejects(w.watch.tick({ ...w.env, WATCH_KV: undefined }), /WATCH_KV/);
  await assert.rejects(w.watch.tick({ ...w.env, DISCORD_WEBHOOK_URL: "https://example.com/private-token" }),
    error => /DISCORD_WEBHOOK_URL/.test(error.message) && !error.message.includes("private-token"));
  await w.step();
  const page = await (await w.watch.fetch(new Request("https://watch.example/"), w.env)).text();
  assert(!page.includes("discord.com"));
  assert.equal(JSON.parse(page).last_tick, iso(w.now));
});
