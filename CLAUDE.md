# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Treeline is a GeoDjango application that models the topography of mountains: their
**prominence**, **isolation**, and related hierarchies. It stores summits, cols, rivers,
and confluences as geographic points and exposes them through HTML list/detail pages,
statistics, tree/forest visualizations, and GeoJSON endpoints that feed OpenLayers maps.

Stack: Django 6, Python 3.14, PostGIS (via `django.contrib.gis`), `uv` for dependency
management. Config is read from `.env` through `python-decouple`.

## Commands

```bash
uv sync                              # install deps (incl. editable ../python/django-cairn)
uv run python manage.py runserver    # dev server
uv run python manage.py migrate
uv run python manage.py makemigrations
uv run python manage.py test                       # all tests
uv run python manage.py test mountains             # one app
uv run python manage.py test mountains.tests.Foo   # one test case/method
./db_import.sh                       # dump on amos (via ssh), then DROP + recreate `treeline` here from it
uv run python manage.py refresh_map_zooms   # the map's zoom table: after imports, edits, and migrate (see below)
uv run python manage.py refresh_rankings    # summit pages' slope/horizon tables: likewise (~2.5 min)
```

Running the tests builds a throwaway `test_treeline` database, which needs two one-time
grants — `kvik` is neither a superuser nor able to create databases by default:

```bash
sudo -u postgres psql -c 'ALTER ROLE kvik CREATEDB'
sudo -u postgres psql -d template1 -c 'CREATE EXTENSION postgis'   # so new DBs inherit it
```

Without the first, `manage.py test` reports "permission denied to create database"; without
the second, it gets as far as `CREATE EXTENSION postgis` and stops at "must be superuser".

### Vertical datums

