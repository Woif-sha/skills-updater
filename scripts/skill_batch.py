"""Share exact remote observations and archives within a bounded Skill batch."""

from __future__ import annotations

import heapq
import json
import sys
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock


class RetryLater(Exception):
    def __init__(self, ready_at, attempt, error):
        super().__init__(str(error))
        self.ready_at = ready_at
        self.attempt = attempt


class ObservationPending(Exception):
    def __init__(self, completed):
        self.completed = completed


@dataclass
class Observation:
    attempts: int = 0
    ready_at: float = 0
    completed: bool = False
    value: object = None
    error: Exception | None = None
    in_flight: Future | None = None


class NetworkBatch:
    def __init__(self, directory: Path):
        self.directory = directory
        self.observations = {}
        self.lock = Lock()

    def request(self, key, operation, transient_error, terminal_error):
        with self.lock:
            observation = self.observations.setdefault(key, Observation())
            if observation.in_flight is not None:
                raise ObservationPending(observation.in_flight)
            if observation.completed:
                if observation.error is not None:
                    raise observation.error
                return observation.value
            if observation.ready_at > time.monotonic():
                raise RetryLater(observation.ready_at, observation.attempts, observation.error)
            observation.attempts += 1
            observation.in_flight = Future()
        try:
            observation.value = operation()
        except transient_error as error:
            observation.error = error
            delay = max(2 ** (observation.attempts - 1), error.retry_after)
            if observation.attempts == 4 or delay > 300:
                observation.completed = True
                explanation = f" after {observation.attempts} attempt(s)"
                if delay > 300 and observation.attempts < 4:
                    explanation += f"; source cooldown {delay:.0f}s exceeds the retry limit"
                observation.error = terminal_error(f"{error}{explanation}")
                raise observation.error from error
            observation.ready_at = time.monotonic() + delay
            raise RetryLater(observation.ready_at, observation.attempts, error) from error
        except terminal_error as error:
            observation.completed = True
            observation.error = error
            raise
        else:
            observation.completed = True
            observation.error = None
            return observation.value
        finally:
            with self.lock:
                observation.in_flight.set_result(None)
                observation.in_flight = None


ACTIVE_BATCH: ContextVar[NetworkBatch | None] = ContextVar("skill_network_batch", default=None)


def batch_items(items, process, *, report=False, workers=4):
    """Schedule each Skill independently and share in-flight source requests."""
    if not items:
        return {}

    def emit(phase, **fields):
        if report:
            print(json.dumps({"phase": phase, **fields}, ensure_ascii=False), file=sys.stderr, flush=True)

    sequence = count()
    ready = [(0, next(sequence), item) for item in items]
    heapq.heapify(ready)
    active = {}
    blocked = {}
    output = {}

    with TemporaryDirectory(prefix="skills-updater-batch-") as directory:
        batch = NetworkBatch(Path(directory))

        def attempt(name, entry):
            token = ACTIVE_BATCH.set(batch)
            try:
                return process(name, entry)
            finally:
                ACTIVE_BATCH.reset(token)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            emit("skill_batch_started", total=len(items))
            while ready or active or blocked:
                while ready and len(active) < workers and ready[0][0] <= time.monotonic():
                    _, _, item = heapq.heappop(ready)
                    name, entry = item
                    emit("skill_started", name=name)
                    active[pool.submit(attempt, name, entry)] = item
                delay = max(0, ready[0][0] - time.monotonic()) if ready and len(active) < workers else None
                if not active and not blocked:
                    time.sleep(delay)
                    continue
                completed, _ = wait(active.keys() | blocked.keys(), timeout=delay, return_when=FIRST_COMPLETED)
                for task in completed:
                    if task in blocked:
                        for item in blocked.pop(task):
                            heapq.heappush(ready, (0, next(sequence), item))
                        continue
                    item = active.pop(task)
                    name, _ = item
                    try:
                        output[name] = task.result()
                    except ObservationPending as pending:
                        blocked.setdefault(pending.completed, []).append(item)
                        emit("skill_waiting_for_source", name=name)
                    except RetryLater as retry:
                        heapq.heappush(ready, (retry.ready_at, next(sequence), item))
                        emit("skill_retry", name=name, attempt=retry.attempt + 1, error_message=str(retry),
                             retry_in_seconds=round(max(0, retry.ready_at - time.monotonic()), 2))
                    else:
                        row = output[name]
                        fields = {key: row[key] for key in ("status", "action", "error_message",
                                                           "diagnostic_journal", "intervention_record")
                                  if isinstance(row, dict) and key in row}
                        emit("skill_result", name=name, completed=len(output), total=len(items), **fields)
    return output
