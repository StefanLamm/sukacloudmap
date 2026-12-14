"""Only brand-new test copies drop the source's encrypted map profiles."""
from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3

import pytest

from app.map_profiles import key_path
from conftest import login
from scripts.backup_sqlite import backup
from scripts.disposable_database import disposable_copy
from scripts.serve_delivery_qa import backup_readonly, cancel_copied_queues, protected_table_hashes
from test_prepare_test_runtime import module


def configuration(path):
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        return db.execute('SELECT * FROM map_profiles').fetchall(), db.execute('SELECT username FROM accounts').fetchall()


def test_new_copies_drop_map_profiles_while_source_and_real_backup_preserve_them(client, app, tmp_path):
    login(client)
    result = client.post('/api/maps/profiles', json={
        'expected_revision': 0, 'name': '源服务', 'provider': 'AMAP',
        'web_key': 'TEST_PRIVATE_WEB', 'apply': True,
    })
    assert result.status_code == 201
    source = Path(app.state.engine.url.database)
    key = key_path(app.state.settings)
    before = configuration(source)
    original_key = key.read_bytes()
    assert before[0] and before[1] and 'TEST_PRIVATE_WEB' not in str(before[0])
    target = tmp_path / 'test-copy.db'
    module().clone_test_database(source, target)
    qa = tmp_path / 'qa.db'
    backup_readonly(source, qa)
    cancel_copied_queues(qa)
    assert protected_table_hashes(qa) == protected_table_hashes(source)
    private = tmp_path / 'private.db'
    report = disposable_copy(source, private)
    assert report['sha256'] == hashlib.sha256(private.read_bytes()).hexdigest()
    for path in (target, qa, private):
        assert configuration(path) == ([], before[1])
        assert not Path(str(path) + '.map-key').exists()
        assert '源服务'.encode() not in path.read_bytes()
    destination = tmp_path / 'real-backup.db'
    backup(source, destination)
    assert configuration(destination) == before
    with pytest.raises(RuntimeError, match='拒绝覆盖'):
        module().clone_test_database(source, destination)
    with pytest.raises(ValueError, match='已存在'):
        disposable_copy(source, destination)
    assert configuration(source) == configuration(destination) == before
    assert original_key == key.read_bytes()
