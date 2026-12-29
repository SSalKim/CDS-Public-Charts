# Cloudflare scheduler

Use [worker.js](worker.js) as the complete replacement for the existing Worker.
This repository does not have Cloudflare deployment credentials; a GitHub push
does not deploy the Worker or change its Cron Triggers.

## Dashboard setup

1. Open the existing Worker, replace its JavaScript with `worker.js`, then deploy.
2. Keep its existing `GITHUB_TOKEN` secret. The token must have Actions read/write
   access to both `SSalKim/CDS` and `SSalKim/CDS-Public-Charts`. For a fine-grained
   token, add the new repository to its selected-repository list.
3. Under Settings / Trigger Events / Cron Triggers, keep only these three schedules:

| Target | Cron (UTC) | GitHub workflow |
| --- | --- | --- |
| Public charts | `*/1 * * * *` | `SSalKim/CDS-Public-Charts`, `public_charts.yml` |
| Existing VTG | `9,19,29,39,49,59 * * * *` | `SSalKim/CDS`, `vtg.yml` |
| Meteogram collect | `4,14,24,34,44,54 * * * *` | `SSalKim/CDS-Public-Charts`, `meteogram.yml` (`command=collect`, `dry_run=false`; one run may wait behind a running one) |

Replace the previous chart trigger `3,13,23,33,43,53 * * * *` with the every-minute
trigger; do not leave both installed. Deploy the new code before changing the
trigger: it accepts the previous chart schedule during this transition. Routing
uses the exact trigger expression so chart checks and VTG both run at VTG minutes
without rerouting chart ticks to VTG. Remove the retired GDM/DMDW triggers; unknown
expressions are ignored. Existing GDM/DMDW repositories are not modified.
Both `*/1 * * * *` and `* * * * *` are accepted, along with the equivalent full
minute ranges `0-59` and `0-59/1`; install only one of these chart triggers.
Whitespace is normalized before routing. Unknown expressions emit a sanitized
`scheduler_skipped` warning rather than disappearing without a routing log.
`wrangler.example.jsonc` shows the same schedules for CLI users; replace its
placeholder with the existing Worker's real name before using it.

