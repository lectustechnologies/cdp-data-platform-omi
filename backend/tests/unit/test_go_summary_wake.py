"""Verify the enrichment dispatcher accepts the summary repair outbox row."""

from unittest.mock import Mock

from utils import cloud_tasks
from utils.conversations import demand_processing
from utils.enrichment import outbox


def test_canonical_dispatcher_accepts_go_summary_repair_wake(monkeypatch):
    # Inline summary-repair wake payload after backend-go removal.
    row = {
        "conversation_id": "fixture-conversation",
        "dispatch": {
            "audience": "https://worker.fixture.invalid/v2/enrichment/run",
            "handler": "https://worker.fixture.invalid/v2/enrichment/run",
            "invoker_sa": "enrichment@fixture.invalid",
            "queue": "projects/fixture/locations/test/queues/enrichment",
        },
        "document_id": "21cddadd046eac66195effb2625e1846239523c030e00c581619976be210d8cb",
        "dormant": False,
        "due_at": 2000,
        "effects_only": False,
        "first_pending_at": 1800,
        "language": "en",
        "latest_pending_at": 2000,
        "summary_deadline_at": 2000,
        "summary_expected_revision": 4,
        "summary_lane": "unknown",
        "summary_repair": True,
        "task_due_at": 2000,
        "task_token": "bound",
        "uid": "fixture-owner",
        "version": 1,
        "wake_generation": 3,
    }
    enqueue = Mock()
    monkeypatch.setattr(cloud_tasks, 'enqueue_named_task', enqueue)
    monkeypatch.setattr(demand_processing, 'schedule', lambda *_args, **_kwargs: False)

    outbox.wake_row(row)

    dispatch = row['dispatch']
    key = row['document_id']
    enqueue.assert_called_once_with(
        dispatch['queue'],
        dispatch['handler'],
        f'sr-{key}-bound-repair-3',
        {'kind': 'sync_reprocess', 'key': key, 'task_token': 'bound'},
        audience=dispatch['audience'],
        invoker_sa=dispatch['invoker_sa'],
        schedule_at=2000,
    )
