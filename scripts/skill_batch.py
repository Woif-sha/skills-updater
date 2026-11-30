"""Share exact remote observations and archives within a bounded Skill batch."""

from __future__ import annotations

import heapq
import json
import sys
import time
from collections import defaultdict, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory


class RetryLater(Exception):
    def __init__(self, ready_at, attempt, error):
        super().__init__(str(error))
        self.ready_at = ready_at
        self.attempt = attempt


@dataclass
class Observation:
    attempts: int = 0
    ready_at: float = 0
    completed: bool = False
    value: object = None
    error: Exception | None = None


class NetworkBatch:
    def __init__(self, directory: Path):
        self.directory = directory
        self.observations = {}

    def request(self, key, operation, transient_error, terminal_error):
        observation = self.observations.setdefault(key, Observation())
        if observation.completed:
            if observation.error is not None:
                raise observation.error
            return observation.value
        if observation.ready_at > time.monotonic():
            raise RetryLater(observation.ready_at, observation.attempts, observation.error)

        observation.attempts += 1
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
        observation.completed = True
        observation.error = None
        return observation.value


ACTIVE_BATCH: ContextVar[NetworkBatch | None] = ContextVar("skill_network_batch", default=None)


def item_group(name, entry):
    repository = entry.get("repoUrl")
    if (entry.get("updateMode") in {"snapshot", "git-generated"} and isinstance(repository, str)
            and entry.get("updatePolicy") != "local-only" and not entry.get("metadataError")):
        return ("repository", repository.rstrip("/").removesuffix(".git").casefold())
    return ("entry", name)


def batch_items(items, process, *, report=False, workers=4):
    """Apply one attempt per source lane. Delayed retries release their worker."""
    groups = defaultdict(deque)
    for name, entry in items:
        groups[item_group(name, entry)].append((name, entry))
    if not groups:
        return {}

    def emit(phase, **fields):
        if report:
            print(json.dumps({"phase": phase, **fields}, ensure_ascii=False), file=sys.stderr, flush=True)

    sequence = count()
    ready = [(0, next(sequence), group) for group in groups]
    heapq.heapify(ready)
    active = {}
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
            while ready or active:
                while ready and len(active) < workers and ready[0][0] <= time.monotonic():
                    _, _, group = heapq.heappop(ready)
                    name, entry = groups[group][0]
                    active[pool.submit(attempt, name, entry)] = group
                delay = max(0, ready[0][0] - time.monotonic()) if ready and len(active) < workers else None
                if not active:
                    time.sleep(delay)
                    continue
                completed, _ = wait(active, timeout=delay, return_when=FIRST_COMPLETED)
                for task in completed:
                    group = active.pop(task)
                    name, _ = groups[group][0]
                    try:
                        output[name] = task.result()
                    except RetryLater as retry:
                        heapq.heappush(ready, (retry.ready_at, next(sequence), group))
                        emit("skill_retry", name=name, attempt=retry.attempt + 1, error=str(retry))
                    else:
                        groups[group].popleft()
                        if groups[group]:
                            heapq.heappush(ready, (0, next(sequence), group))
                        emit("skill_result", name=name, completed=len(output), total=len(items))
    return output
