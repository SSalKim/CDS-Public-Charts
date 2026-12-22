"""Model verification against KMA ASOS and domestic radiosondes (plan 12-17, thread "수치모델 검증").

Surface forecasts are not extracted again: the meteogram station packs (one per model cycle, every
ASOS station, KMA grid-point rule, model terrain in ``grid.terrain_m``) are the forecast files.
Upper-air forecasts are cut once per cycle to a small native-grid box around the sonde stations,
because the sonde position (it drifts) is known only after the launch.

R2 layout (all under ``verify/``):
  index.json                                upper packs, obs days, daily digests (no-cache; the only state)
  obs/asos/{YYYYMMDD}.json.gz               ASOS hourly obs of one UTC day (permanent, shared with the meteogram)
  obs/sonde/{YYYYMMDD}.json.gz              fixed-station radiosonde ascents at standard levels (permanent)
  forecast/{YYYYMMDD}.json.gz               every station's forecast values of one init date (permanent)
  upper/{model}/{cycle}.{rev}.bin.gz        upper-air box fields, 12-hourly leads (deleted after ~14 days)
  daily/{YYYYMMDD}.json.gz                  score sums of the 00/12 UTC cycles of one init date (permanent)
  stations.json                             which models fitted each station lately (weekly guidance)
  summary.json                              what the page opens: per-day Day 1-7 sums, 30-day lead sums
In the private bucket (never public): state/verify/weathernext/{cycle}.json.gz, WeatherNext 3 station forecasts
(``openmeteo``).
"""
