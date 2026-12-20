"""Per-device runtime state (de)serialization.

Covers state that isn't device *configuration* but must survive restarts:
one-off charge targets, road trip mode (incl. departure targeting and the
car charge limit to restore), the auto-control flag, and the learned
kWh-per-% of each car.
Only non-default values are stored, so state.json stays minimal and
defaults can evolve without stale files pinning old behaviour.
"""

import logging
from datetime import datetime

logger = logging.getLogger(__name__)


def serialize_runtime_state(device_states):
    """Build the state.json dict from live DeviceState objects."""
    state = {}
    for name, ds in device_states.items():
        entry = {}
        if ds.one_off_charge_target is not None:
            entry['one_off_charge_target'] = ds.one_off_charge_target
            entry['one_off_charge_start_energy'] = ds.one_off_charge_start_energy
        if ds.road_trip:
            entry['road_trip'] = True
        if not ds.auto_control:
            entry['auto_control'] = False
        if getattr(ds, 'departure_target', False):
            entry['departure_target'] = True
        if getattr(ds, 'departure_time', None) is not None:
            entry['departure_time'] = ds.departure_time.isoformat()
        if getattr(ds, 'car_limit_original', None) is not None:
            entry['car_limit_original'] = ds.car_limit_original
        if getattr(ds, 'departure_committed', None):
            entry['departure_committed'] = ds.departure_committed
        learner = getattr(ds, 'learner', None)
        if learner is not None and learner.kwh_per_pct is not None:
            entry['kwh_per_pct'] = round(learner.kwh_per_pct, 4)
        if entry:
            state[name] = entry
    return state


def apply_runtime_state(device_states, state):
    """Restore saved runtime state onto live DeviceState objects.

    Unknown device names are ignored (device may have been deleted)."""
    for name, values in state.items():
        ds = device_states.get(name)
        if not ds:
            continue
        if values.get('one_off_charge_target') is not None:
            ds.one_off_charge_target = values['one_off_charge_target']
            ds.one_off_charge_start_energy = values.get('one_off_charge_start_energy')
            logger.info(f"Restored one-off charge for {name}: target={ds.one_off_charge_target} kWh")
        if values.get('road_trip'):
            ds.road_trip = True
            logger.info(f"Restored road trip mode for {name}")
        if values.get('auto_control') is False:
            ds.auto_control = False
            logger.info(f"Restored auto control OFF for {name}")
        if values.get('departure_target'):
            ds.departure_target = True
        if values.get('departure_time'):
            try:
                ds.departure_time = datetime.fromisoformat(values['departure_time'])
                logger.info(f"Restored departure time for {name}: {ds.departure_time.isoformat()}")
            except (TypeError, ValueError):
                logger.warning(f"Ignoring invalid saved departure time for {name}")
        if values.get('car_limit_original') is not None:
            ds.car_limit_original = float(values['car_limit_original'])
        if values.get('departure_committed') in ('final', 'deadline'):
            ds.departure_committed = values['departure_committed']
        if values.get('kwh_per_pct') is not None:
            ds.learner.kwh_per_pct = float(values['kwh_per_pct'])
