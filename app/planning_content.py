"""Canonical JSON for frozen inputs, plan versions and road evidence.

Keep this module independent of HTTP and database access. The encoding is part
of the on-disk format and changing it would invalidate historical hashes.
"""
import hashlib
import json


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def content_hash(value) -> str:
    return _digest(encode(value))


def content_fields(value) -> dict[str, str]:
    """Hash the same serialized text inserted into an immutable row."""
    text = encode(value)
    return {'content': text, 'content_hash': _digest(text)}
