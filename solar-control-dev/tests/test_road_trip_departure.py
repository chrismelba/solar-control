"""Controller-level tests for road trip departure targeting, the car charge
limit, and charge-refusal alerts."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
import pytz

import departure as dep
from departure import DeparturePlan
from device import Device
from runtime_state import serialize_runtime_state, apply_runtime_state
from solar_controller import SolarController, DeviceState, DebugState

SYD = pytz.timezone("Australia/Sydney")
LIMIT = "number.car_charging_limit"


def make_controller(tmp_path):
    config_file = tmp_path / "solar_config.json"
    devices_file = tmp_path / "devices.json"
    config_file.write_text("{}")
    devices_file.write_text("[]")
    ctrl = SolarController(config_file=str(config_file), devices_file=str(devices_file))
    ctrl._tz = SYD
    ctrl.notifier._call = MagicMock(return_value=True)
    return ctrl


def make_car(soc=80.0, road_trip=True, limit_entity=LIMIT, **kwargs):
    device = Device(
        name="Car",
        switch_entity="switch.charger",
        typical_power_draw=7000.0,
        current_power_sensor="sensor.charger_power",
        has_variable_amperage=True,
        min_amperage=6.0,
        max_amperage=32.0,
        variable_amperage_control="number.charger_amps",
        is_car=True,
        car_soc_sensor="sensor.car_battery",
        car_floor_soc=20.0,
        car_cheap_soc=70.0,
        car_charge_limit_entity=limit_entity,
    )
    return DeviceState(device=device, car_soc=soc, road_trip=road_trip, **kwargs)


def refresh(ctrl, state, soc, power=0.0, limit=100.0):
    """Run refresh_car_states with HA reads stubbed; returns the _set_number mock."""
    ctrl.device_states["Car"] = state
    with patch.object(ctrl, "get_car_soc", return_value=soc), \
         patch.object(ctrl, "get_device_power", return_value=power), \
         patch.object(ctrl, "_read_entity_float", return_value=limit), \
         patch.object(ctrl, "_set_number", return_value=True) as set_number:
        ctrl.refresh_car_states(230.0)
    return set_number


def notifications(ctrl, service="create"):
    return [c.args[2] for c in ctrl.notifier._call.call_args_list
            if c.args[0] == "persistent_notification" and c.args[1] == service]


def debug(ctrl):
    ctrl.debug_state = DebugState(timestamp=datetime.now(timezone.utc), available_power=0,
                                  grid_voltage=230.0, grid_power=0)


def soon(**kwargs):
    return datetime.now(timezone.utc) + timedelta(**kwargs)


# ---------------------------------------------------------------------------
# Road trip without a departure time: charge to the hold level, then clear
# ---------------------------------------------------------------------------

class TestRoadTripWithoutDeparture:
    def test_charges_on_cheap_below_hold(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car()
        refresh(ctrl, state, soc=85.0)
        assert state.road_trip is True
        assert ctrl.get_car_charge_tier(state) == "cheap"

    def test_clears_at_hold_level(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car()
        refresh(ctrl, state, soc=90.2)
        assert state.road_trip is False

    def test_custom_hold_level(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car()
        state.device.car_road_trip_soc = 95.0
        refresh(ctrl, state, soc=92.0)
        assert state.road_trip is True


# ---------------------------------------------------------------------------
# Departure planning wired into the controller
# ---------------------------------------------------------------------------

class TestDeparturePhasesInController:
    def test_hold_tier(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car(departure_target=True, departure_time=soon(hours=10))
        refresh(ctrl, state, soc=90.5)
        assert state.departure_plan.phase == "hold"
        assert ctrl.get_car_charge_tier(state) == "hold"
        assert state.road_trip is True  # not cleared at the hold level

    def test_waiting_uses_normal_rules(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car(departure_target=True, departure_time=soon(days=3))
        refresh(ctrl, state, soc=80.0)
        assert state.departure_plan.phase == "waiting"
        assert ctrl.get_car_charge_tier(state) == "solar"   # above cheap target 70

    def test_waiting_does_not_touch_car_limit(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car(departure_target=True, departure_time=soon(days=3))
        set_number = refresh(ctrl, state, soc=60.0, limit=85.0)
        set_number.assert_not_called()

    def test_final_tier_is_departure(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car(departure_target=True, departure_time=soon(hours=1, minutes=30))
        refresh(ctrl, state, soc=90.5)
        assert state.departure_plan.phase == "final"
        assert ctrl.get_car_charge_tier(state) == "departure"

    def test_floor_still_wins(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car(departure_target=True, departure_time=soon(hours=10))
        refresh(ctrl, state, soc=10.0)
        assert ctrl.get_car_charge_tier(state) == "floor"

    def test_departure_target_without_time_uses_normal_rules(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car(departure_target=True)
        refresh(ctrl, state, soc=92.0)
        assert state.road_trip is True       # waiting for a time, not cleared
        assert ctrl.get_car_charge_tier(state) == "solar"

    def test_complete_clears_and_notifies(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car(departure_target=True, departure_time=soon(minutes=20),
                         car_limit_original=85.0)
        set_number = refresh(ctrl, state, soc=100.0)
        assert state.road_trip is False
        assert state.departure_target is False
        assert state.departure_time is None
        set_number.assert_called_with(LIMIT, 85.0)
        assert any("ready" in n["title"] for n in notifications(ctrl))

    def test_after_departure_grace_clears_and_notifies(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car(departure_target=True, departure_time=soon(hours=-2))
        refresh(ctrl, state, soc=93.0)
        assert state.road_trip is False
        assert any("ended" in n["title"] for n in notifications(ctrl))

    def test_after_departure_within_grace_keeps_charging(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car(departure_target=True, departure_time=soon(minutes=-10))
        refresh(ctrl, state, soc=97.0)
        assert state.road_trip is True
        assert ctrl.get_car_charge_tier(state) == "departure"

    def test_road_trip_off_clears_departure(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car(road_trip=False, departure_target=True, departure_time=soon(hours=10))
        refresh(ctrl, state, soc=80.0)
        assert state.departure_target is False
        assert state.departure_time is None
        assert state.departure_plan is None

    def test_stale_estimate_never_declares_complete(self, tmp_path):
        """Dead reckoning may overshoot; only a real 100% reading completes."""
        ctrl = make_controller(tmp_path)
        state = make_car(departure_target=True, departure_time=soon(minutes=30))
        state.learner.energy_since_reading = 20.0   # would estimate > 100%
        state.last_good_soc = 95.0
        refresh(ctrl, state, soc=None)
        assert state.road_trip is True
        assert state.departure_plan.phase != "complete"


# ---------------------------------------------------------------------------
# Control modes honour hold / departure tiers
# ---------------------------------------------------------------------------

def held_car(ctrl):
    state = make_car(soc=91.0, departure_target=True, departure_time=soon(hours=10))
    state.departure_plan = DeparturePlan("hold", status="Holding at 90%")
    ctrl.device_states = {"Car": state}
    debug(ctrl)
    return state


def final_car(ctrl, amps=14.0):
    state = make_car(soc=92.0, departure_target=True, departure_time=soon(hours=2))
    state.departure_plan = DeparturePlan("final", amps=amps, status="Final charge")
    ctrl.device_states = {"Car": state}
    debug(ctrl)
    return state


class TestModesRespectHold:
    def test_solar_mode_does_not_charge_held_car(self, tmp_path):
        ctrl = make_controller(tmp_path)
        held_car(ctrl)
        devices = []
        ctrl._run_solar_control(10000.0, 230.0, devices)
        assert devices == []
        assert "Holding" in ctrl.debug_state.optional_devices[0]["reason"]

    def test_free_mode_does_not_charge_held_car(self, tmp_path):
        ctrl = make_controller(tmp_path)
        held_car(ctrl)
        devices = []
        ctrl._run_free_mode(230.0, devices)
        assert devices == []

    def test_tariff_mode_does_not_charge_held_car(self, tmp_path):
        ctrl = make_controller(tmp_path)
        held_car(ctrl)
        devices = []
        with patch.object(ctrl, "get_current_tariff_mode", return_value="cheap"):
            ctrl._run_tariff_control(230.0, devices)
        assert devices == []


class TestFinalStretchIsMandatory:
    def _iterate(self, ctrl, tariff="normal", daylight=False, available=0.0):
        with patch.object(ctrl, "initialize_device_states"), \
             patch.object(ctrl, "get_grid_power", return_value=0.0), \
             patch.object(ctrl, "get_grid_voltage", return_value=230.0), \
             patch.object(ctrl, "get_available_power", return_value=available), \
             patch.object(ctrl, "get_current_tariff_mode", return_value=tariff), \
             patch.object(ctrl, "is_between_dawn_and_dusk", return_value=daylight), \
             patch.object(ctrl, "refresh_car_states"), \
             patch.object(ctrl, "load_settings", return_value={"power_optimization_enabled": True}), \
             patch.object(ctrl, "get_solar_forecast_remaining", return_value=None), \
             patch.object(ctrl, "get_expected_energy_remaining", return_value=None), \
             patch.object(ctrl, "get_hours_until_sunset", return_value=None), \
             patch.object(ctrl, "check_device_completion", return_value=False), \
             patch.object(ctrl, "set_device_state") as mock_set:
            ctrl._run_control_loop_iteration()
        return mock_set

    @pytest.mark.parametrize("tariff,daylight", [
        ("normal", False),   # tariff mode, expensive power
        ("cheap", False),    # tariff mode, cheap power (would otherwise force max amps)
        ("free", False),     # free mode
        ("normal", True),    # solar mode with no surplus
    ])
    def test_final_charges_at_plan_amps_in_every_mode(self, tmp_path, tariff, daylight):
        ctrl = make_controller(tmp_path)
        state = final_car(ctrl, amps=14.0)
        mock_set = self._iterate(ctrl, tariff=tariff, daylight=daylight)
        mock_set.assert_called_once_with(state, True, 14.0)

    def test_deadline_charges_at_max_on_normal_tariff(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = final_car(ctrl)
        state.departure_plan = DeparturePlan("deadline", amps=32.0, status="Behind schedule")
        mock_set = self._iterate(ctrl, tariff="normal")
        mock_set.assert_called_once_with(state, True, 32.0)

    def test_min_on_time_keeps_plan_amps(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = final_car(ctrl, amps=12.0)
        state.is_on = True
        state.current_amperage = 16.0
        state.last_state_change = datetime.now(timezone.utc)   # inside min_on_time
        mock_set = self._iterate(ctrl, tariff="cheap")
        mock_set.assert_called_once_with(state, True, 12.0)

    def test_mandatory_reason_shows_status(self, tmp_path):
        ctrl = make_controller(tmp_path)
        final_car(ctrl)
        self._iterate(ctrl)
        reasons = [d["reason"] for d in ctrl.debug_state.mandatory_devices]
        assert "Road trip: Final charge" in reasons


# ---------------------------------------------------------------------------
# Car charge limit management
# ---------------------------------------------------------------------------

class TestCarChargeLimit:
    def test_raises_limit_to_hold_level(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car()
        set_number = refresh(ctrl, state, soc=80.0, limit=85.0)
        set_number.assert_called_once_with(LIMIT, 90.0)
        assert state.car_limit_original == 85.0

    def test_raises_limit_to_100_for_final(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car(departure_target=True, departure_time=soon(hours=1, minutes=30))
        set_number = refresh(ctrl, state, soc=90.5, limit=90.0)
        set_number.assert_called_once_with(LIMIT, 100.0)

    def test_no_change_when_limit_high_enough(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car()
        set_number = refresh(ctrl, state, soc=80.0, limit=100.0)
        set_number.assert_not_called()
        assert state.car_limit_original is None

    def test_alerts_when_car_ignores_new_limit(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car()
        refresh(ctrl, state, soc=80.0, limit=85.0)
        state.car_limit_requested_at -= timedelta(minutes=6)
        set_number = refresh(ctrl, state, soc=80.0, limit=85.0)
        set_number.assert_not_called()   # not re-sent within 15 min
        titles = [n["title"] for n in notifications(ctrl)]
        assert titles == ["Couldn't raise Car's charge limit"]
        refresh(ctrl, state, soc=80.0, limit=85.0)
        assert len(notifications(ctrl)) == 1    # once per episode

    def test_restores_original_when_road_trip_turned_off(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car(road_trip=False, car_limit_original=85.0)
        set_number = refresh(ctrl, state, soc=88.0)
        set_number.assert_called_once_with(LIMIT, 85.0)
        assert state.car_limit_original is None

    def test_restore_retried_after_failure(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car(road_trip=False, car_limit_original=85.0)
        ctrl.device_states["Car"] = state
        with patch.object(ctrl, "get_car_soc", return_value=88.0), \
             patch.object(ctrl, "get_device_power", return_value=0.0), \
             patch.object(ctrl, "_set_number", return_value=False):
            ctrl.refresh_car_states(230.0)
        assert state.car_limit_original == 85.0

    def test_no_entity_configured_is_noop(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car(limit_entity=None)
        set_number = refresh(ctrl, state, soc=80.0, limit=85.0)
        set_number.assert_not_called()


# ---------------------------------------------------------------------------
# Car refusing charge
# ---------------------------------------------------------------------------

class TestChargeRefusal:
    def _charging_car(self):
        state = make_car(is_on=True)
        state.last_state_change = datetime.now(timezone.utc) - timedelta(minutes=30)
        return state

    def test_no_alert_before_10_minutes(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = self._charging_car()
        refresh(ctrl, state, soc=85.0, power=0.0)
        assert notifications(ctrl) == []
        assert state.low_power_since is not None

    def test_alert_mentions_car_limit(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = self._charging_car()
        state.low_power_since = datetime.now(timezone.utc) - timedelta(minutes=11)
        refresh(ctrl, state, soc=85.0, power=0.0, limit=85.0)
        msgs = [n["message"] for n in notifications(ctrl)
                if n["title"] == "Car not accepting charge"]
        assert len(msgs) == 1
        assert "charge limit is 85%" in msgs[0]

    def test_generic_alert_when_limit_unknown(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = self._charging_car()
        state.device.car_charge_limit_entity = None
        state.low_power_since = datetime.now(timezone.utc) - timedelta(minutes=11)
        refresh(ctrl, state, soc=60.0, power=0.0)
        msgs = [n["message"] for n in notifications(ctrl)]
        assert "plugged in" in msgs[0]

    def test_alert_once_then_dismissed_when_charging_resumes(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = self._charging_car()
        state.low_power_since = datetime.now(timezone.utc) - timedelta(minutes=11)
        refresh(ctrl, state, soc=85.0, power=0.0)
        refresh(ctrl, state, soc=85.0, power=0.0)
        assert len(notifications(ctrl)) == 1
        refresh(ctrl, state, soc=85.0, power=7000.0)
        dismissed = notifications(ctrl, "dismiss")
        assert dismissed == [{"notification_id": "solar_control_car_rt_refusal"}]

    def test_no_alert_while_holding(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = self._charging_car()
        state.departure_target = True
        state.departure_time = soon(hours=10)
        state.low_power_since = datetime.now(timezone.utc) - timedelta(minutes=30)
        refresh(ctrl, state, soc=90.5, power=0.0)
        assert notifications(ctrl) == []


class TestNotifyService:
    def test_also_sends_to_configured_notify_service(self, tmp_path):
        ctrl = make_controller(tmp_path)
        (tmp_path / "solar_config.json").write_text(json.dumps({"notify_service": "notify.mobile_app_phone"}))
        ctrl.notifier.notify("k", "Title", "Body")
        calls = [(c.args[0], c.args[1]) for c in ctrl.notifier._call.call_args_list]
        assert ("persistent_notification", "create") in calls
        assert ("notify", "mobile_app_phone") in calls


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

class TestRuntimeStateRoundTrip:
    def test_new_fields_round_trip(self):
        when = datetime(2026, 12, 21, 20, 30, tzinfo=timezone.utc)
        state = make_car(departure_target=True, departure_time=when, car_limit_original=85.1)
        state.learner.kwh_per_pct = 1.07
        saved = serialize_runtime_state({"Car": state})
        assert saved["Car"]["departure_time"] == when.isoformat()

        restored = make_car(road_trip=False)
        apply_runtime_state({"Car": restored}, json.loads(json.dumps(saved)))
        assert restored.road_trip is True
        assert restored.departure_target is True
        assert restored.departure_time == when
        assert restored.car_limit_original == 85.1
        assert restored.kwh_per_pct == 1.07

    def test_learned_kwh_saved_without_road_trip(self):
        state = make_car(road_trip=False)
        state.learner.kwh_per_pct = 0.95
        assert serialize_runtime_state({"Car": state}) == {"Car": {"kwh_per_pct": 0.95}}


class TestFinalStartAmps:
    def test_start_from_off_ignores_stale_amperage(self, tmp_path):
        """A charger that's off must start at the planned rate, not be
        rate-limited from its leftover amperage setting."""
        ctrl = make_controller(tmp_path)
        state = make_car(departure_target=True, departure_time=soon(hours=1, minutes=50))
        state.current_amperage = 32.0
        state.last_amp_change = datetime.now(timezone.utc) - timedelta(minutes=1)
        refresh(ctrl, state, soc=90.5)
        assert state.departure_plan.phase == "final"
        assert state.departure_plan.amps < 32.0

    def test_running_charger_decrease_is_rate_limited(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car(departure_target=True, departure_time=soon(hours=2, minutes=10),
                         is_on=True)
        state.departure_committed = "final"
        state.current_amperage = 32.0
        state.last_amp_change = datetime.now(timezone.utc) - timedelta(minutes=1)
        refresh(ctrl, state, soc=90.5, power=7000.0)
        assert state.departure_plan.amps == 32.0


class TestMoreAlertsAndReplan:
    def test_at_risk_alert_when_cannot_reach_100(self, tmp_path):
        ctrl = make_controller(tmp_path)
        # 40% to go at 7.36 kW in 2 h -> ~85% at departure
        state = make_car(departure_target=True, departure_time=soon(hours=2))
        refresh(ctrl, state, soc=60.0)
        assert state.departure_plan.phase == "deadline"
        titles = [n["title"] for n in notifications(ctrl)]
        assert "Car may not be full by departure" in titles

    def test_stale_soc_alert_in_final_stretch(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car(departure_target=True, departure_time=soon(hours=1, minutes=30))
        ctrl._soc_updated["Car"] = datetime.now(timezone.utc) - timedelta(minutes=90)
        ctrl.device_states["Car"] = state
        with patch.object(ctrl, "get_car_soc", return_value=91.0), \
             patch.object(ctrl, "get_device_power", return_value=0.0), \
             patch.object(ctrl, "_read_entity_float", return_value=100.0), \
             patch.object(ctrl, "_set_number", return_value=True):
            ctrl.refresh_car_states(230.0)
        titles = [n["title"] for n in notifications(ctrl)]
        assert "Car SoC not updating" in titles

    def test_no_stale_alert_while_holding(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car(departure_target=True, departure_time=soon(hours=10))
        ctrl._soc_updated["Car"] = datetime.now(timezone.utc) - timedelta(hours=5)
        ctrl.device_states["Car"] = state
        with patch.object(ctrl, "get_car_soc", return_value=91.0), \
             patch.object(ctrl, "get_device_power", return_value=0.0), \
             patch.object(ctrl, "_read_entity_float", return_value=100.0), \
             patch.object(ctrl, "_set_number", return_value=True):
            ctrl.refresh_car_states(230.0)
        assert notifications(ctrl) == []

    def test_replan_without_ha_calls(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car(departure_target=True, departure_time=soon(hours=10))
        state.last_good_soc = 91.0
        with patch("requests.get") as get, patch("requests.post") as post:
            plan = ctrl.replan_departure(state)
        get.assert_not_called()
        post.assert_not_called()
        assert plan.phase == "hold"
        assert "Holding" in ctrl.car_status_text(state)

    def test_replan_clears_plan_when_departure_off(self, tmp_path):
        ctrl = make_controller(tmp_path)
        state = make_car(departure_target=False, departure_time=soon(hours=10))
        state.departure_plan = DeparturePlan("hold")
        assert ctrl.replan_departure(state) is None
        assert state.departure_plan is None

    def test_committed_phase_survives_restart(self):
        state = make_car(departure_target=True, departure_time=soon(hours=3))
        state.departure_committed = "final"
        saved = serialize_runtime_state({"Car": state})
        restored = make_car(road_trip=False)
        apply_runtime_state({"Car": restored}, saved)
        assert restored.departure_committed == "final"
