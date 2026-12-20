"""Tests for departure.py (road trip departure planning)."""

from datetime import datetime, timedelta, timezone

import pytest
import pytz

import departure as dep
from departure import (
    KwhPerPctLearner,
    plan_departure,
    parse_departure,
    estimate_soc,
    effective_kwh_per_pct,
    rate_limit_amps,
    update_accept_ratio,
)

SYD = pytz.timezone("Australia/Sydney")
NOW = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)   # 21:00 Sydney (AEDT)


def plan(**overrides):
    kwargs = dict(
        now=NOW,
        departure=NOW + timedelta(hours=10),
        soc=90.0,
        hold_soc=90.0,
        kwh_per_pct=1.0,
        voltage=230.0,
        max_amps=32.0,
        min_amps=6.0,
        fixed_power_w=7000.0,
        tz=SYD,
    )
    kwargs.update(overrides)
    return plan_departure(**kwargs)


# ---------------------------------------------------------------------------
# kWh per % learning
# ---------------------------------------------------------------------------

def feed(learner, start, minutes, power_w, socs):
    """Run the learner minute by minute; socs maps minute -> new SoC reading."""
    soc = None
    stamp = None
    for m in range(minutes + 1):
        now = start + timedelta(minutes=m)
        if m in socs:
            soc = socs[m]
            stamp = now
        learner.update(now, power_w, soc, stamp)


class TestLearner:
    def test_learns_from_3pct_rise(self):
        learner = KwhPerPctLearner()
        # 6 kW for 30 min = 3 kWh while SoC goes 50 -> 53
        feed(learner, NOW, 30, 6000, {0: 50.0, 30: 53.0})
        assert learner.kwh_per_pct == pytest.approx(1.0, rel=0.01)

    def test_no_sample_below_3pct(self):
        learner = KwhPerPctLearner()
        feed(learner, NOW, 20, 6000, {0: 50.0, 20: 52.0})
        assert learner.kwh_per_pct is None

    def test_ewma_smooths_new_samples(self):
        learner = KwhPerPctLearner(kwh_per_pct=1.0)
        # 2 kWh for 4% -> sample 0.5; EWMA alpha 0.3 -> 0.85
        feed(learner, NOW, 20, 6000, {0: 50.0, 20: 54.0})
        assert learner.kwh_per_pct == pytest.approx(0.85, rel=0.01)

    def test_noisy_soc_dip_does_not_reset(self):
        learner = KwhPerPctLearner()
        feed(learner, NOW, 30, 6000, {0: 50.0, 10: 49.7, 20: 51.5, 30: 53.0})
        assert learner.kwh_per_pct == pytest.approx(1.0, rel=0.01)

    def test_drive_resets_anchor(self):
        learner = KwhPerPctLearner()
        feed(learner, NOW, 10, 6000, {0: 60.0})
        # Car driven: SoC now much lower, then a fresh 3% rise from there
        feed(learner, NOW + timedelta(minutes=11), 30, 6000, {0: 40.0, 30: 43.0})
        assert learner.kwh_per_pct == pytest.approx(1.0, rel=0.01)

    def test_idle_resets_anchor(self):
        learner = KwhPerPctLearner()
        feed(learner, NOW, 10, 6000, {0: 50.0})
        # 30 min not charging, SoC reading changes (e.g. sensor catch-up)
        feed(learner, NOW + timedelta(minutes=11), 30, 0, {30: 55.0})
        assert learner.anchor_soc is None
        assert learner.kwh_per_pct is None

    def test_rejects_implausible_sample(self):
        learner = KwhPerPctLearner()
        # 3 kWh for 30% -> 0.1 kWh/% (below bounds)
        feed(learner, NOW, 30, 6000, {0: 40.0, 30: 70.0})
        assert learner.kwh_per_pct is None

    def test_energy_since_reading_resets_on_fresh_reading(self):
        learner = KwhPerPctLearner()
        feed(learner, NOW, 10, 6000, {0: 50.0})
        assert learner.energy_since_reading == pytest.approx(1.0, rel=0.01)
        learner.update(NOW + timedelta(minutes=11), 6000, 51.0, NOW + timedelta(minutes=11))
        assert learner.energy_since_reading == 0.0


