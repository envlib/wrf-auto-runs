# wrf-auto-runs

Automated pipeline to run the WRF (Weather Research and Forecasting) model using ERA5 reanalysis data or WRF output as boundary and initial conditions. All configuration is driven by a single `parameters.toml` file. Runs inside a Docker container with WRF 4.7.1-ARW and WPS 4.6.0 pre-installed.

The recommended workflow is **unified per-chunk**: with `[restart].enable=true` set in `parameters.toml`, each container invocation runs its own preprocess + WRF for one chunk of the simulation (length `interval_days`). For `stop_after_upload=true` the container exits after one chunk and SLURM submits a chained job per chunk; for `stop_after_upload=false` the container loops internally through all chunks. Only wrfrst (chunk handoff) and namelists (debug archive) round-trip through S3 — wrfbdy/wrffdda/wrfinput/wrflowinp/trmask are local-only, which avoids hours of redundant network transfer for long FDDA-enabled runs.

A **single-stage** workflow (one container does everything end-to-end) is supported for short runs that fit in one job. A **legacy split workflow** (preprocess job → WRF job, handed off via S3) is preserved for backwards compat.

## Prerequisites

- Linux with Docker installed (your user must be in the `docker` group)
- WPS_GEOG static geography data — see the **WPS_GEOG path** section below for the download

## Quick Start (Unified Per-Chunk — Recommended)

```bash
# Edit parameters.toml — at minimum fill in [domains], [time_control], [remote] credentials,
# and the [restart] section:
#   enable = true
#   interval_days = N
#   stop_after_upload = false   # local dev: one container loops through all chunks
cp parameters_example.toml parameters.toml

# Run the chunked pipeline. With stop_after_upload=false, one container loops through all
# chunks until sim_end. With stop_after_upload=true, ./run_local.sh re-runs once per chunk
# (mirrors the SLURM chained-jobs pattern locally — useful for testing the resume-from-S3 path).
./run_local.sh

# Or run a single chunk for iteration / debugging:
./run_one_chunk.sh   # SLURM cluster
docker compose run --rm chunk   # local
```

**On a Slurm cluster, use [`launcher/`](launcher/README.md):** a project dir is just `parameters.toml` (with
`stop_after_upload = true`) plus a small `launcher.toml`, and `launcher/submit --cluster <name> --site <site.toml>
<project_dir>` queues the whole chain. Nothing is copied per project or per cluster.

## Quick Start (Single-Stage)

For short runs that fit in one job and don't need restart support:

```bash
cp parameters_example.toml parameters.toml
# Leave the [restart] section commented out

docker compose up -d           # Run and detach from process
docker compose logs -f         # Look at the logs go!
docker compose down            # Clean up after completion / failure
```

## docker-compose.yml

### WPS_GEOG path

The local WPS_GEOG path must be mapped to /WPS_GEOG in the docker image:

```
- /local/path/WPS_GEOG:/WPS_GEOG
```

The static data for NZ can be downloaded and extracted like this:

```bash
wget -N https://b2.envlib.xyz/file/envlib/wrf/static_data/nz_wps_geog.tar.zst
tar --zstd -xf nz_wps_geog.tar.zst
rm nz_wps_geog.tar.zst
```

### Mount the data directory

WRF in the docker image runs all processes in `/data`. Mount this path to a local drive to inspect intermediate files:

```
- /local/path/test_data:/data
```

## Configuration

All settings live in `parameters.toml`. See `parameters_example.toml` for a fully annotated template.

### Top-level

