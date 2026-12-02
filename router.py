#!/usr/bin/env python3
"""CI capacity router: decide per repo/lane whether new CI jobs may use GitHub-hosted runners.

One run = one decision pass:
  1. Read account billing usage for the current month (shared included-minutes pool).
  2. Compute the paced allowance (cap * month fraction + burst, never above the hard stop).
  3. For every configured lane, measure self-hosted pressure (idle runners, queued jobs, oldest wait).
  4. Write the lane's routing variable in its repo: hosted labels or the self-hosted labels.

Fail-safe: any error reading billing => every lane routes self-hosted. Workflows default to
self-hosted when the variable is missing, so a dead router can only ever cost speed, not money.

Stdlib only (runs on a bare ubuntu-latest image). Auth: GH_TOKEN env var.
"""

from __future__ import annotations

import argparse
import calendar
import dataclasses
import datetime as dt
import json
import os
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

API = "https://api.github.com"
HOSTED = "hosted"
SELF = "self-hosted"
FAST = "fast-pool"


# --------------------------------------------------------------------------- config


@dataclasses.dataclass(frozen=True)
class Budget:
    cap_minutes: float
    hard_stop_minutes: float
    burst_minutes: float
    macos_multiplier: float
    priority_step: float  # each lower priority tier loses this fraction of the allowance


@dataclasses.dataclass(frozen=True)
class Lane:
    repo: str
    name: str
    variable: str
    self_hosted_labels: tuple[str, ...]
    hosted_labels: tuple[str, ...]
    # "overflow" (hosted only under pressure) | "prefer_hosted" (whenever budget allows) |
    # "fast_pool" (no hosted minutes: pick the fast self-hosted pool while it has idle runners)
    mode: str
    priority: int
    on_queued_jobs: int  # pressure if at least this many jobs wait for the lane ...
    on_wait_minutes: float  # ... or the oldest waiting job has waited this long
    off_idle_runners: int  # release back to self-hosted once this many lane runners are idle
    fast_labels: tuple[str, ...] = ()  # fast_pool only: labels identifying the fast pool
    fast_min_idle: int = 1  # fast_pool only: idle fast runners needed to route any slot
    fast_max_slots: int = 6  # fast_pool only: highest slot number ever written


@dataclasses.dataclass(frozen=True)
class Storage:
    # Actions artifact storage is billed as GB-hours averaged over the month and shared by every
    # private repo (Pro includes 2 GB). With a $0 budget, going over blocks artifact uploads.
    included_gb: float = 2.0
    warn_fraction: float = 0.75  # warn once the month is projected past this share of the pool


@dataclasses.dataclass(frozen=True)
class Config:
    owner: str
    budget: Budget
    lanes: tuple[Lane, ...]
    storage: Storage = Storage()


def load_config(path: str | None) -> Config:
    """Config from ROUTER_CONFIG (TOML text, kept in a secret so repo names stay private) or a file."""
    text = os.environ.get("ROUTER_CONFIG")
    if text:
        raw = tomllib.loads(text)
    else:
        with open(path or "config.toml", "rb") as fh:
            raw = tomllib.load(fh)
    b = raw["budget"]
    budget = Budget(
        cap_minutes=float(b["cap_minutes"]),
        hard_stop_minutes=float(b["hard_stop_minutes"]),
        burst_minutes=float(b.get("burst_minutes", 0)),
        macos_multiplier=float(b.get("macos_multiplier", 10)),
        priority_step=float(b.get("priority_step", 0.1)),
    )
    if budget.hard_stop_minutes > budget.cap_minutes:
        raise ValueError("hard_stop_minutes must be <= cap_minutes")
    defaults = raw.get("lane_defaults", {})
    lanes = []
    for item in raw["lanes"]:
        merged = {**defaults, **item}
        lanes.append(
            Lane(
                repo=merged["repo"],
                name=merged["name"],
                variable=merged["variable"],
                self_hosted_labels=tuple(merged["self_hosted_labels"]),
                hosted_labels=tuple(merged.get("hosted_labels", ["ubuntu-latest"])),
                mode=merged.get("mode", "overflow"),
                priority=int(merged.get("priority", 1)),
                on_queued_jobs=int(merged.get("on_queued_jobs", 2)),
                on_wait_minutes=float(merged.get("on_wait_minutes", 10)),
                off_idle_runners=int(merged.get("off_idle_runners", 2)),
                fast_labels=tuple(merged.get("fast_labels", ())),
                fast_min_idle=int(merged.get("fast_min_idle", 1)),
                fast_max_slots=int(merged.get("fast_max_slots", 6)),
            )
        )
        lane = lanes[-1]
        if lane.mode not in ("overflow", "prefer_hosted", "fast_pool"):
            raise ValueError(f"lane {lane.name}: unknown mode {lane.mode}")
        if lane.mode == "fast_pool" and (
            not lane.fast_labels or lane.fast_labels[0] != "self-hosted"
        ):
            raise ValueError(f"lane {lane.name}: fast_pool needs self-hosted fast_labels")
    st = raw.get("storage", {})
    storage = Storage(
        included_gb=float(st.get("included_gb", Storage.included_gb)),
        warn_fraction=float(st.get("warn_fraction", Storage.warn_fraction)),
    )
    return Config(owner=raw["owner"], budget=budget, lanes=tuple(lanes), storage=storage)


