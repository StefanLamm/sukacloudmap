"""The committed installer must fail before opening the destination or copying settings."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from scripts.runtime_preflight import SEAL, frontend_manifest, migration_head, verify_project
from test_prepare_test_runtime import module, workspace


def source(root):
    files = {
        'app/main.py': 'APP = True',
        'migrations/versions/first.py': 'revision = "first"\ndown_revision = None',
        'migrations/versions/second.py': 'revision: str = "second"\ndown_revision = "first"',
        'pyproject.toml': '[project]\nversion = "1.2.3"\ndependencies = ["fastapi>=0.1,<1"]',
        'requirements.lock': 'fastapi==0.2',
        'frontend/package.json': '{"version":"1.2.3","dependencies":{"react":"^19.0.0"}}',
        'frontend/pnpm-lock.yaml': """lockfileVersion: '9.0'
importers:
  .:
    dependencies:
      react:
        specifier: ^19.0.0
        version: 19.0.1
packages:
  react@19.0.1:
""",
        'frontend/index.html': 'index',
        'frontend/tsconfig.json': '{}',
        'frontend/vite.config.ts': 'export default {}',
        'frontend/src/main.tsx': '<span>V1.2.3</span>',
        'frontend/public/logo.svg': '<svg/>',
        'frontend/dist/index.html': '<script src="/assets/index.js"></script>',
        'frontend/dist/assets/index.js': 'const version="V1.2.3";',
    }
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(text)
    (root / 'frontend/dist' / SEAL).write_text(json.dumps(frontend_manifest(root)))
    return [name for name in files if not name.startswith('frontend/dist/')]


@pytest.mark.parametrize('name,text,reason', [
    ('migrations/versions/second 2.py', 'revision="second"\ndown_revision="first"', '重复迁移'),
    ('migrations/versions/fork.py', 'revision="fork"\ndown_revision="first"', '单一 head'),
    ('migrations/versions/second.py', 'revision="second"\ndown_revision="lost"', '前序版本'),
    ('requirements.lock', 'fastapi==1.0', 'Python 依赖锁'),
    ('frontend/pnpm-lock.yaml', 'empty', '前端依赖锁'),
    ('frontend/src/main.tsx', '<span>V0.1.0</span>', '版本不一致'),
    ('frontend/dist/assets/index.js', 'corrupted', '清单不一致'),
    ('frontend/src/late.ts', 'dirty after build', '清单不一致'),
    ('frontend/dist/index.html', '<script src="/assets/absent.js"></script>', '引用资源'),
])
def test_faults_block_install_before_target_access(tmp_path, monkeypatch, name, text, reason):
    helper = module()
    check_output = subprocess.check_output
    root, _, target, _ = workspace(tmp_path, monkeypatch, helper)
    monkeypatch.setattr(helper.subprocess, 'check_output', check_output)
    files = source(root)
    (root / name).write_text(text)
    if name not in files and 'dist/' not in name:
        files.append(name)
    for args in (['init', '-b', 'test'], ['add', *files],
                 ['-c', 'user.email=test@example.com', '-c', 'user.name=Test', 'commit', '-m', 'fixture']):
        check_output(['git', *args], cwd=root)
    monkeypatch.setattr(helper, '_install', lambda *_: pytest.fail('entered install'))
    with pytest.raises(RuntimeError, match=reason):
        helper.prepare(committed_only=True)
    assert not target.exists()


def test_untouched_untracked_app_and_migration_files_never_enter_staging(tmp_path, monkeypatch):
    helper = module()
    check_output = subprocess.check_output
    root, _, target, _ = workspace(tmp_path, monkeypatch, helper)
    monkeypatch.setattr(helper.subprocess, 'check_output', check_output)
    files = source(root)
    for args in (['init', '-b', 'test'], ['add', *files],
                 ['-c', 'user.email=test@example.com', '-c', 'user.name=Test', 'commit', '-m', 'fixture']):
        check_output(['git', *args], cwd=root)
    (root / 'app/main 2.py').write_text('untracked')
    (root / 'migrations/versions/second 2.py').write_text('revision="second"\ndown_revision="first"')
    helper.prepare(committed_only=True)
    assert not (target / 'app/main 2.py').exists()
    assert not (target / 'migrations/versions/second 2.py').exists()
    manifest = json.loads((target / 'source-manifest.json').read_bytes())
    assert manifest['preflight']['migration_head'] == 'second'
    assert manifest['preflight']['version'] == '1.2.3'
    assert verify_project(target) == manifest['preflight']
    (target / 'migrations/versions/second 2.py').write_text('untracked')
    monkeypatch.setattr(helper, 'write_test_config', lambda *_: pytest.fail('touched runtime'))
    with pytest.raises(RuntimeError, match='残留文件'):
        helper.prepare(committed_only=True)


def test_no_execution_of_migrations_and_cycle_rejected(tmp_path):
    (tmp_path / 'a.py').write_text('revision="a"\ndown_revision=None\nraise AssertionError()')
    assert migration_head(tmp_path) == 'a'
    (tmp_path / 'b.py').write_text('revision="b"\ndown_revision="b"')
    with pytest.raises(RuntimeError, match='循环'):
        migration_head(tmp_path)


def test_seal_from_an_archive_needs_no_git_or_third_party_python(tmp_path):
    source(tmp_path)
    script = tmp_path / 'scripts/runtime_preflight.py'
    script.parent.mkdir()
    script.write_bytes((Path(__file__).resolve().parents[1] / 'scripts/runtime_preflight.py').read_bytes())
    subprocess.run([sys.executable, '-IS', str(script), '--seal-frontend'], cwd=tmp_path, check=True)
    assert verify_project(tmp_path)['version'] == '1.2.3'
