import threading
import time
from pathlib import Path

from agent_shared import ModelRequest, ModelResponse, ScriptedModel
from codepilot.agent import CodePilotAgent
from codepilot.queue import InMemoryTaskQueue
from codepilot.session_store import SqliteApprovalSessionStore
from codepilot.state import CodePilotState
from codepilot.task_manager import CodePilotTaskManager, TaskStatus


def make(tmp_path: Path, **kwargs):
    database = tmp_path / "state.sqlite3"
    queue = InMemoryTaskQueue()
    store = SqliteApprovalSessionStore(database)
    api = CodePilotTaskManager(store=store, queue=queue)
    worker = CodePilotTaskManager(
        store=SqliteApprovalSessionStore(database), queue=queue, **kwargs
    )
    return store, queue, api, worker


def events(store, task_id):
    return [e.event_type for e in store.list_task_events(task_id)]


def test_claim_sets_an_owner_lease_and_a_fencing_token(tmp_path: Path):
    store, _, api, worker = make(tmp_path, owner_id="w1", lease_seconds=30)
    try:
        task = api.submit(issue="x", repo_path=tmp_path, created_by="alice")
        assert worker.claim_queued(task.task_id)
        snap = store.get_task(task.task_id)
        assert (snap.owner_id, snap.fencing_token) == ("w1", 1)
        assert snap.lease_expires_at and snap.lease_expires_at > time.time() + 20
        assert not worker.claim_queued(task.task_id)
        assert not store.renew_lease(task.task_id, owner_id="other", fencing_token=1, lease_seconds=5)
        assert not store.renew_lease(task.task_id, owner_id="w1", fencing_token=99, lease_seconds=5)
        assert store.renew_lease(task.task_id, owner_id="w1", fencing_token=1, lease_seconds=5)
    finally:
        api.shutdown()
        worker.shutdown()


def test_expired_lease_without_side_effects_is_requeued(tmp_path: Path):
    store, queue, api, worker = make(tmp_path)
    try:
        task = api.submit(issue="x", repo_path=tmp_path, created_by="alice")
        assert store.claim_task(task.task_id, owner_id="dead-worker", lease_seconds=0.01)
        time.sleep(0.05)

        assert worker.recover_expired_tasks() == [task.task_id]

        snap = store.get_task(task.task_id)
        assert snap.status == "pending" and snap.owner_id is None
        assert {"task.lease_expired", "task.requeued"} <= set(events(store, task.task_id))
        assert worker.claim_queued(task.task_id)  # a live worker can take it over
        assert store.get_task(task.task_id).fencing_token == 2
        # the dead worker is fenced off: it no longer holds the lease
        assert not store.holds_lease(task.task_id, owner_id="dead-worker", fencing_token=1)
    finally:
        api.shutdown()
        worker.shutdown()


def test_live_lease_is_never_recovered(tmp_path: Path):
    store, _, api, worker = make(tmp_path)
    try:
        task = api.submit(issue="x", repo_path=tmp_path, created_by="alice")
        store.claim_task(task.task_id, owner_id="alive", lease_seconds=60)
        assert worker.recover_expired_tasks() == []
        assert store.get_task(task.task_id).status == "running"
    finally:
        api.shutdown()
        worker.shutdown()


def test_expired_task_with_an_applied_patch_needs_attention(tmp_path: Path):
    store, _, api, worker = make(tmp_path)
    try:
        task = api.submit(issue="x", repo_path=tmp_path, created_by="alice")
        assert worker.claim_queued(task.task_id)
        record = worker.get(task.task_id)
        state = CodePilotState(issue="x", repo_path=tmp_path, patch_applied=True)
        record.state = state
        worker._persist(record)
        # simulate a dead worker: expire the lease
        store.renew_lease(
            task.task_id,
            owner_id=worker._owner_id,
            fencing_token=record.fencing_token,
            lease_seconds=-1,
        )

        assert worker.recover_expired_tasks() == [task.task_id]

        snap = store.get_task(task.task_id)
        assert snap.status == "failed"
        assert "needs_attention" in (snap.error or "")
        assert "task.needs_attention" in events(store, task.task_id)
    finally:
        api.shutdown()
        worker.shutdown()


