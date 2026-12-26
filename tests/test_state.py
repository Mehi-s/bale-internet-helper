from __future__ import annotations

from pathlib import Path

import pytest

from bale_bot.state import QueueError, State


class Clock:
    def __init__(self, value: float = 1000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def state(tmp_path: Path, clock: Clock) -> State:
    st = State(tmp_path / "state.db", clock=clock)
    yield st
    st.close()


def enqueue(state: State, **overrides):
    params = {
        "user_id": 1,
        "chat_id": 1,
        "kind": "wiki",
        "args": {"query": "test"},
        "queue_max": 5,
        "hourly_limit": 3,
    }
    params.update(overrides)
    return state.enqueue(**params)


def test_store_updates_advances_offset_and_pending(state: State) -> None:
    assert state.offset is None
    assert state.pending_updates() == []
    state.store_updates(
        [
            {"update_id": 10, "message": {"text": "a"}},
            {"update_id": 12, "message": {"text": "b"}},
            {"update_id": "bad"},
        ]
    )
    assert state.offset == 13
    pending = state.pending_updates()
    assert [update_id for update_id, _ in pending] == [10, 12]
    state.mark_processed(10)
    assert [update_id for update_id, _ in state.pending_updates()] == [12]
    state.store_updates([{"update_id": 5, "message": {}}])
    assert state.offset == 13
    state.store_updates([{"update_id": 20, "message": {}}])
    assert state.offset == 21


def test_pending_updates_skips_corrupt_payload(state: State) -> None:
    state.db.execute("INSERT INTO updates(update_id, payload, processed) VALUES(1, '{bad json', 0)")
    state.db.execute("INSERT INTO updates(update_id, payload, processed) VALUES(2, '123', 0)")
    state.db.execute("INSERT INTO updates(update_id, payload, processed) VALUES(3, '{\"update_id\": 3}', 0)")
    state.db.commit()
    pending = state.pending_updates()
    assert pending == [(3, {"update_id": 3})]
    assert state.db.execute("SELECT processed FROM updates WHERE update_id=1").fetchone()[0] == 1
    assert state.db.execute("SELECT processed FROM updates WHERE update_id=2").fetchone()[0] == 1


def test_enqueue_dedupes_source_update(state: State) -> None:
    job_id, created = enqueue(state, source_update_id=42)
    assert created is True
    again, created_again = enqueue(state, source_update_id=42)
    assert (again, created_again) == (job_id, False)
    job = state.get_job(job_id)
    assert job is not None
    assert job["status"] == "queued"
    assert job["args"] == {"query": "test"}
    assert job["attempts"] == 0


def test_enqueue_limits_queue_user_busy_quota_and_size(state: State) -> None:
    first, _ = enqueue(state, queue_max=3)
    with pytest.raises(QueueError) as busy:
        enqueue(state)
    assert busy.value.code == "user_busy"
    for user in (2, 3):
        enqueue(state, user_id=user, chat_id=user, queue_max=3)
    with pytest.raises(QueueError) as full:
        enqueue(state, user_id=4, chat_id=4, queue_max=3)
    assert full.value.code == "queue_full"
    state.cancel_job(1, first)
    assert state.claim_job(first) is False
    job2, _ = enqueue(state, user_id=1, chat_id=1, queue_max=3)
    state.claim_job(job2)
    state.complete_job(job2)
    job3, _ = enqueue(state, user_id=1, chat_id=1, queue_max=5)
    state.claim_job(job3)
    state.complete_job(job3)
    third, _ = enqueue(state, user_id=1, chat_id=1, queue_max=5)
    state.claim_job(third)
    state.complete_job(third)
    with pytest.raises(QueueError) as quota:
        enqueue(state, user_id=1, chat_id=1, queue_max=5)
    assert quota.value.code == "quota"
    # Cancelled jobs do not count against the hourly quota.
    state.clock.value += 3601
    fourth, _ = enqueue(state, user_id=1, chat_id=1, queue_max=5)
    assert fourth
    with pytest.raises(QueueError) as too_large:
        enqueue(state, user_id=5, chat_id=5, args={"query": "x" * 17000})
    assert too_large.value.code == "too_large"


def test_job_lifecycle_attempts_and_failures(state: State) -> None:
    job_id, _ = enqueue(state)
    assert state.queued_ids() == [job_id]
    assert state.claim_job(job_id) is True
    assert state.claim_job(job_id) is False
    job = state.get_job(job_id)
    assert job is not None and job["attempts"] == 1 and job["status"] == "running"
    state.set_progress(job_id, "x" * 700)
    assert len(state.get_job(job_id)["progress"]) == 500
    assert state.begin_attempt(job_id) is True
    assert state.get_job(job_id)["attempts"] == 2
    assert state.fail_job(job_id, "bad\n  news") == "failed"
    job = state.get_job(job_id)
    assert job["status"] == "failed"
    assert job["error"] == "bad news"
    assert state.complete_job(job_id) is None
    assert state.get_job(job_id)["status"] == "failed"
    assert state.fail_job("missing-id", "x") == "missing"


def test_fail_job_retry_and_recover_jobs(tmp_path: Path, clock: Clock) -> None:
    state = State(tmp_path / "state.db", clock=clock)
    try:
        first, _ = enqueue(state)
        state.claim_job(first)
        assert state.fail_job(first, "temporary", retry=True) == "queued"
        assert state.get_job(first)["status"] == "queued"
        assert state.get_job(first)["attempts"] == 1
        state.claim_job(first)
        second, _ = enqueue(state, user_id=2, chat_id=2)
        state.claim_job(second)
        assert state.recover_jobs(attempt_limit=2) == [second]
        # first had attempts=2 after the retry claim, so it is failed on recovery.
        assert state.get_job(first)["status"] == "failed"
        assert state.get_job(second)["status"] == "queued"
    finally:
        state.close()


def test_cancel_job_only_owner_and_active(state: State) -> None:
    job_id, _ = enqueue(state)
    assert state.cancel_job(999, job_id) == "missing"
    assert state.cancel_job(1, job_id) == "cancelled"
    assert state.cancel_job(1, job_id) == "cancelled"
    assert state.active_jobs(1) == []
    assert state.queue_counts() == {"queued": 0, "running": 0}


def test_active_recent_and_counts(state: State) -> None:
    a, _ = enqueue(state, user_id=1, chat_id=1)
    state.claim_job(a)
    b, _ = enqueue(state, user_id=2, chat_id=2)
    assert [job["id"] for job in state.active_jobs()] == [a, b]
    assert [job["id"] for job in state.active_jobs(2)] == [b]
    assert state.queue_counts() == {"queued": 1, "running": 1}
    state.complete_job(a)
    recent = state.recent_jobs(1)
    assert recent[0]["id"] == a and recent[0]["status"] == "done"
    assert state.active_jobs(1) == []


def test_choices_bound_to_user_chat_and_expire(state: State) -> None:
    choice_id = state.add_choice(user_id=1, chat_id=1, kind="yt", value={"url": "u"})
    choice = state.get_choice(choice_id, user_id=1, chat_id=1)
    assert choice is not None and choice["value"] == {"url": "u"}
    assert state.get_choice(choice_id, user_id=2, chat_id=1) is None
    assert state.get_choice(choice_id, user_id=1, chat_id=2) is None
    state.clock.value += 86401
    assert state.get_choice(choice_id, user_id=1, chat_id=1) is None
    state.delete_choice(choice_id)


def test_quality_settings(state: State) -> None:
    assert state.get_quality(1) == "480"
    state.set_quality(1, "720")
    assert state.get_quality(1) == "720"
    state.set_quality(1, "1080")
    assert state.get_quality(1) == "1080"
    assert state.get_quality(2) == "480"


def test_sessions_store_payload_and_expire(tmp_path: Path, clock: Clock) -> None:
    state = State(tmp_path / "state.db", clock=clock)
    try:
        assert state.get_session(1, 1) is None
        state.set_session(user_id=1, chat_id=1, action="input", payload={"kind": "yt_search"})
        session = state.get_session(1, 1)
        assert session == {"action": "input", "payload": {"kind": "yt_search"}}
        assert state.get_session(1, 2) is None
        state.set_session(user_id=1, chat_id=1, action="gh_search", payload={"actions": {}, "keyboard": []})
        assert state.get_session(1, 1) == {"action": "gh_search", "payload": {"actions": {}, "keyboard": []}}
        state.clear_session(1, 1)
        assert state.get_session(1, 1) is None
        state.set_session(user_id=2, chat_id=2, action="input")
        assert state.get_session(2, 2) == {"action": "input", "payload": {}}
        state.clock.value += 86401
        assert state.get_session(2, 2) is None
    finally:
        state.close()


def test_session_invalid_payload_is_ignored(tmp_path: Path) -> None:
    state = State(tmp_path / "state.db")
    try:
        with state.db:
            state.db.execute(
                "INSERT INTO sessions(user_id, chat_id, action, payload, updated) VALUES(1, 1, 'x', ?, ?)",
                ("not-json", state.clock()),
            )
        assert state.get_session(1, 1) is None
    finally:
        state.close()
