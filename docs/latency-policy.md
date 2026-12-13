# Production Latency Policy

The `20261117-v1` policy keeps the chart catalog, styling and scientific calculations unchanged.

- Production downloads 300 hPa in November-April and 200 hPa in May-October. General-purpose collection still supports both.
- Every source transfer has one elapsed-time budget across retries. Base preparation has a 180-second budget; each winter diagnostic phase has 300 seconds. Blocking socket reads also have short timeouts.
- Two consecutive ICON feed transport failures demote that feed for five minutes in the renderer process. Both exact-cycle feeds remain available, including recovery probes after cooldown. Data and range validation are never bypassed.
- Validated partial source downloads remain available during retries in the current batch. Completed regional arrays survive batch changes through a SHA-256-checked cache with identity validation, a 24-hour TTL and a 512 MiB post-pruning cap per runner. These derived caches use Actions cache storage, not either chart Drive. Raw GRIB scratch directories are still removed after the batch.
- New local preparations stop 90 seconds before the batch deadline. Ready local work can start until 90 seconds after the deadline. In-flight work remains bounded by source and diagnostic budgets.
- Asia surface charts and Korean current-interval winter charts publish before total-accumulation calculations. Snow depth still sums interval-specific snow-ratio diagnostics, never a single final ratio applied to total rain.
- Shared cumulative locks cover checkpoint commits only, not network transfers. Independent interval snow diagnostics are cached separately. Prefix sums retain the original ordering and formulas.
- A helper lease initially lasts ten minutes. New verified images or increasing progress counters can extend it by six minutes from the latest progress, capped at twenty minutes and the coordinator session limit. Host heartbeats alone cannot extend a lease. Revoked work stops cooperatively at transfer, diagnostic and image-publication boundaries.
- `source_received` records the locally observed successful receipt, source host, forecast identity, byte count and transfer duration. It is not proof of the supplier's first publication time. `prefetch_ready` reports whether regional inputs were reused. Window and total diagnostics have separate readiness events.
- Helper transport errors include a sanitized operation and HTTP status when available; credentials, signed URLs and response bodies are not logged.
- The helper uploads a result bundle up to three times, waiting 5 s and then 15 s, under a new artifact name each time. An upload that runs past 120 s counts as a failed attempt. If a bundle still fails, the helper drops that lead and sends a small return message. The coordinator then gives the lead to the main runner next (`helper_upload_lease_returned`), and the model keeps its helper record. If the return message also fails, the helper takes no new leads, and the coordinator reclaims its leases when the heartbeats stop.
- The coordinator treats a helper as lost when it has heard nothing for 90 s: neither a heartbeat it has read, nor a new result artifact in the listing (`created_at`). In a burst it reads results one at a time and can fall a minute or more behind, so the listing shows a helper that is still uploading even before its latest heartbeat is read.

Deployment does not invalidate already published charts. Ongoing jobs finish on their checked-out revision; subsequent jobs use the new revision.

## Ready-Work Rollover And Transport Update

The `20261118-rollover-v3` update removes the separate runner-routing job and
overlaps verified reads of the two independent Drive accounts. Pinned Python
environments and Node artifact modules can be reused on a persistent runner;
their signatures include the interpreter/runtime identity and dependency pins.
GitHub-hosted machines remain ephemeral and still install their isolated runtime.

Normal automatic production opts into ready-operational-backlog extensions near
its preparation cutoff: while ready work is still waiting at the deadline, the run
continues in ten-minute steps, to at most 45 minutes from its start (job timeout 60).
Each handoff costs about seven minutes in which no new render starts, so a busy
peak (GFS, AIGFS and CMC at 00/12Z) is better served by one longer run than by two.
On the slowest hosted CPUs (AMD EPYC 7763 and Xeon Platinum 8370C, which render
about 1.4-1.5x slower than the median runner) the cap is 30 minutes instead: one
step, then the next job, which usually lands on a faster CPU, takes the rest.
Explicit manual budgets and chosen-cycle jobs are not extended.

Each rollover leaves about five minutes in which no run accepts new leads (about
three minutes of drain, then about two of dispatch and setup). A model cycle that
becomes ready in that window with nothing published and nothing started in the
current run, such as AIFS's 39 leads arriving within three minutes, reopens the
window once (`batch_extended`, reason `fresh_cycle_at_rollover`): for up to ten
minutes, never past 40 minutes from the start of the run, and only if at least
three minutes of preparation remain. Later leads of cycles already in progress
never trigger it. The workflow timeout is 55 minutes to cover this.
The helper admission deadline is updated with the coordinator; existing lease
hard limits and workflow timeouts still apply.

The helper has no clock limit of its own. It takes new leads while the coordinator's
control is live (until the coordinator deadline plus the 8-minute lease allowance) and
while it has created fewer than 350 artifacts. After that it still renders and returns
the leads it already holds, reporting no capacity so unstarted leases go back. Within
20 minutes of the lease limit, a model is leased to the helper only if 1.2 times its
slowest recent helper lead (or 10 minutes, with none yet) still fits before that limit.

ICON uses its exact-cycle static compressed feed first, retaining v1 fallback.
The per-request limit is 15 seconds, including transfers, with 5/8-second socket
limits and no repeat on the same URL in that call. A five-minute failure marker
is shared among processes on that runner; success on another variable does not
erase it. Already verified fields remain cached. One failed helper preparation
can retry on the same lease; another failure or lost heartbeat releases it through
the existing recovery path. Local failed preparations have a bounded three-minute
local preference. This is not a cross-runner field-cache sharing mechanism.

The 90-second cleanup submission window remains in place while its backlog is
large; this update does not pretend that deletion or hosted-runner startup is free.
Fewer unnecessary rollovers reduce how often those costs interrupt new inputs.

## Total Precipitation Panel Correction

Only the first panel of `acptot` receives the magenta snow-area hatch. The first
panel of `acrain` remains plain total precipitation; its snow and snow-depth
panels retain their scientific values and styling. From 2026111812, only the
`acrain`/`acrain1` winter composite revision advances to 12. At deployment the
only published charts of that cycle are ICON, so this selectively repairs those
two layouts without rebuilding ICON's other products or earlier cycles.

## Selective Marker Density

GFS and ICON use stronger local prominence and wider search radii for pressure,
height, temperature, vorticity, precipitation and wind markers in both domains.
Nearby similar H/L and W/C markers are consolidated before annotation. Other
models retain their existing criteria. This changes annotations only, not the
source fields, contours, shading or snow thresholds; published images are not
invalidated or force-rebuilt.
