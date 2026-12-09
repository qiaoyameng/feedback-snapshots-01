import threading
import time

from s3transfer.download import _PendingWriteBudget
from s3transfer.futures import (
    LARGE_REQUEST_PRIORITY,
    SMALL_REQUEST_PRIORITY,
    BoundedExecutor,
    TransferCoordinator,
)
from s3transfer.tasks import Task


class _RecordingTask(Task):
    def __init__(self, coordinator, name, priority, gate=None):
        super().__init__(
            coordinator,
            main_kwargs={'name': name, 'gate': gate},
            priority=priority,
        )

    def _main(self, name, gate):
        if gate is not None:
            gate.wait()
        _RecordingTask.order.append(name)


def test_high_priority_waiter_gets_first_released_slot():
    _RecordingTask.order = []
    coordinator = TransferCoordinator()
    executor = BoundedExecutor(1, 1)
    gate = threading.Event()
    executor.submit(_RecordingTask(coordinator, 'running', 0, gate)).done
    time.sleep(0.02)

    normal = threading.Thread(
        target=lambda: executor.submit(
            _RecordingTask(coordinator, 'normal', LARGE_REQUEST_PRIORITY)
        )
    )
    high = threading.Thread(
        target=lambda: executor.submit(
            _RecordingTask(coordinator, 'small', SMALL_REQUEST_PRIORITY)
        )
    )
    normal.start()
    time.sleep(0.05)
    high.start()
    time.sleep(0.05)
    gate.set()
    normal.join(timeout=2)
    high.join(timeout=2)
    executor.shutdown()
    assert _RecordingTask.order[-2:] == ['small', 'normal']


def test_equal_priority_stays_fifo():
    _RecordingTask.order = []
    coordinator = TransferCoordinator()
    executor = BoundedExecutor(1, 1)
    gate = threading.Event()
    executor.submit(_RecordingTask(coordinator, 'running', 0, gate))
    time.sleep(0.02)
    first = threading.Thread(
        target=lambda: executor.submit(
            _RecordingTask(coordinator, 'first', LARGE_REQUEST_PRIORITY)
        )
    )
    second = threading.Thread(
        target=lambda: executor.submit(
            _RecordingTask(coordinator, 'second', LARGE_REQUEST_PRIORITY)
        )
    )
    first.start()
    time.sleep(0.05)
    second.start()
    time.sleep(0.05)
    gate.set()
    first.join(timeout=2)
    second.join(timeout=2)
    executor.shutdown()
    assert _RecordingTask.order[-2:] == ['first', 'second']


def test_continuous_high_priority_does_not_starve_normal():
    _RecordingTask.order = []
    coordinator = TransferCoordinator()
    executor = BoundedExecutor(1, 1)
    gate = threading.Event()
    executor.submit(_RecordingTask(coordinator, 'running', 0, gate))
    time.sleep(0.02)
    normal = threading.Thread(
        target=lambda: executor.submit(
            _RecordingTask(coordinator, 'normal', LARGE_REQUEST_PRIORITY)
        )
    )
    normal.start()
    time.sleep(0.05)
    highs = []
    for i in range(5):
        thread = threading.Thread(
            target=lambda i=i: executor.submit(
                _RecordingTask(coordinator, f'high{i}', SMALL_REQUEST_PRIORITY)
            )
        )
        thread.start()
        highs.append(thread)
        time.sleep(0.01)
    gate.set()
    normal.join(timeout=2)
    for thread in highs:
        thread.join(timeout=2)
    executor.shutdown()
    positions = _RecordingTask.order
    normal_index = positions.index('normal')
    # The normal task must appear within the bounded high-priority burst.
    assert normal_index <= BoundedExecutor.HIGH_PRIORITY_BURST + 1


