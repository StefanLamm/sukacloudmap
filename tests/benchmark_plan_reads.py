"""Run explicitly via pytest -s tests/benchmark_plan_reads.py on a checkout with 881be33."""
import importlib.util
import statistics
import subprocess
from time import perf_counter

from sqlalchemy import event

from app import plan_queries
from app.models import PlanningProgress
from app.planning_content import encode
from app.planning_api import group_summaries
from test_demand_groups import create_group
from test_plan_queries import seed_versions
from test_stage4 import DAY, scale_snapshot


def load_reference(tmp_path):
    path = tmp_path / 'reference_queries.py'
    path.write_bytes(subprocess.check_output(['git', 'show', '881be33:app/plan_queries.py']))
    spec = importlib.util.spec_from_file_location('reference_queries', path)
    reference = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reference)
    return reference


def measure(app, query, capture=False):
    statements = []
    with app.state.sessions() as db:
        conn = db.connection()
        if capture:
            def record(conn, cursor, statement, parameters, context, executemany):
                statements.append((statement, parameters))
            event.listen(conn, 'before_cursor_execute', record)
        start = perf_counter()
        response = encode(query(db)).encode()
        elapsed = (perf_counter() - start) * 1000
        if not capture:
            return elapsed
        event.remove(conn, 'before_cursor_execute', record)
        # Re-execute the captured SELECTs outside the timed section. Count UTF-8
        # text values, omitting binary protocol overhead and SQL NULLs.
        payload = sum(len(str(v).encode()) for sql, params in statements
                      for row in conn.exec_driver_sql(sql, params) for v in row if v is not None)
        return len(statements), payload, len(response)


def test_reads(client, app, tmp_path):
    reference = load_reference(tmp_path)
    app.state.planning_runner.close()
    snap = scale_snapshot(client, app)
    seed_versions(app, snap['id'], 20)
    for n in range(20):
        create_group(client, f'读取组{n}')
    with app.state.sessions() as db:
        db.add(PlanningProgress(job_id='job-00', payload=encode({'_progress': {'stage':'SAVING'}})))
        db.commit()
    for name, old, new in (
        ('groups', lambda db:{'items':group_summaries(db, DAY)}, lambda db:{'items':group_summaries(db, DAY)}),
        ('versions', lambda db:reference.version_page(db, DAY, None, 0, 20),
                     lambda db:plan_queries.version_page(db, DAY, None, 0, 20)),
        ('jobs', lambda db:reference.recent_jobs(db, DAY), lambda db:plan_queries.recent_jobs(db, DAY)),
        ('poll', lambda db:reference.job_detail(db, 'job-00'),
                 lambda db:plan_queries.progress_page(db, 'job-00', 1)),
    ):
        for label, query in [('baseline',old),('candidate',new)]:
            stats = measure(app, query, capture=True)
            times = sorted(measure(app, query) for _ in range(20))
            print(name, label, *stats, round(statistics.median(times),3), round(times[18],3))
