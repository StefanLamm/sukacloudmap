"""Byte compatibility with persisted pre-upgrade evidence, including non-ASCII text."""
from pathlib import Path
import subprocess
import sys

import pytest

from app import planning_content, planning_inputs


def test_single_encoding_preserves_frozen_bytes_and_digest(monkeypatch):
    value = {'甲': {'路': 'π', '额': '1.20'}, 'v': [1, True, None]}
    canonical = '{"v":[1,true,null],"甲":{"路":"π","额":"1.20"}}'
    digest = '3f4b96b02dafd6e8b5ea98769d72794f81235a59336fb3d9d2cd5c0937ff7ac4'
    original = planning_content.encode
    calls = []

    def observed(body):
        calls.append(body)
        return original(body)

    monkeypatch.setattr(planning_content, 'encode', observed)
    assert planning_content.content_fields(value) == {'content': canonical, 'content_hash': digest}
    assert calls == [value]
    assert planning_inputs.encode(value) == canonical and planning_inputs.content_hash(value) == digest
    with pytest.raises(ValueError):
        planning_content.content_fields({'cost': float('nan')})


def test_pricing_and_bounds_import_without_api_or_database():
    # A fresh interpreter prevents application fixtures from masking new dependencies.
    check = """import sys
from app import routing_engine, route_lower_bound
unexpected = {'app.planning_inputs', 'app.models', 'fastapi', 'sqlalchemy'}.intersection(sys.modules)
assert not unexpected, unexpected
"""
    subprocess.run([sys.executable, '-S', '-c', check], cwd=Path(__file__).resolve().parents[1],
                   check=True, timeout=15)
