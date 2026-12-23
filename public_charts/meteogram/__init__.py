"""Point forecast (meteogram) data: Korea-box grid time series, station packs and a DEM.

R2 layout (all under ``meteogram/``):
  index.json                               models -> cycles -> current grid/station objects (no-cache)
  stations.json                            side-panel stations with coordinates and elevation
  grid/{model}/{cycle}.{rev}.bin           native-grid time series of the Korea box (immutable)
  station/{model}/{cycle}.{rev}.json       every default station for one model cycle (immutable)
  (verify/upper/ecmwf/{cycle}.{rev}.bin.gz  ECMWF 00/12 UTC upper-air verification pack cut from the same
                                           APIHUB gb1 downloads; the cycle record's ``upper``, expires with it)
  dem.{rev}.bin                            Copernicus GLO-90 elevation, ~250 m (immutable)
"""