Every `NamedPoint.altitude` is stored as its source gave it, in `altitude_datum` (a
`core.VerticalDatum`: Bpv, PL-EVRF2007, EGM2008, ETRS89-h, …; null = unknown).
`altitude_egm2008` is that altitude converted to EGM2008, the canonical system, by
`core/functions/heights.py` on every save. Every metric and invariant (prominence, dominance,
isolation, slope, horizon, the key-col/parent/mouth checks, the map's declutter) compares
`NamedPoint.height` instead: a column the database generates as `COALESCE(altitude_egm2008,
altitude)`, so EGM2008 wherever it converts and the altitude as given where its datum is unknown.
Pages show `altitude` with its datum. Use `point__height` / `point.height` in new metric code,
never `altitude`. The conversion needs PROJ grids that pyproj does not ship. Fetch them once
per machine (the desktop and amos), then fill the column:

```bash
mkdir -p ~/.local/share/proj
for g in sk_gku_Slovakia_ETRS89h_to_Baltic1957 cz_cuzk_CR-2005 pl_gugik_geoid2021-PL-EVRF2007-NH \
         pl_gugik_geoid2011-PL-KRON86-NH at_bev_GEOID_GRS80_Oesterreich us_nga_egm08_25; do
    uv run pyproj sync --file $g --target-directory ~/.local/share/proj
done
# Taiwan's TWVD 2001 has no PROJ grid: the hybrid geoid TWGEOID18h (ISG, CC BY 4.0) as one
uv run python manage.py install_isg_grid \
    https://isgeoid.polimi.it/Geoid/Asia/Taiwan/public/Taiwan_2018_TWGEOID2018h_gravG_20201201.isg tw_isg_twgeoid18h
uv run python manage.py recompute_altitudes
```

Without a grid, a conversion stores null and logs a warning; it never stores the
unconverted number (PROJ's "ballpark" fallback is refused). A datum EPSG cannot route to
EGM2008 names its geoid grid in a PROJ string instead (`+geoidgrids=…`, as TWVD2001 does).
The grids must be readable by the user that uwsgi runs as.

### Lidar (`lidar/`)

Offline tooling, desktop only (`uv sync --group lidar`): Slovakia's DMR 5.0 lidar (1 m) against the
database. The server needs none of it — only the changesets it writes.

The lidar is kept as `lidar/compact.py` copies: integer centimetres (the GDAL scale says 0.01),
3–4× smaller than the float32 the agencies ship, every cell within 5 mm, checked as written.

All the data sits under one root, `TREELINE_DATA` (default `/mnt/data/treeline`); `lidar/data.py`
builds every path from it, so moving the data means setting that variable, not editing tools (a
source's own variable, e.g. `TREELINE_DMR5`, still overrides its one path). The integer-cm copies
are in `intcm/<country>/`, apart from the originals: `SK/dmr5_etrs89.tif` (46 GB), `CZ/`, `AT/`,
`PL/EVRF/` (sheets + index.json), `PL/KRON86/tiles/` and `DE/<state>/` (found through the tile
indexes), and the Alpine `CH/`, `FR/`, `SI/`, `IT/<region>/` (tile indexes too; Italy's heights as given, no free grid
converts them), which `joint.py` reads. Each downloaded country keeps its
downloader beside its tiles. Readers take heights through `catchments.heights()`, which applies
the scale; the older tools that read raw values (`prominence.py` and what imports its `SOURCE`)
read `intcm/SK/dmr5_etrs89_m.vrt`, the Slovak copy as float metres. `lidar/coverage_map.py` maps
which source covers what (`coverage/`). `lidar/joint_grid.py` builds the joint terrain once into 4 km blocks for runs
(`joint.py --grid DIR`) and extends a built grid with more sources (`extend`).

`joint.py` runs grow: tiles sit in one EPSG:3035 frame over Europe, and every tile and merged
block is kept in `$TREELINE_DATA/store/joint` (`--store`) under a hash of its files (with each source's
height system and PROJ grids), the reader's code and the threshold (`catchments.run_store`). Adding a country or widening the box floods only the
tiles the new files reach; a run cut off resumes. Each top in the output is `border` (its key col
may still change with data beyond the edge) or settled, and `parent_proven` says its parent cannot
change either (`catchments.walk_settled`). `catchments.py store-gc STORE [--delete]` drops blocks
no run listed in `STORE/runs/` uses.

```bash
uv run --group lidar python lidar/prominence.py --out OUT   # every P100, blind: ~12 min, cached in ~/.cache/treeline/lidar
cd lidar && uv run --project .. --group lidar python parents.py --out OUT   # TreeLine's prominence parents
LIDAR_DB=db.json uv run python manage.py shell < lidar/export_db.py
cd lidar && uv run --project .. --group lidar python compare.py db.json OUT osm-peaks.json > cmp.json
python3 lidar/report.py cmp.json report.html
uv run --group lidar python lidar/changeset.py cmp.json db.json NEW.json
uv run python manage.py apply_lidar_changeset NEW.json --dry-run   # then without, here and on amos
```

The exact way, which supersedes the pooled `prominence.py`/`parents.py` above: the catchment
engine floods the full 1 m grid in tiles and stitches them (`lidar/catchments.py`, tested against
the one-piece flood in `lidar/test_catchments.py`). DMR 5.0's spikes are filtered first; tops
whose ground reaches the edge of the data are flagged and keep the database's key col and parent.

```bash
cd lidar && uv run --project .. --group lidar python catchments.py dmr5 --out P10.json   # all of Slovakia: ~47 min, 10 workers
CATCHMENTS=lidar/P10.json OUT=DIR uv run python manage.py shell < lidar/catchments_db.py # changesets + DIR/review.json
uv run --group lidar python -m unittest lidar/test_catchments.py
```

The one-graph way (2026-12-16), meant to replace matching lidar runs to model runs: `lidar/hetero.py` floods the
lidar (1 m, EPSG:3035, P10) and GEDTM30 (1″, P100) as one graph per landmass. The lidar region is every 1″ model
cell the lidar tiles with data hold whole; there a 1 m cell reads the lidar wherever it has ground, else the lowest
lidar beside it in a cell the lidar covers whole (decided once, on 4 m samples, kept under `STORE/coverage`), else
the model cell's height (lakes, gaps, foreign strips: tops there are flagged `gap`, model quality). So the regions
meet only along the outline: JOIN round every cell not covered (the first design) kept billions of nodes open
through the merges. The other region's cells are JOIN (-1500) in each frame, the ocean is SEA (-2000: final,
settles what reaches it), unknown is NO_DATA. Each
region runs in tiles through the store with its open edge kept (`run_store(..., keep=True)`), and
`catchments.join` floods the two leftovers together across the pairs of touching cells. Exact for that graph
(`lidar/test_join.py` against the one-piece flood). `hetero_chain.py` prints a summit's walk, `hetero_errors.py`
the model's error measured against the lidar.

```bash
cd lidar && uv run --project .. --group lidar python hetero.py 42.8,55.3,2.9,24.7 -35,82,-18,191 OUT.json --jobs 20 --store DIR
uv run --group lidar python -m unittest lidar/test_join.py lidar/test_hetero.py
```

`catchments.py world` is the same idea on the 1″ world model for whole continents: GEDTM30 v1.2
(OpenGeoHub, CC BY 4.0, bare earth; `lidar/gedtm30.py`), with Copernicus GLO-30's water-body masks for
the sea (`$TREELINE_DATA/copernicus/aux`, the only Copernicus layer kept). FABDEM (non-commercial) and
Copernicus's heights (a surface model, canopy included) are deleted; `lidar/tiled.py`, which ran South
America on Copernicus (`lidar/southamerica/README.md`), has no tiles left to read: South America is to be
redone on GEDTM30.

Countries come from OpenStreetMap's borders (`$TREELINE_DATA/borders/*.geojson`, made by
`lidar/osm_borders.py` from an extract or fetched by `lidar/borders.py fetch PL SK …`): a point
within 100 m of a line is in both countries (10 m in Europe, where the outlines are cadastral and every
outline near the point is a European country's). Natural Earth (a few hundred metres off, padded by
1 km) decides only where no outline is on disk, and `catchments_changeset.py` says how many tops
that was: fetch the outlines of every country a run touches before it.

Beyond the border, GEDTM30 fills in (a 30 m model): anything it decides is flagged less precise. Names come from an OpenStreetMap extract (what
Freemap draws). `apply_lidar_changeset` is idempotent and checks each point's name before
touching it, so a changeset can be applied locally, re-imported over, and applied on amos.
Changesets are data, not code: they are not committed (`lidar/changesets/` ignores everything)
but kept in `/mnt/data/treeline/products/` and copied to amos's `lidar/changesets/` with scp.

`.env` (not committed) must define: `SECRET_KEY`, `DB_PASSWORD`, `DEBUG`, `ALLOWED_HOSTS`,
`INTERNAL_IPS`, `EMAIL_PASSWORD`; optionally `FREEMAP_TOKEN` (a Freemap app token: its outdoor tiles at
zoom 19 and closer need it, and without one the map stops at 18). The database is PostGIS, name `treeline`, user `kvik`,
localhost — see `treeline/settings.py`. `db_import.sh` pulls the SQL dump from a remote host
`amos` over `scp`, so it only works on the maintainer's machine.

## Domain model (the core abstraction)

Everything geographic bottoms out in `mountains.models.point.NamedPoint`: a name, a
PostGIS `PointField` `location` (lon/lat, SRID 4326, geography), and an `altitude`.
`Summit` and `Col` each **wrap** a `NamedPoint` through a `OneToOneField` named `point` —
so a summit's coordinates, name, and altitude are always accessed via `summit.point.*`,
and almost every query must `select_related('point')` to avoid N+1s.

The interesting relationships hang off `Summit` (`mountains/models/summit.py`):

- **Prominence** — `prominence = point.altitude − key_col.point.altitude`. `key_col` is the
  saddle (a `Col`) connecting this summit to higher terrain; `prominence_parent` forms a
  tree of summits. `island_high_point` summits use their full altitude as prominence.
- **Isolation** — distance from the summit to `nearest_higher_point` (a raw `PointField`,
  the closest higher ground), with `isolation_parent` pointing at the summit that ground
  belongs to.
- **Slope** and **Horizon** parents — two more alternative parent hierarchies
  (`slope_parent`, `horizon_parent`/`horizon_parent_std`) with their own geometric metrics.

`Col` links summits (`key_for` reverse of `key_col`) and optionally to a `River` for
hydrological connectivity; a river's `source` and `mouth` are both `NamedPoint`s, so a
junction carries its own name and countries. `River`, `Source`, `Note`, and the
`PointName` (multilingual names) round out the app. `core` provides `Country`/`Language`
and geodesic helpers (`core/functions/world.py`); `users` supplies the custom
`AUTH_USER_MODEL = 'users.User'`.

### The global map loads by view

The map fetches summits and cols tile by tile from `map/features.json`
(`mountains/views/map_features.py`), never the whole database. Which summit shows from which
zoom (spacing 48 px, `core/functions/declutter.py`) and each summit's edge to its parent in every
hierarchy are stored in `SummitMapZoom`, rebuilt whole by `mountains/map_zooms.py`, and only
explicitly: `refresh_map_zooms` after an import or a batch of them, after edits, and after
`migrate` on a deploy (`apply_lidar_changeset` rebuilds only with `--refresh-map`). A map request
never rebuilds: a rebuild is global, ~25 s at 240 000 summits and minutes at millions, so the map
shows the table as last built until the command runs. The data version (`mountains/views/cache.py`)
moves once per committed transaction, never at each write inside one.

The summit page's "slope to" and "horizon to" tables work the same way: which 26 summits each
lists is stored in `SummitRanking` (pk arrays), rebuilt whole by `refresh_rankings`
(`mountains/rankings.py`, the top-k search in `core/functions/parents.py`), never by a request.
The page measures only the summits named there; a summit with no row yet is ranked live, over
every summit (~1.5 s).

## Key patterns to follow

**Composable QuerySet `with_*` methods.** The expensive annotation and prefetch logic lives
in `SummitQuerySet` / `ColQuerySet` as chainable methods (`with_point()`, `with_prominence()`,
`with_isolation()`, `with_slope_parent()`, `with_horizon_parent()`, `with_full_name()`,
`only_complete()`, …). Views compose these rather than writing raw annotations. Metrics like
`prominence`, `isolation`, `slope`, and `angle` become queryset annotations that ordering and
filtering then reference by those names — add new derived metrics as a `with_*` method, not
inline in a view. `Summit.compute_*()` methods prefer an existing annotation before recomputing
in Python.

**`to_dict()` / `to_geojson()` serialization.** Models that appear on maps implement these
(and inherit the `GeoJsonMixin` contract via `GeoModel`). Map views build a GeoJSON
`FeatureCollection` where each feature's `properties.type` (`summit`, `col`, `isolation_point`,
`prominence_line_up/down`, `isolation_line_first/second`, …) drives styling in the frontend
(`static/js/*.js`). Keep that `type` vocabulary consistent between Python and JS.

**Views are packages, not single files.** `mountains/views/` splits into `summit/`, `river/`,
`tree/`, plus `col.py`, `confluence.py`, `statistics.py`. Function-based map builders live in
`mountains/views/__init__.py`; class-based list/detail/JSON views live in the subpackages and
are re-exported so `mountains.urls` can reference `views.summit.X`. Add new views to the
relevant subpackage and re-export through its `__init__.py`.

**`cairn` base classes.** `../python/django-cairn` (editable dependency) provides `AdminModel`
(admin add/change/delete URL helpers — used everywhere via `GeoModel`) and
`OrderableListView` (the base for list views; subclasses define an `ORDERING` dict mapping
query-string keys to ORM field paths and override `parse_get_arguments`/`get_queryset`).
Model `admin.py`, `forms/`, and `views/` are likewise split per-model rather than monolithic.

**Coordinate order.** GeoDjango `Point` is `(x=lon, y=lat)`. `location.y` is latitude,
`location.x` is longitude; the geodesic helpers in `core/functions/world.py` take `(lat, lon)`
tuples. Getting this backwards is the most common bug here.
