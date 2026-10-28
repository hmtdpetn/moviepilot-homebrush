"""Offline tests and allowlisted source package; never collect runtime directories."""
from datetime import datetime, timezone
from hashlib import sha256
import ast
import importlib.metadata
import json
from pathlib import Path
import re
import sys
import unittest
import zipfile

ROOT=Path(__file__).resolve().parents[1]


def source_files():
    paths=[ROOT/name for name in ('.gitignore','.gitattributes','README.md','CHANGELOG.md',
        'LICENSE','NOTICE-Vertex-MIT.txt','package.v3.json','defaults.disabled.json','requirements-dev.txt',
        'tools/validate.py','upstream/README.md','upstream/hddolby.py','upstream/mp-http.py',
        'upstream/qbittorrentapi-torrents.py','upstream/LICENSE-qbittorrent-api.txt')]
    paths+=sorted((ROOT/'plugins.v3/homebrush').glob('*.py'))
    paths+=sorted((ROOT/'tests').glob('test_*.py'))
    paths+=sorted((ROOT/'tests/fixtures').glob('*.json'))
    assert all(path.is_file() and not path.is_symlink() for path in paths)
    return paths


def audit(paths):
    patterns={
        'github-token':rb'\b(?:gh[pousr]_[A-Za-z0-9_]{25,}|github_pat_[A-Za-z0-9_]{30,})\b',
        'private-key':rb'-----BEGIN (?:OPENSSH|RSA|EC|DSA)? ?PRIVATE KEY-----',
        'credential-url':rb'(?i)(?:rsskey|passkey|authkey|downhash|api_key|apikey)=[A-Za-z0-9_+%/.-]{16,}',
        'cookie-value':rb'(?i)(?:c_secure_pass|c_secure_uid|cf_clearance)\s*[=:]\s*[A-Za-z0-9_.%/-]{8,}',
        'literal-secret':rb'(?i)(?:password|cookie|token)\s*[:=]\s*["\'][A-Za-z0-9_.%/+=-]{20,}["\']',
        'local-identity-path':rb'(?i)(?:[A-Z]:[\\/](?:Users|[^\r\n]{0,20}\xe5\xb7\xa5\xe4\xbd\x9c)|/volume[1-9]/|192\.168\.1\.7\b)',
    }
    for path in paths:
        name=path.relative_to(ROOT).as_posix()
        assert not {'private','.git','node_modules','appdata','key'} & set(path.relative_to(ROOT).parts)
        body=path.read_bytes()
        for label,pattern in patterns.items():
            if re.search(pattern,body):
                raise RuntimeError('Possible private data in '+name+' ('+label+'); value not printed')
    defaults=json.loads((ROOT/'defaults.disabled.json').read_text('utf-8'))
    assert defaults['enabled'] is False and defaults['downloader']==''
    assert all(defaults[key+'_enabled'] is False and defaults[key+'_site_id']==0
               for key in ('hdsky','hhclub','hdhome','audiences','hddolby'))


if __name__=='__main__':
    paths=source_files();audit(paths)
    for path in paths:
        if path.suffix=='.py':ast.parse(path.read_text('utf-8'),filename=path.name)
    sys.dont_write_bytecode=True
    sys.path.insert(0,str(ROOT/'tests'))
    suite=unittest.defaultTestLoader.discover(str(ROOT/'tests'),pattern='test_*.py')
    result=unittest.TextTestRunner(verbosity=1).run(suite)
    if not result.wasSuccessful() or result.testsRun<112 or result.skipped:
        raise SystemExit(1)
    version=json.loads((ROOT/'package.v3.json').read_text('utf-8'))['HomeBrush']['version']
    report=dict(version=version,recorded_utc=datetime.now(timezone.utc).isoformat(),
        tests_run=result.testsRun,failures=0,errors=0,skipped=0,
        dependencies={name:importlib.metadata.version(name) for name in ('lxml','requests','urllib3')},
        real_network_connections=0,real_PT_requests=0,real_qB_mutations=0,
        validation_scope='Offline unit/contract tests with no-socket fixtures and mocked qB/HTTP',
        limitations=['No real-account end-to-end test in this report','No complete frontend DOM verification'],
        runtime_data_or_credentials_included=False)
    (ROOT/'validation.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n','utf-8')
    manifest=dict(version=version,files=[dict(path=path.relative_to(ROOT).as_posix(),bytes=path.stat().st_size,
        sha256=sha256(path.read_bytes()).hexdigest()) for path in sorted(paths)])
    (ROOT/'source-manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n','utf-8')
    dist=ROOT/'dist';dist.mkdir(exist_ok=True)
    package=dist/('homebrush-v'+version+'.zip')
    selected=sorted((ROOT/'plugins.v3/homebrush').glob('*.py'))
    selected+=[ROOT/name for name in ('package.v3.json','defaults.disabled.json','README.md','CHANGELOG.md',
                                    'LICENSE','NOTICE-Vertex-MIT.txt','validation.json','source-manifest.json')]
    with zipfile.ZipFile(package,'w',zipfile.ZIP_DEFLATED) as archive:
        for path in selected:archive.write(path,path.relative_to(ROOT).as_posix())
    print(json.dumps({'version':version,'tests_passed':result.testsRun,'source_files':len(paths),
        'runtime_data_included':False,'package':package.relative_to(ROOT).as_posix(),
        'package_sha256':sha256(package.read_bytes()).hexdigest()},ensure_ascii=False))
