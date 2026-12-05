from __future__ import annotations

import pytest

from opencode_pipeline import opencode_runner, origin_runtime
from opencode_pipeline.config import Config
from opencode_pipeline.origin_budget import OriginError, Store
from tests.test_origin_budget import ROOT, Reader


@pytest.fixture
def observation(tmp_path):
    root = tmp_path / 'ledger'
    root.mkdir(mode=0o700)
    store = Store(root)
    store.initialize()
    store.enroll(ROOT, 'reviewed-baseline')
    config = Config(data_dir=tmp_path / 'data', state_dir=tmp_path / 'state',
                    gitlab_url=ROOT.instance, tasks_project='group/tasks',
                    allowed_authors=['bot', 'human'], origin_budget='log',
                    origin_budget_dir=str(root), origin_budget_limits='8,2,6,3000')
    origin_runtime.begin('log')
    try:
        yield config, store
    finally:
        origin_runtime.end()


def test_actual_runner_retries_counted_at_attempt_boundary(observation, monkeypatch, tmp_path):
    config, store = observation
    origin_runtime.configure(config, Reader(), [{'row_number': 3}], resume=False)
    calls = []

    def fake_run(*args, **kwargs):
        calls.append(store.usage(ROOT))
        kwargs['stdout'].write('UnknownError' if len(calls) == 1 else 'success')
        return type('Process', (), {'returncode': int(len(calls) == 1)})()

    monkeypatch.setattr(opencode_runner, 'run_in_process_group', fake_run)
    repo = tmp_path / 'repo'
    repo.mkdir()
    code, _ = origin_runtime.tagged('test', opencode_runner.run_task, repo, 'prompt', 'model', 1,
                                    tmp_path / 'run.log', max_tries=2, retry_wait=0)
    assert code == 0
    assert [u.pending for u in calls] == [1, 1]
    used = store.usage(ROOT)
    assert (used.test, used.technical, used.calls, used.external, used.pending) == (1, 1, 2, 2, 0)
    assert origin_runtime.summary()['complete'] is True


def test_log_over_limit_does_not_block(observation):
    config, store = observation
    origin_runtime.configure(config, Reader(), [{'row_number': 1}], resume=False)
    event = origin_runtime.reserve_attempt(1, 10)
    assert event is not None
    assert origin_runtime.summary()['exceeded_projected'] == ['ai_ms']
    assert store.usage(ROOT).pending == 1
    origin_runtime.settle_attempt(event, 0.12)
    assert store.usage(ROOT).ai_ms == 120


@pytest.mark.parametrize('rows', [[{'row_number': 1}, {'row_number': 2}], [{'row_number': 'local'}]])
def test_ambiguous_attribution_never_creates_budget(observation, rows):
    config, store = observation
    origin_runtime.configure(config, Reader(), rows, resume=False)
    assert origin_runtime.reserve_attempt(1, 10) is None
    assert origin_runtime.summary()['complete'] is False
    assert store.usage(ROOT).calls == 0


def test_missing_store_not_bootstrapped(observation):
    config, store = observation
    store.path.unlink()
    origin_runtime.configure(config, Reader(), [{'row_number': 3}], resume=False)
    assert origin_runtime.reserve_attempt(1, 1) is None
    assert not store.path.exists()
    assert 'identité_ou_registre_non_vérifié' in origin_runtime.summary()['gaps']


def test_crash_reservation_survives_and_resume_counts(observation):
    config, store = observation
    origin_runtime.configure(config, Reader(), [{'row_number': 1}], resume=False)
    assert origin_runtime.reserve_attempt(1, 1)
    origin_runtime.end()
    origin_runtime.begin('log')
    origin_runtime.configure(config, Reader(), [{'row_number': 1}], resume=True)
    event = origin_runtime.reserve_attempt(1, 1)
    origin_runtime.settle_attempt(event, 0.1)
    assert store.usage(ROOT).pending == 1
    assert store.usage(ROOT).technical == 1
    assert store.usage(ROOT).calls == 2


def test_no_implicit_root_enrollment(observation):
    config, store = observation
    reader = Reader()
    reader.issues[1]['iid'] = 4
    reader.issues[4] = reader.issues[1]
    origin_runtime.configure(config, reader, [{'row_number': 4}], resume=False)
    assert origin_runtime.reserve_attempt(1, 1) is None
    with pytest.raises(OriginError):
        store.usage(type(ROOT)(ROOT.forge, ROOT.instance, ROOT.project, 4))


def test_off_and_enforce_not_qualified(observation):
    _, store = observation
    origin_runtime.begin('off')
    assert origin_runtime.reserve_attempt(1, 1) is None
    assert origin_runtime.summary() is None
    assert store.usage(ROOT).calls == 0
    with pytest.raises(ValueError, match='enforce non qualifié'):
        Config(origin_budget='enforce')


def test_same_trusted_run_replay_refuses_second_launch(observation):
    config, store = observation
    for index in range(2):
        origin_runtime.begin('log', observation_id='stable-host-run', trusted_replay=True)
        origin_runtime.configure(config, Reader(), [{'row_number': 1}], resume=False)
        if index == 0:
            assert origin_runtime.reserve_attempt(1, 1) == 'stable-host-run:1'
        else:
            with pytest.raises(origin_runtime.DuplicateAttempt):
                origin_runtime.reserve_attempt(1, 1)
    assert store.usage(ROOT).calls == 1
    assert store.usage(ROOT).pending == 1
