"""Exercise external data routing using only throwaway local directories."""
import importlib.util
import json
from pathlib import Path
import shutil

import pytest

from scripts.runtime_isolation import qa_runtime_records, runtime_roots, runtime_workspace, service_root


@pytest.fixture
def split(tmp_path):
    checkout = (tmp_path / 'output/test').resolve()
    storage = checkout.parents[1] / '数据库'
    (checkout / 'data').mkdir(parents=True)
    (checkout / 'data/runtime-isolation.json').write_text(
        json.dumps({'runtime_workspace': '../../数据库'}))
    roots = {}
    for name in ('stable', 'test'):
        root = storage / 'data/runtimes' / name
        (root / 'data').mkdir(parents=True)
        roots[name + '_root'] = str(root)
    (storage / 'data/runtime-isolation.json').write_text(json.dumps(roots))
    return checkout, storage


def test_service_manager_uses_external_records_and_runtime_executables(split):
    checkout, storage = split
    manager = checkout / 'scripts/manage-services.py'
    manager.parent.mkdir()
    shutil.copyfile(Path(__file__).parents[1] / 'scripts/manage-services.py', manager)
    spec = importlib.util.spec_from_file_location('external_manager', manager)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.FOLDER == storage / 'data/managed-services'
    assert runtime_roots(checkout) == runtime_roots(storage)
    assert qa_runtime_records(checkout) == {}
    for service, folder in [('main', 'stable'), ('test', 'test'), ('test-external', 'test')]:
        expected = storage / 'data/runtimes' / folder
        assert service_root(checkout, service) == expected
        _, command, cwd = module.service_spec(service)
        assert cwd == expected and any(str(expected) in part for part in command)


def test_checkout_cleanup_does_not_remove_external_databases(split):
    checkout, storage = split
    database = service_root(checkout, 'test') / 'data/application.db'
    database.write_bytes(b'test fixture')
    shutil.rmtree(checkout)
    assert database.read_bytes() == b'test fixture'
    assert runtime_roots(storage)['test_root'] == database.parents[1]
    with pytest.raises(RuntimeError, match='未回退'):
        runtime_roots(checkout)


@pytest.mark.parametrize('case', ['missing', 'bad_path', 'alias', 'invalid', 'other_tree'])
def test_external_registry_cannot_redirect_or_silently_fall_back(split, case):
    checkout, storage = split
    registry = storage / 'data/runtime-isolation.json'
    if case == 'missing':
        registry.unlink()
    elif case == 'bad_path':
        (checkout / 'data/runtime-isolation.json').write_text(
            json.dumps({'runtime_workspace': '/tmp'}))
    elif case == 'alias':
        real = storage.rename(storage.with_name('untrusted'))
        storage.symlink_to(real, target_is_directory=True)
    elif case == 'invalid':
        registry.write_text('not json')
    else:
        outside = checkout / 'data/runtimes/bad'
        outside.mkdir(parents=True)
        registry.write_text(json.dumps({'stable_root': str(outside)}))
    with pytest.raises(RuntimeError, match='未回退'):
        service_root(checkout, 'main')


def test_regular_checkout_and_private_snapshot_keep_local_layout(tmp_path):
    root = (tmp_path / 'output/test').resolve()
    root.mkdir(parents=True)
    assert runtime_workspace(root) == root
    assert runtime_roots(root) is None
    snapshot = root / 'data/runtimes/test'
    assert runtime_workspace(snapshot) == snapshot


@pytest.mark.parametrize('case', ['old', 'both_missing', 'linked', 'dangling'])
def test_conflicting_or_missing_registries_do_not_reactivate_checkout(split, case):
    checkout, storage = split
    marker = checkout / 'data/runtime-isolation.json'
    registry = storage / 'data/runtime-isolation.json'
    if case == 'old':
        old = checkout / 'data/runtimes/stable'
        old.mkdir(parents=True)
        marker.write_text(json.dumps({'stable_root': str(old)}))
    elif case == 'both_missing':
        marker.unlink()
        registry.unlink()
    elif case == 'linked':
        marker.with_suffix('.copy').hardlink_to(marker)
    else:
        registry.unlink()
        registry.symlink_to(storage / 'missing')
    with pytest.raises(RuntimeError, match='未回退'):
        service_root(checkout, 'main')
