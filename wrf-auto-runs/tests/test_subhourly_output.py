"""Sub-hourly history intervals, the PREC_ACC landing refusal, the [afwa] section and the iofields remove list.

Written for 5-minute output (SHEP, wrf-model-eval lab/2026-09_shep): domain 1 steps to its own history times and the
nests tile its step, so a 5-min domain-1 interval puts every domain on exact 5-min marks.
"""
import importlib.util
import pathlib

import f90nml
import pytest

import registry_history_fields
import set_params
from set_params import set_nml_params

GEN = pathlib.Path(__file__).resolve().parents[2] / 'tools' / 'gen_registry_history_fields.py'
FIVE_MIN = 0.08333333333333333       # 1/12 h to 17 digits, as a config writes it


def _gen():
    spec = importlib.util.spec_from_file_location('gen_registry_history_fields', GEN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _nml(tmp_path):
    return f90nml.read(tmp_path / 'namelist.input')


class TestSubHourlyHistory:
    def test_five_minutes_on_domains_1_and_3(self, mock_params, tmp_path):
        mock_params['time_control']['history_file']['interval_hours'] = [FIVE_MIN, 1, FIVE_MIN]
        set_nml_params()
        tc = _nml(tmp_path)['time_control']
        assert tc['history_interval'] == [5, 60, 5]
        assert tc['frames_per_outfile'] == [288, 24, 288]
        assert _nml(tmp_path)['physics']['prec_acc_dt'] == [5, 60, 5]

    def test_short_decimal_rounds_not_truncates(self, mock_params, tmp_path):
        """0.083333333333333 h is 4.99999999999998 min: inside the tolerance, and int() would have made it 4."""
        mock_params['time_control']['history_file']['interval_hours'] = [0.083333333333333, 1, 1]
        set_nml_params()
        assert _nml(tmp_path)['time_control']['history_interval'] == [5, 60, 60]

    @pytest.mark.parametrize('hours', [True, 1e-9, float('nan'), float('inf')])
    def test_degenerate_values_refused(self, hours):
        """True would be 60 min; 1e-9 h would silently mean 'no history'; NaN and inf used to raise unrelated errors."""
        with pytest.raises(ValueError, match='whole number of minutes'):
            set_params.history_minutes(hours)

    @pytest.mark.parametrize('hours, message', [(0.0833, 'whole number of minutes'), (-1, 'whole number of minutes'),
                                                (7 / 60, 'does not divide a day')])
    def test_refused(self, mock_params, hours, message):
        """0.0833 h is 4.998 min (int() made it 4); -1 is negative; 7 min does not divide a day. Each must be refused
        by its own check: a later refusal (the PREC_ACC landing one) catches -1 by accident."""
        mock_params['time_control']['history_file']['interval_hours'] = [hours, hours, hours]
        with pytest.raises(ValueError, match=message):
            set_nml_params()

    def test_ninety_minutes_divides_the_day(self, mock_params, tmp_path):
        mock_params['time_control']['history_file']['interval_hours'] = [1.5, 3, 3]
        set_nml_params()
        assert _nml(tmp_path)['time_control']['frames_per_outfile'] == [16, 8, 8]

    def test_whole_hours_keep_the_old_arithmetic(self, mock_params, tmp_path):
        """9 h does not divide a day; whole hours keep int(24 / hours) frames, as before."""
        mock_params['time_control']['history_file']['interval_hours'] = [9, 9, 9]
        mock_params['physics'] = {'prec_acc_dt': 0}
        set_nml_params()
        assert _nml(tmp_path)['time_control']['frames_per_outfile'] == [2, 2, 2]

    def test_zero_still_means_no_history(self, mock_params, tmp_path):
        mock_params['time_control']['history_file']['interval_hours'] = [1, 0, 1]
        set_nml_params()
        tc = _nml(tmp_path)['time_control']
        assert tc['history_interval'] == [60, 0, 60]
        assert tc['frames_per_outfile'] == [24, 0, 24]


class TestPrecAccLanding:
    """Under adaptive stepping only domain 1 steps to chosen times (boundary times; its history times)."""

    def test_nest_finer_than_domain_1_refused(self, mock_params):
        mock_params['time_control']['history_file']['interval_hours'] = [1, FIVE_MIN, FIVE_MIN]
        with pytest.raises(ValueError, match=r'prec_acc_dt \[\(2, 5\), \(3, 5\)\]'):
            set_nml_params()

    def test_daily_domain_1_with_hourly_nests_refused(self, mock_params):
        """The wrf_3k hindcast shape: 60 is a multiple of neither 1440 nor 180."""
        mock_params['time_control']['history_file']['interval_hours'] = [24, 24, 1]
        with pytest.raises(ValueError, match=r'\(3, 60\)'):
            set_nml_params()

    def test_boundary_interval_multiple_accepted(self, mock_params, tmp_path):
        mock_params['time_control']['history_file']['interval_hours'] = [24, 3, 3]
        set_nml_params()
        assert _nml(tmp_path)['physics']['prec_acc_dt'] == [1440, 180, 180]

    def test_prec_acc_off_on_the_nests_accepted(self, mock_params, tmp_path):
        mock_params['time_control']['history_file']['interval_hours'] = [24, 24, 1]
        mock_params['physics'] = {'prec_acc_dt': [1440, 1440, 0]}
        set_nml_params()
        assert _nml(tmp_path)['physics']['prec_acc_dt'] == [1440, 1440, 0]

    def test_fixed_time_step_must_divide_the_window(self, mock_params, tmp_path):
        """dx 27 km -> fixed steps 162, 54, 18 s. 1440 min is 533.3 steps on domain 1; 9 h is whole on all three."""
        mock_params['domains']['use_adaptive_time_step'] = False
        mock_params['time_control']['history_file']['interval_hours'] = [24, 24, 1]
        with pytest.raises(ValueError, match=r'whole number of time steps.*\(1, 1440, 162\.0\)'):
            set_nml_params()
        mock_params['time_control']['history_file']['interval_hours'] = [9, 9, 9]
        set_nml_params()
        assert _nml(tmp_path)['physics']['prec_acc_dt'] == [540, 540, 540]

    def test_fixed_time_step_five_minutes_refused(self, mock_params):
        """300 s is not a whole number of 162 s steps: the case review shep-code-1 found accepted."""
        mock_params['domains']['use_adaptive_time_step'] = False
        mock_params['time_control']['history_file']['interval_hours'] = [FIVE_MIN, FIVE_MIN, FIVE_MIN]
        with pytest.raises(ValueError, match='whole number of time steps'):
            set_nml_params()

    def test_first_pass_does_not_judge_a_subset(self, mock_params, tmp_path):
        """main.first_pass_namelist builds every domain for geogrid when the run is [2, 3]. Judged there, the nests'
        5-min windows would be held to a daily domain 1 the run does not have. The run's own namelist is checked."""
        import main
        mock_params['time_control']['history_file']['interval_hours'] = [24, FIVE_MIN, FIVE_MIN]
        main.first_pass_namelist([2, 3])                                      # must not raise
        assert _nml(tmp_path)['domains']['max_dom'] == 3
        set_nml_params([2, 3])                                               # wrf.exe's namelist: checked, lands
        assert _nml(tmp_path)['physics']['prec_acc_dt'] == [5, 5]
        with pytest.raises(ValueError, match=r'prec_acc_dt \[\(2, 5\), \(3, 5\)\]'):
            set_nml_params()                                                 # the same tree judged as a full run

    def test_first_pass_contiguous_run_also_unchecked(self, mock_params, tmp_path):
        import main
        mock_params['time_control']['history_file']['interval_hours'] = [24, FIVE_MIN, FIVE_MIN]
        main.first_pass_namelist([1, 2, 3])                                   # must not raise
        assert _nml(tmp_path)['domains']['max_dom'] == 3

    def test_without_step_to_output_time_only_boundary_times_count(self, mock_params):
        """Hourly everywhere is fine normally; with step_to_output_time off domain 1 only lands every 3 h."""
        mock_params['domains']['step_to_output_time'] = False
        with pytest.raises(ValueError, match=r'\(1, 60\), \(2, 60\), \(3, 60\)'):
            set_nml_params()

    def test_domain_subset_judged_against_the_run_domain_1(self, mock_params, tmp_path):
        """Running [2, 3] makes old domain 2 the run's domain 1, so its interval is what WRF steps to."""
        mock_params['time_control']['history_file']['interval_hours'] = [24, FIVE_MIN, FIVE_MIN]
        set_nml_params(domains=[2, 3])
        assert _nml(tmp_path)['physics']['prec_acc_dt'] == [5, 5]


class TestAfwaSection:
    def test_scalars_broadcast_and_arrays_kept(self, mock_params, tmp_path):
        mock_params['afwa'] = {'afwa_diag_opt': [0, 0, 1], 'afwa_buoy_opt': 1}
        set_nml_params()
        afwa = _nml(tmp_path)['afwa']
        assert afwa['afwa_diag_opt'] == [0, 0, 1]
        assert afwa['afwa_buoy_opt'] == [1, 1, 1]

    def test_absent_without_a_block(self, mock_params, tmp_path):
        set_nml_params()
        assert 'afwa' not in _nml(tmp_path)

    def test_domain_subset_slices(self, mock_params, tmp_path):
        mock_params['afwa'] = {'afwa_diag_opt': [0, 0, 1]}
        set_nml_params(domains=[1, 3])
        assert _nml(tmp_path)['afwa']['afwa_diag_opt'] == [0, 1]

    def test_scalar_keys_stay_scalar(self, mock_params, tmp_path):
        """afwa_ptype_ccn_tmp is a single value in registry.afwa; three values would not read into it."""
        mock_params['afwa'] = {'afwa_ptype_opt': 1, 'afwa_ptype_ccn_tmp': 264.15}
        set_nml_params()
        afwa = _nml(tmp_path)['afwa']
        assert afwa['afwa_ptype_opt'] == [1, 1, 1]
        assert afwa['afwa_ptype_ccn_tmp'] == 264.15


def _listed(tmp_path):
    lines = (tmp_path / 'iofields_history.txt').read_text().splitlines()
    names = set()
    for line in lines:
        assert line.startswith('-:h:0:') and len(line) < 8000
        names.update(line[len('-:h:0:'):].split(','))
    return lines, names


class TestIofields:
    def test_no_filter_no_iofields(self, mock_params, tmp_path):
        set_nml_params()
        assert 'iofields_filename' not in _nml(tmp_path)['time_control']
        assert not (tmp_path / 'iofields_history.txt').exists()

    def test_filter_writes_the_remove_list(self, mock_params, tmp_path):
        mock_params['time_control']['history_file']['output_variables'] = ['T2', 'RAINNC']
        set_nml_params()
        tc = _nml(tmp_path)['time_control']
        path = str(tmp_path / 'iofields_history.txt')
        assert tc['iofields_filename'] == [path, path, path]
        assert tc['ignore_iofields_warning'] is True
        lines, names = _listed(tmp_path)
        assert all(line for line in lines)                       # WRF stops at the first empty line
        assert not names & {'T2', 'RAINNC', 'XLAT', 'XLONG', 'XTIME'}   # requested + coordinates kept
        assert {'U', 'PH', 'QVAPOR', 'QGRAUP'} <= names           # always-allocated, and WSM6 (the default)'s
        assert 'QHAIL' not in names                               # no package of the default physics has it
        assert len(names) <= 1000

    def test_requested_3d_keeps_its_auxiliaries(self, mock_params, tmp_path):
        mock_params['time_control']['history_file']['output_variables'] = ['QVAPOR']
        set_nml_params()
        _, names = _listed(tmp_path)
        assert not names & {'QVAPOR', 'P', 'PB', 'PH', 'PHB', 'HGT'}

    def test_package_switch_decides_membership(self, mock_params, tmp_path):
        mock_params['time_control']['history_file']['output_variables'] = ['T2']
        set_nml_params()
        assert 'AFWA_CAPE' not in _listed(tmp_path)[1]
        mock_params['afwa'] = {'afwa_diag_opt': [0, 0, 1], 'afwa_buoy_opt': [0, 0, 1]}
        set_nml_params()
        assert 'AFWA_CAPE' in _listed(tmp_path)[1]               # on for domain 3 only: on for the file

    def test_requested_package_field_not_listed(self, mock_params, tmp_path):
        mock_params['time_control']['history_file']['output_variables'] = ['T2', 'AFWA_CAPE']
        mock_params['afwa'] = {'afwa_diag_opt': 1, 'afwa_buoy_opt': 1}
        set_nml_params()
        assert 'AFWA_CAPE' not in _listed(tmp_path)[1]

    def test_staggered_coordinates_never_removed(self, mock_params, tmp_path):
        """U carries coordinates="XLONG_U XLAT_U XTIME" and ncks delivers those beside a requested U; the remove list
        must not take them away, requested or not."""
        for request in (['U', 'T2'], ['T2']):
            mock_params['time_control']['history_file']['output_variables'] = request
            set_nml_params()
            names = _listed(tmp_path)[1]
            assert not names & {'XLAT_U', 'XLONG_U', 'XLAT_V', 'XLONG_V'}
            assert ('U' in names) == ('U' not in request)

    def test_lower_case_request_kept(self, mock_params, tmp_path):
        """WRF matches iofields names case-insensitively, and presets spell WVT families in lower case (qv_tr) where
        the Registry says QV_TR: a case-sensitive keep comparison would remove what was asked for."""
        mock_params['time_control']['history_file']['output_variables'] = ['t2', 'rainnc']
        set_nml_params()
        assert not _listed(tmp_path)[1] & {'T2', 'RAINNC'}

    def test_lower_case_wvt_member_kept(self, monkeypatch):
        monkeypatch.setattr(registry_history_fields, 'HISTORY_FIELDS', {'QV_TR': (), 'QV_TR_02': (), 'T2': ()})
        assert set_params.iofields_remove_list([{}], ['qv_tr', 'qv_tr_02']) == ['T2']

    def test_names_per_line_pinned(self, mock_params, tmp_path):
        """WRF truncates an iofields line at 8000 characters without a word; lines hold IOFIELDS_PER_LINE names."""
        mock_params['time_control']['history_file']['output_variables'] = ['T2']
        set_nml_params()
        lines, names = _listed(tmp_path)
        per = set_params.IOFIELDS_PER_LINE
        assert len(names) > per
        assert [len(line[6:].split(',')) for line in lines[:-1]] == [per] * (len(lines) - 1)
        assert 1 <= len(lines[-1][6:].split(',')) <= per

    @pytest.mark.parametrize('section, key, value, field', [
        ('dynamics', 'tracer_opt', 2, 'TR17_1'),           # package tracer_test1: tracer_opt == 2
        ('time_control', 'nwp_diagnostics', 1, 'WSPD10MAX'),  # package nwp_output
        ('fdda', 'grid_fdda', 1, 'HFX_FDDA'),              # package psufddagd
    ])
    def test_each_namelist_group_decides_membership(self, mock_params, tmp_path, section, key, value, field):
        """The package keys are read from the namelist groups as written; a group left out of the lookup would make
        every package keyed in it fall back to its Registry default."""
        mock_params['time_control']['history_file']['output_variables'] = ['T2']
        set_nml_params()
        assert field not in _listed(tmp_path)[1]
        mock_params.setdefault(section, {})[key] = value
        set_nml_params()
        assert field in _listed(tmp_path)[1]

    def test_over_1000_refused(self, mock_params, monkeypatch):
        mock_params['time_control']['history_file']['output_variables'] = ['T2']
        monkeypatch.setattr(registry_history_fields, 'HISTORY_FIELDS', {f'F{i}': () for i in range(1001)})
        with pytest.raises(ValueError, match='1001 names'):
            set_nml_params()

    def test_exactly_1000_accepted(self, monkeypatch):
        monkeypatch.setattr(registry_history_fields, 'HISTORY_FIELDS', {f'F{i}': () for i in range(1000)})
        assert len(set_params.iofields_remove_list([], [])) == 1000

    def test_undecidable_package_counts_as_on(self, monkeypatch):
        monkeypatch.setattr(registry_history_fields, 'HISTORY_FIELDS', {'A': ('derived',), 'B': ('off',)})
        monkeypatch.setattr(registry_history_fields, 'PACKAGES', {'derived': ('cu_used', 1, None),
                                                                 'off': ('mp_physics', 99, -1)})
        assert set_params.iofields_remove_list([{'mp_physics': [6, 6]}], []) == ['A']

    def test_registry_default_used_when_namelist_silent(self, monkeypatch):
        monkeypatch.setattr(registry_history_fields, 'HISTORY_FIELDS', {'A': ('p',)})
        monkeypatch.setattr(registry_history_fields, 'PACKAGES', {'p': ('some_opt', 1, 1)})
        assert set_params.iofields_remove_list([{}], []) == ['A']
        assert set_params.iofields_remove_list([{'some_opt': 0}], []) == []


class TestNdownNamelist:
    def test_iofields_removed_for_ndown(self):
        """ndown.exe reads the parent's wrfout through input_history, which applies the history masks first; a
        remove list written for wrf.exe's output would stop it reading the parent's 3-D fields."""
        import run_ndown
        nml = f90nml.Namelist({'time_control': {'history_interval': [60, 60], 'iofields_filename': ['f', 'f'],
                                                'ignore_iofields_warning': True, 'interval_seconds': 10800}})
        assert run_ndown.ndown_namelist(nml) == 3600
        tc = nml['time_control']
        assert 'iofields_filename' not in tc and 'ignore_iofields_warning' not in tc
        assert tc['interval_seconds'] == 3600 and tc['io_form_auxinput2'] == 2 and tc['fine_input_stream'] == [0, 2]


class TestRegistryParser:
    @pytest.mark.parametrize('io, expected', [
        ('rh', True), ('i01rhusdf', True), ('rh02', True), ('h', True), ('i012rhdu=(copy_fcnm)', True),
        ('h0{23}', True), ('h{23}', False), ('h{10}', False), ('h3', False), ('r', False), ('ih1', False),
    ])
    def test_is_history(self, io, expected):
        assert _gen().is_history(io) is expected

    def test_synthetic_registry(self, tmp_path):
        """include, continuation, package groups split on ';', rconfig defaults, derived keys, upper-casing."""
        reg = tmp_path / 'Registry'
        reg.mkdir()
        (reg / 'Registry.EM').write_text('include registry.extra\n'
                                         'state real always ij misc 1 - rh "always" "d" "u"\n'
                                         'state real pl i{np}j misc 1 Z h{23} "PL" "d" "u"\n')
        (reg / 'registry.extra').write_text(
            'state real qv ikjftb moist 1 - \\\n   i0rhusdf "QVAPOR" "it\'s vapour" "kg"\n'
            'state real cape ij misc 1 - rh02 "CAPE" "d" "u"\n'
            'state real drv ij misc 1 - rh "DRV" "d" "u"\n'
            'state real dn k dyn_em 1 - irh "dn " "trailing space, as Registry.EM_COMMON declares it" ""\n'
            '# state real commented ij misc 1 - rh "COMMENTED" "a commented-out declaration" ""\n'
            '# an old declaration, continued \\\n'           # uncut, the backslash would swallow the next line
            'state real kept ij misc 1 - rh "KEPT" "d" "u"\n'
            'state real hfx2 ij misc 1 - rh "HFX2" "d" "u"   # a trailing comment\n'
            'package upper mp_physics==8 - state:HFX2\n'
            'rconfig integer mp_physics namelist,physics max_domains -1 rh "mp" "" ""\n'
            'rconfig integer cu_used derived 1 0 - "cu_used" "" ""\n'
            'package wsm6 mp_physics==6 - moist:qv;state:cape\n'
            'package cu cu_used==1 - state:drv\n')
        fields, packages, _ = _gen().parse_registry(tmp_path, 'unused', tmp_path)
        assert fields == {'ALWAYS': (), 'QVAPOR': ('wsm6',), 'CAPE': ('wsm6',), 'DRV': ('cu',), 'DN': (),
                          'KEPT': (), 'HFX2': ('upper',)}     # package symbols compared case-insensitively
        assert packages == {'wsm6': ('mp_physics', 6, -1), 'cu': ('cu_used', 1, None), 'upper': ('mp_physics', 8, -1)}

    def test_generated_module_matches_known_registry_facts(self):
        f, p = registry_history_fields.HISTORY_FIELDS, registry_history_fields.PACKAGES
        assert f['U'] == () and f['T2'] == () and f['XTIME'] == ()
        assert 'wsm6scheme' in f['QVAPOR'] and p['wsm6scheme'] == ('mp_physics', 6, -1)
        assert 'afwa_buoy' in f['AFWA_CAPE'] and p['afwa_buoy'] == ('afwa_buoy_opt', 1, 0)
        assert 'P_PL' not in f and 'TKE' not in f                # auxhist23 only; restart only