class TestHelpers:
    def test_effective_kwh_per_pct_prefers_learned(self):
        assert effective_kwh_per_pct(0.8, 100) == 0.8

    def test_effective_kwh_per_pct_from_capacity(self):
        assert effective_kwh_per_pct(None, 90) == pytest.approx(1.0)

    def test_effective_kwh_per_pct_default(self):
        assert effective_kwh_per_pct(None, None) == dep.DEFAULT_KWH_PER_PCT

    def test_estimate_soc_dead_reckons(self):
        assert estimate_soc(90.0, 2.0, 1.0) == 92.0

    def test_estimate_soc_caps_at_100(self):
        assert estimate_soc(99.0, 5.0, 1.0) == 100.0

    def test_accept_ratio_tracks_taper(self):
        r = 1.0
        for _ in range(20):
            r = update_accept_ratio(r, 230 * 16 * 0.5, 230, 16)
        assert r == pytest.approx(0.5, abs=0.01)

    def test_rate_limit_ignores_small_change(self):
        assert rate_limit_amps(16.4, 16, None, NOW) == 16

    def test_rate_limit_delays_decrease(self):
        assert rate_limit_amps(10, 16, NOW - timedelta(minutes=2), NOW) == 16
        assert rate_limit_amps(10, 16, NOW - timedelta(minutes=6), NOW) == 10

    def test_rate_limit_allows_increase_immediately(self):
        assert rate_limit_amps(20, 16, NOW - timedelta(minutes=1), NOW) == 20


# ---------------------------------------------------------------------------
# Phase selection
# ---------------------------------------------------------------------------

class TestPhases:
    def test_waiting_when_more_than_24h_away(self):
        p = plan(soc=60.0, departure=NOW + timedelta(days=5))
        assert p.phase == "waiting"
        assert not p.wants_mandatory_charge

    def test_bulk_within_24h_below_hold(self):
        p = plan(soc=60.0, departure=NOW + timedelta(hours=20))
        assert p.phase == "bulk"

    def test_hold_at_hold_level(self):
        p = plan(soc=90.0, departure=NOW + timedelta(hours=10))
        assert p.phase == "hold"
        assert "Holding at 90%" in p.status

    def test_final_start_timing(self):
        # 10 kWh to go at 0.75 * 7360 W -> 1.81 h, plus 15 min buffer
        dep_time = NOW + timedelta(hours=10)
        p = plan(soc=90.0, departure=dep_time)
        expected = dep_time - timedelta(minutes=15) - timedelta(hours=10000 / (0.75 * 7360))
        assert abs((p.final_start - expected).total_seconds()) < 1

    def test_final_once_start_reached(self):
        p = plan(soc=90.0, departure=NOW + timedelta(hours=1, minutes=30))
        assert p.phase == "final"
        assert p.wants_mandatory_charge
        assert p.committed == "final"

    def test_final_is_sticky_even_if_soc_noise_drops_below_hold(self):
        p = plan(soc=89.8, departure=NOW + timedelta(hours=5), committed="final")
        assert p.phase == "final"

    def test_deadline_when_no_slack_below_hold(self):
        # 40 kWh to 100% at 7.36 kW = 5.4 h; departure in 5 h -> deadline
        p = plan(soc=60.0, departure=NOW + timedelta(hours=5))
        assert p.phase == "deadline"
        assert p.amps == 32.0
        assert p.wants_mandatory_charge

    def test_deadline_ignores_lookahead(self):
        # 80 kWh needed at 1.4 kW (6 A max) is >24 h: start before the 24h window
        p = plan(soc=20.0, departure=NOW + timedelta(hours=30), max_amps=6.0)
        assert p.phase == "deadline"

    def test_deadline_hands_over_to_final_at_hold(self):
        p = plan(soc=90.5, departure=NOW + timedelta(hours=3), committed="deadline")
        assert p.phase == "final"

    def test_after_departure(self):
        p = plan(soc=95.0, departure=NOW - timedelta(minutes=5))
        assert p.phase == "after_departure"
        assert p.amps == 32.0

    def test_complete(self):
        p = plan(soc=99.6)
        assert p.phase == "complete"


# ---------------------------------------------------------------------------
# Final stretch amperage
# ---------------------------------------------------------------------------

