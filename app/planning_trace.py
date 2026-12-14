"""Private test-only evidence. Never used as search input or publication authority."""
from contextlib import contextmanager
import gzip
import json
import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time

from sqlalchemy.engine import make_url

from app.planning_content import content_hash

log = logging.getLogger(__name__)


class JobTrace:
    """Encode routes by ordinal in sorted snapshot IDs. No raw IDs, geometry or addresses."""
    limit = 32 * 1024 * 1024

    def __init__(self, file, body):
        self.file = file
        self.size = 0
        self.truncated = False
        field = 'store_id' if 'stores' in body else 'id'
        self.tasks = {key: i for i, key in enumerate(sorted(t[field] for t in body['tasks']))}
        self.cars = {key: i for i, key in enumerate(sorted(v['id'] for v in body['vehicles']))}
        self.previous = set()
        self.write('snapshot', schema=1, input_hash=content_hash(body))

    def write(self, event, **fields):
        raw = (json.dumps(dict(event=event, **fields), separators=(',', ':')) + '\n').encode()
        if self.size + len(raw) > self.limit and event not in ('final', 'end'):
            self.truncated = True
            return
        self.file.write(raw)
        self.size += len(raw)

    def encode(self, key):
        vehicle, tasks = key
        return [self.cars[vehicle], *[self.tasks[t] for t in tasks]]

    def batch(self, keys, stage, rejected=()):
        if self.truncated:
            return
        retained = set(keys)
        self.write('pool', stage=stage,
                   admitted=[self.encode(k) for k in keys if k not in self.previous],
                   evicted=[self.encode(k) for k in sorted(self.previous - retained)],
                   filtered=[self.encode(k) for k in rejected])
        self.previous = retained

    def finish(self, road, selected, stages, control):
        # Save the final binding first. Summary receipts are for offline metric
        # analysis only and cannot replace per-segment proof.
        self.write('final', road_provider=getattr(road, 'provider', 'AMAP'), fee_hash=content_hash(selected['total_fee']),
                   routes=[self.encode((r['vehicle_id'], r['task_ids'])) for r in selected['routes']],
                   stages=[[s['stage'], s.get('elapsed_seconds'), s.get('compute_seconds')] for s in stages])
        metrics = getattr(road, 'iter_batch_metrics', None)
        count = 0
        if metrics:
            for row in metrics(control):
                if self.truncated:
                    break
                self.write('direction', **{k: row[k] for k in
                           ('provider_key', 'meters', 'seconds', 'received_at', 'evidence_hash')})
                count += 1
        self.write('end', directions=count, truncated=self.truncated)


@contextmanager
def job_trace(settings, job_id, generation, body, road):
    """Best effort. Separate attempts, private atomic publication, lazy expiry."""
    days = getattr(settings, 'planning_trace_days', 0)
    if not days or settings.environment != 'test':
        yield
        return
    tmp = output = None
    previous = getattr(road, 'job_trace', None)
    try:
        url = make_url(settings.database_url.get_secret_value())
        if url.get_backend_name() != 'sqlite' or not url.database or not Path(url.database).is_absolute():
            raise ValueError('No isolated local database path')
        directory = Path(url.database).parent / 'planning-traces'
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink() or directory.stat().st_mode & 0o077:
            raise ValueError('Non-private trace directory')
        for old in directory.glob('attempt-*.jsonl.gz*'):
            if old.is_file() and not old.is_symlink() and old.stat().st_mtime < time.time() - 86400 * days:
                old.unlink(missing_ok=True)
        name = 'attempt-' + content_hash([str(job_id), generation])
        tmp = NamedTemporaryFile(dir=directory, prefix=name+'.jsonl.gz.', suffix='.tmp', delete=False)
        output = gzip.GzipFile(filename='', mode='wb', fileobj=tmp, compresslevel=1)
        trace = JobTrace(output, body)
        road.job_trace = trace
    except Exception as error:
        log.warning('planning_trace_disabled type=%s', type(error).__name__)
        if output:
            output.close()
        if tmp:
            tmp.close()
            Path(tmp.name).unlink(missing_ok=True)
        yield
        return
    try:
        yield
    finally:
        road.job_trace = previous
        try:
            with tmp:
                output.close()
            os.replace(tmp.name, directory / (name + '.jsonl.gz'))
        except OSError:
            log.warning('planning_trace_save_failed')
