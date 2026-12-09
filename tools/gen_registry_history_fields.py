#!/usr/bin/env python3
"""Write wrf-auto-runs/registry_history_fields.py: the fields WRF writes to wrfout by default, and when each exists.

    python3 tools/gen_registry_history_fields.py --wrf-repo ~/git/wrf-repos/WRF --tag v4.7.1 \
        --overlay ~/git/wrf-repos/wrf-docker-builds/debian/wvt-multi
    python3 tools/gen_registry_history_fields.py ... --check     # exit 1 if the committed file differs

The pipeline uses it to write an iofields file that removes every history field the run did not ask for
(set_params, "iofields"), so WRF never writes what the post-run ncks prune would delete. It must describe the
Registry the IMAGE was built from: WRF `--tag` with the `--overlay` tree copied over it (the Dockerfiles copy the
overlay's Registry/ onto /WRF/Registry/). Standard library only.

WRF refuses an iofields file with more than 1000 names (frame/module_domain.F, max_hst_mods), and this Registry
declares about 1300 history fields, most of which exist only when a physics package is on. So the output records,
per field, the packages that allocate it, and per package the namelist condition that switches it on, so that
set_params can leave out the fields a run cannot have.

How the Registry is read, following WRF's tools/reg_parse.c (v4.7.1):
  - `include` lines are followed from Registry.EM. `ifdef` blocks are not evaluated (a superset is harmless: a
    removed name the build lacks only draws a warning under ignore_iofields_warning).
  - `state` lines: token 3 is the symbol, token 8 the IO string, token 9 the output name. The IO string is cut at the
    first `=`; an `h` sets history stream 0, but digits or `{n}` right after it REPLACE that with the listed aux
    streams, and a `0` among the digits puts stream 0 back (lines ~495-530). So `rh`, `i01rhusdf` and `rh02` are
    history; `h{23}` (the p-level stream) and `h3` are not. Output names are upper-cased: WRF writes them that way,
    and iofields matching is case-insensitive (module_domain.F, modify_io_masks1).
  - `package NAME COND ASSOC VARS`: COND is `key==int`; VARS is `group:sym,sym;group:sym` (state, moist, scalar...).
    A field listed in packages exists when any of them is on. A field listed in none is recorded as always allocated,
    which holds for state fields but not for 4-D array members: WRF only activates a member through a package, so a
    member no package names (DFI_QVHAIL, DFI_QZGRAUPEL, DFI_QZHAIL, DFI_QZRAIN, P15 in this Registry) never exists and
    only draws a warning when listed. Checked against WRF's own registry program in review shep-code-1.
  - `rconfig TYPE NAME HOWSET N DEFAULT ...`: the default a package condition falls back to when the namelist does not
    set the key. A `derived` key is set by WRF at run time, so its packages count as undecidable (= on).
"""
import argparse
import pathlib
import re
import subprocess
import sys

TOKEN = re.compile(r'"[^"]*"|\S+')   # whitespace-separated, double-quoted strings kept whole (descriptions hold apostrophes)
COND = re.compile(r'(\w+)==(-?\d+)')
OUT = pathlib.Path(__file__).resolve().parent.parent / 'wrf-auto-runs' / 'registry_history_fields.py'


def is_history(io):
    """True when a Registry IO string puts the field on history stream 0 (reg_parse.c semantics)."""
    io = io.split('=', 1)[0].lower()
    on = False
    i = 0
    while i < len(io):
        if io[i] == 'h':
            j = i + 1
            while j < len(io) and not io[j].isalpha():
                j += 1
            tail = io[i + 1:j]
            if not tail:
                on = True
            else:
                digits = tail.split('{')[0]          # digits before any {n}; a {n} is stream n >= 10 here
                on = on or ('0' in digits)
            i = j
        else:
            i += 1
    return on


def read_registry_file(name, wrf_repo, tag, overlay):
    """Text of Registry/<name> as the image sees it: the overlay's copy if it has one, else WRF's at `tag`."""
    o = pathlib.Path(overlay) / 'Registry' / name
    if o.exists():
        return o.read_text(), f'overlay:{name}'
    res = subprocess.run(['git', '-C', str(wrf_repo), 'show', f'{tag}:Registry/{name}'],
                         capture_output=True, text=True)
    if res.returncode != 0:
        # *.inc includes are written by WRF's build (io_boilerplate_temporary.inc: the aux stream rconfigs) and
        # are not in the source tree. They declare no state. Anything else missing is a real error.
        if name.endswith('.inc'):
            return '', f'build-generated, not in source:{name}'
        raise FileNotFoundError(f'Registry/{name}: not in the overlay and not in {tag}: {res.stderr.strip()}')
    return res.stdout, f'{tag}:{name}'


def logical_lines(text):
    """Join backslash continuations; drop comments (# to end of line)."""
    buf = ''
    for raw in text.splitlines():
        line = raw.split('#', 1)[0].rstrip()
        if line.endswith('\\'):
            buf += line[:-1] + ' '
            continue
        buf += line
        if buf.strip():
            yield buf
        buf = ''
    if buf.strip():
        yield buf


