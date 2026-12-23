import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { gzipSync } from "node:zlib";
import test from "node:test";

const source = await readFile(new URL("../cloudflare/private.js", import.meta.url), "utf8");
const { default: worker } = await import(`data:text/javascript;base64,${Buffer.from(source).toString("base64")}`);

const TEAM = "https://example.cloudflareaccess.com";
const VIEWER = "https://cds3.uzo1o1.party";
const algorithm = { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256", modulusLength: 2048, publicExponent: new Uint8Array([1, 0, 1]) };
const own = await crypto.subtle.generateKey(algorithm, true, ["sign", "verify"]);
const other = await crypto.subtle.generateKey(algorithm, true, ["sign", "verify"]);
const jwk = { ...await crypto.subtle.exportKey("jwk", own.publicKey), kid: "k1" };
globalThis.fetch = async url => {
  assert.equal(url, `${TEAM}/cdn-cgi/access/certs`);
  return Response.json({ keys: [jwk] });
};

const encode = value => Buffer.from(JSON.stringify(value)).toString("base64url");
async function token(change = {}, key = own.privateKey, head = {}) {
  const now = Math.floor(Date.now() / 1000);
  const text = `${encode({ alg: "RS256", kid: "k1", ...head })}.${encode({ iss: TEAM, aud: ["aud"], email: "a@example.com", nbf: now - 5, exp: now + 60, ...change })}`;
  return `${text}.${Buffer.from(await crypto.subtle.sign("RSASSA-PKCS1-v1_5", key, new TextEncoder().encode(text))).toString("base64url")}`;
}

const files = {
  "state/verify/weathernext/2026122300.json.gz": gzipSync(JSON.stringify({ cycle: "2026122300" })),
  "state/verify/weathernext/2026122212.json.gz": gzipSync("{}"),
  "state/meteogram/weathernext/2026122300.bin": Buffer.from("0123456789"),
  "state/charts/weathernext/index.json": Buffer.from(JSON.stringify({ cycles: {
    2026122300: { charts: { 6: ["gph500_asia"] }, upper: true }, 2026122312: { charts: {} } } })),
  "state/charts/weathernext/2026122300/006_gph500_asia.webp": Buffer.from("image"),
  "state/charts/weathernext/2026122412/wn3_asia_gph500_s006_2026122412_0123456789abcdef.webp": Buffer.from("named"),
  "state/charts/weathernext/2026122300/f006.npz": Buffer.from("fields"),
  "state/charts/weathernext/usage.json": Buffer.from("{}"),
  "state/state.json.gz": gzipSync("{}"),
};
const env = { ACCESS_TEAM: TEAM, ACCESS_AUD: "aud", PRIVATE: {
  list: async ({ prefix }) => ({ truncated: false, objects: Object.keys(files).filter(key => key.startsWith(prefix)).map(key => ({ key })) }),
  get: async (key, { range } = {}) => {
    const body = files[key];
    if (!body) return null;
    return { size: body.length, json: async () => JSON.parse(body), body: new Blob([range ? body.subarray(range.offset, range.offset + range.length) : body]).stream() };
  } } };
const ask = async (path, { headers = {}, jwt, settings = env, method = "GET" } = {}) => worker.fetch(new Request(`https://wn.example${path}`, {
  method, headers: { Origin: VIEWER, "Cf-Access-Jwt-Assertion": jwt ?? await token(), ...headers } }), settings);

test("only a valid Access token opens anything", async () => {
  const past = Math.floor(Date.now() / 1000) - 60;
  const refused = { none: "", garbage: "a.b.c", expired: await token({ exp: past }), audience: await token({ aud: ["x"] }),
    issuer: await token({ iss: "https://evil.cloudflareaccess.com" }), signature: await token({}, other.privateKey),
    unsigned: await token({}, own.privateKey, { alg: "none" }), service: await token({ email: undefined }) };
  for (const [name, jwt] of Object.entries(refused)) {
    for (const path of ["/weathernext/2026122300.json", "/weathernext/index.json", "/login", "/weathernext/charts/index.json",
      "/weathernext/charts/2026122300/006_gph500_asia.webp"]) {
      assert.equal((await ask(path, { jwt })).status, 403, `${name} ${path}`);
    }
  }
  for (const settings of [{ ...env, ACCESS_AUD: "" }, { ...env, ACCESS_TEAM: undefined }]) {
    assert.equal((await ask("/weathernext/2026122300.json", { settings })).status, 403);
  }
});

test("a signed-in viewer reads packs, grids by range and the list", async () => {
  const pack = await ask("/weathernext/2026122300.json");
  assert.deepEqual(await pack.json(), { cycle: "2026122300" });
  assert.equal(pack.headers.get("Cache-Control"), "private, no-store");
  assert.equal(pack.headers.get("Access-Control-Allow-Origin"), VIEWER);
  assert.equal(pack.headers.get("Access-Control-Allow-Credentials"), "true");
  const part = await ask("/weathernext/2026122300.bin", { headers: { Range: "bytes=2-4" } });
  assert.deepEqual([part.status, await part.text(), part.headers.get("Content-Range")], [206, "234", "bytes 2-4/10"]);
  assert.equal((await ask("/weathernext/2026122300.bin", { headers: { Range: "bytes=4-2" } })).status, 416);
  assert.deepEqual((await (await ask("/weathernext/index.json")).json()).cycles, { 2026122212: { grid: false }, 2026122300: { grid: true } });
});

test("a signed-in viewer reads the charts and which there are", async () => {
  assert.deepEqual((await (await ask("/weathernext/charts/index.json")).json()).cycles, { 2026122300: { 6: ["gph500_asia"] } });
  const chart = await ask("/weathernext/charts/2026122300/006_gph500_asia.webp");
  assert.deepEqual([await chart.text(), chart.headers.get("Content-Type"), chart.headers.get("Cache-Control")],
    ["image", "image/webp", "private, max-age=86400"]);
  assert.equal(chart.headers.get("Access-Control-Allow-Origin"), VIEWER);
  const named = await ask("/weathernext/charts/2026122412/wn3_asia_gph500_s006_2026122412_0123456789abcdef.webp");
  assert.deepEqual([named.status, await named.text()], [200, "named"]);
  const none = await ask("/weathernext/charts/index.json", { settings: { ...env, PRIVATE: { get: async () => null } } });
  assert.deepEqual((await none.json()).cycles, {});
});

test("the chart list says when each run's charts came out, beside the unchanged cycles", async () => {
  const index = { cycles: {
    2026122300: { charts: { 6: ["gph500_asia"] }, complete: true },     // drawn before the times were kept
    2026122312: { charts: { 6: ["gph500_asia"] }, complete: true, first_at: "2026-12-23T20:05:10+00:00", last_at: "2026-12-23T20:11:40+00:00" },
    2026122400: { charts: { 6: ["gph500_asia"] }, first_at: "2026-12-24T08:04:30+00:00" },
    2026122412: { charts: {} } } };
  const settings = { ...env, PRIVATE: { get: async () => ({ json: async () => index }) } };
  const answer = await (await ask("/weathernext/charts/index.json", { settings })).json();
  const charts = { 6: ["gph500_asia"] };
  assert.deepEqual(answer.cycles, { 2026122300: charts, 2026122312: charts, 2026122400: charts });
  assert.deepEqual(answer.times, {
    2026122312: { first: "2026-12-23T20:05:10+00:00", last: "2026-12-23T20:11:40+00:00" },
    2026122400: { first: "2026-12-24T08:04:30+00:00" } });
  assert.equal((await ask("/weathernext/charts/index.json", { settings, jwt: "" })).status, 403);
});

test("nothing else in the bucket can be read, and other sites get no CORS header", async () => {
  for (const path of ["/state/state.json.gz", "/weathernext/../state.json", "/weathernext/2026122300.json.gz", "/weathernext/2020010100.json",
    "/weathernext/charts/usage.json", "/weathernext/charts/2026122300/f006.npz", "/weathernext/charts/2026122300/012_gph500_asia.webp"]) {
    assert.equal((await ask(path)).status, 404, path);
  }
  assert.equal((await ask("/weathernext/2026122300.json", { method: "PUT" })).status, 405);
  assert.equal((await ask("/weathernext/index.json", { headers: { Origin: "https://evil.example" } })).headers.get("Access-Control-Allow-Origin"), null);
});

test("the sign-in returns to the viewer only, and turns the forecasts on there", async () => {
  const back = async to => (await ask(`/login?back=${encodeURIComponent(to)}`)).headers.get("Location");
  assert.equal(await back(`${VIEWER}/meteogram.html?a=1`), `${VIEWER}/meteogram.html?a=1&wn3=1`);
  assert.equal(await back("https://evil.example/"), `${VIEWER}/?wn3=1`);
  assert.equal(await back("javascript:alert(1)"), `${VIEWER}/?wn3=1`);
  assert.equal((await ask("/login")).headers.get("Location"), `${VIEWER}/?wn3=1`);
});
