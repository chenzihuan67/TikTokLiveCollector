"""Independent stdlib-only release verification; checks the *final extracted folder or ZIP*.

Usage: python verify_release_integrity.py <release-folder-or-release.zip>
This does not require a Windows runtime, internet connection, or Collector imports.
"""
import hashlib
import json
import sys
import zipfile
from pathlib import Path, PurePosixPath

EXCLUDED_FROM_MANIFEST = {'SOURCE_MANIFEST.json', 'SHA256SUMS.txt'}

def _sha(data):
    return hashlib.sha256(data).hexdigest()

def verify(root):
    root = Path(root)
    if root.is_dir():
        def get(name):
            f = root / name
            if not f.is_file():
                raise AssertionError('Missing: '+name)
            return f.read_bytes()
        names = sorted(str(f.relative_to(root)).replace('\\','/') for f in root.rglob('*') if f.is_file())
        def extras(n):
            return n.startswith('.git/') or n.startswith('__pycache__/') or '/__pycache__/' in n or n.endswith('.pyc') or n.startswith('_runtime/') or n.startswith('_cache/') or n.startswith('_runtime_state/') or n.startswith(('config/','data/','logs/')) or n in {'BUILD_INFO.json','build.log','build_error.log','install_error.log','self_check_last.log'}
        names = [n for n in names if not extras(n)]
    else:
        with zipfile.ZipFile(root) as z:
            corrupt = z.testzip()
            if corrupt:
                raise AssertionError('Bad ZIP member: '+corrupt)
            zfiles=[i.filename for i in z.infolist() if not i.is_dir()]
            if len(zfiles)!=len(set(zfiles)):
                raise AssertionError('Duplicate ZIP members')
            prefixes={PurePosixPath(n).parts[0] for n in zfiles}
            if len(prefixes)!=1 or any('..' in PurePosixPath(n).parts or n.startswith('/') for n in zfiles):
                raise AssertionError('ZIP paths are unsafe or have multiple roots')
            prefix=next(iter(prefixes))+'/'
            entries = {name[len(prefix):]:z.read(name) for name in zfiles}
        names=sorted(entries)
        def get(name):
            if name not in entries:raise AssertionError('Missing: '+name)
            return entries[name]
    meta=json.loads(get('VERSION.json').decode('utf-8-sig'))
    m=json.loads(get('SOURCE_MANIFEST.json').decode('utf-8-sig'))
    version=meta.get('collector_version')
    if not version or version != m.get('collector_version'):
        raise AssertionError('Version disagreement: '+str(version)+' != '+str(m.get('collector_version')))
    expected_names={i['path'] for i in m['files']}
    actual_names=set(names)-EXCLUDED_FROM_MANIFEST
    if expected_names!=actual_names:
        raise AssertionError('Unexpected/missing files from manifest: '+str(sorted(actual_names-expected_names))+'; '+str(sorted(expected_names-actual_names)))
    for i in m['files']:
        data=get(i['path'])
        if _sha(data)!=i['sha256'] or len(data)!=i['bytes']:
            raise AssertionError('SHA256 or size mismatch: '+i['path'])
    if 'RUN_ME.cmd' not in expected_names or 'INSTALL_AND_RUN.ps1' not in expected_names or 'BUILD_ONCE.ps1' not in expected_names:
        raise AssertionError('Missing one-click launcher/install scripts')
    if f'VERSION = "{version}"' not in get('collector.py').decode('utf8'):
        raise AssertionError('Collector Python version incorrect')
    for ps in ('BUILD_ONCE.ps1','INSTALL_AND_RUN.ps1'):
        txt=get(ps).decode('utf-8-sig')
        if '$Version = "3.20.1"' in txt or '3.20.2' in txt:
            raise AssertionError('Stale installer version: '+ps)
        if 'VERSION.json' not in txt or 'SOURCE_MANIFEST.json' not in txt:
            raise AssertionError('Installer does not validate version/manifest: '+ps)
    sums=get('SHA256SUMS.txt').decode('utf8').splitlines()
    check={}
    for line in sums:
        sha, sep, name = line.partition('  ')
        if not sep or not name or name in check:
            raise AssertionError('Malformed SHA256SUMS line: '+line)
        check[name]=sha
    if set(check)!=set(names)-{'SHA256SUMS.txt'}:
        raise AssertionError('SHA256SUMS entries do not match ZIP files')
    for name,sha in check.items():
        if _sha(get(name))!=sha:
            raise AssertionError('SHA256SUMS mismatch: '+name)
    return {'version':version,'files_checked':len(m['files']),'sha_sums_checked':len(check),'path':str(root)}

if __name__=='__main__':
    try:
        result=verify(sys.argv[1] if len(sys.argv)>1 else Path(__file__).parent)
        print('PASS: '+json.dumps(result,ensure_ascii=False))
    except Exception as e:
        print('FAIL: '+str(e),file=sys.stderr)
        sys.exit(1)
