const GITHUB_API = "https://api.github.com";
const OWNER = "SSalKim";
const REF = "main";
const USER_AGENT = "cds-cloudflare-scheduler";
const SCHEDULER_VERSION = "20261229-ensemble-v10";
const ACTIVE_STATUSES = ["in_progress", "queued", "waiting", "pending", "requested"];
// Once the production run has been going this long, one more run is dispatched to wait behind
// it in the workflow's concurrency group, so GitHub starts it as soon as the slot frees instead
// of at the next minute tick. Production lasts 20-40 minutes, so a run never waits long.
const HANDOFF_AFTER_MS = 15 * 60 * 1000;
// GitHub's status-filtered run lists can lag a new run by a minute (on 2026-11-25 a waiting run
// created at 15:50:43 was missed at 15:51:42 and replaced). Before dispatching, the unfiltered
// list of the latest runs is read too, and a run created this recently that has not completed
// counts as already dispatched.
const RECENT_DISPATCH_MS = 3 * 60 * 1000;
// GitHub can leave a run "queued" forever with no jobs and reject cancelling it (2026-12-07,
// run 47899677908). A run that has not started this long after creation never blocks dispatch;
// a real waiting run is at most one production job (under an hour) behind.
const STALE_UNSTARTED_MS = 2 * 60 * 60 * 1000;
// Verified empty benchmark record; GitHub rejects both cancel APIs for this run.
const EMPTY_QUEUED_CHART_RUN_IDS = new Set(["43883299059"]);
// A hosted runner can be lost while its job still shows "in_progress"; GitHub then took about
// 45 minutes to fail run 2156 (2026-12-15), and the next run waited behind it. The coordinator's
// main loop writes its latest pass to status/coordinator.json on R2 every three minutes. A run
// that has been going at least WATCHDOG_MIN_RUN_MS and whose own heartbeat is CANCEL_AFTER_MS
// old is cancelled, and force-cancelled at FORCE_CANCEL_AFTER_MS, since a lost runner cannot
// acknowledge an ordinary cancel. A run with no heartbeat of its own is never touched.
const HEARTBEAT_URL = "https://cds.uzo1o1.party/status/coordinator.json";
const WATCHDOG_MIN_RUN_MS = 10 * 60 * 1000;
const CANCEL_AFTER_MS = 8 * 60 * 1000;
const FORCE_CANCEL_AFTER_MS = 12 * 60 * 1000;
const RETIRED_TARGETS = new Set(["gdm", "gdm-check", "dmdw"]);
// Meteogram collection (meteogram.yml) shares one concurrency group across branches and a new
// dispatch would replace a pending run. Like the chart handoff, a tick that finds a collect run
// going and none waiting dispatches one more to wait behind it, so GitHub starts it the moment the
// slot frees (12-19); a run already waiting (not stale) means skip. The queue is therefore at most
// one running plus one waiting. A collect run polls for new leads for its whole ~20-minute budget;
// ticks every 10 minutes.
const TARGETS = {
  vtg: { repo: "CDS", workflow: "vtg.yml" },
  charts: {
    repo: "CDS-Public-Charts",
    workflow: "public_charts.yml",
    inputs: { dry_run: false, runner_mode: "auto", model: "all", max_leads: "2", force: false }
  },
  meteogram: {
    repo: "CDS-Public-Charts",
    workflow: "meteogram.yml",
    inputs: { command: "collect", dry_run: false }
  },
  // Hourly ASOS obs for the weekly guidance OBS line (verify.yml `command: obs`, ~2 minutes).
  // GitHub's own hourly cron started only 2 of 8 runs overnight on 12-19, so OBS stalled. It rides
  // the meteogram trigger at minute VERIFY_OBS_MINUTE (no extra Cron Trigger to add). verify.yml
  // has one concurrency group and a new dispatch would replace a pending full run, so any
  // unfinished verify run means skip, as for meteogram.
  "verify-obs": {
    repo: "CDS-Public-Charts",
    workflow: "verify.yml",
    inputs: { command: "obs", dry_run: false }
  },
  "ecmwf-ingest": {
    repo: "CDS-Public-Charts",
    workflow: "ecmwf_ingest.yml",
    inputs: { dry_run: false, minutes: "55" }
  },
  // WeatherNext 3 (12-24): only this Worker starts them; GitHub's own cron ran one to two hours late or
  // not at all. Both commands skip what is stored already, and weathernext-daily pays for a run's averages once,
  // so a start too many ends after a minute and costs nothing.
  weathernext: {
    repo: "CDS-Public-Charts",
    workflow: "meteogram.yml",
    inputs: { command: "weathernext", dry_run: false, minutes: "50" }
  },
  "weathernext-daily": {
    repo: "CDS-Public-Charts",
    workflow: "meteogram.yml",
    inputs: { command: "weathernext-daily", dry_run: false, minutes: "50" }
  },
  // AIFS-ENS charts (12-29), 00/12 UTC only (user). A start with nothing left to draw ends in about a minute.
  ensemble: {
    repo: "CDS-Public-Charts",
    workflow: "ensemble.yml",
    inputs: { dry_run: false }
  }
};
const VERIFY_OBS_MINUTE = 14;
// ECMWF ingest (ecmwf_ingest.yml, 12-19): one downloader of the KMA APIHUB 00/12Z gb1 files, staged on R2
// for the Meteogram collector and the charts. KMA publishes a cycle's files from ~5.8 h to ~7.6 h after
// 00/12Z, so it rides the meteogram trigger only from 05:30 to 08:30 and from 17:30 to 20:30 UTC. Runs stay
// up to 55 minutes; like meteogram, one more is queued behind a running one.
const INGEST_WINDOWS_MIN = [[5 * 60 + 30, 8 * 60 + 30], [17 * 60 + 30, 20 * 60 + 30]];
export function inIngestWindow(scheduledTime) {
  if (!Number.isFinite(scheduledTime)) return false;
  const at = new Date(scheduledTime);
  const minute = at.getUTCHours() * 60 + at.getUTCMinutes();
  return INGEST_WINDOWS_MIN.some(([from, to]) => minute >= from && minute < to);
}
// Google completes a run 6.7 to 9 hours after its start time. Both commands ride the meteogram trigger: every
// tick from 6 h 30 to 10 h after a run (the charts exist for 00/12 UTC only), and once an hour otherwise, for
// data that come later still.
const WEATHERNEXT_WINDOW_MIN = [6 * 60 + 30, 10 * 60];
const WEATHERNEXT_HOURLY_MINUTE = 34;
export function weathernextTargets(scheduledTime) {
  if (!Number.isFinite(scheduledTime)) return [];
  const at = new Date(scheduledTime);
  const minute = at.getUTCHours() * 60 + at.getUTCMinutes();
  const due = hours => {
    // The run starts are `hours` apart; the window can reach past the next one.
    for (let age = minute % (hours * 60); age < WEATHERNEXT_WINDOW_MIN[1]; age += hours * 60) {
      if (age >= WEATHERNEXT_WINDOW_MIN[0]) return true;
    }
    return at.getUTCMinutes() === WEATHERNEXT_HOURLY_MINUTE;
  };
  return [...(due(6) ? ["weathernext"] : []), ...(due(12) ? ["weathernext-daily"] : [])];
}
// ECMWF completes a run's AIFS-ENS files 5.9 to 6.6 hours after 00/12 UTC. The ticks after that go on with a run
// that broke off.
const ENSEMBLE_WINDOW_MIN = [5 * 60 + 50, 10 * 60];
export function inEnsembleWindow(scheduledTime) {
  if (!Number.isFinite(scheduledTime)) return false;
  const at = new Date(scheduledTime);
  const age = (at.getUTCHours() * 60 + at.getUTCMinutes()) % (12 * 60);
  return age >= ENSEMBLE_WINDOW_MIN[0] && age < ENSEMBLE_WINDOW_MIN[1];
}
// meteogram.yml's run-name is "Meteogram <command>". The WeatherNext commands have concurrency groups of their
// own there, so they neither hold up the collector nor wait for it.
const runTitle = run => String(run.display_title ?? run.name ?? "").replace(" (dry run)", "");
const CRONS = {
  charts: "*/1 * * * *",
  vtg: "9,19,29,39,49,59 * * * *",
  meteogram: "4,14,24,34,44,54 * * * *"
};
const LEGACY_CHARTS_CRON = "3,13,23,33,43,53 * * * *";
const MINUTE_CHART_CRONS = new Set([CRONS.charts, "* * * * *", "0-59 * * * *", "0-59/1 * * * *"]);