- **`n_cores`** — Number of MPI processes for `wrf.exe` (max ~24 before efficiency drops).
- **`n_cores_preprocess`** — Number of MPI processes for `metgrid.exe` / `real.exe` / `ndown.exe`. Default `4`. Bump higher (8–16) to speed up long preprocessing runs. Requires the gfortran preprocess image (built dmpar from `wrf-wps-wvt-debian:1.3` onward).
- **`preprocess_only`** — Run preprocessing through `real.exe`, then exit without invoking `wrf.exe`. Useful for testing the preprocessing chain in isolation; inputs are left in the local `run_path` for inspection.
- **`cleanup_inputs`** — Default `true`. Deletes intermediate preprocessing files (met_em, ERA5 NetCDF, WPS int files) locally as the run progresses. Set to `false` to keep everything for inspection.
- **`upload_end_frame`** — Default `false`. A run that ends exactly at midnight leaves a single-frame wrfout named like a new day; the hindcast pattern skips it (the next week's job rewrites it, and may run first). A single-stage forecast whose last lead lives in that frame sets it `true`. Env var override.
- **`[input]`** — `kind = 'era5'` (default) | `'wrf'` (implied by `[remote.wrf]`) | `'intermediate'`. With `'intermediate'` and `prefix = 'IFS'`, the WPS intermediate files `IFS:<date>` are already in the data directory (staged by an external tool such as `cfdb-to-int`): no download, no conversion, `fg_name` points at the prefix, and the files are removed after metgrid when `cleanup_inputs` is true. Single-stage only; `[sst].source` must be absent (or `'era5'`, the default, meaning "from the input"); a `[remote.era5]` block is ignored; the staging tool owns the extent check.
- **`[hooks]`** — `on_output_file = '<command> {path}'` runs a command per completed output file (`{path}` = the local file under its archived colon-free name, ncks-filtered only when its stream has an `output_variables` list); with `[remote.output]` after the upload succeeded and before the local delete. Optional `match` (fnmatch on the basename, default `*`), `timeout_seconds` (900), `grace_seconds` (60). Never raises: a failure, timeout, bad command string or undecodable output is printed (Sentry warning when configured) and WRF continues; the hook runs in its own process group, and a timed-out hook gets SIGTERM, the grace period, then SIGKILL to the whole group. The tail of the hook's stderr is printed on success too, so the pipeline log records what each hook did. Without `[remote.output]` the hook is the *only* consumer: each matching file is filtered/renamed as usual, handed to the hook, and deleted after the hook succeeds (`delete_on_success`, default `true`) or kept when it fails; non-matching files and everything else stay in `run_path` as before.
- **`run_uuid`** — Optional 13-char hex identifier for the run. Normally generated fresh per run; set explicitly to resume a chunked run against an existing `inputs/<run_uuid>/` prefix on S3, or to make a run reproducible by uuid. Precedence: env var > TOML > generated.
- **`output_variables` / `output_presets` are PER OUTPUT FILE** (image 2.13 / avx512 1.6 on). Each `[time_control.*]` block below takes its own optional `output_variables`; a top-level `output_variables` / `output_presets` is refused with the new location. Resolved at call time (`utils.resolve_stream_variables`), one row per stream in `defaults.OUTPUT_STREAMS`.
- **`[time_control.history_file] output_presets` / `output_variables`** — wrfout. Presets (e.g. `'wrf_to_int'`, `'wvt_2d'`) expand to the wrfout variables a tool needs and union with the list. Coordinate and auxiliary 3D variables are included automatically; a name a file lacks is warned and dropped per file (d01/d02 differ). Omit both to keep all variables.

### `[restart]`

Activates the unified per-chunk workflow (the recommended mode for production runs). With `enable=true` and `preprocess_only` not set, each container invocation runs its own preprocess + WRF for one `interval_days` chunk; chunk boundaries auto-detect from the latest wrfrst on S3.

- **`enable`** (default `false`) — Master switch.
- **`interval_days`** (required when `enable=true`) — Chunk window length and WRF `restart_interval` (set to `interval_days * 24 * 60` minutes). Each chunk writes a wrfrst at chunk_end and uploads it to `inputs/<run_uuid>/` (only the latest per domain is kept on S3; older ones are deleted automatically).
- **`stop_after_upload`** (default `false`) — When true, each invocation processes one chunk and exits cleanly (achieved by overriding `end_date*` in the namelist to `chunk_end`). Designed for SLURM chained jobs: queue multiple `sbatch chunk.sl` invocations reusing the same `RUN_UUID` (`launcher/submit` computes how many chunks are needed and submits them via `--dependency=afterany`). When true, **disables auto-cleanup of `inputs/<run_uuid>/` regardless of `cleanup_inputs`** — manually purge after the simulation completes. When false, the chunk loop runs internally until sim_end (best for local docker-compose dev).

Notes on chunked-run behaviour:

- `apply_restart_namelist` automatically sets `write_hist_at_0h_rst=.true.` so each restart chunk writes a wrfout frame at chunk_start; combined with WRF's `NF_CLOBBER` open-for-write semantics, the next chunk's full 8-frame wrfout file overwrites the prior chunk's 1-frame placeholder at the same filename. Net effect: `Feb13_00_00_00.nc`, `Feb14_00_00_00.nc`, etc. all end up as 8-frame day files after the chain finishes.
- ⚠ **The clobber above depends on the two files having the SAME name, so never change the archive naming convention mid-chain.** A chain that straddles such a change uploads the 1-frame placeholder under one spelling and its 8-frame replacement under the other; they are different object keys, nothing is overwritten, and the archive keeps a file with an eighth of the data beside the good one. Cut over at a chain boundary. (This is why the colon rename below shipped with duplicate-date detection on the reader side.)
- The wrfout file at chunk_end IS skipped on upload when chunk_end falls exactly at midnight (00:00:00) — that file is a "deceptive partial day" containing just the rollover frame, which is captured either in the next chunk's clobber or in the final chunk's wrfrst. Mid-day end_dates produce non-deceptive multi-frame final files and are uploaded normally.

### Archived output filenames have no colons

Uploaded output is named `wrfout_d01_2023-01-02_00_00_00.nc` — colons are replaced with underscores so the files are painless in shell globs, rclone filters and S3 keys. The same applies to `wrfxtrm`, `wrfzlevels` and `wrfplevels`.

- **The model is not configured for this.** WRF and WPS are untouched; `monitor_wrf` adds a `':' -> '_'` rule to the `rename_dict` it already uses for domain renumbering, so the rename happens on local disk immediately before upload. Files still on disk mid-run, and the `Times` values *inside* every file, keep their colons.
- **`wrfrst` is deliberately excluded.** A restart file has to return to `run_path` under exactly the name `wrf.exe` reconstructs for itself, so renaming it would break the chunk handoff. It cannot reach the renamer anyway: `rename_files` only ever receives `query_out_files` output, which prefix-filters to the `defaults.OUTPUT_STREAMS` prefixes.
- **Archives written before this change keep their colons permanently** and cannot be regenerated, so both spellings will coexist indefinitely. `download_wrf.py` and `download_ndown_input.py` request both when consuming a prior run's output, and collapse a date found under both to one file (underscore wins — it is by construction the later upload).
- WRF's `nocolons` namelist option was evaluated for this and **rejected**: it rewrites *every* filename WRF constructs, including the `met_em` input `real.exe` opens, and it permanently disables WRF's own `NUM_METGRID_SOIL_LEVELS` consistency check by breaking a date-string comparison it depends on. Do not re-propose it.

### `[time_control]`

Simulation period and output configuration.

- **`start_date`** — Desired *output* start (timestamp of the first wrfout frame). The actual WRF integration begins `[time_control.history_file].begin_hours` before this; that leading span is spin-up and produces no wrfout.
- **`end_date`** or **`duration_hours`** — Simulation end. `duration_hours` is measured from `start_date` (i.e. covers only the output window, not the spin-up).
- **`interval_hours`** — ERA5 boundary-condition update interval.
- **`[time_control.history_file]`** — wrfout interval per domain (`interval_hours`, whole minutes: write 5 min as `0.08333333333333333`; a sub-hourly interval must divide a day; give d01 the finest interval, since only d01 steps to its output times) and spin-up length in hours (`begin_hours`). `begin_hours > 0` shifts the real WRF start back by that amount; the namelist's `history_begin_h_<n>` suppresses output for the leading span. In unified chunked mode the orchestrator submits enough chunks to cover the extended window and each chunk gets a chunk-aware `history_begin_h` so output starts cleanly at `start_date`.
- **`[time_control.summary_file]`** — Enable wrfxtrm daily diagnostic output.
- **`[time_control.z_level_file]`** — Enable wrfzlevels height-interpolated output at specified AGL heights. Optional `output_variables` (any of `U/V/T/RH/GHT/S/TD/Q/P_ZL`; `Z_ZL` always kept).
- **`[time_control.p_level_file]`** — Optional; off unless `output = true`. WRF's pressure-level diagnostics (`&diags p_lev_diags`, stream auxhist23) → `wrfplevels_d0N_<date>.nc` at the wrfout interval and `begin`. `p_levels_hpa` in **hPa, strictly descending** (WRF keeps its search index across levels and writes every later level as missing otherwise); `output_variables` (any of `U/V/T/RH/GHT/S/TD/Q_PL`; `P_PL` always kept — WRF writes every field at every level, so pruning is by field only); `extrap_below_grnd` (1 = −999 below the lowest model level, default; 2 = extrapolate, UPP method); `use_tot_or_hyd_p` (default 2). `p_lev_missing` is fixed at −999. The three settings and the level set are stamped on every archived file as `p_lev_*` global attributes (WRF records none of them). Refused: non-descending or duplicate levels, levels outside (0, 1100) hPa, above `p_top_requested`, > 100 levels, unknown fields, a history interval of 0, raw `[diags]`/`auxhist23_*` passthrough of the keys it owns. `U_PL`/`V_PL` are **grid-relative**. ⚠ Needs base `wrf-wps-intel-wvt-ubuntu` ≥ 2.7 (avx512 ≥ 1.3, wvt-mr ≥ 1.1): earlier `start_em` passed moist θ to the init-time `pld`, so the first frame of every run and every restart had `T_PL`/`RH_PL`/`TD_PL` warm-biased by (1 + 1.61 qv), ~2 K at 850 hPa. ⚠ Under `use_adaptive_time_step` (the default) WRF computes the diagnostic on every step, not only at output times. A data-level failure on an aux file (a requested field absent, ncks failing) delivers that file **unpruned** with a warning; an aux file that cannot be opened is **withheld** (alerted once, left in `run_path` for a retry). Neither blocks the other streams. `output` must be explicit; `output_variables = []` is refused (omit the key to keep everything); without adaptive stepping the output interval must be a whole number of time steps (WRF computes the diagnostic only on such steps). ⚠ `extrap_below_grnd` and `use_tot_or_hyd_p` are shared with the z-level diagnostic, so setting them here changes `wrfzlevels` too.

### `[domains]`

Domain geometry (replaces the WPS `&geogrid` namelist section). Array fields must have one value per domain.

- **`run`** — Optional list of which domains to actually run (e.g. `[3, 4]`). When omitted, all domains run. The pipeline renumbers domains internally and renames output files back to the original numbering.
- **`dx`**, **`dy`**, **`map_proj`**, **`ref_lat`**, **`ref_lon`**, etc. — Projection and grid parameters.
- **`e_vert`**, **`p_top_requested`**, **`parent_time_step_ratio`** — Vertical levels, model top, and time-step ratios.
- Any key not consumed by the pipeline passes through directly to the WRF `&domains` namelist section.

### `[physics]` / `[dynamics]`

Optional overrides for WRF physics and dynamics schemes. Sensible defaults are built in (see `parameters_example.toml` for the full list with alternatives). Scalar values apply to all domains; arrays set per-domain values.

### `[fdda]`, `[bdy_control]`, `[grib2]`, `[namelist_quilt]`, `[diags]`

Direct WRF namelist passthrough sections. All keys are forwarded to their respective namelist sections.

**`[fdda]` — nudging covers the WHOLE integration** (image 2.14 / avx512 1.7 on). WRF stops grid/spectral nudging once
`xtime > gfdda_end_h*60`, and `xtime` counts minutes from the **simulation** start — `SIMULATION_START_DATE`, carried
through every restart. So the pipeline derives `gfdda_end_h` = hours from that start (the real WRF start, spin-up
included; on a restart, read from the wrfrst, which also covers a run seeded from another run's restart) to the run's
final `end_date`. Earlier images counted from the chunk start (every chunk after the first ran unnudged) or from
`start_date` (nudging stopped `begin_hours` before the end). Three guards:
- **refusals** at namelist time: a pinned `gfdda_end_h` that stops before the run ends; a pinned `gfdda_interval_m` other
  than `interval_hours*60`; `grid_fdda = 2` without `xwavenum`/`ywavenum` (WRF's 0 nudges only the domain mean);
  `[time_control]` `reset_simulation_start` or `run_days/hours/minutes/seconds` on a nudged run (they move WRF's clock);
- **pre-flight** (`utils.preflight_nudging`, top of `monitor_wrf`): `wrf.exe` is not started unless the realised
  `namelist.input` nudges every nudged domain through this run's end, measured from WRF's own origin;
- **WRF's record at delivery** (`utils.check_wrfout_nudging`): a wrfout whose `XTIME` passes `GFDDA_END_H*60` is alerted
  (log + Sentry error), still delivered.

⚠ The WRF Registry says "from start of run" for both the stream alarms and nudging, but alarms count from the CLOCK
start (the restart time) and nudging from the SIMULATION start.

### `[remote]`

Rclone configuration for data transfer (uses rclone config syntax).

- **`[remote.era5]`** — Source for ERA5 boundary-condition files.
- **`[remote.wrf]`** — Source for WRF output files (alternative to ERA5). Includes a `domain` key to specify which domain's wrfout files to use (e.g. `d03`). When present, the pipeline downloads wrfout files and converts them to WPS intermediate format using `wrf_to_int` instead of ERA5.
- **`[remote.output]`** — Destination for WRF output uploads, the `inputs/<run_uuid>/` handoff prefix (split workflow), and `logs/<run_uuid>/` failure-log uploads.

### `[ndown]`

Optional downscaling from a prior WRF run. The `[ndown.input]` sub-section specifies the rclone remote where prior parent-domain wrfout files are stored. Two modes, selected by the length of `[domains].run`:

- **Single (`run = [N]`)** — `ndown.exe` produces `wrfinput_dN` / `wrfbdy_dN` from the prior parent's wrfout, then `wrf.exe` runs domain N standalone. Example: `run = [3]` downscales a prior d02 wrfout to d03.

- **Nested-run (`run = [N, M, ...]`)** — `ndown.exe` produces `wrfinput_dN` / `wrfbdy_dN` as above, then `wrf.exe` runs N plus the listed nested children in a single invocation using two-way nesting. The inner nests get their boundary conditions from the in-run WRF simulation of N, **not** a second `ndown.exe` call. Each subsequent domain's `parent_id` must point at a domain earlier in the list. Example for a 12km → 3km → 1km hierarchy where the 12km has already been run:

  ```toml
  [domains]
  run = [2, 3]            # ndown 12km→3km, then wrf.exe runs 3km + 1km nested
  ```

**ndown and output variable filtering:** `ndown.exe` requires essentially **all** wrfout variables. It calls `input_history()` which reads every registered state variable from the coarse-domain wrfout file — all 3D atmospheric fields (U, V, W, T, P, PB, PH, PHB, MU, MUB, moisture species), all surface and soil fields, vertical coordinate data, and 119 additional fields flagged for ndown interpolation in the WRF Registry (land use, urban, radiation accumulators, ocean mixed-layer, etc.). Because of this, wrfout files that have been filtered with `output_presets` or `output_variables` should not be used as ndown input — missing variables will cause ndown to fail. The pipeline already handles this correctly: wrfout files downloaded for ndown input are never filtered.

### `[sentry]`

`dsn` may be left out of the file and supplied as the `SENTRY_DSN` environment variable instead (a credential-free config); `tags` are attached to every event.

Optional Sentry error tracking. Provide a DSN and optional tags.

### `[no_docker]`

Local (non-Docker) mode. Uncomment and set four paths (`wps_path`, `wrf_path`, `data_path`, `geog_data_path`) to run outside the container. This is really only used for debugging.

## Running Locally

To run without Docker, uncomment the `[no_docker]` section in `parameters.toml` and set the required paths:

```toml
[no_docker]
wps_path = '/path/to/WPS-4.6.0'
wrf_path = '/path/to/WRF-4.7.1-ARW'
data_path = '/path/to/working/directory'
geog_data_path = '/path/to/WPS_GEOG'
```

Then run:

```bash
uv run wrf-auto-runs/main.py
```

Set `preprocess_only = true` in `parameters.toml` to run preprocessing only and exit before `wrf.exe`. Inputs are left in the local `run_path` for inspection.

## Pipeline Steps

### Unified per-chunk (`[restart].enable=true`)

`run_chunked_pipeline` loops the following until `chunk_start >= sim_end` (or returns after one iteration if `stop_after_upload=true`):

1. `detect_remote_restart_state(run_uuid)` — `rclone lsf` against `inputs/<run_uuid>/`; finds latest wrfrst timestamp (or None on chunk 1)
2. `chunk_start = restart_state if restart_state else sim_start`; exit if `chunk_start >= sim_end`
3. `chunk_end = min(chunk_start + interval_days, sim_end)`
4. `params.set_chunk_dates(chunk_start, chunk_end)` — mutates `params.file['time_control']`
5. Validate ndown parameters and resolve domain list
6. Configure namelists, run `geogrid.exe`, configure time/output params
7. Generate WVT tracer mask files (`tracer_opt=4` only)
8. Download ERA5 or WRF data for the chunk window via rclone
9. Convert to WPS intermediate format (`era5_to_int` or `wrf_to_int`); optional CCI SST processing
10. Run `metgrid.exe` (parallel via `n_cores_preprocess` on dmpar builds), auto-detect `num_metgrid_levels`
11. Run `real.exe` — `run_real` rmtrees `run_path` so every iteration starts fresh
12. If `restart_state is not None`: `download_wrfrst_to_run_path(run_uuid)` pulls the prior chunk's wrfrst from S3
13. `apply_restart_namelist(restart_state, restart_interval_minutes, end_date_override=chunk_end)` — always called
14. `upload_chunk_namelists(run_uuid)` — uploads only `namelist.input` + `namelist.wps` to `inputs/<run_uuid>/`
15. `monitor_wrf` runs `wrf.exe`; uploads wrfout / wrfxtrm / wrfzlevels / wrfplevels / wrfrst as they complete
16. If `stop_after_upload=true`: return; else loop to step 1

### Single-stage (no restart) or `preprocess_only=true`

1. Validate ndown parameters and determine mode
2. Validate executables and resolve domain list
3. Configure namelists for the initial domain set
4. Run `geogrid.exe` (static geography processing)
5. Set time/date/output parameters and generate output file list
6. Generate WVT tracer mask files (`tracer_opt=4` only)
7. Download prior wrfout files (ndown mode only)
8. Download ERA5 or WRF data via rclone (skipped for `[input].kind = 'intermediate'`)
9. Convert to WPS intermediate format (`era5_to_int` or `wrf_to_int`; skipped when the files are pre-staged)
10. Process CCI SST to WPS Int (CCI SST source only)
11. Run `metgrid.exe` (horizontal interpolation; parallel via `n_cores_preprocess` on dmpar builds)
12. Auto-detect `num_metgrid_levels` from met_em files and update namelist
13. Run `real.exe` (vertical interpolation and initial/boundary conditions)
14. Run `ndown.exe` (ndown mode only). On success:
    - **Single mode** (`run = [N]`): delete the coarse-parent `*_d01` files and rename the ndown-produced `*_d02` files into the `*_d01` slot. `wrf.exe` then runs domain N as a 1-domain simulation; outputs get renamed back to `_d{N}_` on upload.
    - **Nested-run mode** (`run = [N, M, ...]`): delete the coarse-parent `*_d01` and `geo_em.d01.nc` files, then shift every other domain down by one slot in ascending order (`d02 → d01`, `d03 → d02`, ...). The namelist is rebuilt for the post-promote `nested_run_domains` set, `wrf.exe` runs that subtree with two-way nesting in a single invocation, and outputs get renamed back to user-space `_d{M}_` numbering on upload.
15. (`preprocess_only=true`) Print "preprocessing complete; inputs left in run_path" and exit
16. Otherwise run `wrf.exe`, poll for completed output files and deliver each: upload to `[remote.output]` (then the `[hooks].on_output_file` command, then delete), or, without a remote, the hook alone (delete on success, keep on failure with one post-run retry), or leave them in `run_path`. The post-run pass skips the midnight single-frame end file unless `upload_end_frame = true`.

## WRF Output as Boundary Conditions

As an alternative to ERA5, the pipeline can use output from a prior WRF run as boundary conditions. Configure `[remote.wrf]` instead of `[remote.era5]` in `parameters.toml`:

```toml
[remote.wrf]
type = 's3'
provider = 'Mega'
endpoint = 'https://s3.ca-west-1.s4.mega.io'
access_key_id = ''
secret_access_key = ''
path = '/wrf-1k/output/'
domain = 'd03'
```

When `[remote.wrf]` is present, the pipeline:
1. Downloads wrfout files for the specified domain
2. Reads the source wrfout's vertical structure (eta levels and P_TOP) to generate appropriate log-spaced pressure levels
3. Converts to WPS intermediate format using `wrf_to_int` (with SST land-filling to prevent coastline interpolation artifacts)
4. Auto-detects `num_metgrid_levels` from the resulting met_em files and updates the WRF namelist accordingly

The number of pressure levels matches the source wrfout's eta level count, spaced logarithmically from 1000 hPa to P_TOP. This adapts automatically to any source WRF configuration.

## S3 Layout

Under `[remote.output].path`:

| Prefix | Contents | Lifetime |
|---|---|---|
| `inputs/<run_uuid>/` | `namelist.input`, `namelist.wps`, `wrfinput_d*`, `wrfbdy_d*`, `wrffdda_d*`, `wrflowinp_d*`, `trmask_d*`, `wrfrst_d*_<TIMESTAMP>` (restart only — only the latest per domain) | Created by preprocess; consumed by wrf-only; purged after successful WRF if `cleanup_inputs=true` AND NOT `restart.stop_after_upload` |
| `wrfout_d*` / `wrfxtrm_d*` / `wrfzlevels_d*` / `wrfplevels_d*` (directly under root, NO `<run_uuid>/` prefix) | Main WRF output files | Uploaded during `monitor_wrf`; persisted |
| `logs/<run_uuid>/rsl.*` | `rsl.error.*` / `rsl.out.*` from failed `real.exe` / `ndown.exe` / `wrf.exe` | Uploaded only on failure |

## Output Files

| File prefix | Description |
|---|---|
| `wrfout` | Main history output |
| `wrfxtrm` | Daily diagnostic extremes (requires `summary_file` enabled) |
| `wrfzlevels` | Height-interpolated fields (requires `z_level_file` enabled) |
| `wrfplevels` | Pressure-level fields (requires `p_level_file` `output = true`) |

All output files are uploaded to `[remote.output]` during the run and deleted locally after upload.

## Image Matrix

| Image | Compiler | WPS | Use |
|---|---|---|---|
| `mullenkamp/wrf-auto-runs-intel-wvt:2.16` | Intel oneAPI | dmpar | **Current — multi-region WVT** (**2.16, 2026-11-03, NOT BUILT yet (only its avx512 twin 1.9 was): the ERA5 steps are judged by return code (era5-s3-dl 0.2.2, era5_to_int 0.5.0: a missing or mislabelled ERA5 input now fails loudly instead of reaching metgrid as a truncated set) and a chunk's preprocessing is retried up to 3 times inside the job (`launcher/README.md`); pipeline-only, same base 2.8.** **2.15, 2026-10-05: terrain outside NZ** — base 2.8's geogrid table falls back to GMTED2010 wherever the LINZ DEM has no data; every earlier image wrote 0 m on every land cell outside New Zealand. `run_geogrid` now refuses a geogrid run without "Successful completion" or with more than 1 % of land cells at 0 m. 2.14: **2.14, 2026-09-30: nudging is on for the WHOLE run** — `gfdda_end_h` is counted from WRF's simulation start (spin-up included; a restart's from its wrfrst) to the run's end. Every earlier image stopped nudging after a chunked run's first chunk, and `begin_hours` short of a single-stage run's end; see `[fdda]` below. Pipeline-only, same base 2.7. 2.13, 2026-09-29: pressure-level output (`[time_control.p_level_file]`) and per-file `output_variables` (the top-level keys moved under `[time_control.history_file]`); base 2.7, whose init-time p/z-level diagnostics use dry θ.** **2.12, 2026-09-24: nested domains update SST** — `auxinput4_interval` is written per domain; every earlier image left d02+ at their initial SST for the whole run, see CLAUDE.md. 2.11, 2026-09-19: pipeline-only — `[input].kind='intermediate'`, `[hooks].on_output_file`, `upload_end_frame`; same base 2.6.) (1..12 tagged regions incl. 4 lateral-boundary faces via `[[wvt.regions]]`; `num_wvt_regions=1` reproduces single-region bit-for-bit). **2.10 / base 2.6 (2026-09-19; 2.9 / 2.5 the day before, whose source/sink rule wrongly refused tracer-off namelists carrying `tracer2dsource=1`): every WVT state field is Registry-packaged — a `tracer_opt=0` run allocates and writes none of it; `tracer_opt=4` must be on every domain or none; `tracer3dsource`/`tracer3dsink` need `tracer_opt=4`; the pipeline prunes WVT names from `ncks -v` when tracers are off. Base compiled `-march=core-avx2` (any CPU since 2013).** Earlier: 2.5/2.2 added the nine New Tiedtke water-vapour-tag mirrors (output from images before that carries a defective convective tagging, see `wrf-model-eval/docs/wvt_cumulus_tagging.md`); 2.1+ added the face tags. Not pushed. |
| `mullenkamp/wrf-auto-runs-intel-wvt:1.14` | Intel oneAPI | dmpar | Legacy single-region WVT (all modes). Base `wrf-wps-intel-wvt-ubuntu:1.5`. |
| `mullenkamp/wrf-auto-runs-wvt:1.7` | gfortran | dmpar | Backup image. Legacy split-pipeline preprocess stage; short single-stage runs |
| `mullenkamp/wrf-auto-runs:2.10` | gfortran | dmpar | Non-WVT variant (2.10: the terrain fallback, as intel-wvt 2.15; 2.9: the nudging window fix, as intel-wvt 2.14). Build context `gfortran_wrf/` ✦ |
| `mullenkamp/wrf-auto-runs-intel:1.6` | Intel oneAPI | dmpar | Non-WVT variant (1.6: the terrain fallback; 1.5: the nudging window fix). Build context `intel_wrf/` |
| `mullenkamp/wrf-auto-runs-intel-wvt-sr:1.3` | Intel oneAPI | dmpar | **Single-region WVT** (frozen reference; supersedes `:1.14`; 1.3: the terrain fallback; 1.2: the nudging window fix). Build context `intel_wvt_sr/` ✦ |
| `mullenkamp/wrf-auto-runs-intel-wvt-avx512:1.11` | Intel oneAPI | dmpar | **Multi-region WVT, AVX-512 build** (**1.11 = the 2.18 pipeline on the same base avx512 1.4, for 5-minute output (the SHEP event runs); built 2026-12-09 from commit `1417f25`, `wrf.exe` identical to 1.9's:** sub-hourly history intervals; a refusal of any `prec_acc_dt` WRF is not guaranteed to land on (⚠ it refuses every existing `wrf_3k` config, whose daily d01 cannot carry hourly `PREC_ACC` nests); an `iofields` remove list, so WRF never writes the fields the post-run prune deletes; an `[afwa]` section. Only this image carries 2.18 so far. 1.10 = the 2.17 pipeline on the same base avx512 1.4: a `[hooks].match` that matches none of the names the run delivers is refused before WPS (`utils.check_hook_reaches_output`), and one builder makes the delivered-name map (`utils.output_rename_dict`); built 2026-11-10 for the 3 km forecast runner; 1.9 = the 2.16 pipeline on the same base avx512 1.4: ERA5 steps by return code and the in-job preprocessing retry; built and pushed 2026-11-03, C1's image for new years; binaries identical to 1.8; 1.8 = the 2.15 pipeline on base avx512 1.4: the GMTED terrain fallback outside NZ; 1.7 = the 2.14 pipeline — the nudging window fix — on the same base; 1.6 = the 2.13 pipeline on base avx512 1.3; 1.5 = 1.4 + nested domains update SST (`auxinput4_interval` per domain); 1.4 = 1.3 + `SENTRY_DSN` from the environment overrides `[sentry].dsn`, and a `[sentry]` table without `dsn` no longer raises; 1.3 = the 2.11 pipeline — intermediate input, output hook, `upload_end_frame` — on the AVX-512 WRF; the base of the forecast runner `wrf-forecasts-runner`) — same pipeline and same WRF source as `intel-wvt:2.11`, WRF compiled with `-march=skylake-avx512` (−4% at 0 regions, −6% at 12 on the harness; output byte-identical to `intel-wvt` there). Needs an AVX-512 host (all current Slurm clusters are Zen 4; not Milan / older Intel). Base `wrf-wps-intel-wvt-ubuntu-avx512:1.4`. Build context `intel_wvt_avx512/`. Pushed 2026-09-19 (the Hetzner P1 timing family ran on it). |
| `mullenkamp/wrf-auto-runs-wvt-mr:1.3` | gfortran | dmpar | **Multi-region WVT** (gfortran; 1.3: the terrain fallback; 1.2: the nudging window fix). Build context `gfortran_wvt_mr/` ✦ |
| `mullenkamp/wrf-auto-runs-wvt-ref:1.4` | gfortran | serial | WRF 4.3.3 + original WVT (frozen reference; 1.4 layers the fixed geogrid table over the frozen base, see `gfortran_wvt_ref/` and FREEZE.md). Build context `gfortran_wvt_ref/` |

✦ = new scaffolding — build + validate on demand. Full variant × compiler matrix (+ build contexts + bases) is in `CLAUDE.md`.

## Project Structure

```
wrf-auto-runs/           Python pipeline modules
launcher/                Generic Slurm launcher for restart chains (submit + chunk.sl; README there)
slurm_scripts/           Older per-cluster SLURM job scripts (reference)
parameters_example.toml  Annotated configuration template
docker-compose.yml       Docker run configuration (single-stage default)
intel_wvt/               Intel WVT pipeline image build context (+ parameters_example_wvt.toml — multi-region [[wvt.regions]] schema)
gfortran_wvt/            gfortran WVT pipeline image build context
intel_wrf/               Intel non-WVT pipeline image build context
gfortran_wvt_ref/        gfortran reference (WRF 4.3.3) build context
```