class TestFinalAmps:
    def test_amps_sized_to_finish_at_departure(self):
        # 10 kWh in (2h15m - 15m) = 2 h -> 5 kW -> ceil(5000/230) = 22 A
        p = plan(soc=90.0, departure=NOW + timedelta(hours=2, minutes=15), committed="final")
        assert p.amps == 22

    def test_taper_raises_amps(self):
        p = plan(soc=90.0, departure=NOW + timedelta(hours=2, minutes=15), committed="final",
                 accept_ratio=0.8)
        assert p.amps == 28   # ceil(5000 / (230*0.8))

    def test_clamped_to_min(self):
        p = plan(soc=99.0, departure=NOW + timedelta(hours=5), committed="final")
        assert p.amps == 6.0

    def test_clamped_to_max(self):
        p = plan(soc=90.0, departure=NOW + timedelta(minutes=30), committed="final")
        assert p.amps == 32.0

    def test_past_finish_buffer_uses_max(self):
        p = plan(soc=98.0, departure=NOW + timedelta(minutes=10), committed="final")
        assert p.amps == 32.0

    def test_rate_limited_decrease(self):
        p = plan(soc=90.0, departure=NOW + timedelta(hours=2, minutes=15), committed="final",
                 current_amps=30, last_amp_change=NOW - timedelta(minutes=1))
        assert p.amps == 30

    def test_fixed_power_charger(self):
        p = plan(soc=90.0, departure=NOW + timedelta(hours=1), max_amps=None, min_amps=None)
        assert p.phase == "final"
        assert p.amps is None

    def test_projected_soc_flags_risk(self):
        p = plan(soc=70.0, departure=NOW + timedelta(hours=2), committed="deadline")
        # 2 h at 7.36 kW = 14.7 kWh -> ~84.7%
        assert p.projected_soc == pytest.approx(84.72, abs=0.1)
        assert p.projected_soc < dep.AT_RISK_SOC


# ---------------------------------------------------------------------------
# Parsing departure times
# ---------------------------------------------------------------------------

class TestParseDeparture:
    def test_hhmm_later_today(self):
        # NOW is 21:00 Sydney; 22:30 is later today
        result = parse_departure("22:30", SYD, NOW)
        assert result.astimezone(SYD).strftime("%Y-%m-%d %H:%M") == "2026-12-20 22:30"

    def test_hhmm_rolls_to_tomorrow(self):
        result = parse_departure("07:30", SYD, NOW)
        assert result.astimezone(SYD).strftime("%Y-%m-%d %H:%M") == "2026-12-21 07:30"

    def test_full_local_datetime(self):
        result = parse_departure("2026-12-27T06:15", SYD, NOW)
        assert result.astimezone(SYD).strftime("%Y-%m-%d %H:%M") == "2026-12-27 06:15"
        assert result.tzinfo is not None

    def test_space_separated_datetime(self):
        result = parse_departure("2026-12-27 06:15", SYD, NOW)
        assert result.astimezone(SYD).hour == 6

    def test_past_datetime_rejected(self):
        with pytest.raises(ValueError):
            parse_departure("2026-12-19T06:15", SYD, NOW)

    def test_empty_clears(self):
        assert parse_departure("", SYD, NOW) is None

    def test_invalid_time_rejected(self):
        with pytest.raises(ValueError):
            parse_departure("25:00", SYD, NOW)

    def test_dst_offset_applied_per_date(self):
        # Sydney DST ends first Sunday of April 2027: AEDT (+11) -> AEST (+10)
        before = parse_departure("2027-04-03T08:00", SYD, NOW)
        after = parse_departure("2027-04-05T08:00", SYD, NOW)
        assert before.utcoffset() == timedelta(0)
        assert before.hour == 21   # 08:00 +11
        assert after.hour == 22    # 08:00 +10

    def test_hhmm_across_dst_change(self):
        # Saturday 2027-04-03 20:00 Sydney (+11); "08:00" is Sunday after DST ends (+10)
        now = SYD.localize(datetime(2027, 4, 3, 20, 0)).astimezone(timezone.utc)
        result = parse_departure("08:00", SYD, now)
        local = result.astimezone(SYD)
        assert local.strftime("%Y-%m-%d %H:%M") == "2027-04-04 08:00"
        assert local.utcoffset() == timedelta(hours=10)