class GateModel:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def complete(self, request: ModelRequest) -> ModelResponse:
        self.started.set()
        self.release.wait(timeout=10)
        return ModelResponse(content="late")


def test_cancel_from_another_process_reaches_the_running_worker(tmp_path: Path):
    store, _, api, worker = make(tmp_path, lease_seconds=0.3)
    gate = GateModel()
    agent = CodePilotAgent(gate, session_store=store)
    try:
        task = api.submit(issue="x", repo_path=tmp_path, created_by="alice")
        assert worker.claim_queued(task.task_id)
        thread = threading.Thread(target=worker.execute_claimed, args=(task.task_id,), kwargs={"agent": agent})
        thread.start()
        assert gate.started.wait(timeout=5)

        cancelled = api.cancel(task.task_id, requested_by="alice")

        assert cancelled.status == TaskStatus.CANCELLING
        assert store.is_cancel_requested(task.task_id)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not worker.get(task.task_id).cancel_event.is_set():
            time.sleep(0.02)
        assert worker.get(task.task_id).cancel_event.is_set()  # seen by the heartbeat
        gate.release.set()
        thread.join(timeout=10)
        assert store.get_task(task.task_id).status == "cancelled"
        assert store.get_task(task.task_id).owner_id is None  # lease released
    finally:
        gate.release.set()
        api.shutdown()
        worker.shutdown()


def test_a_worker_that_lost_its_lease_discards_its_result(tmp_path: Path):
    store, _, api, worker = make(tmp_path, lease_seconds=30)
    gate = GateModel()
    agent = CodePilotAgent(gate, session_store=store)
    try:
        task = api.submit(issue="x", repo_path=tmp_path, created_by="alice")
        assert worker.claim_queued(task.task_id)
        thread = threading.Thread(target=worker.execute_claimed, args=(task.task_id,), kwargs={"agent": agent})
        thread.start()
        assert gate.started.wait(timeout=5)
        # another process takes the task over (lease expired + reclaimed)
        store.renew_lease(task.task_id, owner_id=worker._owner_id, fencing_token=1, lease_seconds=-1)
        assert store.settle_expired(task.task_id, fencing_token=1, requeue=True)
        assert store.claim_task(task.task_id, owner_id="new-owner", lease_seconds=60)

        gate.release.set()
        thread.join(timeout=10)

        snap = store.get_task(task.task_id)
        assert snap.status == "running" and snap.owner_id == "new-owner"  # stale result not written
        assert "task.lease_lost" in events(store, task.task_id)
    finally:
        gate.release.set()
        api.shutdown()
        worker.shutdown()


def test_expired_task_records_are_created_on_old_databases(tmp_path: Path):
    import sqlite3

    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as c:
        c.execute(
            "CREATE TABLE tasks (task_id TEXT PRIMARY KEY, issue TEXT NOT NULL, repo_path TEXT NOT NULL,"
            " created_by TEXT NOT NULL, status TEXT NOT NULL, state_json TEXT, error TEXT,"
            " approval_session_id TEXT, final_message TEXT NOT NULL DEFAULT '',"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        c.execute(
            "INSERT INTO tasks (task_id, issue, repo_path, created_by, status, created_at, updated_at)"
            " VALUES ('t', 'i', ?, 'a', 'pending', 'a', 'b')",
            (str(tmp_path),),
        )
    store = SqliteApprovalSessionStore(path)
    snap = store.get_task("t")
    assert (snap.owner_id, snap.fencing_token, snap.cancel_requested, snap.model_profile) == (
        None, 0, False, None,
    )
    assert store.claim_task("t", owner_id="w", lease_seconds=5)
