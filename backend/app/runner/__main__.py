"""Pull work from the PDF Accessibility Worker and run it: ``python -m app.runner``.

The runner makes only outbound calls. It needs RUNNER_WORKER_URL (the
Worker's runner API, reached through Doorway) and RUNNER_TOKEN; Docling,
OCR, and validation use the shared pipeline settings.
"""

import asyncio
import faulthandler
import logging
import os
import signal
import socket
import sys
import time
from collections.abc import Callable
from enum import Enum
from pathlib import Path

import httpx

from app.config import get_settings
from app.runner.client import Task, WorkerClient
from app.runner.state import cleanup_abandoned_attempts
from app.runner.tasks import run_task
from app.services.file_storage import ensure_dirs
from app.services.thread_work import ThreadsOverran

logger = logging.getLogger("app.runner")
IDLE_BACKOFF_SECONDS = 30.0
WATCH_SECONDS = 30.0
# Consecutive 401/403 answers to a claim before the runner exits. A revoked or
# wrong RUNNER_TOKEN never heals by retrying, so it should restart loudly.
AUTH_REFUSAL_LIMIT = 3


class RunnerHealth:
    """Whether the Worker still answers this runner.

    Docker's restart policy ignores an unhealthy container, so a runner that
    can't reach the Worker would stay down unnoticed. After ``give_up_after``
    seconds without an answer, through claims or a task's lease renewals, the
    runner stops with an error and Docker restarts it.
    """

    def __init__(
        self,
        client,
        *,
        started: float,
        give_up_after: float,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.client = client
        self.started = started
        self.give_up_after = give_up_after
        self.clock = clock
        self.failure: str | None = None

    def gave_up(self) -> bool:
        last = self.client.last_contact
        return self.clock() - (self.started if last is None else last) >= self.give_up_after


class RunnerMode(Enum):
    ACCEPTING = "accepting"
    STOPPING = "stopping"
    STOPPED = "stopped"


class RunnerControl:
    def __init__(self):
        self.mode = RunnerMode.ACCEPTING
        self.stopping = asyncio.Event()

    def transition(self, target: RunnerMode) -> None:
        allowed = {
            RunnerMode.ACCEPTING: {RunnerMode.STOPPING},
            RunnerMode.STOPPING: {RunnerMode.STOPPED},
            RunnerMode.STOPPED: set(),
        }
        if target not in allowed[self.mode]:
            raise ValueError(f"Illegal claim-loop transition: {self.mode.value} -> {target.value}")
        self.mode = target
        if target is RunnerMode.STOPPING:
            self.stopping.set()

    def stop(self) -> None:
        if self.mode is RunnerMode.ACCEPTING:
            self.transition(RunnerMode.STOPPING)


async def acquire_slot(slots: asyncio.Semaphore, stopping: asyncio.Event) -> bool:
    acquire = asyncio.create_task(slots.acquire())
    stop = asyncio.create_task(stopping.wait())
    try:
        await asyncio.wait({acquire, stop}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        acquire.cancel()
        stop.cancel()
        await asyncio.gather(acquire, stop, return_exceptions=True)
    acquired = not acquire.cancelled() and acquire.exception() is None
    if acquired and stopping.is_set():
        slots.release()
    return acquired and not stopping.is_set()


async def main() -> None:
    settings = get_settings()
    if not settings.runner_worker_url.strip() or not settings.runner_token.strip():
        raise SystemExit("RUNNER_WORKER_URL and RUNNER_TOKEN are required")
    ensure_dirs()
    cleanup_abandoned_attempts(settings)
    runner_id = settings.runner_id.strip() or socket.gethostname()
    client = WorkerClient(settings.runner_worker_url, settings.runner_token)
    slots = asyncio.Semaphore(max(1, settings.runner_slots))
    running = {}
    control = RunnerControl()
    stopping = control.stopping
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, control.stop)

    logger.info("Runner %s taking work from %s", runner_id, client.base_url)
    alive = Path(settings.runner_alive_file) if settings.runner_alive_file.strip() else None
    client.alive_file = alive
    if alive is not None:
        alive.unlink(missing_ok=True)
    health = RunnerHealth(
        client, started=time.monotonic(), give_up_after=settings.runner_contact_timeout_seconds
    )
    watchdog = asyncio.create_task(_watch_contact(control, health))
    awake = asyncio.create_task(_end_if_frozen(health.give_up_after))
    refusals = 0
    try:
        while not stopping.is_set():
            if not await acquire_slot(slots, stopping):
                break
            try:
                task = await client.claim(runner_id)
                if alive is not None:
                    alive.touch()
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                slots.release()
                status = (
                    exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                )
                refusals = refusals + 1 if status in {401, 403} else 0
                if refusals >= AUTH_REFUSAL_LIMIT:
                    health.failure = (
                        f"the Worker refused RUNNER_TOKEN {refusals} times in a row (HTTP {status})"
                    )
                    break
                logger.warning("Claim failed (%s); waiting", exc)
                await _sleep_unless(stopping, IDLE_BACKOFF_SECONDS)
                continue
            refusals = 0
            if stopping.is_set():
                if task is not None:
                    await client.release(task)
                slots.release()
                break
            if task is None:
                slots.release()
                await _sleep_unless(stopping, settings.runner_poll_seconds)
                continue
            logger.info(
                "Took %s task for job %s (attempt %s)", task.kind, task.job_id, task.attempt
            )
            job = asyncio.create_task(run_task(client, task, settings))
            running[job] = task
            job.add_done_callback(lambda done: running.pop(done, None))
            job.add_done_callback(lambda _done: slots.release())
            job.add_done_callback(
                lambda done, job_id=task.job_id: _task_ended(done, job_id, control, health)
            )
    finally:
        control.stop()
        watchdog.cancel()
        await asyncio.gather(watchdog, return_exceptions=True)
        await _drain(client, running, settings.runner_drain_seconds)
        await client.close()
        awake.cancel()
        await asyncio.gather(awake, return_exceptions=True)
        control.transition(RunnerMode.STOPPED)
    if health.failure is not None:
        logger.error("Runner stopping: %s", health.failure)
        raise SystemExit(f"Runner stopped: {health.failure}")


def _task_ended(
    done: asyncio.Task, job_id: str, control: RunnerControl, health: RunnerHealth
) -> None:
    if done.cancelled():
        return
    error = done.exception()
    if isinstance(error, ThreadsOverran):
        # Python can't stop a thread: only a new process frees its slot.
        health.failure = f"job {job_id} left work running that can't be stopped ({error})"
        control.stop()
    elif error is not None:
        logger.error("Task for job %s ended with an error", job_id, exc_info=error)


async def _watch_contact(control: RunnerControl, health: RunnerHealth) -> None:
    """Stop the runner, with an error, once the Worker has been silent too long."""
    while not control.stopping.is_set():
        if health.gave_up():
            health.failure = f"no answer from the Worker for {health.give_up_after:.0f} seconds"
            control.stop()
            return
        await _watch_pause(control.stopping)


async def _end_if_frozen(seconds: float) -> None:
    """End the process if none of its Python code runs for this long.

    One call that never returns, such as a regular expression that backtracks
    without end, can hold Python's global lock. Then no other Python code runs,
    ``_watch_contact`` and signal handlers included. faulthandler's timer runs
    outside Python: unless it is set again in time, it prints where every thread
    was and exits with an error, and Docker restarts the runner.
    """
    try:
        while True:
            faulthandler.dump_traceback_later(seconds, exit=True)
            await asyncio.sleep(min(WATCH_SECONDS, seconds / 2))
    finally:
        faulthandler.cancel_dump_traceback_later()


async def _watch_pause(stopping: asyncio.Event) -> None:
    try:
        await asyncio.wait_for(stopping.wait(), timeout=WATCH_SECONDS)
    except TimeoutError:
        pass


async def _drain(client: WorkerClient, running: dict, grace_seconds: float) -> None:
    """Let running tasks finish for a while, then hand the rest back to the Worker.

    A released task is queued again without spending one of its attempts.
    """
    if running:
        logger.info("Waiting up to %.0f s for %d task(s) to finish", grace_seconds, len(running))
        await asyncio.wait(set(running), timeout=grace_seconds)
    unfinished: dict[asyncio.Task, Task] = {
        job: task for job, task in running.items() if not job.done()
    }
    for job in unfinished:
        job.cancel()
    # Release before joining: a cancelled task may be waiting on a thread.
    await asyncio.gather(
        *unfinished, *(client.release(task) for task in unfinished.values()), return_exceptions=True
    )


async def _sleep_unless(stopping: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stopping.wait(), timeout=seconds)
    except TimeoutError:
        pass


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    code = 0
    try:
        asyncio.run(main())
    except SystemExit as exit_:
        if isinstance(exit_.code, str):
            print(exit_.code, file=sys.stderr)
        code = exit_.code if isinstance(exit_.code, int) else 1
    # Exit without waiting for worker threads: a thread that won't stop would
    # otherwise hold the interpreter's shutdown, and the restart, forever.
    logging.shutdown()
    sys.stderr.flush()
    os._exit(code)
