from datetime import datetime, timedelta, timezone

import pytest

from app import flux_notice as flux


START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def resource(name="apps", *, ready=False, reason="HealthCheckFailed", kind="Kustomization"):
    return {"kind": kind, "where": f"demo/{name}", "ready": ready, "reason": reason}


def run(minutes, objects=None, previous=None, **kwargs):
    return flux.step(previous, [resource()] if objects is None else objects,
                     START + timedelta(minutes=minutes), **kwargs)


def held(until=60, objects=None, **kwargs):
    state = None
    for minute in range(until + 1):
        result = run(minute, objects, state, **kwargs)
        state = result["eps"]
    return result


def test_eighteen_minute_failure_never_qualifies_and_leaves_no_episode():
    problem = held(18)
    assert problem["items"] == [] and problem["sig"] == []
    assert problem["raw"] == 1 and not problem["_complete"]
    healthy = run(19, [resource(ready=True)], problem["eps"])
    assert healthy == {"eps": {}, "since": None, "sig": [], "items": [],
                       "raw": 0, "_complete": True}


def test_failure_qualifies_only_after_continuous_hour():
    assert held(59)["items"] == []
    result = held()
    assert result["items"] == [resource()]
    assert result["sig"] == ["Kustomization|demo/apps"]
    assert result["since"] == START.isoformat() and result["_complete"]


def test_another_object_cannot_inherit_elapsed_time():
    first = held(59)
    replacement = run(60, [resource("other")], first["eps"])
    assert replacement["items"] == []
    assert replacement["since"] == (START + timedelta(minutes=60)).isoformat()


def test_new_member_does_not_reset_old_member_or_qualify_early():
    first = held(59)
    result = run(60, [resource("new"), resource()], first["eps"])
    assert result["items"] == [resource()]
    assert set(result["eps"]) == {"Kustomization|demo/apps", "Kustomization|demo/new"}


@pytest.mark.parametrize("reason", ["Progressing", "ProgressingWithRetry", "Reconciling", "Unknown"])
def test_transient_reasons_remain_excluded_without_claiming_positive_recovery(reason):
    result = held(60, [resource(reason=reason)])
    assert result["items"] == [] and result["eps"] == {} and not result["_complete"]


@pytest.mark.parametrize("reason", ["HealthCheckFailed", "UpgradeFailed", "DependencyNotReady"])
def test_stalled_rollout_failure_still_qualifies(reason):
    assert held(60, [resource(reason=reason)])["items"] == [resource(reason=reason)]


def test_reason_and_message_changes_do_not_restart_same_failed_rollout():
    first = held(59, [resource(reason="HealthCheckFailed")])
    result = run(60, [dict(resource(reason="UpgradeFailed"), message="retry 7")], first["eps"])
    assert len(result["items"]) == 1


@pytest.mark.parametrize("kwargs", [{"observed": False}, {"sample_at": "invalid"}, {"sample_at": True},
                                    {"sample_at": START.timestamp() - 2 * 3600}])
def test_unknown_observation_breaks_episode_without_confirming_recovery(kwargs):
    result = run(60, previous=held(59)["eps"], **kwargs)
    assert result["eps"] == {} and not result["_complete"] and result["items"] == []


@pytest.mark.parametrize("objects", [None, {}, [resource(reason="Unknown")],
                                      [resource(reason=[])], [{**resource(), "message": {}}],
                                      [{"kind": "Kustomization", "where": "demo/apps"}],
                                      [resource(), resource(ready=True)]])
def test_missing_malformed_or_conflicting_snapshot_cannot_confirm_recovery(objects):
    result = flux.step(held()["eps"], objects, START + timedelta(minutes=61))
    assert not result["_complete"] and result["items"] == []


def test_unknown_period_does_not_lend_time_to_next_failure():
    before = held(59)
    unknown = flux.step(before["eps"], None, START + timedelta(minutes=60))
    after = run(61, previous=unknown["eps"])
    assert after["items"] == [] and after["since"] == (START + timedelta(minutes=61)).isoformat()


@pytest.mark.parametrize("kwargs, minute", [({}, 63), ({"reset": True}, 60)])
def test_scheduler_gap_or_new_report_epoch_restarts_confirmation(kwargs, minute):
    result = run(minute, previous=held(59)["eps"], **kwargs)
    assert result["items"] == [] and result["since"] == (START + timedelta(minutes=minute)).isoformat()


def test_helm_repository_keeps_two_hour_confirmation():
    objects = [resource(kind="HelmRepository")]
    assert held(119, objects, hold_seconds=flux.STALE_HOLD)["items"] == []
    assert held(120, objects, hold_seconds=flux.STALE_HOLD)["items"] == objects


def test_disappeared_member_does_not_keep_episode_for_later_reappearance():
    first = held(59)
    absent = run(60, [], first["eps"])
    assert absent["eps"] == {}
    assert run(61, previous=absent["eps"])["items"] == []


def test_stale_helper_snapshot_cannot_accumulate_hour_from_fresh_transport():
    result = None
    for minute in range(61):
        result = run(minute, previous=result["eps"] if result else None, sample_at=START.timestamp())
        assert result["items"] == []
    assert not result["_complete"] and result["eps"]["Kustomization|demo/apps"]["held"] == 0


def test_regressing_helper_timestamp_restarts_confirmation():
    first = held(59)
    for ep in first["eps"].values():
        ep["sample"] = (START + timedelta(minutes=59)).timestamp()
    result = run(60, previous=first["eps"], sample_at=(START + timedelta(minutes=58)).timestamp())
    assert result["items"] == []


