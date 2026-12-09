#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Created on Mon Sep 22 17:21:47 2025

@author: mike
"""
import math
from collections import OrderedDict

import f90nml
import subprocess
import pendulum

import params
import utils
import defaults
import registry_history_fields
from create_trmask import num_wvt_regions as count_wvt_regions
from create_trmask import normalize_boundary_faces, resolve_relax_width

# Compiled tracer-member ceiling. Must match MAX_WVT_REGIONS in the WRF build:
# module_check_a_mundo.F (the num_wvt_regions bound), MAXREG in module_diag_wvt_columns.F,
# and the three Registry generators (gen_wvt_{tracers,cuten,thum}.py).
MAX_WVT_REGIONS = 12


def _first(v):
    """Namelist values may be per-domain lists; these checks look at d01.

    Module level, not nested: set_nml_params calls it too. While it was nested inside
    validate_wvt_regions, every config with a non-empty boundary_faces died with NameError
    before a namelist was written -- and no test drove that path.
    """
    return v[0] if isinstance(v, list) else v


################################################
### Helper


def apply_overrides(target, overrides, domains, old_n_domains):
    """Merge TOML overrides into a WRF namelist section dict, slicing per-domain arrays."""
    n_domains = len(domains)
    for k, v in overrides.items():
        if isinstance(v, list) and len(v) == old_n_domains and old_n_domains != n_domains:
            target[k] = [v[d - 1] for d in domains]
        else:
            target[k] = v


def broadcast_field(value, n_domains, domains, old_n_domains):
    """
    Handle per-domain values from TOML:
    - scalar -> [scalar] * n_domains
    - array of old_n_domains -> slice to selected domains
    - array of n_domains -> pass through
    """
    if not isinstance(value, list):
        return [value] * n_domains
    if len(value) == old_n_domains and old_n_domains != n_domains:
        return [value[d - 1] for d in domains]
    if len(value) == n_domains:
        return list(value)
    raise ValueError(f'Array has {len(value)} values, expected {old_n_domains} (full domain count) or {n_domains} (run domain count)')


def history_minutes(hours):
    """[time_control.history_file] interval_hours -> whole minutes for WRF's history_interval.

    Sub-hourly intervals are written as fractions of an hour (1/12 for 5 min, to 17 digits). A value that is not a
    whole number of minutes is refused rather than truncated: int(0.0833 * 60) is 4, and a 4-min interval would also
    window PREC_ACC (prec_acc_dt follows it) over 4 min without any error. 0 stays legal (that domain writes none), but
    a positive value that rounds to 0 is refused, as are booleans and non-finite values.
    """
    bad = (isinstance(hours, bool) or not isinstance(hours, (int, float)) or not math.isfinite(hours))
    minutes = 0.0 if bad else hours * 60
    if bad or minutes < 0 or abs(minutes - round(minutes)) > 1e-6 or (minutes > 0 and round(minutes) == 0):
        raise ValueError(f'[time_control.history_file] interval_hours {hours!r} must be a whole number of minutes, '
                         f'>= 0 (write 5 min as 0.08333333333333333, i.e. 1/12 to 17 digits)')
    return int(round(minutes))


def frames_per_day(minutes):
    """frames_per_outfile for one-day files. Whole hours keep the original arithmetic (a 9 h interval gives 2 frames,
    as it always has); a sub-hourly or other non-whole-hour interval must divide the day exactly."""
    if minutes == 0:
        return 0
    if minutes % 60 == 0:
        return int(24 / (minutes // 60))
    if 1440 % minutes:
        raise ValueError(f'history interval {minutes} min is not a whole number of hours and does not divide a day '
                         f'(1440 min), so the daily output files would not hold whole frames')
    return 1440 // minutes


def domain_time_steps(wrf_dom, n_domains):
    """Each domain's fixed time step (s): domain 1's `time_step`, divided down the tree by parent_time_step_ratio.
    The one place this is derived; the p-level check and check_prec_acc_landing both use it."""
    parent_id = utils.to_list(wrf_dom['parent_id'])
    ratio = utils.to_list(wrf_dom['parent_time_step_ratio'])
    dts = []
    for d in range(n_domains):
        dts.append(float(wrf_dom['time_step']) if d == 0 else dts[parent_id[d] - 1] / ratio[d])
    return dts


def check_prec_acc_landing(prec_acc_dt, history_interval, interval_seconds, adaptive, step_to_output, dts=None):
    """Refuse a prec_acc_dt that WRF's clock is not guaranteed to land on.

    PREC_ACC_C/NC and SNOW_ACC_NC reset when the clock hits a multiple of prec_acc_dt exactly
    (module_diag_misc.F: `IF (mod(curr_secs2, 60.*prec_acc_dt) == 0.)`). Under adaptive stepping only domain 1 steps
    to chosen times -- to every boundary-condition time, and to its own history times when step_to_output_time is on
    (adapt_timestep_em.F:286-322, the second block guarded by `.not. grid%nested`) -- and the nests tile its step. A
    window that is not a multiple of one of those is missed whenever the step does not happen to divide it, and the
    accumulator then runs on into the next window with no error. Seen in data: nests of a [3, 1, 1, 1] h run were up
    to 16 s off the hour. With a fixed step (`dts`, one per domain) a window lands only if it is a whole number of
    that domain's steps.
    `history_interval` is the run's per-domain list (minutes), so its first entry is the run's domain 1.

    Known limit: while d01 is stepping to a boundary time it does not also step to an output time
    (adapt_timestep_em.F:321, `.not. stepping_to_bc`), so a d01 interval much finer than its step can still miss a
    mark just before a boundary time. A replay in review shep-code-1 found misses at a 1-min interval on a 12 km d01
    and none at 2, 5, 10 or 15 min. Not refused here.
    """
    if not adaptive:
        bad = [(d + 1, p, dts[d]) for d, p in enumerate(prec_acc_dt)
               if p and abs(p * 60 / dts[d] - round(p * 60 / dts[d])) > 1e-6]
        if bad:
            raise ValueError(f'prec_acc_dt with use_adaptive_time_step = false must be a whole number of time steps; '
                             f'(domain, min, dt s): {bad}. Otherwise the PREC_ACC windows silently run into the next.')
        return
    marks = [interval_seconds / 60.0]
    if step_to_output and history_interval[0] > 0:
        marks.append(float(history_interval[0]))
    bad = []
    for d, p in enumerate(prec_acc_dt):
        if p and not any(abs(p / m - round(p / m)) < 1e-9 for m in marks):
            bad.append((d + 1, p))
    if bad:
        raise ValueError(
            f'prec_acc_dt {bad} (domain, min): under adaptive stepping WRF only lands exactly on multiples of the '
            f'boundary interval ({interval_seconds / 60:g} min) or of domain 1\'s history interval '
            f'({history_interval[0]} min), so these PREC_ACC windows would silently run into the next one. Make '
            f'domain 1\'s history interval divide them (2-D output on domain 1 is cheap), or set prec_acc_dt to 0 '
            f'for those domains.'
        )


def iofields_remove_list(sections, keep):
    """History fields to switch off with an iofields file: every field this run can allocate, minus `keep` and minus
    NEVER_REMOVE.

    `sections` are the namelist groups as written; a package is on when its key, read there or else at its Registry
    default, equals its value on ANY domain, and counts as on when undecidable (key derived at run time). Leaving a
    field out only means WRF writes it and the post-run prune deletes it; a field in `keep` is never listed. WRF
    refuses more than 1000 names in the file (frame/module_domain.F, max_hst_mods), so a longer list raises here.

    Known limits (review shep-code-1), each costing scratch only: WRF switches some packages on by routes the
    condition does not show (any AFWA option forces afwa_diag_opt on; mp_physics 17 becomes 18; a scalar
    bl_mynn_edmf reaches domain 1 only), so their fields are written and pruned afterwards. And a listed name the run
    does not allocate draws a 'Variable not found' warning on every I/O call (~116 lines a call for SHEP's e2).
    """
    values = {}
    for section in sections:
        for k, v in section.items():
            values[k.lower()] = v

    def on(pkg):
        key, value, default = registry_history_fields.PACKAGES[pkg]
        if key is None:
            return True
        v = values.get(key, default)
        if v is None:
            return True
        return any(int(x) == value for x in (v if isinstance(v, list) else [v]))

    keep_lower = {k.lower() for k in keep} | {k.lower() for k in NEVER_REMOVE}
    names = sorted(n for n, owners in registry_history_fields.HISTORY_FIELDS.items()
                   if n.lower() not in keep_lower and (not owners or any(on(p) for p in owners)))
    if len(names) > 1000:
        raise ValueError(f'the iofields remove list has {len(names)} names; WRF refuses more than 1000 '
                         f'(max_hst_mods). Request more fields in output_variables, or remove the filter.')
    return names


# Never on the iofields remove list: the staggered coordinates. WRF tags U with coordinates="XLONG_U XLAT_U XTIME"
# (and V likewise), and `ncks -v` follows that attribute, so the prune has always delivered them beside a requested
# U or V without their being on the keep list (review shep-code-1).
NEVER_REMOVE = frozenset({'XLAT_U', 'XLONG_U', 'XLAT_V', 'XLONG_V'})

# iofields lines: WRF reads at most 8000 characters a line and silently truncates the rest (modify_io_masks1).
# 150 names stays far below that: the longest Registry history name is well under 50 characters.
IOFIELDS_PER_LINE = 150


def write_iofields(path, names, per_line=IOFIELDS_PER_LINE):
    """`-:h:0:` lines removing `names` from history stream 0. WRF stops reading at the first empty line and allows
    8000 characters per line (modify_io_masks1), so the names go in short lines with no blank line between."""
    lines = [f'-:h:0:{",".join(names[i:i + per_line])}' for i in range(0, len(names), per_line)]
    path.write_text('\n'.join(lines) + '\n')


def validate_tracer_opt_uniform(dynamics):
    """tracer_opt must be one value on every domain (mirrors the check_a_mundo rule added
    2026-09-18): every WVT state field is Registry-packaged on tracer_opt==4 PER DOMAIN, while
    WRF's generated nest interpolation/feedback guards on the PARENT's array size only, so
    `tracer_opt = 4, 0` would interpolate a full patch into the nest's size-1 dummy. Raises
    ValueError; a scalar or a uniform list passes."""
    v = dynamics.get('tracer_opt', 0)
    if isinstance(v, list) and 4 in v and len(set(v)) > 1:
        raise ValueError(
            f'[dynamics] tracer_opt={v}: tracer_opt=4 (WVT) must be set on every domain or on none '
            '(the WVT fields are packaged per domain, and each side of a nest exchange tests only its '
            'own array). Stock tracer_opt values may still differ between domains.'
        )


def validate_tracer_sources_need_wvt(dynamics):
    """tracer3dsource / tracer3dsink require tracer_opt=4 (mirrors the check_a_mundo rule added
    2026-09-18: the 3-D masks they read are Registry-packaged on tracer_opt==4 and their solve_em
    loops were keyed on these switches alone). tracer2dsource is deliberately NOT checked: its
    consumers were always gated on tracer_opt==4, so tracer_opt=0 + tracer2dsource=1 is a harmless
    no-op -- the shape of the P1 timing family's n00 configs (2026-09-19). Raises ValueError."""
    if _first(dynamics.get('tracer_opt', 0)) == 4:
        return
    on = {k: _first(dynamics.get(k, 0)) for k in ('tracer3dsource', 'tracer3dsink')}
    bad = {k: val for k, val in on.items() if val}
    if bad:
        raise ValueError(
            f'[dynamics] {bad} set without tracer_opt=4: the WVT source/sink masks exist only in a '
            'WVT run. Set tracer_opt=4 or switch the source/sink options off.'
        )


def validate_wvt_regions(wvt_config, dynamics, bl_pbl):
    """Validate the multi-region WVT constraints (mirrors WRF check_a_mundo) so a bad
    config fails fast, before geogrid/metgrid/real, rather than at WRF startup.

    num_wvt_regions is derived from the number of [[wvt.regions]] (1 for the flat
    single-region form). `bl_pbl` is the de-listed bl_pbl_physics value. Raises ValueError.
    """
    n_regions = count_wvt_regions(wvt_config)
    if n_regions > MAX_WVT_REGIONS:
        raise ValueError(
            f'[wvt] defines {n_regions} regions but the build supports at most {MAX_WVT_REGIONS} '
            '(MAX_WVT_REGIONS). Reduce the number of [[wvt.regions]].'
        )
    if n_regions <= 1:
        return

    tracer_opt = _first(dynamics.get('tracer_opt', 0))
    t3src = _first(dynamics.get('tracer3dsource', 0))
    t3sink = _first(dynamics.get('tracer3dsink', 0))
    if tracer_opt != 4:
        raise ValueError(
            f'[wvt] defines {n_regions} regions but [dynamics] tracer_opt={tracer_opt} (must be 4). '
            'Set tracer_opt=4 to enable multi-region WVT, or define a single region.'
        )
    if bl_pbl != 0:
        raise ValueError(
            f'multi-region WVT ({n_regions} regions) requires bl_pbl_physics=0 (SMS-3DTKE); '
            f'got bl_pbl_physics={bl_pbl}. Multi-region is not wired for YSU.'
        )
    if t3src != 0 or t3sink != 0:
        raise ValueError(
            f'multi-region WVT ({n_regions} regions) requires tracer3dsource=0 and tracer3dsink=0 '
            f'(3D source/sink is single-region only); got tracer3dsource={t3src}, tracer3dsink={t3sink}.'
        )

    # The auxinput8 trmask read is gated on tracer2dsource/tracer3dsource/tracer3dsink in
    # share/mediation_wrfmain.F, and NOTHING couples that gate to the region count. With all
    # three off, grid%trmask stays zero and every region sources nothing -- silently, with no
    # error anywhere. That failure has happened in this stack before; refuse it here.
    t2src = _first(dynamics.get('tracer2dsource', 0))
    if t2src != 1:
        raise ValueError(
            f'multi-region WVT ({n_regions} regions) requires tracer2dsource=1 so WRF actually '
            f'reads the trmask file; got tracer2dsource={t2src}. Without it grid%trmask stays '
            'zero and every region sources nothing, without erroring.'
        )


################################################
### Functions


def check_nml_params(domains):
    """
    Validate executables and domain configuration from parameters.toml.
    """
    ##############################################
    ### Assign and check executables

    if not params.wrf_path.exists():
        raise ValueError(f'wrf path does not exist: {params.wrf_path}')

    if not params.wrf_exe.exists():
        raise ValueError(f'wrf.exe does not exist: {params.wrf_exe}')

    if not params.real_exe.exists():
        raise ValueError(f'real.exe does not exist: {params.real_exe}')

    if not params.wps_path.exists():
        raise ValueError(f'wps path does not exist: {params.wps_path}')

    if not params.geogrid_exe.exists():
        raise ValueError(f'geogrid.exe does not exist: {params.geogrid_exe}')

    if not params.metgrid_exe.exists():
        raise ValueError(f'metgrid.exe does not exist: {params.metgrid_exe}')

    ##############################################
    ### Validate domain config from TOML [domains] section

    if 'domains' not in params.file:
        raise ValueError('[domains] section is missing from parameters.toml.')

    domain_config = params.file['domains']

    parent_ids = utils.to_list(domain_config['parent_id'])

    src_n_domains = len(parent_ids)

    for f in params.geogrid_array_fields:
        if f not in domain_config:
            raise ValueError(f'The field {f} is missing from [domains] in parameters.toml.')

        v = utils.to_list(domain_config[f])

        if len(v) != src_n_domains:
            raise ValueError(f'The field {f} must be an array with {src_n_domains} values.')

        if f in ('e_we', 'e_sn'):
            for i in v:
                if i < 100:
                    raise ValueError('The number of grid points in the domain must be greater than or equal to 100.')

    for f in params.geogrid_single_fields:
        if f not in domain_config:
            raise ValueError(f'The field {f} is missing from [domains] in parameters.toml.')

        v = domain_config[f]

        if isinstance(v, list):
            raise ValueError(f'The field {f} must be a single value.')

    if domains:

        domains.sort()

        # Check if assigned domains are properly nested
        for domain in domains[1:]:
            parent_id = parent_ids[domain - 1]
            if parent_id not in domains:
                raise ValueError(
                    f'The parent_id {parent_id} does not exist in the assigned domains. The parent/child domains must match.'
                )
    else:
        domains = list(range(1, src_n_domains + 1))

    ##############################################
    ### Validate physics configuration

    physics = params.file.get('physics', {})
    dynamics = params.file.get('dynamics', {})

    bl_pbl = physics.get('bl_pbl_physics', 0)
    if isinstance(bl_pbl, list):
        bl_pbl = bl_pbl[0]

    if bl_pbl == 0:
        scalar_pblmix = physics.get('scalar_pblmix', 0)
        tracer_pblmix = physics.get('tracer_pblmix', 0)
        if scalar_pblmix == 0:
            raise ValueError(
                'bl_pbl_physics=0 requires scalar_pblmix=1. '
                'Without it, scalars will not be vertically mixed.'
            )
        if _first(dynamics.get('tracer_opt', 0)) > 0 and tracer_pblmix == 0:
            raise ValueError(
                'bl_pbl_physics=0 with tracer_opt>0 requires tracer_pblmix=1. '
                'Without it, tracers will not be vertically mixed.'
            )

    # WVT multi-region constraints (caught before geogrid/metgrid/real).
    validate_tracer_opt_uniform(dynamics)
    validate_tracer_sources_need_wvt(dynamics)
    validate_wvt_regions(params.file.get('wvt', {}), dynamics, bl_pbl)

    return src_n_domains, domains


def _scalarize(value):
    """First element of a per-domain list, or the value itself. None stays None.

    Namelist fields reach here either as a scalar or as an already-broadcast per-domain list,
    depending on whether the user wrote one value or many; every comparison against a switch
    wants the domain-1 value.
    """
    if isinstance(value, list):
        return value[0] if value else None
    return value


def set_nml_params(domains=None, check_landing=True):
    """
    Build WPS and WRF namelists from scratch using defaults + TOML overrides.

    check_landing: run check_prec_acc_landing. main passes False for a namelist wrf.exe will not run with (the first
    all-domains pass, and ndown's preprocessing passes).
    """
    #########################################
    ### Read domain geometry from TOML [domains] section

    grid_config = params.file['domains']
    parent_ids = utils.to_list(grid_config['parent_id'])
    old_n_domains = len(parent_ids)

    # Build geogrid dict from TOML
    geogrid = {}
    for field in defaults.GEOGRID_ARRAY_FIELDS:
        geogrid[field] = list(utils.to_list(grid_config[field]))
    for field in defaults.GEOGRID_SINGLE_FIELDS:
        geogrid[field] = grid_config[field]
    for field, default_val in defaults.GEOGRID_OPTIONAL_DEFAULTS.items():
        geogrid[field] = grid_config.get(field, default_val)
    if 'truelat1' in grid_config:
        geogrid['truelat1'] = grid_config['truelat1']
    if 'truelat2' in grid_config:
        geogrid['truelat2'] = grid_config['truelat2']

    #########################################
    ### Domain subsetting

    if domains:

        domains.sort()

        # Update the geogrid if needed
        _ = utils.update_geogrid(geogrid, domains)

        n_domains = len(domains)

    else:
        domains = list(range(1, old_n_domains + 1))
        n_domains = old_n_domains

    data_path = params.data_path

    #########################################
    ### BUILD WPS NAMELIST

    wps_share = dict(defaults.WPS_SHARE_DEFAULTS)
    wps_share['max_dom'] = n_domains
    wps_share['opt_output_from_geogrid_path'] = str(data_path)

    wps_geogrid = dict(geogrid)
    wps_geogrid['geog_data_path'] = str(params.geog_data_path)
    wps_geogrid['opt_geogrid_tbl_path'] = str(params.geogrid_exe.parent.joinpath('geogrid'))

    wps_ungrib = dict(defaults.WPS_UNGRIB_DEFAULTS)

    wps_metgrid = dict(defaults.WPS_METGRID_DEFAULTS)
    if params.input_kind == 'intermediate':
        wps_metgrid['fg_name'] = str(data_path.joinpath(params.input_prefix))
    elif params.is_wrf_input:
        wps_metgrid['fg_name'] = str(data_path.joinpath('WRF'))
    else:
        fg_names = [str(data_path.joinpath('ERA5'))]
        if params.sst_source == 'cci':
            fg_names.append(str(data_path.joinpath('SST')))
        wps_metgrid['fg_name'] = fg_names if len(fg_names) > 1 else fg_names[0]
    wps_metgrid['opt_metgrid_tbl_path'] = str(params.metgrid_exe.parent.joinpath('metgrid'))
    wps_metgrid['opt_output_from_metgrid_path'] = str(data_path)

    #########################################
    ### BUILD WRF NAMELIST

    ## time_control
    wrf_tc = dict(defaults.WRF_TIME_CONTROL_DEFAULTS)

    ## domains
    wrf_dom = dict(defaults.WRF_DOMAINS_DEFAULTS)

    # Merge domain geometry from geogrid (only WRF-relevant fields)
    for k, v in geogrid.items():
        if k in defaults.WRF_DOMAIN_GEOGRID_FIELDS:
            wrf_dom[k] = v

    wrf_dom['max_dom'] = n_domains

    # e_vert from TOML (scalar or array)
    e_vert = grid_config.get('e_vert', 33)
    wrf_dom['e_vert'] = broadcast_field(e_vert, n_domains, domains, old_n_domains)

    # p_top_requested from TOML (override default)
    wrf_dom['p_top_requested'] = grid_config.get('p_top_requested', defaults.WRF_DOMAINS_DEFAULTS['p_top_requested'])

    # parent_time_step_ratio from TOML or derive from parent_grid_ratio
    ptr = grid_config.get('parent_time_step_ratio', geogrid.get('parent_grid_ratio', [1] * n_domains))
    wrf_dom['parent_time_step_ratio'] = broadcast_field(ptr, n_domains, domains, old_n_domains)
    wrf_dom['parent_time_step_ratio'][0] = 1

    # grid_id: sequential
    wrf_dom['grid_id'] = list(range(1, n_domains + 1))

    # time_step: derived from dx
    wrf_dom['time_step'] = int(wrf_dom['dx'] * 0.001 * 6)

    # max_step_increase_pct: broadcast then force parent=5
    msip = broadcast_field(wrf_dom.get('max_step_increase_pct', 51), n_domains, domains, old_n_domains)
    msip[0] = 5
    wrf_dom['max_step_increase_pct'] = msip

    # Broadcast remaining per-domain domain fields
    for field in defaults.DOMAINS_PER_DOMAIN_FIELDS:
        if field in wrf_dom and field not in ('max_step_increase_pct', 'parent_time_step_ratio', 'e_vert'):
            wrf_dom[field] = broadcast_field(wrf_dom[field], n_domains, domains, old_n_domains)

    ## physics: merge defaults + user overrides
    physics = dict(defaults.PHYSICS_DEFAULTS)
    if 'physics' in params.file:
        physics.update(params.file['physics'])
    for field in defaults.PHYSICS_PER_DOMAIN_FIELDS:
        if field in physics:
            physics[field] = broadcast_field(physics[field], n_domains, domains, old_n_domains)

    ## dynamics: merge defaults + user overrides
    dynamics = dict(defaults.DYNAMICS_DEFAULTS)
    if 'dynamics' in params.file:
        dynamics.update(params.file['dynamics'])

    ## WVT ONLY: moisture and tags must ride the same advection scheme, and the method names it
    ## (defaults.WVT_ADV_OPT). Injected here rather than set as a global default so a NON-WVT run
    ## keeps WRF's own moist_adv_opt -- it has no tags to stay consistent with, so the scheme is
    ## the user's choice. Done BEFORE the per-domain broadcast below so both switches become
    ## max_dom-length lists like every other dynamics field.
    if _scalarize(dynamics.get('tracer_opt', 0)) == 4:
        user_dyn = params.file.get('dynamics') or {}
        for field in ('moist_adv_opt', 'tracer_adv_opt'):
            asked = _scalarize(user_dyn.get(field))
            if asked is not None and asked != defaults.WVT_ADV_OPT:
                raise ValueError(
                    f'[dynamics] {field}={asked} is incompatible with tracer_opt=4 (WVT). Moisture '
                    f'and its tags must use the same advection scheme, and the WVT method specifies '
                    f'{defaults.WVT_ADV_OPT} (5th-order WENO with a positive-definite limiter; '
                    f'Insua-Costa & Miguez-Macho 2018). WRF itself refuses the mismatch at real.exe. '
                    f'Omit {field} to have it set automatically.'
                )
            dynamics[field] = defaults.WVT_ADV_OPT

    for field in defaults.DYNAMICS_PER_DOMAIN_FIELDS:
        if field in dynamics:
            dynamics[field] = broadcast_field(dynamics[field], n_domains, domains, old_n_domains)

    ## other sections
    bdy_control = dict(defaults.WRF_BDY_CONTROL_DEFAULTS)
    diags = {}
    namelist_quilt = dict(defaults.WRF_NAMELIST_QUILT_DEFAULTS)
    fdda = {}
    grib2 = {}
    ## &afwa: the *_opt switches are per domain (Registry/registry.afwa, max_domains) and are written one per domain;
    ## the other three keys (afwa_ptype_ccn_tmp, afwa_ptype_tot_melt, afwa_bad_data_check) are scalars and pass as
    ## given. ⚠ WRF then switches any option that is on for one domain on for EVERY domain (check_a_mundo.F:129-216),
    ## so AFWA cannot be confined to a nest. Written only when the config has an [afwa] block.
    afwa = {k: broadcast_field(v, n_domains, domains, old_n_domains) if k.endswith('_opt') else v
            for k, v in (params.file.get('afwa') or {}).items()}

    ## Passthrough: unknown [domains] keys → WRF &domains
    domain_overrides = {k: v for k, v in params.file['domains'].items()
                        if k not in defaults.DOMAINS_PIPELINE_KEYS}
    apply_overrides(wrf_dom, domain_overrides, domains, old_n_domains)

    ## Passthrough: unknown [time_control] keys → WRF &time_control
    tc_overrides = {k: v for k, v in params.file['time_control'].items()
                    if k not in defaults.TIME_CONTROL_PIPELINE_KEYS}
    apply_overrides(wrf_tc, tc_overrides, domains, old_n_domains)

    ## auxinput4_interval (SST updates from wrflowinp) is per domain in WRF, and a namelist scalar sets
    ## domain 1 only: WRF's default for the others is 0, which never fires (tools/gen_streams.c), so every
    ## nested domain kept its initial SST for the whole run (found 2026-09-24; the forecast archive's d02 and
    ## the SST-study runs' d02 showed 0.000 K change while d01 changed by up to 5 K). One value per domain.
    wrf_tc['auxinput4_interval'] = broadcast_field(wrf_tc['auxinput4_interval'], n_domains, domains, old_n_domains)

    ## WVT: auto-inject auxinput8 settings when tracer_opt=4
    ## TRMASK is read via manual open/input/close in mediation_wrfmain.F.
    ## Only io_form and inname are needed -- interval/begin/end alarm settings
    ## interfere with the manual read and must NOT be set.
    tracer_opt_val = dynamics.get('tracer_opt', 0)
    if isinstance(tracer_opt_val, list):
        tracer_opt_val = tracer_opt_val[0]
    if tracer_opt_val == 4:
        wrf_tc.setdefault('io_form_auxinput8', 2)
        wrf_tc.setdefault('auxinput8_inname', 'trmask_d<domain>')
        # num_wvt_regions drives the wvtreg dimension + tracer packages in WRF. The
        # [wvt] region list is the single source of truth; derive the count and inject
        # it. If the user also set num_wvt_regions in [dynamics] (e.g. copied from a raw
        # namelist), require the two to agree rather than silently overriding.
        n_regions = count_wvt_regions(params.file.get('wvt', {}))
        user_n = dynamics.get('num_wvt_regions')
        if isinstance(user_n, list):
            user_n = user_n[0]
        if user_n is not None and int(user_n) != n_regions:
            raise ValueError(
                f'[dynamics] num_wvt_regions={user_n} does not match the {n_regions} region(s) '
                'defined in [wvt]. Omit num_wvt_regions to derive it automatically, or fix the count.'
            )
        dynamics['num_wvt_regions'] = n_regions

        # Lateral-boundary face tags: the LAST n_bdy regions are boundary regions.
        # normalize_wvt_regions appends them, so "last" is true by construction and there is
        # no ordering to validate. 0 (the Registry default) means the face relabel in
        # solve_em.F never runs, which is exactly today's 8-region behaviour.
        n_bdy = len(normalize_boundary_faces(params.file.get('wvt', {})))
        user_b = dynamics.get('num_wvt_bdy_regions')
        if isinstance(user_b, list):
            user_b = user_b[0]
        if user_b is not None and int(user_b) != n_bdy:
            raise ValueError(
                f'[dynamics] num_wvt_bdy_regions={user_b} does not match the {n_bdy} face(s) '
                'in [wvt] boundary_faces. Omit it to derive it automatically.'
            )
        dynamics['num_wvt_bdy_regions'] = n_bdy

        # Face tags are d01-only. On a nest, solve_em.F's spec_bdy_final runs AFTER the
        # relabel and overwrites the boundary cells, and relax_bdy_scalar/spec_bdy_scalar run
        # for tracers as well -- so d02 shells would be silently wrong rather than absent.
        # create_trmask writes a mask for every domain, so without this guard a two-domain run
        # would look fine and produce a broken d02 attribution.
        if n_bdy:
            # ⚠ Read the DERIVED domain count, not a TOML key. `max_dom` is something this
            # function WRITES (wrf_dom['max_dom'] = n_domains above); real configs define
            # nests with parent_id/parent_grid_ratio arrays and never carry a max_dom key, so
            # reading it back from params.file always saw the default 1 and the guard never
            # fired. Both arms of round wvt-bdytags-code-2 built a two-domain config and
            # walked straight through it. Same shape as the earlier _first() defect: a check
            # reading a value that is not where it looks.
            if int(n_domains) > 1:
                raise ValueError(
                    f'[wvt] boundary_faces is set but the run has {n_domains} domains. '
                    f'Lateral-boundary face '
                    'tags are validated for a single domain only: on a nest WRF overwrites the '
                    'relabelled boundary cells after the relabel runs. See '
                    'wvt_boundary_tags_design.md sec 8.'
                )

        # create_trmask derives its margin width from [wvt] relax_width -> [bdy_control]
        # spec_bdy_width -> literal 5, while the namelist value written below comes from
        # defaults.WRF_BDY_CONTROL_DEFAULTS. Two independent derivations that agree only by
        # coincidence of defaults. For a source mask a mismatch is cosmetic; for a boundary
        # shell the margin width IS the region definition, so tie them together.
        if n_bdy:
            # Both sides must come from the SAME merged view. Reading the namelist side out
            # of `bdy_control` was wrong: that dict is seeded from defaults above and the
            # user's [bdy_control] is not merged into it until the override loop further
            # down, so it always read 5 -- refusing a legitimate spec_bdy_width=10 and,
            # worse, PASSING relax_width=5 alongside spec_bdy_width=10, which is exactly the
            # silent mask/namelist mismatch this check exists to catch.
            wvt_cfg = params.file.get('wvt', {})
            bdy_cfg = params.file.get('bdy_control', {})
            nml_w = _first(bdy_cfg.get('spec_bdy_width',
                                       defaults.WRF_BDY_CONTROL_DEFAULTS['spec_bdy_width']))
            # The mask side is asked THROUGH create_trmask's own resolver, so this compares the
            # width the masks will actually be built with -- not a re-derivation of it.
            mask_w = resolve_relax_width(wvt_cfg, bdy_cfg)
            if int(mask_w) != int(nml_w):
                raise ValueError(
                    f'[wvt] boundary_faces is set, but the mask margin width ({mask_w}) does not '
                    f'match the spec_bdy_width written to the namelist ({nml_w}). The shells would '
                    'not line up with the boundary zone they are meant to cover.'
                )

    ## Direct WRF namelist sections from TOML
    override_sections = {
        'fdda': fdda,
        'bdy_control': bdy_control,
        'grib2': grib2,
        'namelist_quilt': namelist_quilt,
        'diags': diags,
    }
    for section_name, target in override_sections.items():
        if section_name in params.file:
            apply_overrides(target, params.file[section_name], domains, old_n_domains)

    #########################################
    ### TIME / OUTPUT LOGIC

    start_date = pendulum.parse(params.file['time_control']['start_date'])
    if 'end_date' in params.file['time_control']:
        end_date = pendulum.parse(params.file['time_control']['end_date'])
    elif 'duration_hours' in params.file['time_control']:
        end_date = start_date.add(hours=params.file['time_control']['duration_hours'])
    else:
        raise ValueError('end_date or duration must be assigned in the parameters.')

    if start_date > end_date:
        raise ValueError(f'start_date ({start_date}) is greater than end_date ({end_date}).')

    interval_hours = int(params.file['time_control']['interval_hours'])

    wps_share['interval_seconds'] = interval_hours * 60 * 60
    wrf_tc['interval_seconds'] = interval_hours * 60 * 60

    # History intervals - list per domain (was dict keyed by domain number)
    history_intervals_raw = params.file['time_control']['history_file']['interval_hours']
    history_intervals = [history_minutes(hi) for hi in utils.to_list(history_intervals_raw)]
    history_interval_nml = broadcast_field(history_intervals, n_domains, domains, old_n_domains)

    wrf_tc['history_interval'] = history_interval_nml

    frames_per_outfile = [frames_per_day(hi) for hi in history_interval_nml]

    history_begin = int(params.file['time_control']['history_file']['begin_hours']) * 60

    wrf_tc['frames_per_outfile'] = frames_per_outfile
    wrf_tc['history_begin'] = [history_begin] * n_domains
    wrf_tc['history_outname'] = params.history_outname

    if params._chunked_mode_active:
        # Chunked mode: chunk_start IS the chunk's real WRF start, and history_begin
        # already holds the remaining spin-up for this chunk (set by main.py via
        # params.set_chunk_dates). Subtracting again would double-count the offset.
        new_start_date = start_date
    else:
        # Single-stage / preprocess-only: pull start back by history_begin so WRF actually
        # integrates the spin-up period; history_begin_h then suppresses wrfout for that span.
        new_start_date = start_date.subtract(minutes=history_begin)

    ## FDDA (grid / spectral nudging): per-domain defaults where grid_fdda > 0, scalars as-is.
    ## Placed AFTER new_start_date: gfdda_end_h is counted from WRF's xtime origin, the simulation start
    ## (spin-up included), to the RUN's final end -- never from start_date or a chunk start (utils,
    ## "Spectral / analysis nudging window"). A restart chunk's origin comes from its wrfrst and is set
    ## again in apply_restart_namelist; the value here is what a cold start or a single stage runs with.
    if 'grid_fdda' in fdda:
        grid_fdda = broadcast_field(fdda['grid_fdda'], n_domains, domains, old_n_domains)
        fdda['grid_fdda'] = grid_fdda
        nudge_mask = [v > 0 for v in grid_fdda]

        # Per-domain defaults (masked by grid_fdda)
        for key, default_val in defaults.FDDA_PER_DOMAIN_DEFAULTS.items():
            if key not in fdda:
                fdda[key] = [default_val if on else 0 for on in nudge_mask]

        # Scalar defaults
        fdda.setdefault('gfdda_inname', 'wrffdda_d<domain>')

        user_fdda = params.file.get('fdda', {})
        if params._chunked_mode_active:
            origin, run_end = params.run_window()      # the whole run: params.file holds the chunk now
        else:
            origin, run_end = new_start_date, end_date  # single stage: WRF starts here, spin-up included
        if 'gfdda_interval_m' not in user_fdda:
            fdda['gfdda_interval_m'] = [interval_hours * 60 if on else 0 for on in nudge_mask]
        if 'gfdda_end_h' not in user_fdda:
            end_h = utils.nudging_end_hours(origin, run_end)
            fdda['gfdda_end_h'] = [end_h if on else 0 for on in nudge_mask]

        # A list shorter than the configured domains means 0 on the rest -- WRF's Registry default for an
        # unlisted domain (xwavenum/ywavenum/gph: configs write [3, 0] on 4-domain setups). Pad, never refuse.
        for field in ('xwavenum', 'ywavenum', 'gph'):
            if isinstance(fdda.get(field), list) and len(fdda[field]) < old_n_domains:
                fdda[field] = list(fdda[field]) + [0] * (old_n_domains - len(fdda[field]))

        # Broadcast any remaining user-specified per-domain fdda fields
        for field in defaults.FDDA_PER_DOMAIN_FIELDS:
            if field in fdda and field != 'grid_fdda':
                fdda[field] = broadcast_field(fdda[field], n_domains, domains, old_n_domains)

        _check_nudging_config(fdda, grid_fdda, interval_hours, origin, run_end)

    interval = pendulum.interval(start_date, end_date.subtract(minutes=1))

    domain_i = list(range(1, len(domains) + 1))
    output_files = utils.dt_to_file_names('wrfout', interval.range('days'), domain_i)

    ## Summary file
    summ_file = params.file['time_control']['summary_file']

    if summ_file['output']:
        if start_date.hour != 0 or end_date.hour != 0:
            raise ValueError('Generating the summary file requires that the start and end dates are on the hour.')

        diag_interval_days = int(summ_file['interval_days'])
        n_days_per_file = summ_file['n_days_per_file']

        if n_days_per_file < diag_interval_days:
            raise ValueError('For the summary file, n_days_per_file must be >= interval_days')

        wrf_tc['output_diagnostics'] = 1

        wrf_tc['auxhist3_interval'] = [diag_interval_days * 60 * 24] * n_domains

        wrf_tc['frames_per_auxhist3'] = [int(n_days_per_file / diag_interval_days)] * n_domains

        wrf_tc['auxhist3_outname'] = params.summ_outname
        wrf_tc['io_form_auxhist3'] = 2
        wrf_tc['auxhist3_begin'] = [history_begin + 1440] * n_domains

        interval = pendulum.interval(start_date.add(days=1), end_date.add(days=1))

        if interval.days % n_days_per_file != 0:
            raise ValueError(
                f'For the summary file, n_days_per_file ({n_days_per_file}) must divide evenly into '
                f'the end_date - start_date interval ({interval.days}).'
            )

        dts = list(interval.range('days', n_days_per_file))[:-1]
        files = utils.dt_to_file_names('wrfxtrm', dts, domain_i)
        output_files.extend(files)

    else:
        wrf_tc['output_diagnostics'] = 0

    ## Z-level file
    z_level_file = params.file['time_control']['z_level_file']

    if z_level_file['output']:
        diags['z_lev_diags'] = 1

        diags['z_levels'] = [-z for z in z_level_file['z_levels']]
        diags['num_z_levels'] = len(z_level_file['z_levels'])

        wrf_tc['auxhist22_outname'] = params.zlevel_outname
        wrf_tc['io_form_auxhist22'] = 2
        wrf_tc['auxhist22_interval'] = history_interval_nml
        wrf_tc['frames_per_auxhist22'] = frames_per_outfile
        wrf_tc['auxhist22_begin'] = [history_begin] * n_domains

        interval = pendulum.interval(start_date, end_date.subtract(minutes=1))
        files = utils.dt_to_file_names('wrfzlevels', interval.range('days'), domain_i)
        output_files.extend(files)

    else:
        diags['z_lev_diags'] = 0

    ## Per-file output_variables: resolve every stream now, so a bad list (or the moved top-level
    ## output_variables / output_presets) refuses here -- before preprocessing -- not mid-run.
    for stream in defaults.OUTPUT_STREAMS:
        utils.resolve_stream_variables(params.file, stream)

    ## P-level file: WRF's pressure-level diagnostics, stream auxhist23. Off unless
    ## [time_control.p_level_file] output = true; utils.resolve_p_level_file holds the refusals.
    ## Mirrors the z-level stream: same interval and frames as wrfout, and begin = history_begin (NOT
    ## auxhist3's +1440), so each chunk's daily files line up with its wrfout. The three &diags
    ## settings are written explicitly even at their defaults: the file does not record them.
    ## Under use_adaptive_time_step WRF computes the diagnostic on EVERY step, not only at output
    ## times (module_diagnostics_driver.F, the `.OR. use_adaptive_time_step` clause).
    ## Needs a WRF base whose start_em passes dry theta to pld (wrf-wps-intel-wvt-ubuntu >= 2.7,
    ## -avx512 >= 1.3, wvt-mr >= 1.1); older ones write a warm-biased first frame after every restart.
    p_level = utils.resolve_p_level_file(params.file)

    if p_level is not None:
        if 0 in history_interval_nml:
            raise ValueError(
                '[time_control.p_level_file] follows the wrfout interval, and a domain has history interval 0 '
                f'({history_interval_nml}); WRF refuses auxhist23_interval = 0 when wrf.exe starts.'
            )
        if not wrf_dom.get('use_adaptive_time_step', False):
            # Without adaptive stepping WRF computes the diagnostic only on a step that ENDS on a multiple of
            # the interval (module_diagnostics_driver.F:820); any other output frame would carry stale values.
            dts = domain_time_steps(wrf_dom, n_domains)
            bad = [(d + 1, iv, dt) for d, (iv, dt) in enumerate(zip(history_interval_nml, dts))
                   if abs(iv * 60 / dt - round(iv * 60 / dt)) > 1e-6]
            if bad:
                raise ValueError(f'[time_control.p_level_file] with use_adaptive_time_step = false needs each '
                                 f'output interval to be a whole number of time steps; (domain, minutes, dt s): {bad}')
        if p_level['extrap_below_grnd'] != 1 and diags.get('z_lev_diags') == 1:
            print('set_params: NOTE extrap_below_grnd from [time_control.p_level_file] also applies to wrfzlevels '
                  '(WRF shares the setting between the two diagnostics)')
        diags['p_lev_diags'] = 1
        diags['press_levels'] = p_level['levels_pa']
        diags['num_press_levels'] = len(p_level['levels_pa'])
        diags['extrap_below_grnd'] = p_level['extrap_below_grnd']
        diags['use_tot_or_hyd_p'] = p_level['use_tot_or_hyd_p']
        diags['p_lev_missing'] = p_level['p_lev_missing']

        wrf_tc['auxhist23_outname'] = params.plevel_outname
        wrf_tc['io_form_auxhist23'] = 2
        wrf_tc['auxhist23_interval'] = list(history_interval_nml)
        wrf_tc['frames_per_auxhist23'] = list(frames_per_outfile)
        wrf_tc['auxhist23_begin'] = [history_begin] * n_domains

        interval = pendulum.interval(start_date, end_date.subtract(minutes=1))
        files = utils.dt_to_file_names('wrfplevels', interval.range('days'), domain_i)
        output_files.extend(files)

    else:
        diags['p_lev_diags'] = 0

    ## Date arrays
    wps_share['start_date'] = [new_start_date.strftime(params.wps_date_format)] * n_domains
    wps_share['end_date'] = [end_date.strftime(params.wps_date_format)] * n_domains

    wrf_tc['start_year'] = [new_start_date.year] * n_domains
    wrf_tc['start_month'] = [new_start_date.month] * n_domains
    wrf_tc['start_day'] = [new_start_date.day] * n_domains
    wrf_tc['start_hour'] = [new_start_date.hour] * n_domains
    wrf_tc['end_year'] = [end_date.year] * n_domains
    wrf_tc['end_month'] = [end_date.month] * n_domains
    wrf_tc['end_day'] = [end_date.day] * n_domains
    wrf_tc['end_hour'] = [end_date.hour] * n_domains
    wrf_tc['input_from_file'] = [True] * n_domains

    ## prec_acc_dt: window each domain's PREC_ACC_C/NC + SNOW_ACC_NC to its own history
    ## interval, so frame t carries the precip over (t - history_interval, t]. Without it the
    ## only precip signal is the RAINC/RAINNC running totals, which restart from zero at every
    ## cold start -- so an archive stitched from independent runs loses one interval per seam.
    ## setdefault, not assignment: `physics` already holds the [physics] TOML block, which wins.
    ## list(): history_interval_nml is also bound into wrf_tc['history_interval'] and
    ## auxhist22_interval, and this file mutates such lists in place elsewhere (see
    ## max_step_increase_pct), so sharing one object across three namelist groups is a footgun.
    physics.setdefault('prec_acc_dt', list(history_interval_nml))
    ## Only on the namelist wrf.exe will run: main's first all-domains pass (a domain subset or ndown) is judged
    ## against a domain 1 the run does not have, and ndown's preprocessing namelist is rebuilt after ndown.exe.
    if check_landing:
        adaptive = bool(wrf_dom.get('use_adaptive_time_step', False))
        check_prec_acc_landing(utils.to_list(physics['prec_acc_dt']), history_interval_nml, interval_hours * 3600,
                               adaptive, bool(wrf_dom.get('step_to_output_time', True)),
                               None if adaptive else domain_time_steps(wrf_dom, n_domains))

    ## Noah-MP symlink
    surface_physics = physics.get('sf_surface_physics', 4)
    if not isinstance(surface_physics, list):
        surface_physics = [surface_physics]

    # if 4 in surface_physics:
    #     subprocess.run(
    #         'ln -sf GEOGRID.TBL.ARW.noahmp GEOGRID.TBL',
    #         shell=True,
    #         check=False,
    #         cwd=params.wps_path.joinpath('geogrid'),
    #     )

    ## iofields: when wrfout is filtered, tell WRF not to write what the post-run prune would delete. The remove list is
    ## every history field this run can allocate (registry_history_fields, generated from the image's Registry) minus
    ## the prune's own keep list -- one resolver, utils._history_keep_list, for both -- so the delivered file is the
    ## same either way; only the bytes written to scratch and the write time change. The prune stays as the fallback
    ## for anything the list misses. The file must not start with 'wrf': run_real moves data_path/wrf* into run_path.
    history_request = utils.resolve_stream_variables(params.file, 'history')
    if history_request:
        sections = [wrf_tc, wrf_dom, physics, fdda, dynamics, bdy_control, diags, afwa]
        remove = iofields_remove_list(sections, utils._history_keep_list(history_request))
        iofields_path = params.wrf_nml_path.parent / 'iofields_history.txt'
        write_iofields(iofields_path, remove)
        wrf_tc['iofields_filename'] = [str(iofields_path)] * n_domains
        wrf_tc['ignore_iofields_warning'] = True

    #############################################
    ### ASSEMBLE AND WRITE NAMELISTS

    # OrderedDict preserves section order; f90nml.Namelist sorts plain dicts
    # alphabetically, which breaks WPS (geogrid reads &share then &geogrid sequentially).
    wps_nml = f90nml.Namelist(OrderedDict([
        ('share', wps_share),
        ('geogrid', wps_geogrid),
        ('ungrib', wps_ungrib),
        ('metgrid', wps_metgrid),
    ]))

    wrf_sections = OrderedDict([
        ('time_control', wrf_tc),
        ('domains', wrf_dom),
        ('physics', physics),
        ('fdda', fdda),
        ('dynamics', dynamics),
        ('bdy_control', bdy_control),
        ('diags', diags),
        ('grib2', grib2),
        ('namelist_quilt', namelist_quilt),
    ])
    if afwa:
        wrf_sections['afwa'] = afwa

    wrf_nml = f90nml.Namelist(wrf_sections)

    with open(params.wps_nml_path, 'w') as nml_file:
        wps_nml.write(nml_file)

    with open(params.wrf_nml_path, 'w') as nml_file:
        wrf_nml.write(nml_file)

    return new_start_date.naive(), end_date.naive(), int(interval_hours), output_files


def set_ndown_params(interval_seconds):
    """
    Should be set after ndown is run.
    """
    wrf_nml = f90nml.read(params.wrf_nml_path)

    wrf_nml['bdy_control']['have_bcs_moist'] = True
    wrf_nml['bdy_control']['have_bcs_scalar'] = True

    tracer_opt_val = params.file.get('dynamics', {}).get('tracer_opt', 0)
    if isinstance(tracer_opt_val, list):
        tracer_opt_val = tracer_opt_val[0]
    if tracer_opt_val == 4:
        wrf_nml['bdy_control']['have_bcs_tracer'] = True

    wrf_nml['time_control']['io_form_auxinput2'] = 2
    wrf_nml['time_control']['interval_seconds'] = interval_seconds

    with open(params.wrf_nml_path, 'w') as nml_file:
        wrf_nml.write(nml_file)


def _check_nudging_config(fdda, grid_fdda, interval_hours, origin, run_end):
    """
    Refusals for a nudged run (review nudging-fix-plan-1). Each is a way WRF would nudge for less than
    the whole run, or nudge nothing useful, without saying so:
      - time_control keys that move WRF's clock: reset_simulation_start re-bases xtime on the restart
        time; run_days/hours/minutes/seconds override end_* so WRF can run past the window;
      - spectral nudging (grid_fdda = 2) without xwavenum/ywavenum: WRF's default 0 keeps only the
        domain mean (spectral_nudging_filter, nh = 1 + 2*nwave);
      - a pinned gfdda_interval_m that is not the input interval: WRF reads the analyses one input
        interval apart, whatever this says;
      - a pinned gfdda_end_h that stops before the run ends (ruled 2026-09-30: nudged throughout).
    """
    nudged = [d for d, g in enumerate(grid_fdda) if g > 0]
    if not nudged:
        return
    tc = params.file['time_control']
    for key in ('reset_simulation_start', 'run_days', 'run_hours', 'run_minutes', 'run_seconds'):
        if tc.get(key):
            raise ValueError(f'[time_control] {key} = {tc[key]!r} on a nudged run moves WRF\'s clock away from '
                             'the one the nudging window is measured on; remove it (the run window is '
                             'start_date/end_date and begin_hours).')
    for d in nudged:
        if grid_fdda[d] == 2:
            for key in ('xwavenum', 'ywavenum'):
                val = utils.to_list(fdda.get(key, [0]))
                if (val[d] if d < len(val) else val[-1]) in (None, 0):
                    raise ValueError(f'[fdda] grid_fdda = 2 (spectral nudging) on domain {d + 1} needs {key}: '
                                     'WRF\'s default 0 nudges only the domain mean.')
    user = params.file.get('fdda', {})
    if 'gfdda_interval_m' in user:
        bad = [(d + 1, fdda['gfdda_interval_m'][d]) for d in nudged
               if fdda['gfdda_interval_m'][d] != interval_hours * 60]
        if bad:
            raise ValueError(f'[fdda] gfdda_interval_m {bad} (domain, minutes) is not the input interval '
                             f'({interval_hours * 60} min); omit it to derive it.')
    if 'gfdda_end_h' in user:
        need = utils.nudging_end_hours(origin, run_end)
        short = [(d + 1, fdda['gfdda_end_h'][d]) for d in nudged if fdda['gfdda_end_h'][d] < need]
        if short:
            raise ValueError(f'[fdda] gfdda_end_h {short} (domain, hours) stops nudging before the run ends: it '
                             f'is counted from the simulation start {utils._wall(origin)} (spin-up included), '
                             f'so the whole run needs >= {need}. Omit it to derive it.')


def _restart_nudging_window(nml, restart_time):
    """
    On a restart, WRF's xtime origin is the wrfrst's SIMULATION_START_DATE, which need not be this
    config's start (a run seeded from another run's restart, e.g. S1 from C1). Re-derive gfdda_end_h
    from it, per nudged domain -- or, when the config pins gfdda_end_h, VALIDATE the pin (never
    overwrite it; review nudging-fix-plan-1).
    """
    fdda = nml.get('fdda')
    if not fdda:
        return
    domains = utils.nudged_domains(fdda)
    if not domains:
        return
    n = len(utils.to_list(fdda['grid_fdda']))
    end_h = list(utils.to_list(fdda.get('gfdda_end_h', 0)))
    end_h += [end_h[-1]] * (n - len(end_h))
    pinned = 'gfdda_end_h' in params.file.get('fdda', {})
    run_end = params.run_window()[1]
    for d in domains:
        origin = utils.simulation_start_of(utils.wrfrst_path(params.run_path, d, restart_time))
        need = utils.nudging_end_hours(origin, run_end)
        if not pinned:
            end_h[d - 1] = need
        elif end_h[d - 1] < need:
            raise ValueError(f'[fdda] gfdda_end_h = {end_h[d - 1]} on domain {d} stops nudging before the run ends: '
                             f'this restart\'s simulation start is {origin}, so it needs >= {need}.')
    fdda['gfdda_end_h'] = end_h


def apply_restart_namelist(restart_time, restart_interval_minutes, end_date_override=None):
    """In-place edit of run_path/namelist.input to enable a restart run.

    restart_time: pendulum datetime — the wrfrst timestamp; None for cold-start with restart writes enabled.
    restart_interval_minutes: int — WRF restart_interval (interval_days * 24 * 60).
    end_date_override: pendulum datetime — when set, override end_date* fields (used by stop_after_upload).

    Note: adjust_output_times is intentionally NOT modified. Confirmed by reading WRF's share/output_wrf.F
    that the flag only affects history (wrfout) writes, not restart. wrfrst timestamps always reflect the
    actual internal model time, which is what we want for restart correctness.
    """
    nml_path = params.run_path.joinpath('namelist.input')
    nml = f90nml.read(nml_path)
    parent_id = nml['domains']['parent_id']
    n_domains = len(parent_id) if isinstance(parent_id, (list, tuple)) else 1

    if restart_time is not None:
        nml['time_control']['restart'] = True
        nml['time_control']['start_year']   = [restart_time.year]   * n_domains
        nml['time_control']['start_month']  = [restart_time.month]  * n_domains
        nml['time_control']['start_day']    = [restart_time.day]    * n_domains
        nml['time_control']['start_hour']   = [restart_time.hour]   * n_domains
        nml['time_control']['start_minute'] = [restart_time.minute] * n_domains
        nml['time_control']['start_second'] = [restart_time.second] * n_domains
        _restart_nudging_window(nml, restart_time)
    nml['time_control']['restart_interval'] = restart_interval_minutes
    nml['time_control']['override_restart_timers'] = True
    # write_hist_at_0h_rst forces wrf.exe to write a history frame at chunk_start on restart.
    # Without this, restart chunks skip the chunk_start write and the first wrfout file is named
    # for chunk_start + history_interval (e.g. Feb13_03:00:00.nc), leaving the previous chunk's
    # 1-frame Feb13_00:00:00.nc file orphaned. With it, chunk N+1 writes to Feb13_00:00:00.nc and
    # NF_CLOBBER overwrites the prior 1-frame file with the full 8-frame version. See
    # share/mediation_integrate.F lines 89-120.
    nml['time_control']['write_hist_at_0h_rst'] = True
    if end_date_override is not None:
        nml['time_control']['end_year']   = [end_date_override.year]   * n_domains
        nml['time_control']['end_month']  = [end_date_override.month]  * n_domains
        nml['time_control']['end_day']    = [end_date_override.day]    * n_domains
        nml['time_control']['end_hour']   = [end_date_override.hour]   * n_domains
        nml['time_control']['end_minute'] = [end_date_override.minute] * n_domains
        nml['time_control']['end_second'] = [end_date_override.second] * n_domains

    with open(nml_path, 'w') as f:
        nml.write(f)


def update_metgrid_levels():
    """
    Read the first met_em file and update namelist.input with the actual
    num_metgrid_levels and num_metgrid_soil_levels.
    """
    import h5netcdf

    met_em_files = sorted(params.data_path.glob('met_em.d01.*.nc'))
    if not met_em_files:
        raise FileNotFoundError('No met_em.d01.*.nc files found after metgrid.')

    with h5netcdf.File(str(met_em_files[0]), 'r') as f:
        num_metgrid_levels = int(f.attrs['BOTTOM-TOP_GRID_DIMENSION'])
        num_metgrid_soil_levels = int(f.attrs['NUM_METGRID_SOIL_LEVELS'])

    wrf_nml = f90nml.read(params.wrf_nml_path)
    wrf_nml['domains']['num_metgrid_levels'] = num_metgrid_levels
    wrf_nml['domains']['num_metgrid_soil_levels'] = num_metgrid_soil_levels

    with open(params.wrf_nml_path, 'w') as nml_file:
        wrf_nml.write(nml_file)