# --------------------------------------------------------------------------- github io


class GitHub:
    def __init__(self, token: str) -> None:
        self.token = token

    def request(self, method: str, path: str, body: dict | None = None) -> Any:
        url = path if path.startswith("http") else API + path
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        req.add_header("User-Agent", "ci-capacity-router")
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = resp.read()
        return json.loads(payload) if payload else None

    def get(self, path: str, **params: Any) -> Any:
        if params:
            path = f"{path}?{urllib.parse.urlencode(params)}"
        return self.request("GET", path)


@dataclasses.dataclass(frozen=True)
class Usage:
    metered_minutes: float  # private-repo minutes, macOS weighted
    net_amount: float  # dollars billed beyond the included pool (>0 => already over)
    by_repo: dict[str, float]
    storage_gbh: float = 0.0  # private-repo Actions storage this month, GB-hours
    storage_by_repo: dict[str, float] = dataclasses.field(default_factory=dict)


def read_usage(gh: GitHub, owner: str, now: dt.datetime, macos_multiplier: float) -> Usage:
    """Sum this month's Actions minutes for private repos (public repos are free)."""
    data = gh.get(f"/users/{owner}/settings/billing/usage", year=now.year, month=now.month)
    visibility: dict[str, bool] = {}
    by_repo: dict[str, float] = {}
    storage: dict[str, float] = {}
    net = 0.0
    for item in data.get("usageItems", []):
        if item.get("product", "").lower() != "actions":
            continue
        net += float(item.get("netAmount") or 0)
        unit = item.get("unitType", "").lower()
        if unit not in ("minutes", "gigabytehours"):
            continue
        repo = item.get("repositoryName") or ""
        if repo not in visibility:
            try:
                visibility[repo] = bool(gh.get(f"/repos/{owner}/{repo}")["private"])
            except urllib.error.HTTPError:
                visibility[repo] = True  # unknown => count it (conservative)
        if not visibility[repo]:
            continue
        qty = float(item.get("quantity") or 0)
        if unit == "gigabytehours":
            storage[repo] = storage.get(repo, 0.0) + qty
            continue
        if "macos" in item.get("sku", "").lower():
            qty *= macos_multiplier
        by_repo[repo] = by_repo.get(repo, 0.0) + qty
    return Usage(
        metered_minutes=sum(by_repo.values()),
        net_amount=net,
        by_repo=by_repo,
        storage_gbh=sum(storage.values()),
        storage_by_repo=storage,
    )


@dataclasses.dataclass(frozen=True)
class Pressure:
    online_runners: int
    idle_runners: int
    queued_jobs: int
    oldest_wait_minutes: float


def _matches(job_labels: list[str], lane_labels: tuple[str, ...]) -> bool:
    return {x.lower() for x in job_labels} == {x.lower() for x in lane_labels}


