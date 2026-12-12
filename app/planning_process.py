"""Only a supervisor lives in ASGI. Each child owns its engine and road clients."""
import logging
import multiprocessing as mp
import os
import threading
import time

from app.database import make_engine, session_factory, start_write
from app.models import PlanningExecution, PlanningJob, now

log = logging.getLogger('suka.planning')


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
    job_id, generation = claim
    with runner.sessions() as db:
        start_write(db, runner.engine)
        state = db.get(PlanningExecution, job_id)
        if state is None or state.generation != generation:
            return
        job = db.get(PlanningJob, job_id)
        if job is None or job.status != 'RUNNING' or not job.lease_until:
            return
        if state.metered_at is not None:
            state.used_seconds += max(0., min(stopped_at, job.lease_until + 1) - state.metered_at)
            state.metered_at = None
        job.lease_until = now() - 1
        db.commit()


def supervise(runner):
    ctx = mp.get_context('spawn')
    while not runner.stop_event.is_set():
        shutdown = ctx.Event()
        reader, writer = ctx.Pipe(duplex=False)
        child = ctx.Process(target=worker, args=(runner.settings, shutdown, writer), name='suka-planning-worker')
        claim = None
        try:
            child.start()
            runner.process = child
            while child.is_alive() and not runner.stop_event.wait(.2):
                while reader.poll():
                    claim = reader.recv()
            if child.is_alive():
                shutdown.set()
            child.join(timeout=5)
            if child.is_alive():
                child.terminate()
                child.join(timeout=2)
            if child.is_alive():
                child.kill()
                child.join()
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
