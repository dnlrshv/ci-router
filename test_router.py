import datetime as dt
import pathlib

import pytest

import router
from router import HOSTED, SELF, Budget, Lane, Pressure, Usage, allowance, decide, fast_slots, slots_value

UTC = dt.timezone.utc
BUDGET = Budget(cap_minutes=2700, hard_stop_minutes=2300, burst_minutes=300,
                macos_multiplier=10, priority_step=0.1)


def lane(**kw):
    base = dict(repo="o/r", name="l", variable="V", self_hosted_labels=("self-hosted", "x"),
                hosted_labels=("ubuntu-latest",), mode="overflow", priority=1,
                on_queued_jobs=2, on_wait_minutes=10, off_idle_runners=2)
    base.update(kw)
    return Lane(**base)


def usage(minutes, net=0.0):
    return Usage(metered_minutes=minutes, net_amount=net, by_repo={})


JAM = Pressure(online_runners=4, idle_runners=0, queued_jobs=5, oldest_wait_minutes=30)
CALM = Pressure(online_runners=4, idle_runners=3, queued_jobs=0, oldest_wait_minutes=0)
MID = dt.datetime(2026, 11, 16, tzinfo=UTC)  # 50% of November


def test_allowance_paces_linearly_and_caps_at_hard_stop():
    start = dt.datetime(2026, 11, 1, tzinfo=UTC)
    assert allowance(BUDGET, start, 1) == pytest.approx(300)
    assert allowance(BUDGET, MID, 1) == pytest.approx(2700 * 0.5 + 300)
    end = dt.datetime(2026, 11, 30, 23, 59, tzinfo=UTC)
    assert allowance(BUDGET, end, 1) == pytest.approx(2300)


def test_lower_priority_gets_smaller_allowance():
    assert allowance(BUDGET, MID, 3) == pytest.approx(allowance(BUDGET, MID, 1) * 0.8)


def test_jam_under_budget_goes_hosted():
    assert decide(lane(), usage(100), JAM, False, BUDGET, MID)[0] == HOSTED


def test_no_pressure_stays_self_hosted():
    assert decide(lane(), usage(100), CALM, False, BUDGET, MID)[0] == SELF


def test_over_pace_stays_self_hosted_even_when_jammed():
    assert decide(lane(), usage(1700), JAM, False, BUDGET, MID)[0] == SELF


def test_hard_stop_wins_at_month_end():
    end = dt.datetime(2026, 11, 30, 23, tzinfo=UTC)
    assert decide(lane(), usage(2300), JAM, True, BUDGET, end)[0] == SELF


def test_zero_hard_stop_disables_hosted_for_every_mode():
    off = Budget(cap_minutes=2700, hard_stop_minutes=0, burst_minutes=300,
                 macos_multiplier=10, priority_step=0.1)
    assert allowance(off, MID, 1) == 0
    for mode in ("overflow", "prefer_hosted"):
        for held in (False, True):
            assert decide(lane(mode=mode), usage(0), JAM, held, off, MID)[0] == SELF


def test_any_net_billing_forces_self_hosted():
    assert decide(lane(), usage(10, net=0.01), JAM, False, BUDGET, MID)[0] == SELF


def test_unreadable_inputs_fail_safe():
    assert decide(lane(), None, JAM, False, BUDGET, MID)[0] == SELF
    assert decide(lane(), usage(10), None, False, BUDGET, MID)[0] == SELF


def test_hysteresis_holds_until_enough_idle():
    one_idle = Pressure(4, 1, 0, 0)
    assert decide(lane(), usage(10), one_idle, True, BUDGET, MID)[0] == HOSTED
    assert decide(lane(), usage(10), CALM, True, BUDGET, MID)[0] == SELF


def test_long_wait_alone_is_pressure():
    p = Pressure(online_runners=2, idle_runners=0, queued_jobs=1, oldest_wait_minutes=15)
    assert decide(lane(), usage(10), p, False, BUDGET, MID)[0] == HOSTED


def test_prefer_hosted_needs_only_budget():
    assert decide(lane(mode="prefer_hosted"), usage(10), None, False, BUDGET, MID)[0] == HOSTED
    assert decide(lane(mode="prefer_hosted"), usage(2299), None, False, BUDGET,
                  dt.datetime(2026, 11, 30, tzinfo=UTC))[0] == HOSTED
    assert decide(lane(mode="prefer_hosted"), usage(2300), None, False, BUDGET,
                  dt.datetime(2026, 11, 30, tzinfo=UTC))[0] == SELF


def test_shipped_config_loads(monkeypatch):
    monkeypatch.delenv("ROUTER_CONFIG", raising=False)
    cfg = router.load_config(str(pathlib.Path(router.__file__).with_name("config.example.toml")))
    assert cfg.lanes and all(lane.self_hosted_labels[0] == "self-hosted" for lane in cfg.lanes)
    assert cfg.budget.hard_stop_minutes <= cfg.budget.cap_minutes


def test_env_config_wins(monkeypatch):
    text = pathlib.Path(router.__file__).with_name("config.example.toml").read_text()
    monkeypatch.setenv("ROUTER_CONFIG", text.replace("cap_minutes = 2700", "cap_minutes = 2600"))
    assert router.load_config("does-not-exist.toml").budget.cap_minutes == 2600