def test_corrupt_persisted_episode_cannot_inherit_old_since():
    prior = {"Kustomization|demo/apps": {"since": START.isoformat(), "last": "broken"}}
    assert run(60, previous=prior)["items"] == []


def snapshots(minutes, until, objects=None, previous=None, start=0, **kwargs):
    """Reports every minute, helper snapshots at the given minutes: the first minute that qualifies."""
    state = previous
    for minute in range(start, until + 1):
        taken = max(m for m in minutes if m <= minute)
        result = run(minute, objects(taken) if objects else None, state,
                     sample_at=(START + timedelta(minutes=taken)).timestamp(), **kwargs)
        state = result["eps"]
        if result["items"]:
            return minute
    return None


def test_frequent_snapshots_qualify_after_the_hour_as_before():
    assert snapshots(range(0, 200, 5), 199) == 60
    # one or two passes lost to a restart of the API server do not start the hour over
    assert snapshots([m for m in range(0, 200, 5) if m not in (20, 25)], 199) == 60


def test_two_hourly_snapshots_are_not_an_hour_of_downtime():
    # the false alert: DependencyNotReady for an instant at two full passes, an hour apart
    def seen(taken):
        return [resource(ready=taken >= 120, reason="DependencyNotReady")]
    assert snapshots(range(0, 600, 60), 599, seen) is None


@pytest.mark.parametrize("step_min, hold, expected", [(60, flux.DOWN_HOLD, 120), (61, flux.DOWN_HOLD, 122),
                                                      (60, flux.STALE_HOLD, 120), (120, flux.DOWN_HOLD, 240)])
def test_lasting_failure_still_arrives_where_the_quick_pass_does_not_work(step_min, hold, expected):
    assert snapshots(range(0, 900, step_min), 899, hold_seconds=hold) == expected


def test_gap_counts_for_half_of_the_hold_at_most():
    # broken for 35 minutes, the API server is away for an hour, still broken
    assert snapshots([*range(0, 40, 5), 95, 100], 200) == 95
    assert snapshots([*range(0, 25, 5), 85, 90, 95, 100], 200) == 95
    # nobody looked for longer than a snapshot stays valid: the hour starts over
    late = [*range(0, 55, 5), *range(300, 400, 5)]
    assert snapshots(late, 399) == 360


def test_unknown_reports_keep_the_snapshot_count_but_say_nothing():
    first = run(0, sample_at=START.timestamp())
    lost = run(3, previous=first["eps"], observed=False, reset=True, sample_at=START.timestamp())
    assert lost["eps"] == first["eps"] and lost["items"] == [] and not lost["_complete"]
    old = run(200, previous=first["eps"], sample_at=START.timestamp())
    assert old["eps"] == first["eps"] and old["items"] == [] and not old["_complete"]


def test_snapshot_age_is_taken_by_the_clock_of_the_node():
    skew = 5 * 3600
    kwargs = {"sample_at": START.timestamp() - skew, "clock": START.timestamp() - skew + 60}
    assert run(1, **kwargs)["raw"] == 1
    assert run(1, sample_at=START.timestamp() - skew)["raw"] == 0


def test_switch_between_reports_and_snapshots_starts_over():
    legacy = held(59)
    assert run(60, previous=legacy["eps"], sample_at=(START + timedelta(minutes=60)).timestamp())["items"] == []
    sampled = run(0, sample_at=START.timestamp())
    sampled["eps"]["Kustomization|demo/apps"]["last"] = (START + timedelta(minutes=59)).isoformat()
    assert run(60, previous=sampled["eps"])["items"] == []


@pytest.mark.parametrize("report", [{}, {"extras": None}, {"extras": {"kube-flux": []}},
                                    {"extras": {"kube-flux": {"v": 2, "ts": 5}}},
                                    {"extras": {"kube-flux": {"v": 1, "ts": "x"}}}, {"flux_ts": 5}])
def test_helper_without_a_snapshot_time_keeps_the_old_contract(report):
    assert flux.snapshot_at(report) is None


def test_snapshot_time_comes_from_the_block_of_the_helper():
    assert flux.snapshot_at({"extras": {"kube-flux": {"v": 1, "ts": 1766400000}}}) == 1766400000


@pytest.mark.parametrize("jump", [10, 60, 100])
def test_node_clock_jump_adds_no_hold(jump):
    """Часы узла ушли вперед: разрыв между снимками больше, чем панель на самом деле ждала."""
    state, first = None, None
    for minute in range(90):
        taken = minute // 5 * 5 + (jump if minute >= 35 else 0)
        stamp = (START + timedelta(minutes=taken)).timestamp()
        clock = (START + timedelta(minutes=minute + (jump if minute >= 35 else 0))).timestamp()
        result = run(minute, previous=state, sample_at=stamp, clock=clock)
        state = result["eps"]
        if result["items"] and first is None:
            first = minute
    assert first == 60


def test_late_reports_do_not_slow_the_count_down():
    # снимки каждые 5 минут, отчеты о них приходят то сразу, то через полторы минуты
    state = None
    for n in range(13):
        result = flux.step(state, [resource()], START + timedelta(minutes=5 * n, seconds=90 * (n % 2)),
                           sample_at=(START + timedelta(minutes=5 * n)).timestamp())
        state = result["eps"]
    assert result["items"] == [resource()]
