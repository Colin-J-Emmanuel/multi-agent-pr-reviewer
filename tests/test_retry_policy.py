"""
The retry policy as written must match what the worker does: the delay
schedule, when it gives up, and arq's own cap. Before this test the code said
MAX_RETRIES = 3 and documented delays of 30s, 2m, 8m, while the worker actually
gave up on the 3rd failure (the 8m delay never ran) and arq allowed 4 tries.
"""
import pytest

from app import worker
from app.worker import MAX_ATTEMPTS, WorkerSettings, next_action, retry_delay_seconds


def simulate(kind_per_attempt):
    """Walk the policy the way review_pr does. Returns (attempts made, delays)."""
    delays = []
    for failures, kind in enumerate(kind_per_attempt, start=1):
        if next_action(kind, failures) == "give_up":
            return failures, delays
        delays.append(retry_delay_seconds(failures))
    raise AssertionError("policy never gave up")


def test_transient_failures_get_exactly_max_attempts():
    attempts, delays = simulate(["transient"] * 10)
    assert attempts == MAX_ATTEMPTS == 3
    assert delays == [30, 120]          # 30s, then 2m; the 3rd failure is final


def test_permanent_failure_stops_at_first_attempt():
    assert simulate(["permanent"]) == (1, [])


def test_permanent_after_transient_stops_immediately():
    assert simulate(["transient", "permanent"]) == (2, [30])


def test_delays_grow_by_factor_four():
    assert [retry_delay_seconds(n) for n in (1, 2, 3)] == [30, 120, 480]


def test_arq_cap_matches_policy():
    # A larger cap is dead configuration; a smaller one would cut retries short.
    assert WorkerSettings.max_tries == MAX_ATTEMPTS


@pytest.mark.parametrize("failures,expected", [(1, "retry"), (2, "retry"), (3, "give_up"), (4, "give_up")])
def test_next_action_table(failures, expected):
    assert next_action("transient", failures) == expected


def test_no_stale_name_left():
    assert not hasattr(worker, "MAX_RETRIES")