def parse_registry(wrf_repo, tag, overlay):
    """Returns (fields, packages, sources):
    fields   {output name: tuple of package names that allocate it, () = always allocated}, history fields only
    packages {package: (key, value, default)} for the packages that allocate a history field; key None when the
             condition is not `key==int`, default None when the Registry default is derived or not an integer
    """
    seen, sources = set(), []
    history = {}                 # symbol -> output name
    pkg_syms, pkg_cond = {}, {}  # package -> set of symbols; package -> condition string
    rdefault, derived = {}, set()
    queue = ['Registry.EM']
    while queue:
        name = queue.pop(0)
        if name in seen:
            continue
        seen.add(name)
        text, source = read_registry_file(name, wrf_repo, tag, overlay)
        sources.append(source)
        for line in logical_lines(text):
            tok = [m.strip('"') for m in TOKEN.findall(line)]
            if not tok:
                continue
            kind = tok[0].lower()
            if kind == 'include' and len(tok) > 1:
                queue.append(tok[1])
            elif kind == 'state' and len(tok) >= 9 and is_history(tok[7]):
                history[tok[2].lower()] = tok[8].strip().upper()   # "dn ", "aceflxb ": WRF trims
            elif kind == 'rconfig' and len(tok) >= 6:
                rdefault[tok[2].lower()] = tok[5]
                if 'derived' in tok[3].lower():
                    derived.add(tok[2].lower())
            elif kind == 'package' and len(tok) >= 5:
                pkg_cond[tok[1]] = tok[2]
                syms = pkg_syms.setdefault(tok[1], set())
                for group in tok[4].split(';'):
                    if ':' in group:
                        syms.update(s.strip().lower() for s in group.split(':', 1)[1].split(',') if s.strip())

    fields = {}
    for sym, out in history.items():
        owners = tuple(sorted(p for p, syms in pkg_syms.items() if sym in syms))
        prev = fields.get(out)
        # The same output name from two symbols: always allocated if either is; else the union of owners.
        fields[out] = () if prev == () or not owners else tuple(sorted(set(owners) | set(prev or ())))
    packages = {}
    for p in sorted({p for owners in fields.values() for p in owners}):
        m = COND.fullmatch(pkg_cond[p])
        if not m:
            packages[p] = (None, None, None)
            continue
        key, value = m.group(1).lower(), int(m.group(2))
        default = None if key in derived else _int_or_none(rdefault.get(key))
        packages[p] = (key, value, default)
    return fields, packages, sources


def _int_or_none(text):
    if text is None:
        return None
    low = text.lower()
    if low in ('.true.', '.false.'):
        return int(low == '.true.')
    try:
        return int(text)
    except ValueError:
        return None


def render(fields, packages, sources, tag, overlay_commit):
    always = sum(1 for v in fields.values() if not v)
    lines = [
        '"""GENERATED by tools/gen_registry_history_fields.py -- do not edit; regenerate when the image\'s Registry changes.',
        '',
        f'WRF {tag} with the wvt-multi overlay (wrf-docker-builds commit {overlay_commit}): {len(fields)} history-stream',
        f'fields, {always} always allocated, the rest only when one of their packages is on. Read by set_params to write',
        'the iofields remove list (WRF refuses more than 1000 names, so package-off fields are left out).',
        '"""',
        '',
        'REGISTRY_SOURCES = (',
    ]
    lines += [f'    {s!r},' for s in sources]
    lines += [')', '', '# output name -> packages that allocate it (empty: always allocated)', 'HISTORY_FIELDS = {']
    lines += [f'    {k!r}: {v!r},' for k, v in sorted(fields.items())]
    lines += ['}', '', '# package -> (namelist key, value that switches it on, Registry default); None = undecidable',
              'PACKAGES = {']
    lines += [f'    {k!r}: {v!r},' for k, v in sorted(packages.items())]
    lines += ['}', '']
    return '\n'.join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--wrf-repo', required=True)
    ap.add_argument('--tag', required=True)
    ap.add_argument('--overlay', required=True)
    ap.add_argument('--check', action='store_true')
    a = ap.parse_args()
    overlay = pathlib.Path(a.overlay).expanduser()
    commit = subprocess.run(['git', '-C', str(overlay), 'rev-parse', '--short', 'HEAD'],
                            check=True, capture_output=True, text=True).stdout.strip()
    fields, packages, sources = parse_registry(pathlib.Path(a.wrf_repo).expanduser(), a.tag, overlay)
    text = render(fields, packages, sources, a.tag, commit)
    if a.check:
        same = OUT.exists() and OUT.read_text() == text
        print('up to date' if same else f'{OUT} differs from what the generator writes')
        sys.exit(0 if same else 1)
    OUT.write_text(text)
    print(f'wrote {OUT}: {len(fields)} history fields, {len(packages)} packages, {len(sources)} Registry files')


if __name__ == '__main__':
    main()
