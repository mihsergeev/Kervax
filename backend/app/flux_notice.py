"""Continuous, per-object confirmation before a Flux failure deserves a notice.

Persist ``eps`` on every evaluation, including unknown observations. The caller
owns delivery and recovery: a zero level here must never manufacture a recovery
for a notice that was not sent. ``_complete=False`` cannot confirm recovery.
"""
from datetime import datetime, timezone
from math import isfinite

DOWN_HOLD = 60 * 60
STALE_HOLD = 2 * 60 * 60
MAX_GAP = 120
# Helper kubeexpiry-setup reads Ready every 5 minutes, and with the full pass at least hourly.
BLOCK = "kube-flux"  # extras block with the time of the last good read (helper 0.7+)
SAMPLE_GAP = 15 * 60  # snapshots this close are continuous observation: two missed passes
MAX_SOURCE_AGE = 150 * 60  # even the hourly pass has missed two reads: nothing is known now
LOST = 60 * 60  # not read for longer: the quick unit fails too (LOST_MAX of the helper)
UNIT = "kervax-kube-flux.service"
TRANSIENT = frozenset({"Progressing", "Reconciling", "ProgressingWithRetry", "Unknown"})


def identity(item: dict) -> str:
    return f"{item['kind']}|{item['where']}"


def _date(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def _timestamp(value) -> float | None:
    try:
        if isinstance(value, bool):
            return None
        number = float(value)
        return number if isfinite(number) and number > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def snapshot_at(report: dict) -> float | None:
    """When the helper read Flux on the node, by the node's clock. None: a helper before 0.7.

    Known limitation: the agent reads this block a moment before the Flux list, so one report may
    carry a new list with the time of the previous one. The next report puts it right.
    """
    extras = report.get("extras")
    block = extras.get(BLOCK) if isinstance(extras, dict) else None
    if not isinstance(block, dict) or block.get("v") != 1:
        return None
    return _timestamp(block.get("ts"))


def lost_since(report: dict, ref: float) -> float | None:
    """Time of the last good read when it was over an hour ago, by the node's clock ``ref``.

    The unit of the quick pass is "failed" only between two runs, and every run moves the time of
    its failure: the time of the last read stays put. Not for a node that saw no Flux objects, nor
    right after a boot, when the state is old because the node was off.
    """
    stamp = snapshot_at(report)
    up = _timestamp(report.get("uptime_seconds"))
    if stamp is None or not report.get("flux") or up is None:
        return None
    return stamp if ref - stamp > LOST and up > LOST else None


def _credit(gap: float, hold: float) -> float:
    """How much of the time between two failed snapshots counts as confirmed.

    Snapshots minutes apart: all of it. Further apart nobody saw what was between them,
    and a brief DependencyNotReady at both ends looks the same as an outage: such a gap
    gives at most half of the hold. One pair of rare snapshots is therefore never enough,
    a failure seen in three of them in a row is, so a node with hourly reads only still
    reports a lasting failure.
    """
    return gap if gap <= SAMPLE_GAP else min(gap, hold / 2)


def step(previous, items, now: datetime, *, hold_seconds: float = DOWN_HOLD,
         observed: bool = True, reset: bool = False, sample_at=None, clock=None) -> dict:
    """Return condition context for one alert kind's complete resource inventory.

    ``items`` includes healthy resources so a positive Ready can end an episode.
    Resource identity excludes changing reason/message: an ongoing failed rollout
    does not become a new incident on each retry. Existing transient reasons
    remain excluded; they neither start a failure nor prove positive recovery.

    The caller must pass report freshness/online status via ``observed`` and any
    report continuity break via ``reset``. Where the helper supplies the time of its
    snapshot, pass ``sample_at`` (and ``clock``, the node's time in the same report):
    fresh transport cannot refresh stale data. The hold is then counted over snapshots,
    see ``_credit``, not over reports, so a gap in reports or evaluations neither adds
    to it nor discards it. The node's clock may jump: a snapshot counts for no longer
    than the panel itself waited for it. Without ``sample_at`` the legacy contract only
    proves report freshness.
    """
    stamp = _timestamp(sample_at) if sample_at is not None else None
    old = previous if isinstance(previous, dict) and (stamp is not None or not reset) else {}
    ctx = {"eps": {}, "since": None, "sig": [], "items": [], "raw": 0,
           "_complete": False}
    if sample_at is not None and stamp is None:
        return ctx
    ref = _timestamp(clock) or now.timestamp()
    if not observed or not isinstance(items, list) or (
            stamp is not None and not -60 <= ref - stamp <= MAX_SOURCE_AGE):
        if stamp is not None:
            ctx["eps"] = {k: v for k, v in old.items() if isinstance(v, dict) and "sample" in v}
        return ctx

    complete = True
    inventory = {}
    for item in items:
        if (not isinstance(item, dict) or not isinstance(item.get("kind"), str)
                or not item["kind"] or not isinstance(item.get("where"), str)
                or not item["where"] or type(item.get("ready")) is not bool
                or any(item.get(field) is not None and not isinstance(item[field], str)
                       for field in ("reason", "message"))):
            complete = False
            continue
        key = identity(item)
        if key in inventory:
            complete = False
            inventory[key] = None  # contradictory/duplicate evidence is unknown
        else:
            inventory[key] = item

    starts = []
    for key, item in sorted(inventory.items()):
        if item is None or (not item["ready"] and item.get("reason") in TRANSIENT):
            complete = False
            continue
        if item["ready"]:
            continue
        ctx["raw"] += 1
        prior = old.get(key)
        prior = prior if isinstance(prior, dict) else {}
        since, last = _date(prior.get("since")), _date(prior.get("last"))
        prior_stamp = _timestamp(prior.get("sample"))
        continuous = since is not None and last is not None and since <= last <= now
        if stamp is None:
            continuous = (continuous and prior_stamp is None
                          and (now - last).total_seconds() <= MAX_GAP)
        else:
            continuous = (continuous and prior_stamp is not None
                          and 0 <= stamp - prior_stamp <= MAX_SOURCE_AGE)
        since = since if continuous else now
        episode = {"since": since.isoformat(), "last": now.isoformat()}
        held = (now - since).total_seconds()
        if stamp is not None:
            held, seen = 0, now  # seen: when the panel first got this snapshot
            if continuous:
                seen = _date(prior.get("seen")) or since
                gap, waited = stamp - prior_stamp, (now - seen).total_seconds()
                if gap > waited + MAX_GAP:  # more than a late report explains
                    gap = max(waited, 0)
                held = (_timestamp(prior.get("held")) or 0) + _credit(gap, hold_seconds)
                seen = seen if stamp == prior_stamp else now
            episode |= {"sample": stamp, "held": held, "seen": seen.isoformat()}
        ctx["eps"][key] = episode
        starts.append(since)
        if held >= max(hold_seconds, 0):
            ctx["sig"].append(key)
            ctx["items"].append(item)

    ctx["since"] = min(starts).isoformat() if starts else None
    # Another still-unconfirmed failure is not proof that Flux is healthy.
    ctx["_complete"] = complete and (not ctx["raw"] or bool(ctx["items"]))
    return ctx