def test_fast_pool_names_one_slot_per_idle_fast_runner():
    ln = lane(mode="fast_pool", fast_labels=("self-hosted", "fast"), fast_min_idle=1, fast_max_slots=6)
    assert fast_slots(ln, Pressure(3, 3, 0, 0))[0] == 3
    assert fast_slots(ln, Pressure(3, 1, 0, 0))[0] == 1
    assert fast_slots(ln, Pressure(3, 3, 1, 5))[0] == 0  # anything queued there => none
    assert fast_slots(ln, Pressure(9, 9, 0, 0))[0] == 6  # capped
    assert fast_slots(ln, None)[0] == 0
    assert slots_value(3) == ",1,2,3," and slots_value(0) == "none"


def test_fast_pool_requires_self_hosted_fast_labels(tmp_path, monkeypatch):
    monkeypatch.delenv("ROUTER_CONFIG", raising=False)
    cfg = tmp_path / "c.toml"
    cfg.write_text(
        'owner = "o"\n[budget]\ncap_minutes = 10\nhard_stop_minutes = 5\n'
        '[[lanes]]\nrepo = "o/r"\nname = "s"\nvariable = "V"\n'
        'self_hosted_labels = ["self-hosted", "x"]\nmode = "fast_pool"\n'
        'fast_labels = ["ubuntu-latest"]\n'
    )
    with pytest.raises(ValueError):
        router.load_config(str(cfg))


def test_storage_projection_warns_before_the_included_pool_runs_out():
    st = router.Storage(included_gb=2.0, warn_fraction=0.75)
    # November: 30 days -> 1440 GBh pool; at mid-month 600 GBh projects to 1200 (>= 1080) => warn.
    warn, line = router.storage_check(st, router.Usage(0, 0, {}, storage_gbh=600), MID)
    assert warn and "projected 1200 of 1440" in line
    assert not router.storage_check(st, router.Usage(0, 0, {}, storage_gbh=400), MID)[0]


def test_storage_does_not_extrapolate_wildly_on_day_one():
    st = router.Storage()
    early = dt.datetime(2026, 11, 1, 1, tzinfo=UTC)
    assert not router.storage_check(st, router.Usage(0, 0, {}, storage_gbh=20), early)[0]


def test_read_usage_splits_minutes_and_storage():
    class GH:
        def get(self, path, **params):
            if path.startswith("/repos/"):
                return {"private": not path.endswith("/pub")}
            return {"usageItems": [
                {"product": "actions", "unitType": "Minutes", "sku": "actions_linux",
                 "quantity": 100, "repositoryName": "priv"},
                {"product": "actions", "unitType": "GigabyteHours", "sku": "actions_storage",
                 "quantity": 30, "repositoryName": "priv"},
                {"product": "actions", "unitType": "GigabyteHours", "sku": "actions_storage",
                 "quantity": 99, "repositoryName": "pub"},
            ]}

    got = router.read_usage(GH(), "o", MID, 10)
    assert got.metered_minutes == 100 and got.storage_gbh == 30
    assert got.storage_by_repo == {"priv": 30}


def test_storage_section_is_optional_and_overridable(monkeypatch):
    text = pathlib.Path(router.__file__).with_name("config.example.toml").read_text()
    monkeypatch.setenv("ROUTER_CONFIG", text)
    assert router.load_config(None).storage == router.Storage()
    monkeypatch.setenv("ROUTER_CONFIG", text + "\n[storage]\nincluded_gb = 50\n")
    assert router.load_config(None).storage.included_gb == 50


class _Err(router.urllib.error.HTTPError):
    def __init__(self, code):
        super().__init__("u", code, "x", {}, None)


def test_pressure_failure_after_reading_hosted_value_updates_it_back():
    """#4368 review: a hosted value must not survive a failed lane read."""
    calls = []
    cfg_lane = lane(variable="V", self_hosted_labels=("self-hosted", "x"))

    class GH:
        def get(self, path, **params):
            if path.endswith("/actions/variables/V"):
                return {"value": router.labels_json(("ubuntu-latest",))}
            raise TimeoutError("pressure read timed out")

        def request(self, method, path, body=None):
            calls.append((method, path, body["value"]))

    cfg = router.Config(owner="o", budget=BUDGET, lanes=(cfg_lane,))
    rc = router.run(cfg, GH(), apply=True, now=MID, quiet=True,
                    billing=type("B", (), {"get": lambda self, p, **k: {"usageItems": []}})())
    assert rc == 1  # the read failure is reported
    assert calls == [("PATCH", "/repos/o/r/actions/variables/V", router.labels_json(cfg_lane.self_hosted_labels))]


def test_write_variable_corrects_a_wrong_exists_guess():
    seen = []

    class GH:
        def __init__(self, fail):
            self.fail = fail

        def request(self, method, path, body=None):
            seen.append(method)
            if method in self.fail:
                raise _Err(self.fail[method])

    router.write_variable(GH({"POST": 409}), "o/r", "V", "x", exists=False)
    assert seen == ["POST", "PATCH"]
    seen.clear()
    router.write_variable(GH({"PATCH": 404}), "o/r", "V", "x", exists=True)
    assert seen == ["PATCH", "POST"]
    seen.clear()
    with pytest.raises(router.urllib.error.HTTPError):
        router.write_variable(GH({"PATCH": 500}), "o/r", "V", "x", exists=True)