def test_write_budget_never_exceeds_two_pending_blocks():
    budget = _PendingWriteBudget(max_blocks=2)
    first = budget.acquire()
    second = budget.acquire()
    assert budget.pending == 2

    acquired_third = threading.Event()

    def acquire_third():
        budget.acquire()
        acquired_third.set()

    waiter = threading.Thread(target=acquire_third)
    waiter.start()
    time.sleep(0.05)
    assert not acquired_third.is_set()

    budget.release()
    assert acquired_third.wait(timeout=2)
    assert budget.pending == 2
    assert budget.peak == 2
    budget.release()
    budget.release()
    waiter.join(timeout=2)


def test_manager_shares_one_pending_write_budget_across_downloads():
    from unittest import mock

    from s3transfer.manager import TransferConfig, TransferManager

    manager = TransferManager(mock.Mock(), TransferConfig())
    try:
        budget = manager._pending_write_budget
        assert budget.max_blocks == 2
        assert manager._pending_write_budget is budget
    finally:
        manager.shutdown()


def test_queued_small_task_advances_ahead_of_queued_large_work():
    _RecordingTask.order = []
    coordinator = TransferCoordinator()
    executor = BoundedExecutor(1000, 1)
    gate = threading.Event()
    # Occupy the only worker while several normal tasks and then a high
    # priority task are submitted. The high priority task must be the first
    # of the queued backlog to run once the worker frees.
    executor.submit(_RecordingTask(coordinator, 'running', 0, gate))
    time.sleep(0.02)
    for i in range(20):
        executor.submit(
            _RecordingTask(coordinator, f'large{i}', LARGE_REQUEST_PRIORITY)
        )
    executor.submit(
        _RecordingTask(coordinator, 'small', SMALL_REQUEST_PRIORITY)
    )
    time.sleep(0.05)
    gate.set()
    deadline = time.time() + 2
    while len(_RecordingTask.order) < 22 and time.time() < deadline:
        time.sleep(0.01)
    executor.shutdown()
    assert 'small' in _RecordingTask.order[:4]


def test_download_never_queues_more_than_two_unwritten_blocks():
    from io import BytesIO

    from s3transfer.download import DownloadSubmissionTask
    from s3transfer.futures import (
        BoundedExecutor,
        TransferCoordinator,
        TransferFuture,
        TransferMeta,
    )
    from s3transfer.manager import TransferConfig
    from s3transfer.utils import CallArgs, OSUtils

    content = b'abcdefghijkl'
    target = BytesIO()
    config = TransferConfig(multipart_threshold=1, multipart_chunksize=4)
    config.io_chunksize = 1
    coordinator = TransferCoordinator()
    io_executor = BoundedExecutor(1000, 1)
    budget = _PendingWriteBudget(max_blocks=2)

    call_args = CallArgs(
        bucket='bucket',
        key='key',
        fileobj=target,
        extra_args={},
        subscribers=[],
    )
    transfer_future = TransferFuture(
        meta=TransferMeta(call_args, transfer_id=0), coordinator=coordinator
    )
    transfer_future.meta.provide_transfer_size(len(content))

    responses = [
        BytesIO(content[start : start + 4])
        for start in range(0, len(content), 4)
    ]

    class Client:
        class meta:
            class config:
                response_checksum_validation = 'when_supported'

        def head_object(self, **kwargs):
            return {'ContentLength': len(content), 'ETag': 'etag'}

        def get_object(self, **kwargs):
            return {'Body': responses.pop(0)}

    coordinator.set_status_to_queued()
    coordinator.set_status_to_running()
    task = DownloadSubmissionTask(
        transfer_coordinator=coordinator,
        main_kwargs={
            'client': Client(),
            'config': config,
            'osutil': OSUtils(),
            'request_executor': BoundedExecutor(1000, 2),
            'io_executor': io_executor,
            'transfer_future': transfer_future,
            'pending_write_budget': budget,
        },
    )
    task()
    coordinator.result()
    io_executor.shutdown()
    assert budget.peak <= budget.max_blocks
    target.seek(0)
    assert target.read() == content
