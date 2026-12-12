"""Only a supervisor lives in ASGI. Each child owns its engine and road clients."""
import logging
import multiprocessing as mp
import os
import signal
import threading
import time

from sqlalchemy import select

from app.database import make_engine, session_factory, start_write
from app.models import PlanningExecution, PlanningJob, now

log = logging.getLogger('suka.planning')
CANCEL_GRACE_SECONDS = 5.
STOP_GRACE_SECONDS = 2.


def worker(settings, shutdown, claims):
    from app.plan_service import PlanningRunner
    engine = make_engine(settings)
    runner = PlanningRunner(engine, session_factory(engine), settings)
    runner.stop_event = shutdown
    runner.claim_reporter = claims.send
    parent = mp.parent_process()

    def watch_parent():
        while not shutdown.wait(1):
            if parent is not None and not parent.is_alive():
                # Do not turn web crashes into business cancellations.
                os._exit(1)

    threading.Thread(target=watch_parent, daemon=True).start()
    try:
        runner.loop()
    finally:
        engine.dispose()


def release_joined_child(runner, claim, stopped_at):
    """The supervisor observed process exit. No need to spend a full lease waiting."""
    if claim is None:
        return
    job_id, generation = claim[:2]
    with runner.sessions() as db:
        start_write(db, runner.engine)
        state = db.get(PlanningExecution, job_id)
        if state is None or state.generation != generation:
            return
        job = db.get(PlanningJob, job_id)
        if job is None or job.status != 'RUNNING' or not job.lease_until:
            return
        if state.metered_at is not None:
            delta = max(0., min(stopped_at, job.lease_until + 1) - state.metered_at)
            state.used_seconds = min(state.compute_seconds, state.used_seconds + delta)
            state.metered_at = None
        job.lease_until = now() - 1
        if job.cancel_requested:
            job.status, job.finished_at = 'CANCELLED', now()
            job.error_code, job.error_message = 'CANCELLED', '任务已取消，未保存新方案。'
        elif stopped_at >= state.deadline:
            job.status, job.finished_at = 'FAILED', now()
            job.error_code, job.error_message = 'WALL_BUDGET', '总等待截止，未保存新方案。'
        db.commit()


def _isolated_worker(target, settings, shutdown, claims):
    # Spawned CPU children inherit this dedicated group, never the web group.
    if hasattr(os, 'setsid'):
        os.setsid()
    target(settings, shutdown, claims)


def _watch(runner, claim, cancel_since):
    """Read only ownership metadata. An unresponsive DB cannot renew a deadline."""
    job_id, generation, deadline = claim
    if deadline is not None and time.time() >= deadline:
        return True, cancel_since
    try:
        with runner.sessions() as db:
            row = db.execute(select(PlanningJob.status, PlanningJob.cancel_requested,
                                    PlanningJob.lease_until, PlanningExecution.generation)
                             .outerjoin(PlanningExecution, PlanningExecution.job_id == PlanningJob.id)
                             .where(PlanningJob.id == job_id)).one_or_none()
    except Exception as exc:
        log.warning('planning_watch_error exception_type=%s', type(exc).__name__)
        return False, cancel_since
    if row is None or (row.generation or 0) != generation:
        return True, None
    if row.status != 'RUNNING':
        return False, None
    if (row.lease_until or 0) < now():
        return True, None
    if not row.cancel_requested:
        return False, None
    instant = time.monotonic()
    since = instant if cancel_since is None else cancel_since
    return instant - since >= CANCEL_GRACE_SECONDS, since


def _stop_and_join(child, shutdown):
    if child.is_alive():
        shutdown.set()
        child.join(timeout=STOP_GRACE_SECONDS)
    if child.is_alive():
        child.terminate()
        child.join(timeout=1)
    if child.is_alive():
        child.kill()
    child.join()
    # A hung solver may not observe its parent's death. Only the private
    # session started in _isolated_worker can have this process group ID.
    if hasattr(os, 'killpg') and hasattr(os, 'setsid'):
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def supervise(runner):
    ctx = mp.get_context('spawn')
    while not runner.stop_event.is_set():
        shutdown = ctx.Event()
        reader, writer = ctx.Pipe(duplex=False)
        child = ctx.Process(target=_isolated_worker, args=(worker, runner.settings, shutdown, writer),
                            name='suka-planning-worker')
        claim = cancel_since = None
        try:
            child.start()
            runner.process = child
            try:
                while child.is_alive() and not runner.stop_event.wait(.25):
                    while reader.poll():
                        claim, cancel_since = reader.recv(), None
                    if claim:
                        stop, cancel_since = _watch(runner, claim, cancel_since)
                        if stop:
                            break
            finally:
                _stop_and_join(child, shutdown)
            stopped_at = time.time()
            while reader.poll():
                claim = reader.recv()
            release_joined_child(runner, claim, stopped_at)
            if not runner.stop_event.is_set():
                log.warning('planning_worker_exited status=%s', child.exitcode)
        except Exception as exc:
            log.error('planning_process_error exception_type=%s', type(exc).__name__)
        finally:
            reader.close()
            writer.close()
            runner.process = None
        runner.stop_event.wait(1)