export function createDispatcher(fetcher = fetch, now = () => Date.now()) {
  async function githubRequest(path, token, method = "GET", body) {
    // A timed-out POST may already have been accepted: never retry dispatches.
    const attempts = method === "GET" ? 2 : 1;
    for (let attempt = 0; attempt < attempts; attempt += 1) {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 8000);
      try {
        const response = await fetcher(`${GITHUB_API}${path}`, {
          method,
          headers: {
            Authorization: `Bearer ${token}`,
            Accept: "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT
          },
          signal: controller.signal,
          ...(body === undefined ? {} : { body: JSON.stringify(body) })
        });
        const text = await response.text();
        if (response.status >= 500 && attempt + 1 < attempts) continue;
        if (!response.ok) return { ok: false, status: response.status };
        // Dispatch answers 204; the cancel endpoints answer 202.
        if (method === "POST") return { ok: response.status === 204 || response.status === 202, status: response.status };
        return { ok: true, status: response.status, data: JSON.parse(text) };
      } catch {
        if (attempt + 1 === attempts) return { ok: false, status: 0 };
      } finally {
        clearTimeout(timer);
      }
    }
    return { ok: false, status: 0 };
  }

  async function heartbeatAge(run) {
    // The heartbeat must name this run and attempt; anything else (none yet, an older run, an
    // unreadable file) means no action.
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 8000);
    try {
      const response = await fetcher(`${HEARTBEAT_URL}?cb=${now()}`, {
        headers: { "User-Agent": USER_AGENT, "Cache-Control": "no-cache" }, signal: controller.signal });
      if (!response.ok) return null;
      const beat = JSON.parse(await response.text());
      if (String(beat?.run_id) !== String(run.id) || Number(beat?.attempt) !== Number(run.run_attempt ?? 1)) return null;
      const at = Date.parse(beat.loop_at ?? "");
      return Number.isFinite(at) ? Math.max(0, now() - at) : null;
    } catch {
      return null;
    } finally {
      clearTimeout(timer);
    }
  }

  async function stopSilentRun(run, env, repo) {
    const started = Date.parse(run.run_started_at ?? "");
    if (!Number.isFinite(started) || now() - started < WATCHDOG_MIN_RUN_MS) return null;
    const age = await heartbeatAge(run);
    if (age === null || age < CANCEL_AFTER_MS) return null;
    const action = age >= FORCE_CANCEL_AFTER_MS ? "force-cancel" : "cancel";
    const response = await githubRequest(`/repos/${OWNER}/${repo}/actions/runs/${run.id}/${action}`,
      env.GITHUB_TOKEN, "POST");
    return { ok: response.ok, target: "charts", skipped: true, run_id: run.id, status: response.status,
      watchdog: action, heartbeat_age_seconds: Math.round(age / 1000),
      reason: response.ok ? `Silent chart run: ${action} requested` : `Silent chart run: ${action} failed` };
  }

  async function runTarget(target, env) {
    const config = TARGETS[target];
    if (!config) return { ok: false, target, skipped: true, reason: "Unknown target" };
    if (!env.GITHUB_TOKEN) {
      return { ok: false, target, skipped: true, reason: "Missing GITHUB_TOKEN secret" };
    }
    const base = `/repos/${OWNER}/${config.repo}/actions/workflows/${config.workflow}`;
    let handoff = null;
    if (target === "charts") {
      // Filter server-side so long-queued runs cannot hide behind completed runs.
      for (const status of ACTIVE_STATUSES) {
        const pageSize = status === "queued" ? EMPTY_QUEUED_CHART_RUN_IDS.size + 1 : 1;
        const check = await githubRequest(`${base}/runs?branch=${REF}&status=${status}&per_page=${pageSize}`, env.GITHUB_TOKEN);
        if (!check.ok || !Array.isArray(check.data?.workflow_runs)) {
          return { ok: false, target, skipped: true, status: check.status,
            reason: "Workflow status unavailable; dispatch skipped" };
        }
        const active = check.data.workflow_runs.find(run =>
          (status !== "queued" || !EMPTY_QUEUED_CHART_RUN_IDS.has(String(run.id))) &&
          (status === "in_progress" || !(now() - Date.parse(run.created_at ?? "") >= STALE_UNSTARTED_MS)));
        if (active && status === "in_progress") {
          const stopped = await stopSilentRun(active, env, config.repo);
          if (stopped) return stopped;
        }
        if (active && status === "in_progress" && !handoff) {
          // A missing or unreadable start time never counts as old.
          const started = Date.parse(active.run_started_at ?? "");
          if (Number.isFinite(started) && now() - started >= HANDOFF_AFTER_MS) {
            handoff = active;
            continue;
          }
        }
        if (active) {
          return { ok: true, target, skipped: true, run_id: active.id, run_status: active.status,
            reason: handoff ? "The next chart run is already waiting" : "Chart production is already active" };
        }
      }
    }
    const weathernext = target.startsWith("weathernext");
    if (target === "meteogram" || target === "verify-obs" || target === "ecmwf-ingest" || target === "ensemble" || weathernext) {
      const recent = await githubRequest(`${base}/runs?per_page=10`, env.GITHUB_TOKEN);
      if (!recent.ok || !Array.isArray(recent.data?.workflow_runs)) {
        return { ok: false, target, skipped: true, status: recent.status,
          reason: "Workflow status unavailable; dispatch skipped" };
      }
      const runs = recent.data.workflow_runs.filter(run => run.status !== "completed" &&
        (weathernext ? runTitle(run) === `Meteogram ${target}` : !runTitle(run).startsWith("Meteogram weathernext")));
      if (target === "verify-obs" || target === "ensemble" || weathernext) {
        const active = runs.find(run =>
          run.status === "in_progress" || !(now() - Date.parse(run.created_at ?? "") >= STALE_UNSTARTED_MS));
        if (active) {
          return { ok: true, target, skipped: true, run_id: active.id, run_status: active.status,
            reason: `${target === "verify-obs" ? "A verify" : target === "ensemble" ? "An ensemble" : `A ${target}`} run is already active or waiting` };
        }
      } else {
        const waiting = runs.find(run => run.status !== "in_progress" &&
          !(now() - Date.parse(run.created_at ?? "") >= STALE_UNSTARTED_MS));
        if (waiting) {
          return { ok: true, target, skipped: true, run_id: waiting.id, run_status: waiting.status,
            reason: `The next ${target} run is already waiting` };
        }
        handoff = runs.find(run => run.status === "in_progress") ?? null;
      }
    }
    if (target === "charts") {
      const recent = await githubRequest(`${base}/runs?branch=${REF}&per_page=5`, env.GITHUB_TOKEN);
      if (!recent.ok || !Array.isArray(recent.data?.workflow_runs)) {
        return { ok: false, target, skipped: true, status: recent.status,
          reason: "Workflow status unavailable; dispatch skipped" };
      }
      const fresh = recent.data.workflow_runs.find(run => run.status !== "completed" &&
        !EMPTY_QUEUED_CHART_RUN_IDS.has(String(run.id)) && run.id !== handoff?.id &&
        now() - Date.parse(run.created_at ?? "") < RECENT_DISPATCH_MS);
      if (fresh) {
        return { ok: true, target, skipped: true, run_id: fresh.id, run_status: fresh.status,
          reason: "A chart run was dispatched moments ago" };
      }
    }
    const response = await githubRequest(`${base}/dispatches`, env.GITHUB_TOKEN, "POST",
      { ref: REF, ...(config.inputs ? { inputs: config.inputs } : {}) });
    return { ok: response.ok, target, skipped: false, status: response.status,
      ...(handoff ? { behind_run_id: handoff.id } : {}),
      reason: response.ok ? (handoff ? "Dispatch accepted to wait behind the active run" : "Dispatch accepted")
        : "GitHub dispatch failed" };
  }

  async function handleFetch(request, env) {
    const target = new URL(request.url).searchParams.get("target");
    if (RETIRED_TARGETS.has(target)) {
      return Response.json({ ok: false, target, skipped: true, reason: "Target retired" }, { status: 410 });
    }
    if (!target && request.method === "GET") {
      return Response.json({ ok: true, service: USER_AGENT, version: SCHEDULER_VERSION, crons: CRONS,
        allowedTargets: ["vtg", "cds", "charts", "meteogram", "verify-obs", "ecmwf-ingest",
          "weathernext", "weathernext-daily", "ensemble", "both", "all"] });
    }
    const targets = target === "all" || target === "both" ? ["vtg", "charts"]
      : target === "cds" || target === "vtg" ? ["vtg"] : target === "charts" ? ["charts"]
      : target === "meteogram" ? ["meteogram"] : target === "verify-obs" ? ["verify-obs"]
      : target === "ecmwf-ingest" ? ["ecmwf-ingest"]
      : target === "weathernext" || target === "weathernext-daily" || target === "ensemble" ? [target] : [];
    if (!targets.length) return Response.json({ ok: false, reason: "Unknown target" }, { status: 400 });
    if (request.method !== "POST") {
      return Response.json({ ok: false, reason: "Manual dispatch requires authenticated POST" },
        { status: 405, headers: { Allow: "POST" } });
    }
    // Scheduled execution needs no HTTP trigger secret. Public URLs never dispatch.
    if (!env.MANUAL_TRIGGER_TOKEN) {
      return Response.json({ ok: false, reason: "Manual dispatch is disabled" }, { status: 503 });
    }
    if (request.headers.get("Authorization") !== `Bearer ${env.MANUAL_TRIGGER_TOKEN}`) {
      return Response.json({ ok: false, reason: "Unauthorized" }, { status: 401 });
    }
    const results = [];
    for (const item of targets) results.push(await runTarget(item, env));
    const ok = results.every(result => result.ok);
    return Response.json({ ok, results }, { status: ok ? 200 : 502 });
  }

  function scheduled(event, env, ctx) {
    // The two triggers overlap at VTG minutes; route by trigger, not minute.
    const cron = String(event.cron || "").trim().replace(/\s+/g, " ");
    const target = MINUTE_CHART_CRONS.has(cron) || cron === LEGACY_CHARTS_CRON ? "charts"
      : cron === CRONS.vtg ? "vtg" : cron === CRONS.meteogram ? "meteogram" : null;
    if (!target) {
      console.warn(JSON.stringify({ event: "scheduler_skipped", version: SCHEDULER_VERSION,
        cron: event.cron, ok: false, skipped: true, reason: "Unrecognized cron expression" }));
      return;
    }
    const items = [target];
    // Cloudflare always passes scheduledTime; without it (tests, odd callers) no verify dispatch.
    const minute = Number.isFinite(event.scheduledTime) ? new Date(event.scheduledTime).getUTCMinutes() : null;
    if (target === "meteogram" && minute === VERIFY_OBS_MINUTE) items.push("verify-obs");
    if (target === "meteogram" && inIngestWindow(event.scheduledTime)) items.push("ecmwf-ingest");
    if (target === "meteogram") items.push(...weathernextTargets(event.scheduledTime));
    if (target === "meteogram" && inEnsembleWindow(event.scheduledTime)) items.push("ensemble");
    for (const item of items) {
      ctx.waitUntil(runTarget(item, env).then(result => {
        console.log(JSON.stringify({ event: "scheduler_result", version: SCHEDULER_VERSION, cron: event.cron, ...result }));
        if (!result.ok) {
          const status = result.status === 0 ? "network/response error"
            : Number.isInteger(result.status) ? `HTTP ${result.status}` : "no HTTP request sent";
          throw new Error(`GitHub scheduler request failed [${result.target}] ${status}: ${result.reason}`);
        }
      }));
    }
  }

  return { fetch: handleFetch, scheduled, runTarget };
}

const dispatcher = createDispatcher();
export default { fetch: dispatcher.fetch, scheduled: dispatcher.scheduled };
