# SPDX-License-Identifier: GPL-2.0-only
"""Synchronous batched discard of prepared scratch leases."""

import concurrent.futures
import dataclasses
import threading
import time
import typing


@dataclasses.dataclass(frozen=True)
class DiscardResult:
    queue_s: float
    service_s: float
    elapsed_s: float
    error: typing.Optional[BaseException]


class DiscardBatchError(RuntimeError):
    """An executor failed. The cause is chained and results preserve input order."""

    def __init__(self, message, results):
        super().__init__(message)
        self.results = tuple(results)


def discard_batch(leases, workers, *, clock=time.monotonic):
    """Release distinct freshly consumed leases, none previously released.

    The clock must be monotonic and nonthrowing. Results are in input order,
    and one lease's release error does not stop its siblings from being released.
    Worker startup failure is reported only after unclaimed leases have been
    finished by the caller.
    """
    if isinstance(workers, bool) or not isinstance(workers, int) or workers <= 0:
        raise ValueError("workers must be a positive integer")
    leases = tuple(leases)
    seen = set()
    for lease in leases:
        if id(lease) in seen:
            raise ValueError("duplicate lease")
        seen.add(id(lease))

    arrival = clock()
    results = [None] * len(leases)
    claim_lock = threading.Lock()
    completion = threading.Condition()
    completed = 0
    next_index = 0

    def claim_index():
        nonlocal next_index
        with claim_lock:
            if next_index >= len(leases):
                return None
            index = next_index
            next_index += 1
        return index

    def release_index(index):
        nonlocal completed
        try:
            lease = leases[index]
            start = clock()
            error = None
            try:
                lease.release()
            except BaseException as exc:
                error = exc
            end = clock()
            results[index] = DiscardResult(
                queue_s=start - arrival,
                service_s=end - start,
                elapsed_s=end - arrival,
                error=error,
            )
        finally:
            with completion:
                completed += 1
                completion.notify_all()

    def release_claimed():
        while True:
            index = claim_index()
            if index is None:
                return
            release_index(index)

    if workers == 1 or not leases:
        release_claimed()
        return results

    worker_count = min(workers, len(leases))
    executor = None
    futures = []
    startup_error = None
    try:
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=worker_count)
        for _ in range(worker_count):
            futures.append(executor.submit(release_claimed))
    except BaseException as exc:
        startup_error = exc

    if executor is not None:
        executor.shutdown(wait=True)
    release_claimed()
    with completion:
        while completed < len(leases):
            completion.wait()

    worker_error = None
    for future in futures:
        try:
            future.result()
        except BaseException as exc:
            if worker_error is None:
                worker_error = exc
    if startup_error is not None:
        raise DiscardBatchError("discard worker startup failed", results) from startup_error
    if worker_error is not None:
        raise DiscardBatchError("discard worker failed", results) from worker_error
    return results