def read_pressure(
    gh: GitHub, lane: Lane, now: dt.datetime, labels: tuple[str, ...] | None = None
) -> Pressure:
    labels = labels or lane.self_hosted_labels
    owner_repo = f"/repos/{lane.repo}"
    runners = gh.get(f"{owner_repo}/actions/runners", per_page=100).get("runners", [])
    want = {x.lower() for x in labels}
    lane_runners = [
        r for r in runners if want <= {lab["name"].lower() for lab in r.get("labels", [])}
    ]
    online = [r for r in lane_runners if r.get("status") == "online"]
    idle = [r for r in online if not r.get("busy")]

    since = (now - dt.timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    queued, oldest = 0, 0.0
    seen: set[int] = set()
    for status in ("queued", "in_progress"):
        runs = gh.get(
            f"{owner_repo}/actions/runs", status=status, per_page=50, created=f">={since}"
        ).get("workflow_runs", [])
        for run in runs:
            if run["id"] in seen:
                continue
            seen.add(run["id"])
            jobs = gh.get(f"{owner_repo}/actions/runs/{run['id']}/jobs", per_page=100)
            for job in jobs.get("jobs", []):
                if job.get("status") != "queued" or not _matches(job.get("labels", []), labels):
                    continue
                queued += 1
                created = dt.datetime.fromisoformat(job["created_at"].replace("Z", "+00:00"))
                oldest = max(oldest, (now - created).total_seconds() / 60)
    return Pressure(len(online), len(idle), queued, round(oldest, 1))


def read_variable(gh: GitHub, repo: str, name: str) -> str | None:
    try:
        return gh.get(f"/repos/{repo}/actions/variables/{name}")["value"]
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def write_variable(gh: GitHub, repo: str, name: str, value: str, exists: bool) -> None:
    """Update or create, correcting a wrong guess either way.

    A stale or unknown `exists` must never leave the old value in place: that is how a failed
    lane read could keep a hosted value alive (create -> 409 "already exists").
    """
    update = ("PATCH", f"/repos/{repo}/actions/variables/{name}", {"name": name, "value": value})
    create = ("POST", f"/repos/{repo}/actions/variables", {"name": name, "value": value})
    first, fallback, retry_on = (update, create, 404) if exists else (create, update, (409, 422))
    try:
        gh.request(*first)
    except urllib.error.HTTPError as exc:
        codes = retry_on if isinstance(retry_on, tuple) else (retry_on,)
        if exc.code not in codes:
            raise
        gh.request(*fallback)


# --------------------------------------------------------------------------- pure decisions


def month_fraction(now: dt.datetime) -> float:
    days = calendar.monthrange(now.year, now.month)[1]
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return min(1.0, (now - start).total_seconds() / (days * 86400))


def storage_check(storage: Storage, usage: Usage, now: dt.datetime) -> tuple[bool, str]:
    """Project this month's storage GB-hours to month end against the included pool."""
    days = calendar.monthrange(now.year, now.month)[1]
    pool = storage.included_gb * days * 24
    # Billing lags; before a day of data the projection is noise, so do not extrapolate yet.
    fraction = max(month_fraction(now), 1 / days)
    projected = usage.storage_gbh / fraction
    warn = projected >= storage.warn_fraction * pool
    return warn, (
        f"storage: {usage.storage_gbh:.0f} GBh so far, projected {projected:.0f} of {pool:.0f} GBh "
        f"({storage.included_gb:g} GB included; warn at {storage.warn_fraction:.0%})"
    )


def allowance(budget: Budget, now: dt.datetime, priority: int) -> float:
    """Minutes that may have been used by now for a lane of this priority to still go hosted."""
    paced = budget.cap_minutes * month_fraction(now) + budget.burst_minutes
    tier_factor = max(0.0, 1.0 - budget.priority_step * (priority - 1))
    return min(budget.hard_stop_minutes, paced) * tier_factor


def decide(
    lane: Lane,
    usage: Usage | None,
    pressure: Pressure | None,
    current_hosted: bool,
    budget: Budget,
    now: dt.datetime,
) -> tuple[str, str]:
    """Return (HOSTED|SELF, reason). Pure function — all IO happens outside."""
    if usage is None:
        return SELF, "billing unreadable (fail-safe)"
    if usage.net_amount > 0:
        return SELF, f"already billed ${usage.net_amount:.2f} beyond included minutes"
    limit = allowance(budget, now, lane.priority)
    if usage.metered_minutes >= limit:
        return SELF, f"budget: used {usage.metered_minutes:.0f} >= allowance {limit:.0f}"
    if lane.mode == "prefer_hosted":
        return HOSTED, f"prefer_hosted, used {usage.metered_minutes:.0f} < {limit:.0f}"
    if pressure is None:
        return SELF, "pressure unreadable (fail-safe)"
    if current_hosted:
        if pressure.idle_runners >= lane.off_idle_runners:
            return SELF, f"released: {pressure.idle_runners} idle runners"
        return HOSTED, f"holding: only {pressure.idle_runners} idle runners"
    jammed = pressure.idle_runners == 0 and (
        pressure.queued_jobs >= lane.on_queued_jobs
        or pressure.oldest_wait_minutes >= lane.on_wait_minutes
    )
    if jammed:
        return HOSTED, (
            f"pressure: 0 idle, {pressure.queued_jobs} queued, "
            f"oldest {pressure.oldest_wait_minutes:.0f} min"
        )
    return SELF, (
        f"no pressure: {pressure.idle_runners} idle, {pressure.queued_jobs} queued"
    )


def fast_slots(lane: Lane, fast: Pressure | None) -> tuple[int, str]:
    """fast_pool lanes never use hosted minutes: how many shards may take the fast pool.

    The workflow owns both label lists; the variable only names slot numbers
    (",1,2,3,"), one per idle fast runner, so no shard waits for a busy fast pool.
    """
    if fast is None:
        return 0, "fast pool unreadable (fail-safe: general pool)"
    if fast.queued_jobs or fast.idle_runners < lane.fast_min_idle:
        return 0, f"fast pool busy: {fast.idle_runners} idle, {fast.queued_jobs} queued"
    n = min(fast.idle_runners, lane.fast_max_slots)
    return n, f"fast pool free: {fast.idle_runners} idle, 0 queued -> {n} slot(s)"


def slots_value(n: int) -> str:
    """',1,2,3,' for n=3; 'none' for 0 (repo variables cannot be empty)."""
    return "," + ",".join(str(i) for i in range(1, n + 1)) + "," if n else "none"


def labels_json(labels: tuple[str, ...]) -> str:
    return json.dumps(list(labels), separators=(",", ":"))


# --------------------------------------------------------------------------- main


def run(
    config: Config,
    gh: GitHub,
    apply: bool,
    now: dt.datetime,
    quiet: bool,
    billing: GitHub | None = None,
) -> int:
    try:
        usage: Usage | None = read_usage(
            billing or gh, config.owner, now, config.budget.macos_multiplier
        )
    except Exception as exc:  # noqa: BLE001 — any failure => fail-safe self-hosted
        print(f"::warning::billing read failed: {type(exc).__name__}: {exc}")
        usage = None
    if usage is not None:
        print(
            f"usage: {usage.metered_minutes:.0f} metered min this month "
            f"(month {month_fraction(now):.0%} elapsed, cap {config.budget.cap_minutes:.0f}, "
            f"hard stop {config.budget.hard_stop_minutes:.0f}, net ${usage.net_amount:.2f})"
        )
        if not quiet:
            for repo, mins in sorted(usage.by_repo.items()):
                print(f"  {repo}: {mins:.0f}")
        # Report-only: storage never changes routing, it only warns before uploads get blocked.
        warn, line = storage_check(config.storage, usage, now)
        print(f"::warning::{line} -- shorten artifact retention" if warn else line)
        if warn and not quiet:
            for repo, gbh in sorted(usage.storage_by_repo.items(), key=lambda kv: -kv[1]):
                print(f"  {repo}: {gbh:.0f} GBh")
    errors = 0
    for i, lane in enumerate(config.lanes):
        label = lane.name if not quiet else f"lane{i + 1}"
        hosted_value = labels_json(lane.hosted_labels)
        self_value = labels_json(lane.self_hosted_labels)
        fast_value = labels_json(lane.fast_labels)
        current: str | None = None
        current_known = False
        try:
            current = read_variable(gh, lane.repo, lane.variable)
            current_known = True
            if lane.mode == "fast_pool":
                n, reason = fast_slots(lane, read_pressure(gh, lane, now, lane.fast_labels))
                choice, fast_value = (FAST if n else SELF), slots_value(n)
                self_value = slots_value(0)
            else:
                pressure = None
                if lane.mode == "overflow":
                    pressure = read_pressure(gh, lane, now)
                choice, reason = decide(
                    lane, usage, pressure, current == hosted_value, config.budget, now
                )
        except Exception as exc:  # noqa: BLE001
            errors += 1
            print(f"::warning::{label}: read failed ({type(exc).__name__}); forcing self-hosted")
            # Keep a value that WAS read: forcing self-hosted must update it, not try to create it.
            choice, reason = SELF, "lane read failed (fail-safe)"
        target = {HOSTED: hosted_value, FAST: fast_value}.get(choice, self_value)
        changed = current != target
        verb = ("SET" if apply else "WOULD SET") if changed else "keep"
        print(f"{label}: {choice:<11} {verb:<9} | {reason}")
        if apply and changed:
            try:
                # Unknown state => assume it exists; write_variable falls back to create on 404.
                exists = current is not None or not current_known
                write_variable(gh, lane.repo, lane.variable, target, exists=exists)
            except Exception as exc:  # noqa: BLE001
                errors += 1
                print(f"::error::{label}: variable write failed ({type(exc).__name__})")
    return 1 if errors else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default=os.path.join(os.path.dirname(__file__), "config.toml"),
                    help="TOML file; ignored when the ROUTER_CONFIG env var holds the config text")
    ap.add_argument("--apply", action="store_true", help="write variables (default: dry run)")
    ap.add_argument("--quiet", action="store_true", help="no repo/lane names in output")
    args = ap.parse_args(argv)
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        print("GH_TOKEN is required", file=sys.stderr)
        return 2
    # Billing usage of a personal account needs a user token (fine-grained PAT, Plan: read);
    # repo operations can use a GitHub App installation token. Unset => GH_TOKEN for both.
    billing_token = os.environ.get("GH_BILLING_TOKEN") or token
    config = load_config(args.config)
    now = dt.datetime.now(dt.timezone.utc)
    return run(config, GitHub(token), args.apply, now, args.quiet, GitHub(billing_token))


if __name__ == "__main__":
    sys.exit(main())