Cloudflare cron uses UTC. Trigger changes can take up to 15 minutes to propagate.
See [Cloudflare Cron Triggers](https://developers.cloudflare.com/workers/configuration/cron-triggers/).

## Production behavior

- VTG keeps its original periodic dispatch behavior; the worker does not select
  a VTG cycle or alter VTG's own scheduling logic.
- Public charts receive `dry_run=false`, `runner_mode=auto`, `model=all`,
  `max_leads="2"`, `force=false`. Cycle and hour are deliberately unspecified.
  Send `max_leads` as a JSON string even though the workflow input is numeric;
  GitHub rejects the JSON number with HTTP 422. Automatic production uses its
  existing continuous time budget, not a new workflow or batch every minute.
- Public charts are skipped if any run is in progress, queued, waiting, pending
  or requested. Each status is filtered server-side, avoiding history truncation.
  The one exception is the handoff: once the run in progress has been going for
  15 minutes (by its `run_started_at`) and nothing else is queued, waiting, pending
  or requested, one more run is dispatched. It waits in the workflow's concurrency
  group and GitHub starts it as soon as the active run ends, instead of at the next
  minute tick. A missing or unreadable start time never triggers the handoff, and a
  second waiting run is never created.
- Before any chart dispatch the Worker also reads the unfiltered list of the latest
  five runs: GitHub's status-filtered lists can lag a new run by about a minute, so a
  run created in the last three minutes that has not completed counts as already
  dispatched. An unreadable list skips the dispatch.
- Silent-run watchdog. The coordinator's main loop writes its latest pass to
  `status/coordinator.json` on R2 every two minutes (run id, attempt, `loop_at`).
  For the run in progress, once it has been going for 10 minutes, the Worker reads
  `https://cds.uzo1o1.party/status/coordinator.json?cb=<now>`. If the file names that
  run and attempt and `loop_at` is 8 or more minutes old, the Worker requests
  `cancel`. At 12 or more minutes it requests `force-cancel`, because a lost runner
  cannot acknowledge an ordinary cancel. That tick dispatches nothing; the run
  already waiting behind it, or the next tick's dispatch, takes over. A missing,
  unreadable or other-run heartbeat never cancels. Run 2156 (2026-12-15) lost its
  runner at about 22:35Z, and GitHub failed it only at 23:21Z.
- The meteogram trigger also starts `verify.yml` (`command=obs`, minute 14), `ecmwf_ingest.yml`
  (05:30-08:30 and 17:30-20:30 UTC) and, since `20261224-weathernext-v9`, the WeatherNext 3 commands
  `weathernext` and `weathernext-daily` of `meteogram.yml`: every tick from 6 h 30 to 10 h after a run
  (`weathernext-daily` after 00/12 UTC only) and at minute 34 of the other hours. A command whose own
  run is unfinished is skipped. A start without new data ends in about a minute and costs nothing: the
  averages of a run are paid for once, whoever starts the job. No Cron Trigger has to be added.
  Nothing else starts them: GitHub's own schedule ran hours late or not at all.
- Since `20261229-ensemble-v10` the meteogram trigger also starts `ensemble.yml` (AIFS-ENS charts) on every tick from
  5 h 50 to 10 h after 00/12 UTC, unless one is unfinished. A start with nothing left to draw ends in about a minute.
- A queued, waiting, pending or requested run created two or more hours ago is
  treated as a stuck GitHub record and does not block dispatch.
- One verified empty benchmark record, run `43883299059` (#87), is ignored only
  while its reported status is `queued`: it has no jobs or artifacts, and GitHub
  rejects cancellation, force cancellation and deletion. Other queued runs still
  block dispatch, including a real run behind that record. If #87 actually starts,
  it also blocks dispatch normally. Remove this explicit exception after GitHub
  repairs the orphan record. Deploy the updated Worker JavaScript to apply it;
  this explicit exception remains in place when upgrading to one-minute checks.
  The read-only `GET /` health response reports version `20261216-silent-run-watchdog-v4`
  for this replacement, allowing deployment verification without a dispatch.
- An active production run costs one GitHub status GET per minute for its first
  15 minutes, then up to five per minute (300 requests/hour) while the waiting
  run is found among the other statuses. With no active run the five status checks
  and one dispatch cost at most 360 requests/hour before retries. VTG is unchanged.
  The minute trigger closes the idle gap between workflows; besides the single
  waiting handoff run, it does not create a new rendering job when one is active. Continuous production refreshes
  its plan every 60 seconds and rechecks pending inputs after 60 seconds when
  renderer capacity is available. Startup, draining and busy workers can still
  delay discovery; this is not a guaranteed one-minute source monitor.
- A failed or invalid status lookup prevents a dispatch. GET requests retry
  once on transport/server failures; dispatch POSTs are never retried because
  an ambiguous timeout may already have started a run.
- The GitHub concurrency group remains the final in-repository safeguard. Two
  simultaneous scheduler invocations can still race between lookup and dispatch;
  this is not a distributed lock or a cross-repository runner reservation.
- GitHub responses and tokens are not echoed to logs. HTTP 204 means accepted,
  not that chart production has completed.
- Scheduled failures include the target, HTTP status and sanitized reason in
  the exception itself, for example `[charts] HTTP 403: Workflow status unavailable`.
  In Cloudflare Logs, include Info-level records to see the structured
  `target`, `status`, `reason` line immediately before the exception. Invocation
  summaries alone do not include that line. Never share the GitHub token.

## Optional manual HTTP dispatch

`GET /` is a read-only health page. Unlike the supplied previous Worker, a public
GET URL can no longer start an authenticated GitHub workflow.

Manual dispatch is disabled unless you add a separate `MANUAL_TRIGGER_TOKEN`
Worker secret. It is not the GitHub token. Scheduled execution does not need it.
Then send a POST with `Authorization: Bearer <MANUAL_TRIGGER_TOKEN>`:

```text
POST https://<existing-worker-host>/?target=charts
POST https://<existing-worker-host>/?target=vtg
POST https://<existing-worker-host>/?target=both
```

`cds` remains an alias for VTG; `all`/`both` now mean VTG plus public charts.
Old `gdm`, `gdm-check`, `dmdw` requests return HTTP 410 and never call GitHub.

## Offline tests

```text
node --test tests/test_worker.mjs
```

The tests use mocked HTTP only and do not dispatch real GitHub workflows.

## Stall alert (watch.js)

[watch.js](watch.js) is a second, separate Worker. Every ten minutes it reads the public status
files on R2 and posts to one Discord channel when something stalls, and once more when it ends.
It runs on Cloudflare, so a stop of GitHub Actions is itself reported. It uses no GitHub token.

| Alert | Fires when | Read from |
| --- | --- | --- |
| Production stopped | the coordinator's main loop is 20 minutes old | `status/coordinator.json` |
| Charts late | a model cycle has no chart by its first limit, or not all by its second | `due` in that file, `manifest/index.json` |
| ECMWF source late or stalled | nothing staged by 6 h 40, not complete by 8 h 30, or no new lead for 45 minutes | `stage/ecmwf/{cycle}/done.json` |
| Observations stopped | no ASOS fetch for 150 minutes, or the newest hour is 270 minutes old | `verify/index.json` |
| R2 write refused | a job's status file carries `refused` (`public_charts/r2_refusals.py`) | the files above, `meteogram/index.json` |
| R2 unreadable | two ticks in a row without the heartbeat or the manifest | |

The per-model limits are in `public_charts/watch_targets.py` and reach the Worker through the
heartbeat, so changing them needs a merge, not a deployment. What is already reported is kept in
one KV value; an alert that Discord rejects is tried again at the next tick.

What it cannot tell: a stop of Cloudflare itself (the images are served from there too), or a
job that crashed before it could write any status file, until that job's own limit above passes.

Setup, once:

1. Discord: server settings, Integrations, Webhooks, New Webhook; choose the channel and copy the URL.
2. Cloudflare: create a Worker (for example `cds-watch`), replace its code with `watch.js`, deploy.
3. Storage & Databases, KV: create a namespace. In the Worker's Settings, Bindings, add it as `WATCH_KV`.
4. Settings, Variables and Secrets: add `DISCORD_WEBHOOK_URL` with type **Secret**. Never paste it
   into code, an issue or a chat; anyone who has it can post to the channel.
5. Settings, Trigger Events: add the Cron Trigger `*/10 * * * *`. The free plan allows five per account
   and the scheduler uses three.

The first tick posts a "connected" message. `GET /` shows the version, the last tick and the number
of open alerts. Test offline with `node --test tests/test_watch.mjs`; it sends nothing.

## Signed-in forecasts (private.js)

[private.js](private.js) is a third Worker. It gives the WeatherNext 3 forecasts and charts in the **private** R2 bucket to
people who signed in, because Google's terms do not allow publishing them. Cloudflare Access asks for the sign-in;
the Worker checks Access's token again and refuses everything when a setting is missing.

Setup, once:

1. Create a Worker (for example `cds-private`), replace its code with `private.js`, deploy.
2. Its Settings, Bindings: add an **R2 bucket** binding named `PRIVATE` to the private bucket (the one in the GitHub
   secret `PUBLIC_CHARTS_R2_STATE_BUCKET`, not the public chart bucket).
3. Its Settings, Domains & Routes: add the custom domain `wn.uzo1o1.party`, and turn the `workers.dev` address off.
4. Zero Trust, Integrations, Identity providers: add **One-time PIN** (new accounts do not have it). Then Access
   controls, Applications: add a **self-hosted** application for `wn.uzo1o1.party` with the One-time PIN login and one
   Allow policy that lists the e-mail addresses. The session duration may be up to a month.
5. Copy the application's **AUD tag** (Additional settings). In the Worker's Settings, Variables: add `ACCESS_AUD` with it, and
   `ACCESS_TEAM` with the team address, for example `https://NAME.cloudflareaccess.com`.

Check: `https://wn.uzo1o1.party/weathernext/index.json` asks for the sign-in and then lists the cycles. In a private
window, without signing in, it must show only the sign-in page.

To use it: open `https://wn.uzo1o1.party/login` once in each browser. After the sign-in it leads to the viewer, where
WeatherNext 3 is now one more model on the chart, guidance and verification pages. Everyone else sees no sign of it.
When the sign-in expires, that browser is offered to sign in again; `?wn3=0` makes it forget. Test offline with `node --test tests/test_private.mjs`.
