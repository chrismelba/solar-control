#!/usr/bin/python3

import logging
import threading
import time
from datetime import datetime, timezone, timedelta
import requests
import os
import math
from typing import Dict, List, Optional, Tuple
from dataclasses import dataclass, field
from device import Device
from battery import Battery
import json
import mqtt_client
import departure as dep
from notifier import Notifier
from utils import setup_logging, entity_state_to_is_on

# Configure logging
logger = setup_logging()




@dataclass
class DeviceState:
    """Tracks the current state of a device"""
    device: Device
    is_on: bool = False
    last_state_change: datetime = None
    current_amperage: Optional[float] = None
    has_completed: bool = False
    one_off_charge_target: Optional[float] = None   # kWh requested
    one_off_charge_start_energy: Optional[float] = None  # energy_delivered_today at request time
    road_trip: bool = False                          # car: road trip charge (hold level, or 100% by departure)
    car_soc: Optional[float] = None                  # car: SoC %, refreshed once per control loop
    auto_control: bool = True                        # False = hands off: controller never commands this device
    # --- Road trip departure targeting (see departure.py) ---
    departure_target: bool = False                   # aim for 100% right at departure_time
    departure_time: Optional[datetime] = None        # aware UTC
    car_limit_original: Optional[float] = None       # car's own charge limit before we raised it
    departure_plan: Optional[dep.DeparturePlan] = None
    departure_committed: Optional[str] = None        # 'deadline'/'final' once started (sticky)
    learner: dep.KwhPerPctLearner = field(default_factory=dep.KwhPerPctLearner)
    accept_ratio: float = 1.0                        # measured / commanded power (taper)
    last_amp_change: Optional[datetime] = None
    last_good_soc: Optional[float] = None            # last successful SoC reading
    last_good_soc_at: Optional[datetime] = None      # when the car reported it
    last_power: float = 0.0                          # measured draw this loop (cars)
    low_power_since: Optional[datetime] = None       # charger on but car not drawing
    car_limit_requested: Optional[float] = None
    car_limit_requested_at: Optional[datetime] = None

    @property
    def kwh_per_pct(self) -> Optional[float]:
        return self.learner.kwh_per_pct

@dataclass
class DebugState:
    """Tracks debug information about the controller's decisions"""
    timestamp: datetime
    available_power: float
    grid_voltage: float
    grid_power: float
    mandatory_devices: List[Dict] = None
    optional_devices: List[Dict] = None
    power_optimization_enabled: bool = True
    manual_power_override: Optional[float] = None
    solar_forecast_remaining: Optional[float] = None
    expected_energy_remaining: Optional[float] = None
    hours_until_sunset: Optional[float] = None
    bring_forward_power: Optional[float] = None
    control_mode: str = 'unknown'
    power_breakdown: Optional[List[Dict]] = None

    def to_dict(self) -> dict:
        return {
            'timestamp': self.timestamp.isoformat(),
            'available_power': self.available_power,
            'grid_voltage': self.grid_voltage,
            'grid_power': self.grid_power,
            'mandatory_devices': self.mandatory_devices or [],
            'optional_devices': self.optional_devices or [],
            'power_optimization_enabled': self.power_optimization_enabled,
            'manual_power_override': self.manual_power_override,
            'solar_forecast_remaining': self.solar_forecast_remaining,
            'expected_energy_remaining': self.expected_energy_remaining,
            'hours_until_sunset': self.hours_until_sunset,
            'bring_forward_power': self.bring_forward_power,
            'control_mode': self.control_mode,
            'power_breakdown': self.power_breakdown or []
        }

class SolarController:
    def __init__(self, config_file: str, devices_file: str):
        self.config_file = config_file
        self.devices_file = devices_file
        self.settings_file = os.environ.get('DATA_DIR', '/data') + '/settings.json'
        self.device_states: Dict[str, DeviceState] = {}
        self.supervisor_token = os.environ.get('SUPERVISOR_TOKEN')
        self.hass_url = os.environ.get('HASS_URL', 'http://supervisor/core')
        self.debug_state: Optional[DebugState] = None
        self.manual_power_override: Optional[float] = None
        self._loop_lock = threading.Lock()
        self.notifier = Notifier(self.hass_url, self.supervisor_token,
                                 notify_service_fn=lambda: self.load_config().get('notify_service'))
        self._tz = None
        self._tz_checked_at: Optional[datetime] = None
        self._soc_updated: Dict[str, datetime] = {}  # car name -> SoC sensor last_updated
        self._last_voltage: Optional[float] = None

    def get_local_tz(self):
        """Home Assistant's configured time zone (pytz), cached. Falls back to
        the TZ env var, then UTC; a failed lookup is retried after 10 minutes."""
        now = datetime.now(timezone.utc)
        if self._tz is not None and (self._tz_checked_at is None
                                     or now - self._tz_checked_at < timedelta(minutes=10)):
            return self._tz
        name = None
        try:
            response = requests.get(f"{self.hass_url}/api/config", headers=self.get_headers(), timeout=10)
            response.raise_for_status()
            name = response.json().get('time_zone')
        except Exception as e:
            logger.warning(f"Could not read HA time zone: {e}")
        if name:
            self._tz = dep.resolve_tz(name)
            self._tz_checked_at = None          # success: cache for good
        else:
            self._tz = dep.resolve_tz(os.environ.get('TZ'))
            self._tz_checked_at = now           # fallback: retry later
        return self._tz
        
    def get_headers(self) -> dict:
        """Get headers for Home Assistant API requests"""
        return {
            "Authorization": f"Bearer {self.supervisor_token}",
            "Content-Type": "application/json",
            "X-Solar-Controller": "solar-control-addon"  # Add custom header to identify our addon
        }
        
    def get_grid_voltage(self) -> float:
        """Get the current grid voltage"""
        config = self.load_config()
        if config.get('grid_voltage_fixed'):
            return float(config['grid_voltage_fixed'])
            
        if not config.get('grid_voltage'):
            logger.error("No grid voltage configured")
            return 230.0  # Default to 230V if not configured
            
        try:
            logger.debug(f"Fetching grid voltage from {config['grid_voltage']}")
            response = requests.get(
                f"{self.hass_url}/api/states/{config['grid_voltage']}", 
                headers=self.get_headers()
            )
            response.raise_for_status()
            voltage = float(response.json().get('state', 230.0))
            logger.debug(f"Grid voltage: {voltage}V")
            return voltage
        except Exception as e:
            logger.error(f"Failed to get grid voltage: {e}")
            return 230.0  # Default to 230V on error
            
    def get_available_power(self) -> float:
        """Calculate available power by subtracting controlled loads from grid power.
        Negative grid power means we're exporting to the grid, which is available power.
        Positive grid power means we're importing from the grid.
        We subtract the power consumption of all controlled devices to get the true available power.
        If tariff mode is 'free', returns effectively unlimited power."""
        if self.manual_power_override is not None:
            logger.info(f"Using manual power override: {self.manual_power_override}W")
            if self.debug_state:
                self.debug_state.power_breakdown = [
                    {'label': 'Manual override active', 'value': self.manual_power_override, 'note': 'Power fixed by manual override — normal calculation skipped'}
                ]
            return self.manual_power_override

        # Check if we're in free tariff mode
        if self.get_current_tariff_mode() == 'free':
            logger.info("Free tariff mode - returning unlimited power")
            if self.debug_state:
                self.debug_state.power_breakdown = [
                    {'label': 'Free tariff mode', 'value': None, 'note': 'Unlimited power assumed — all devices can run'}
                ]
            return float('inf')  # Return effectively unlimited power

        config = self.load_config()
        if not config.get('grid_power'):
            logger.error("No grid power sensor configured")
            if self.debug_state:
                self.debug_state.power_breakdown = [
                    {'label': 'Error', 'value': None, 'note': 'No grid power sensor configured'}
                ]
            return 0.0

        try:
            logger.debug(f"Fetching grid power from {config['grid_power']}")
            response = requests.get(
                f"{self.hass_url}/api/states/{config['grid_power']}",
                headers=self.get_headers()
            )
            response.raise_for_status()
            raw_state = response.json().get('state')
            try:
                grid_power = float(raw_state)
            except (TypeError, ValueError):
                # Fail safe: with no trustworthy grid reading we can't know
                # there's a surplus, so offer no power (optional loads shed;
                # min-on-time and car-floor devices are unaffected).
                logger.warning(f"Grid power sensor {config['grid_power']} is '{raw_state}' - "
                               f"assuming no surplus (0W available)")
                if self.debug_state:
                    self.debug_state.power_breakdown = [{
                        'label': f'Grid power ({config["grid_power"]})',
                        'value': None,
                        'note': f"sensor is '{raw_state}' — failing safe with 0W available"
                    }]
                return 0.0

            # Convert to watts if needed
            unit = response.json().get('attributes', {}).get('unit_of_measurement', 'W')
            if unit.lower() == 'kw':
                grid_power *= 1000
                logger.debug(f"Converted grid power from kW to W: {grid_power}W")

            breakdown = []
            grid_direction = 'exporting' if grid_power < 0 else 'importing'
            breakdown.append({
                'label': f'Grid power ({config["grid_power"]})',
                'value': grid_power,
                'note': f'{abs(grid_power):.0f}W {grid_direction} — negative = exporting to grid'
            })

            # Calculate total power consumption of controlled devices
            controlled_power = 0.0
            on_devices = []
            for device_state in self.device_states.values():
                if device_state.is_on:
                    if not device_state.auto_control:
                        # Hands-off device: its draw is not ours to reallocate
                        breakdown.append({'label': f'  {device_state.device.name} (manual, on)',
                                          'value': None,
                                          'note': 'not added back — auto control disabled'})
                        continue
                    power = self.get_device_power(device_state)
                    controlled_power += power
                    on_devices.append((device_state.device.name, power))
                    logger.debug(f"Device {device_state.device.name} consuming {power}W")

            if on_devices:
                for name, power in on_devices:
                    breakdown.append({'label': f'  + {name} (controlled, on)', 'value': power, 'note': 'added back — already included in grid reading'})
                breakdown.append({'label': 'Total controlled power', 'value': controlled_power, 'note': 'sum of controlled devices currently on'})
            else:
                breakdown.append({'label': 'Controlled devices', 'value': 0, 'note': 'none currently on'})

            # Subtract controlled power from grid power
            raw_available = -grid_power + controlled_power
            breakdown.append({
                'label': 'Raw available  (−grid + controlled)',
                'value': raw_available,
                'note': f'= −({grid_power:.0f}) + {controlled_power:.0f} = {raw_available:.0f}W'
            })
            logger.debug(f"Grid power: {grid_power}W, Controlled power: {controlled_power}W, Available power: {raw_available}W")

            available_power = raw_available

            # Apply site export limit if configured
            site_export_limit = config.get('site_export_limit')
            if site_export_limit is not None and isinstance(site_export_limit, (int, float)):
                if grid_power < -site_export_limit:
                    reduction = abs(grid_power) - site_export_limit
                    available_power = max(0, raw_available - reduction)
                    breakdown.append({
                        'label': f'Site export limit ({site_export_limit:.0f}W applied)',
                        'value': available_power,
                        'note': f'grid exporting {abs(grid_power):.0f}W > limit {site_export_limit:.0f}W → reduced by {reduction:.0f}W'
                    })
                    logger.debug(f"Applied site export limit of {site_export_limit}W, new available power: {available_power}W")
                else:
                    breakdown.append({
                        'label': f'Site export limit ({site_export_limit:.0f}W)',
                        'value': None,
                        'note': f'not triggered (grid not exporting more than {site_export_limit:.0f}W)'
                    })
            else:
                logger.debug("No valid site export limit configured, proceeding without export limit")

            available_power = max(0, available_power)
            breakdown.append({'label': 'Available power (before bring-forward)', 'value': available_power, 'note': ''})

            if self.debug_state:
                self.debug_state.power_breakdown = breakdown

            return available_power

        except Exception as e:
            logger.error(f"Failed to get available power: {e}")
            if self.debug_state:
                self.debug_state.power_breakdown = [{'label': 'Error', 'value': None, 'note': str(e)}]
            return 0.0
            
    def load_config(self) -> dict:
        """Load configuration from file"""
        try:
            with open(self.config_file, 'r') as f:
                return json.load(f)
        except Exception as e:
            logger.error(f"Failed to load config: {e}")
            return {}
            
    def load_settings(self) -> dict:
        """Load settings from file"""
        try:
            with open(self.settings_file, 'r') as f:
                return json.load(f)
        except Exception as e:
            logger.error(f"Failed to load settings: {e}")
            return {'power_optimization_enabled': True}  # Default to enabled
            
    def get_device_state_from_hass(self, device: Device) -> Optional[bool]:
        """Get the current state of a device from Home Assistant.

        Returns None on error or unavailable/unknown so callers can keep the
        last-known state instead of treating it as the device turning off.
        Understands non-switch domains: a climate entity in 'heat'/'cool'/...
        counts as on."""
        try:
            logger.debug(f"Fetching state for device {device.name} from {device.switch_entity}")
            response = requests.get(
                f"{self.hass_url}/api/states/{device.switch_entity}",
                headers=self.get_headers()
            )
            response.raise_for_status()
            state = entity_state_to_is_on(response.json().get('state'))
            logger.debug(f"Device {device.name} state: {state}")
            return state
        except Exception as e:
            logger.error(f"Failed to get state for {device.name}: {e}")
            return None

    def initialize_device_states(self):
        """Initialize or update device states"""
        devices = Device.load_all(self.devices_file)

        # Update existing states
        for device in devices:
            if device.name not in self.device_states:
                # Get current state from Home Assistant
                is_on = self.get_device_state_from_hass(device)
                self.device_states[device.name] = DeviceState(
                    device=device,
                    is_on=bool(is_on),
                    last_state_change=None
                )
            else:
                # Update device reference in case it changed
                self.device_states[device.name].device = device
                # Sync state from HA; if it changed externally, reset the timer.
                # None means the fetch failed — keep the last-known state.
                new_is_on = self.get_device_state_from_hass(device)
                if new_is_on is not None and self.device_states[device.name].is_on != new_is_on:
                    logger.info(f"External state change detected for {device.name}: {new_is_on}")
                    self.device_states[device.name].is_on = new_is_on
                    self.device_states[device.name].last_state_change = datetime.now(timezone.utc)
                
        # Remove states for devices that no longer exist
        self.device_states = {
            name: state for name, state in self.device_states.items()
            if name in {d.name for d in devices}
        }
        
    def get_device_power(self, device_state: DeviceState) -> float:
        """Calculate the current power draw of a device"""
        if not device_state.is_on:
            return 0.0
            
        device = device_state.device
        
        # If device has a power sensor, use that
        if device.current_power_sensor:
            try:
                logger.debug(f"Fetching power for {device.name} from {device.current_power_sensor}")
                response = requests.get(
                    f"{self.hass_url}/api/states/{device.current_power_sensor}",
                    headers=self.get_headers()
                )
                response.raise_for_status()
                power = float(response.json().get('state', 0))
                
                # Convert to watts if needed
                unit = response.json().get('attributes', {}).get('unit_of_measurement', 'W')
                if unit.lower() == 'kw':
                    power *= 1000
                    logger.debug(f"Converted power for {device.name} from kW to W: {power}W")
                    
                logger.debug(f"Device {device.name} power: {power}W")
                return power
            except Exception as e:
                logger.error(f"Failed to get power for {device.name}: {e}")
                
        # If device has variable amperage, calculate power
        if device.has_variable_amperage and device_state.current_amperage is not None:
            voltage = self.get_grid_voltage()
            power = voltage * device_state.current_amperage
            logger.debug(f"Calculated power for {device.name} from amperage: {power}W ({voltage}V * {device_state.current_amperage}A)")
            return power
            
        # Fall back to typical power draw
        logger.debug(f"Using typical power draw for {device.name}: {device.typical_power_draw}W")
        return device.typical_power_draw
        
    def check_device_completion(self, device_state: DeviceState) -> bool:
        """Check if a run-once device has completed its task"""
        if not device_state.device.completion_sensor:
            return False
            
        try:
            response = requests.get(
                f"{self.hass_url}/api/states/{device_state.device.completion_sensor}",
                headers=self.get_headers()
            )
            response.raise_for_status()
            return response.json().get('state', 'off').lower() == 'on'
        except Exception as e:
            logger.error(f"Failed to check completion for {device_state.device.name}: {e}")
            return False
            
    def set_device_state(self, device_state: DeviceState, turn_on: bool, amperage: Optional[float] = None):
        """Set a device's state in Home Assistant"""
        device = device_state.device
        current_time = datetime.now(timezone.utc)
        
        try:
            # For variable load devices, we can always set the amperage
            if device.has_variable_amperage and amperage is not None:
                logger.info(f"Setting amperage for {device.name} to {amperage}A")
                logger.debug(f"Device details - min_amperage: {device.min_amperage}A, max_amperage: {device.max_amperage}A")
                logger.debug(f"Control entity: {device.variable_amperage_control}")
                
                service_data = {
                    "entity_id": device.variable_amperage_control,
                    "value": amperage
                }
                logger.debug(f"Sending request to Home Assistant: {service_data}")
                
                # First check the entity type
                try:
                    logger.debug(f"Checking entity type for {device.variable_amperage_control}")
                    entity_response = requests.get(
                        f"{self.hass_url}/api/states/{device.variable_amperage_control}",
                        headers=self.get_headers()
                    )
                    entity_response.raise_for_status()
                    entity_type = entity_response.json().get('entity_id', '').split('.')[0]
                    
                    # Use appropriate service based on entity type
                    service = "input_number/set_value" if entity_type == "input_number" else "number/set_value"
                    logger.debug(f"Using service: {service} for entity type: {entity_type}")
                    
                    response = requests.post(
                        f"{self.hass_url}/api/services/{service}",
                        headers=self.get_headers(),
                        json=service_data
                    )
                    response.raise_for_status()
                    logger.info(f"Successfully set amperage for {device.name} to {amperage}A")
                    if device_state.current_amperage != amperage:
                        device_state.last_amp_change = current_time
                    logger.debug(f"Response status: {response.status_code}")
                    logger.debug(f"Response content: {response.text}")
                    device_state.current_amperage = amperage
                except Exception as e:
                    logger.error(f"Failed to set amperage for {device.name}: {e}")
            else:
                logger.debug(f"No amperage change needed for {device.name} - has_variable_amperage: {device.has_variable_amperage}, amperage: {amperage}")
            
            # Only change switch state if we're allowed to
            if device_state.is_on == turn_on:
                # Already in the desired state — don't re-send the switch command or
                # reset the min on/off timer. (Re-sending turn_on on every amperage
                # change used to re-arm min_on_time indefinitely.)
                logger.debug(f"{device.name} already {'on' if turn_on else 'off'} - no switch change needed")
            elif not (device_state.is_on and device_state.last_state_change and
                   (current_time - device_state.last_state_change).total_seconds() < device.min_on_time):
                success = device.set_state(turn_on)
                if success:
                    device_state.is_on = turn_on
                    device_state.last_state_change = current_time
                    logger.info(f"Set {device.name} to {'on' if turn_on else 'off'}" +
                              (f" with {amperage}A" if amperage is not None else ""))
                else:
                    logger.error(f"Failed to set state for {device.name}")
            
        except Exception as e:
            logger.error(f"Failed to set state for {device.name}: {e}")
            
    def calculate_optimal_amperage(self, device: Device, available_power: float) -> float:
        """Calculate the optimal amperage for a variable amperage device"""
        if not device.has_variable_amperage:
            return None

        if math.isinf(available_power):
            return device.max_amperage

        voltage = self.get_grid_voltage()
        # Floor the power-derived bound to whole amps first, then clamp to the
        # device's limits so we never command less than min_amperage (which may
        # be fractional — flooring after the clamp used to violate it).
        power_amperage = math.floor(available_power / voltage) if voltage > 0 else 0
        optimal_amperage = min(device.max_amperage, power_amperage)
        return max(device.min_amperage, optimal_amperage)
        
    def estimate_variable_power(self, device: Device, device_state: 'DeviceState', target_amperage: float, voltage: float) -> float:
        """Estimate power draw at target_amperage for a variable amperage device.

        If the device is currently ON and has a power sensor with tracked amperage,
        ratio-scale from actual measured power — this reflects the real load (e.g. 0W
        if the car is unplugged, or proportional draw if partially charging).

        If the device is OFF, we have no real data so fall back to theoretical
        voltage × amperage (the assumed worst-case for turn-on planning).
        """
        if (device_state.is_on
                and device.current_power_sensor
                and device_state.current_amperage
                and device_state.current_amperage > 0):
            actual_power = self.get_device_power(device_state)
            ratio = actual_power / device_state.current_amperage
            return ratio * target_amperage
        # Device is off, no sensor, or no amperage tracked — use theoretical
        return voltage * target_amperage

    def get_car_soc(self, device: Device) -> Optional[float]:
        """Read the car's state of charge (%) from its configured sensor."""
        if not device.car_soc_sensor:
            return None
        try:
            response = requests.get(
                f"{self.hass_url}/api/states/{device.car_soc_sensor}",
                headers=self.get_headers()
            )
            response.raise_for_status()
            data = response.json()
            soc = float(data.get('state'))
            try:
                self._soc_updated[device.name] = datetime.fromisoformat(
                    str(data.get('last_updated')).replace('Z', '+00:00'))
            except (TypeError, ValueError):
                self._soc_updated.pop(device.name, None)
            return soc
        except Exception as e:
            logger.warning(f"Failed to read car SoC for {device.name}: {e}")
            return None

    def get_car_charge_tier(self, device_state: DeviceState) -> str:
        """Determine what kind of power a car may currently charge on, based on
        its cached SoC and road-trip plan (refreshed once per control loop).

        Returns:
            'floor'     - below the protection floor: charge in any mode, at max amperage
            'departure' - road trip final stretch / deadline: mandatory, plan's amperage
            'cheap'     - below the cheap-power target (or road trip hold level): cheap/free power
            'hold'      - road trip at its hold level before the final stretch: don't charge
            'solar'     - above targets but not full: charge on excess solar only
            'full'      - at 100%: don't charge

        If the SoC can't be read, falls back to 'solar' (pre-car behaviour).
        """
        device = device_state.device
        soc = device_state.car_soc
        if soc is None:
            return 'solar'
        if device.car_floor_soc is not None and soc < device.car_floor_soc:
            return 'floor'
        if device_state.road_trip:
            plan = device_state.departure_plan
            if plan is not None:
                if plan.wants_mandatory_charge:
                    return 'departure'
                if plan.phase == 'hold':
                    return 'hold'
                if plan.phase == 'bulk':
                    return 'cheap'
                # 'waiting' / 'complete': normal daily rules below
            elif not device_state.departure_target and soc < self.road_trip_hold_soc(device):
                return 'cheap'
        if device.car_cheap_soc is not None and soc < device.car_cheap_soc:
            return 'cheap'
        if soc < 100:
            return 'solar'
        return 'full'

    @staticmethod
    def road_trip_hold_soc(device: Device) -> float:
        return device.car_road_trip_soc or dep.DEFAULT_HOLD_SOC

    def car_status_text(self, device_state: DeviceState) -> str:
        """One-line road trip status for the UI / MQTT sensor."""
        if not device_state.device.is_car:
            return ''
        if not device_state.road_trip:
            return 'Off'
        if device_state.departure_plan is not None:
            return device_state.departure_plan.status
        hold = self.road_trip_hold_soc(device_state.device)
        if device_state.departure_target and device_state.departure_time is None:
            return 'Set a departure time'
        if device_state.car_soc is None:
            return 'Waiting for car SoC'
        return f'Charging to {hold:.0f}% on cheap power'

    def refresh_car_states(self, voltage: Optional[float] = None):
        """Once per control loop: refresh car SoC caches, learn kWh/%, plan road
        trips, manage the car's own charge limit and raise alerts."""
        now = datetime.now(timezone.utc)
        for device_state in self.device_states.values():
            device = device_state.device
            if not (device.is_car and device.car_soc_sensor):
                device_state.car_soc = None
                device_state.departure_plan = None
                continue
            device_state.car_soc = self.get_car_soc(device)
            if device_state.car_soc is not None:
                device_state.last_good_soc = device_state.car_soc
                device_state.last_good_soc_at = self._soc_updated.get(device.name) or now
            try:
                self._update_car_learning(device_state, now, voltage)
            except Exception as e:
                logger.error(f"Error updating charge learning for {device.name}: {e}")
            try:
                if voltage is None:
                    voltage = self.get_grid_voltage()
                self._update_road_trip(device_state, now, voltage)
            except Exception as e:
                logger.error(f"Error updating road trip for {device.name}: {e}", exc_info=True)
            self.publish_car_entities(device_state)

    def format_departure_local(self, device_state: DeviceState, fmt: str = '%Y-%m-%d %H:%M') -> str:
        """Departure time in HA's local time zone ('' if unset)."""
        if device_state.departure_time is None:
            return ''
        return device_state.departure_time.astimezone(self.get_local_tz()).strftime(fmt)

    def road_trip_attributes(self, device_state: DeviceState) -> dict:
        device = device_state.device
        plan = device_state.departure_plan
        attrs = plan.to_dict() if plan is not None else {'phase': None}
        attrs.update({
            'road_trip': device_state.road_trip,
            'departure_target': device_state.departure_target,
            'departure_time': device_state.departure_time.isoformat() if device_state.departure_time else None,
            'hold_soc': self.road_trip_hold_soc(device),
            'kwh_per_pct': round(dep.effective_kwh_per_pct(device_state.learner.kwh_per_pct,
                                                           device.car_battery_kwh), 3),
            'kwh_per_pct_learned': device_state.learner.kwh_per_pct is not None,
            'accept_ratio': round(device_state.accept_ratio, 2),
        })
        return attrs

    def publish_car_entities(self, device_state: DeviceState):
        """Publish the road trip status sensor + departure time text for a car
        (no-ops when unchanged or MQTT discovery isn't set up)."""
        name = device_state.device.name
        try:
            mqtt_client.publish_entity_state('road_trip_status', name,
                                             self.car_status_text(device_state)[:255],
                                             attributes=self.road_trip_attributes(device_state))
            mqtt_client.publish_entity_state('departure_time', name,
                                             self.format_departure_local(device_state))
            mqtt_client.publish_entity_state('departure_target', name, device_state.departure_target)
        except Exception as e:
            logger.error(f"Error publishing road trip entities for {name}: {e}")

    def _update_car_learning(self, device_state: DeviceState, now: datetime, voltage: Optional[float]):
        device = device_state.device
        power = 0.0
        if device_state.is_on and device.current_power_sensor:
            power = self.get_device_power(device_state)
        device_state.last_power = power
        device_state.learner.update(now, power, device_state.car_soc,
                                    self._soc_updated.get(device.name))
        # Learn how much of the commanded power the car actually takes
        # (falls near 100% as the car tapers); skip the first 2 min after a switch
        if (power >= dep.CHARGING_MIN_POWER_W and device.has_variable_amperage
                and device_state.current_amperage
                and device_state.last_state_change
                and now - device_state.last_state_change > timedelta(minutes=2)):
            v = voltage if voltage else self.get_grid_voltage()
            device_state.accept_ratio = dep.update_accept_ratio(
                device_state.accept_ratio, power, v, device_state.current_amperage)

    def _alert_key(self, device: Device, kind: str) -> str:
        return f"{mqtt_client.slugify(device.name)}_rt_{kind}"

    def _update_road_trip(self, device_state: DeviceState, now: datetime, voltage: float):
        device = device_state.device
        if not device_state.road_trip:
            if device_state.departure_target or device_state.departure_time is not None:
                self._clear_departure(device_state)
            device_state.departure_plan = None
            device_state.departure_committed = None
            device_state.low_power_since = None
            self.notifier.clear_prefix(self._alert_key(device, ''))
            self._restore_car_limit(device_state)
            return

        hold = self.road_trip_hold_soc(device)
        soc_est = self._estimated_soc(device_state)
        if soc_est is None:
            device_state.departure_plan = None
            return

        limit_target = None
        if device_state.departure_target and device_state.departure_time is not None:
            plan = self.replan_departure(device_state, now, voltage)
            soc_for_plan = self._soc_for_plan(device_state, soc_est)
            tz = self.get_local_tz()
            depart_str = dep.fmt_local(device_state.departure_time, tz, now)

            if plan.phase == 'complete':
                key = self._alert_key(device, 'ready')
                self.notifier.notify(key, f"{device.name} is ready",
                                     f"{device.name} is at {soc_for_plan:.0f}%, ready for departure at {depart_str}.")
                self.notifier.forget(key)
                self._end_road_trip(device_state, f"reached {soc_for_plan:.0f}%")
                return
            if plan.phase == 'after_departure' and now >= device_state.departure_time + dep.AFTER_DEPARTURE_GRACE:
                if soc_est < dep.FULL_SOC:
                    key = self._alert_key(device, 'missed')
                    self.notifier.notify(key, f"{device.name} road trip charge ended",
                                         f"Departure time {depart_str} passed with {device.name} at "
                                         f"{soc_est:.0f}%. Road trip charging has been turned off.")
                    self.notifier.forget(key)
                self._end_road_trip(device_state, "departure time passed")
                return

            at_risk_key = self._alert_key(device, 'at_risk')
            if plan.phase in ('final', 'deadline') and plan.projected_soc is not None:
                if plan.projected_soc < dep.AT_RISK_SOC:
                    self.notifier.notify(at_risk_key, f"{device.name} may not be full by departure",
                                         f"Even at full rate {device.name} is expected to reach only "
                                         f"~{plan.projected_soc:.0f}% by {depart_str}.")
                elif plan.projected_soc >= dep.AT_RISK_SOC + 0.5:
                    self.notifier.clear(at_risk_key)

            stale_key = self._alert_key(device, 'stale')
            if (plan.wants_mandatory_charge and device_state.last_good_soc_at
                    and now - device_state.last_good_soc_at > timedelta(minutes=60)):
                self.notifier.notify(stale_key, f"{device.name} SoC not updating",
                                     f"{device.name} hasn't reported its charge level for over an hour; "
                                     f"the final charge is running on an estimate (~{soc_est:.0f}%).")
            else:
                self.notifier.clear(stale_key)

            if plan.phase in ('final', 'deadline', 'after_departure'):
                limit_target = 100.0
            elif plan.phase in ('bulk', 'hold'):
                limit_target = hold
        else:
            device_state.departure_plan = None
            device_state.departure_committed = None
            if device_state.departure_target:
                limit_target = None  # waiting for a departure time to be set
            elif device_state.car_soc is not None and device_state.car_soc >= hold:
                self._end_road_trip(device_state, f"reached road trip target {hold:.0f}%")
                return
            else:
                limit_target = hold

        if limit_target is not None:
            self._ensure_car_limit(device_state, limit_target, now)
        self._check_charge_refusal(device_state, now, hold)

    def _estimated_soc(self, device_state: DeviceState) -> Optional[float]:
        k = dep.effective_kwh_per_pct(device_state.learner.kwh_per_pct,
                                      device_state.device.car_battery_kwh)
        return dep.estimate_soc(device_state.last_good_soc,
                                device_state.learner.energy_since_reading, k)

    @staticmethod
    def _soc_for_plan(device_state: DeviceState, soc_est: float) -> float:
        # Only a fresh reading may declare the car full (dead reckoning can overshoot)
        fresh = device_state.car_soc
        if fresh is not None and fresh >= dep.FULL_SOC:
            return fresh
        return min(soc_est, dep.FULL_SOC - 0.1)

    def replan_departure(self, device_state: DeviceState, now: Optional[datetime] = None,
                         voltage: Optional[float] = None) -> Optional[dep.DeparturePlan]:
        """Recompute a road-trip car's departure plan from cached readings (no
        HA calls except a cached time zone). Used by the control loop and right
        after the departure is changed, so the UI/HA status updates at once."""
        device = device_state.device
        now = now or datetime.now(timezone.utc)
        if not (device_state.road_trip and device_state.departure_target
                and device_state.departure_time is not None):
            device_state.departure_plan = None
            return None
        soc_est = self._estimated_soc(device_state)
        if soc_est is None:
            device_state.departure_plan = None
            return None
        if voltage is None:
            voltage = self._last_voltage or 230.0
        self._last_voltage = voltage
        plan = dep.plan_departure(
            now=now, departure=device_state.departure_time,
            soc=self._soc_for_plan(device_state, soc_est),
            hold_soc=self.road_trip_hold_soc(device),
            kwh_per_pct=dep.effective_kwh_per_pct(device_state.learner.kwh_per_pct, device.car_battery_kwh),
            voltage=voltage,
            max_amps=device.max_amperage if device.has_variable_amperage else None,
            min_amps=device.min_amperage, fixed_power_w=device.typical_power_draw,
            accept_ratio=device_state.accept_ratio,
            # Rate limiting only applies while the charger is running; a
            # (re)start should go straight to the planned amperage
            current_amps=device_state.current_amperage if device_state.is_on else None,
            last_amp_change=device_state.last_amp_change,
            committed=device_state.departure_committed, tz=self.get_local_tz())
        device_state.departure_plan = plan
        device_state.departure_committed = plan.committed
        return plan

    def _clear_departure(self, device_state: DeviceState):
        name = device_state.device.name
        device_state.departure_target = False
        device_state.departure_time = None
        device_state.departure_committed = None
        mqtt_client.publish_switch_state('departure_target', name, False)
        mqtt_client.publish_entity_state('departure_time', name, '')

    def _end_road_trip(self, device_state: DeviceState, reason: str):
        device = device_state.device
        logger.info(f"Road trip charge for {device.name} finished ({reason}) - clearing road trip mode")
        device_state.road_trip = False
        mqtt_client.publish_road_trip_state(device.name, False)
        self._clear_departure(device_state)
        device_state.departure_plan = None
        device_state.low_power_since = None
        self.notifier.clear_prefix(self._alert_key(device, ''))
        self._restore_car_limit(device_state)

    def _read_entity_float(self, entity_id: str) -> Optional[float]:
        try:
            response = requests.get(f"{self.hass_url}/api/states/{entity_id}",
                                    headers=self.get_headers(), timeout=10)
            response.raise_for_status()
            return float(response.json().get('state'))
        except Exception as e:
            logger.warning(f"Could not read {entity_id}: {e}")
            return None

    def _set_number(self, entity_id: str, value: float) -> bool:
        domain = entity_id.split('.')[0]
        domain = domain if domain in ('number', 'input_number') else 'number'
        try:
            response = requests.post(f"{self.hass_url}/api/services/{domain}/set_value",
                                     headers=self.get_headers(),
                                     json={'entity_id': entity_id, 'value': value}, timeout=15)
            response.raise_for_status()
            logger.info(f"Set {entity_id} to {value}")
            return True
        except Exception as e:
            logger.error(f"Failed to set {entity_id} to {value}: {e}")
            return False

    def _ensure_car_limit(self, device_state: DeviceState, target: float, now: datetime):
        """Raise the car's own charge limit to target if it's lower. Remembers
        the original value for _restore_car_limit and alerts if the car
        doesn't take the new value within 5 minutes (it may be asleep)."""
        device = device_state.device
        entity = device.car_charge_limit_entity
        if not entity:
            return
        current = self._read_entity_float(entity)
        if current is None:
            return
        key = self._alert_key(device, 'limit')
        if current >= target - 0.5:
            if device_state.car_limit_requested is not None:
                device_state.car_limit_requested = None
                device_state.car_limit_requested_at = None
            self.notifier.clear(key)
            return
        if device_state.car_limit_original is None:
            device_state.car_limit_original = current
        if (device_state.car_limit_requested == target and device_state.car_limit_requested_at
                and now - device_state.car_limit_requested_at < timedelta(minutes=15)):
            if now - device_state.car_limit_requested_at >= timedelta(minutes=5):
                self.notifier.notify(key, f"Couldn't raise {device.name}'s charge limit",
                                     f"Asked {device.name} to raise its charge limit to {target:.0f}% but it's "
                                     f"still {current:.0f}%. The car may be asleep - please set it in the car app.")
            return
        logger.info(f"Raising {device.name} charge limit {current:.0f}% -> {target:.0f}% for road trip")
        self._set_number(entity, target)
        device_state.car_limit_requested = target
        device_state.car_limit_requested_at = now

    def _restore_car_limit(self, device_state: DeviceState):
        original = device_state.car_limit_original
        if original is None:
            return
        entity = device_state.device.car_charge_limit_entity
        if not entity or self._set_number(entity, original):
            if entity:
                logger.info(f"Restored {device_state.device.name} charge limit to {original:.0f}%")
            device_state.car_limit_original = None
            device_state.car_limit_requested = None
            device_state.car_limit_requested_at = None
        # on failure: keep car_limit_original and retry next loop

    def _check_charge_refusal(self, device_state: DeviceState, now: datetime, hold: float):
        """Alert when road trip wants charge, the charger is on, but the car
        isn't drawing power (car's own charge limit reached, or unplugged)."""
        device = device_state.device
        key = self._alert_key(device, 'refusal')
        plan = device_state.departure_plan
        if plan is not None:
            wants = plan.phase in ('bulk', 'final', 'deadline', 'after_departure')
        else:
            wants = (not device_state.departure_target and device_state.car_soc is not None
                     and device_state.car_soc < hold)
        if not (wants and device_state.is_on and device_state.auto_control
                and device.current_power_sensor):
            device_state.low_power_since = None
            self.notifier.clear(key)
            return
        if device_state.last_power >= dep.CHARGING_MIN_POWER_W:
            device_state.low_power_since = None
            self.notifier.clear(key)
            return
        if device_state.low_power_since is None:
            device_state.low_power_since = now
            return
        if now - device_state.low_power_since < timedelta(minutes=10):
            return
        soc = device_state.last_good_soc
        soc_txt = f"{soc:.0f}%" if soc is not None else "unknown"
        limit = (self._read_entity_float(device.car_charge_limit_entity)
                 if device.car_charge_limit_entity else None)
        if limit is not None and soc is not None and soc >= limit - 1:
            message = (f"{device.name} stopped accepting charge at {soc_txt} - the car's own charge "
                       f"limit is {limit:.0f}%. Raise it in the car app.")
        else:
            message = (f"{device.name} isn't accepting charge (charger on, drawing "
                       f"{device_state.last_power:.0f} W, SoC {soc_txt}). Check the car's charge "
                       f"limit and that it's plugged in.")
        self.notifier.notify(key, f"{device.name} not accepting charge", message)

    def refresh_completion_status(self, device_state: DeviceState):
        """Clear a stale has_completed flag if the completion sensor has gone off
        again (e.g. the appliance was reloaded / a new day started)."""
        if device_state.device.completion_sensor and device_state.has_completed:
            if not self.check_device_completion(device_state):
                logger.info(f"Resetting completion status for {device_state.device.name} - "
                            "completion sensor is now off")
                device_state.has_completed = False

    def set_manual_power_override(self, power: Optional[float]):
        """Set a manual override for available power"""
        self.manual_power_override = power

    def get_debug_state(self) -> Optional[DebugState]:
        """Get the current debug state"""
        return self.debug_state

    def get_grid_power(self) -> float:
        """Get the current grid power"""
        config = self.load_config()
        if not config.get('grid_power'):
            logger.error("No grid power sensor configured")
            return 0.0
            
        try:
            response = requests.get(
                f"{self.hass_url}/api/states/{config['grid_power']}", 
                headers=self.get_headers()
            )
            response.raise_for_status()
            grid_power = float(response.json().get('state', 0))
            
            # Convert to watts if needed
            unit = response.json().get('attributes', {}).get('unit_of_measurement', 'W')
            if unit.lower() == 'kw':
                grid_power *= 1000
                
            return grid_power
        except Exception as e:
            logger.error(f"Failed to get grid power: {e}")
            return 0.0

    def get_tariff_rate(self) -> str:
        """Get the current tariff rate from the configured entity
        
        Returns:
            str: The current tariff rate value
        """
        config = self.load_config()
        if not config.get('tariff_rate'):
            logger.error("No tariff rate configured")
            return ''
            
        try:
            response = requests.get(
                f"{self.hass_url}/api/states/{config['tariff_rate']}", 
                headers=self.get_headers()
            )
            response.raise_for_status()
            return response.json().get('state', '')
        except Exception as e:
            logger.error(f"Failed to get tariff rate: {e}")
            return ''

    def get_current_tariff_mode(self) -> str:
        """Determine the current tariff mode (normal, cheap, or free) based on the configured tariff rate and modes.
        
        Returns:
            str: The current tariff mode ('normal', 'cheap', or 'free')
        """
        config = self.load_config()
        if not config.get('tariff_rate'):
            logger.warning("No tariff rate configured, defaulting to normal mode")
            return 'normal'
            
        try:
            # Get current tariff rate from Home Assistant
            response = requests.get(
                f"{self.hass_url}/api/states/{config['tariff_rate']}", 
                headers=self.get_headers()
            )
            response.raise_for_status()
            current_tariff = response.json().get('state')
            
            if not current_tariff:
                logger.warning("No current tariff rate available, defaulting to normal mode")
                return 'normal'
                
            # Get the tariff modes configuration
            tariff_modes = config.get('tariff_modes', {})
            if not tariff_modes:
                logger.warning("No tariff modes configured, defaulting to normal mode")
                return 'normal'
                
            # Get the mode for the current tariff
            mode = tariff_modes.get(current_tariff)
            if not mode:
                logger.warning(f"No mode configured for tariff '{current_tariff}', defaulting to normal mode")
                return 'normal'
                
            # Validate the mode is one of the allowed values
            if mode not in ['normal', 'cheap', 'free']:
                logger.warning(f"Invalid mode '{mode}' for tariff '{current_tariff}', defaulting to normal mode")
                return 'normal'
                
            logger.info(f"Current tariff '{current_tariff}' maps to mode '{mode}'")
            return mode
            
        except Exception as e:
            logger.error(f"Failed to determine tariff mode: {e}")
            return 'normal'

    def get_sunset_time(self) -> Optional[datetime]:
        """Get the sunset time for today from the sun.sun entity.
        
        Returns:
            datetime: Sunset time in local timezone, or None if unable to determine
        """
        try:
            response = requests.get(
                f"{self.hass_url}/api/states/sun.sun",
                headers=self.get_headers()
            )
            response.raise_for_status()
            sun_data = response.json()
            
            # Get sunset time from attributes
            sunset_str = sun_data.get('attributes', {}).get('next_setting')
            if not sunset_str:
                logger.error("No sunset time available from sun.sun entity")
                return None
                
            # Parse the sunset time (it's in ISO format)
            sunset_time = datetime.fromisoformat(sunset_str.replace('Z', '+00:00'))
            logger.debug(f"Sunset time: {sunset_time}")
            return sunset_time
            
        except Exception as e:
            logger.error(f"Failed to get sunset time: {e}")
            return None

    def get_hours_until_sunset(self) -> Optional[float]:
        """Calculate the number of hours until sunset.
        
        Returns:
            float: Hours until sunset, or None if unable to determine
        """
        sunset_time = self.get_sunset_time()
        if not sunset_time:
            return None
            
        current_time = datetime.now(timezone.utc)
        time_until_sunset = sunset_time - current_time
        hours_until_sunset = time_until_sunset.total_seconds() / 3600
        
        logger.debug(f"Hours until sunset: {hours_until_sunset:.2f}")
        return max(0, hours_until_sunset)  # Don't return negative values

    def get_solar_forecast_remaining(self) -> Optional[float]:
        """Get the remaining solar forecast energy for today.
        
        Returns:
            float: Remaining solar forecast in kWh, or None if unable to determine
        """
        config = self.load_config()
        if not config.get('solar_forecast'):
            logger.warning("No solar forecast entity configured")
            return None
            
        try:
            logger.debug(f"Fetching solar forecast from {config['solar_forecast']}")
            response = requests.get(
                f"{self.hass_url}/api/states/{config['solar_forecast']}", 
                headers=self.get_headers()
            )
            response.raise_for_status()
            forecast_data = response.json()
            
            forecast_value = float(forecast_data.get('state', 0))
            unit = forecast_data.get('attributes', {}).get('unit_of_measurement', 'kWh')
            
            # Convert to kWh if needed
            if unit.lower() == 'wh':
                forecast_value /= 1000
            elif unit.lower() == 'mwh':
                forecast_value *= 1000
                
            logger.debug(f"Solar forecast remaining: {forecast_value}kWh")
            return forecast_value
            
        except Exception as e:
            logger.error(f"Failed to get solar forecast: {e}")
            return None

    def get_battery_charging_requirement(self, battery=None) -> Optional[float]:
        """Calculate the energy required to fully charge the battery.

        Returns:
            float: Energy required to charge battery in kWh, or None if unable to determine
        """
        try:
            # Use provided battery or load from file
            if battery is None:
                battery = Battery.load(os.environ.get('DATA_DIR', '/data') + '/battery.json')
            if not battery:
                logger.debug("No battery configuration found")
                return None
                
            # Get current battery percentage
            response = requests.get(
                f"{self.hass_url}/api/states/{battery.battery_percent_entity}",
                headers=self.get_headers()
            )
            response.raise_for_status()
            battery_data = response.json()
            
            current_percentage = float(battery_data.get('state', 0))
            logger.debug(f"Current battery percentage: {current_percentage}%")
            
            # Calculate energy needed to charge to 100%
            energy_needed = battery.size_kwh * (100 - current_percentage) / 100
            
            logger.debug(f"Battery charging requirement: {energy_needed}kWh")
            return energy_needed
            
        except Exception as e:
            logger.error(f"Failed to calculate battery charging requirement: {e}")
            return None

    def is_battery_full_enough(self, battery=None) -> bool:
        """Check if the battery is full enough (>95%) to allow normal device control.

        Returns:
            bool: True if battery is >95% charged, False otherwise or if unable to determine
        """
        try:
            if battery is None:
                battery = Battery.load(os.environ.get('DATA_DIR', '/data') + '/battery.json')
            if not battery:
                logger.debug("No battery configuration found")
                return True  # No battery means no restrictions
                
            # Get current battery percentage
            response = requests.get(
                f"{self.hass_url}/api/states/{battery.battery_percent_entity}",
                headers=self.get_headers()
            )
            response.raise_for_status()
            battery_data = response.json()
            
            current_percentage = float(battery_data.get('state', 0))
            logger.debug(f"Current battery percentage: {current_percentage}%")
            
            # Consider battery "full enough" if >95%
            is_full_enough = current_percentage > 95
            logger.debug(f"Battery full enough: {is_full_enough}")
            return is_full_enough
            
        except Exception as e:
            logger.error(f"Failed to check battery fullness: {e}")
            return True  # Default to allowing control if we can't determine

    def get_bring_forward_power(self, battery=None) -> Optional[float]:
        """Calculate the bring forward power based on battery level and solar forecast.

        The calculation uses two factors:
        1. Battery level factor: 0 when battery is at 50%, 1 when battery is at 100%
        2. Forecast factor: 0 when solar forecast is 0, 1 when solar forecast is 10kWh or greater

        Returns:
            float: Bring forward power in watts, or None if unable to determine
        """
        try:
            if battery is None:
                battery = Battery.load(os.environ.get('DATA_DIR', '/data') + '/battery.json')
            if not battery:
                logger.debug("No battery configuration found")
                return None
                
            if battery.max_charging_speed_kw is None:
                logger.debug("No maximum charging speed configured for battery")
                return None
                
            # Get current battery percentage
            response = requests.get(
                f"{self.hass_url}/api/states/{battery.battery_percent_entity}",
                headers=self.get_headers()
            )
            response.raise_for_status()
            battery_data = response.json()
            
            current_percentage = float(battery_data.get('state', 0))
            logger.debug(f"Current battery percentage: {current_percentage}%")
            
            # Calculate bring_forward_battery factor (0 at 50%, 1 at 100%)
            if current_percentage <= 50:
                bring_forward_battery = 0.0
            elif current_percentage >= 100:
                bring_forward_battery = 1.0
            else:
                # Linear interpolation between 50% and 100%
                bring_forward_battery = (current_percentage - 50) / 50
                
            logger.debug(f"Bring forward battery factor: {bring_forward_battery}")
            
            # Get solar forecast remaining
            solar_forecast = self.get_expected_energy_remaining(battery)
            if solar_forecast is None:
                logger.debug("Unable to get solar forecast")
                return None
                
            # Calculate bring_forward_forecast factor (0 at 0kWh, 1 at 10kWh or greater)
            if solar_forecast <= 0:
                bring_forward_forecast = 0.0
            elif solar_forecast >= 10:
                bring_forward_forecast = 1.0
            else:
                # Linear interpolation between 0kWh and 10kWh
                bring_forward_forecast = solar_forecast / 10
                
            logger.debug(f"Bring forward forecast factor: {bring_forward_forecast}")
            
            # Calculate final bring forward power
            bring_forward_power_kw = bring_forward_battery * bring_forward_forecast * battery.max_charging_speed_kw
            bring_forward_power_w = bring_forward_power_kw * 1000  # Convert kW to W
            
            logger.info(f"Bring forward power: {bring_forward_power_w}W (battery factor: {bring_forward_battery:.2f}, forecast factor: {bring_forward_forecast:.2f}, max charging speed: {battery.max_charging_speed_kw}kW)")
            
            return bring_forward_power_w
            
        except Exception as e:
            logger.error(f"Failed to calculate bring forward power: {e}")
            return None

    def get_expected_energy_remaining(self, battery=None) -> Optional[float]:
        """Calculate the expected energy remaining in the forecast today after accounting
        for household consumption and battery charging.

        Returns:
            float: Expected energy remaining in kWh, or None if unable to determine
        """
        # Get solar forecast remaining
        solar_forecast = self.get_solar_forecast_remaining()
        if solar_forecast is None:
            logger.warning("Unable to get solar forecast - cannot calculate expected energy remaining")
            return None

        try:
            if battery is None:
                battery = Battery.load(os.environ.get('DATA_DIR', '/data') + '/battery.json')
            if not battery:
                logger.debug("No battery configuration found - using full solar forecast")
                return solar_forecast

            if battery.expected_kwh_per_hour is None:
                logger.debug("Battery configured but expected_kwh_per_hour not set - using full solar forecast")
                return solar_forecast

            # Get hours until sunset
            hours_until_sunset = self.get_hours_until_sunset()
            if hours_until_sunset is None:
                logger.warning("Unable to get hours until sunset - using full solar forecast")
                return solar_forecast

            # Calculate house energy consumption
            house_energy_needed = battery.expected_kwh_per_hour * hours_until_sunset

            # Calculate battery charging requirement
            battery_energy_needed = self.get_battery_charging_requirement(battery)
            if battery_energy_needed is None:
                logger.warning("Unable to calculate battery charging requirement - using house energy only")
                battery_energy_needed = 0

            total_energy_needed = house_energy_needed + battery_energy_needed
            net_energy = solar_forecast - total_energy_needed

            logger.info(f"Solar forecast: {solar_forecast}kWh, House needs: {house_energy_needed}kWh, Battery needs: {battery_energy_needed}kWh, Total: {total_energy_needed}kWh over {hours_until_sunset:.2f}h, Net available: {net_energy}kWh")

            return max(0, net_energy)

        except Exception as e:
            logger.error(f"Failed to calculate expected energy remaining: {e}")
            return solar_forecast  # Fall back to full solar forecast

    def is_between_dawn_and_dusk(self) -> bool:
        """Check if current time is between dawn and dusk using sun.sun entity"""
        try:
            response = requests.get(
                f"{self.hass_url}/api/states/sun.sun",
                headers=self.get_headers()
            )
            response.raise_for_status()
            sun_data = response.json()
            
            # Check if sun is above horizon
            return sun_data['state'] == 'above_horizon'
            
        except Exception as e:
            logger.error(f"Failed to check sun state: {e}")
            return True  # Default to True if we can't determine state

    def _run_free_mode(self, voltage: float, devices_to_turn_on: List[Tuple]):
        """Run free tariff mode control logic - maximize all devices"""
        logger.info("Running in free tariff mode - maximizing all devices")
        optional_devices = []
        
        # Turn on all devices at maximum power
        for device_state in self.device_states.values():
            device = device_state.device

            # Hands-off device: already listed in the mandatory debug list
            if not device_state.auto_control:
                continue

            # Check if device is already in devices_to_turn_on
            existing_index = next((i for i, (d, _, _) in enumerate(devices_to_turn_on) if d == device_state), None)

            # Skip if device has completed its task
            if device.run_once and device_state.has_completed:
                optional_devices.append({
                    'name': device.name,
                    'power': 0,
                    'reason': 'Task completed'
                })
                if existing_index is not None:
                    devices_to_turn_on.pop(existing_index)
                continue

            car_tier = self.get_car_charge_tier(device_state) if device.is_car else None

            # Road trip final stretch: keep the planned amperage from phase 1
            # (charging faster would just finish early)
            if car_tier == 'departure' and existing_index is not None:
                continue

            # Skip fully-charged cars and road-trip cars holding before the final stretch
            if car_tier in ('full', 'hold'):
                optional_devices.append({
                    'name': device.name,
                    'power': 0,
                    'reason': self._car_skip_reason(device_state, car_tier)
                })
                if existing_index is not None:
                    devices_to_turn_on.pop(existing_index)
                continue

            # Skip if device is in minimum off time (and not already locked on by Phase 1)
            if existing_index is None and not device_state.is_on and device_state.last_state_change:
                time_since_change = (datetime.now(timezone.utc) - device_state.last_state_change).total_seconds()
                if time_since_change < device.min_off_time:
                    logger.info(f"Skipping {device.name} in free mode - minimum off time not met")
                    optional_devices.append({
                        'name': device.name,
                        'power': 0,
                        'reason': 'Minimum off time not met'
                    })
                    continue

            # For variable amperage devices, set to maximum
            if device.has_variable_amperage:
                max_amperage = device.max_amperage
                power_needed = voltage * max_amperage
                if existing_index is not None:
                    devices_to_turn_on[existing_index] = (device_state, power_needed, max_amperage)
                else:
                    devices_to_turn_on.append((device_state, power_needed, max_amperage))
            else:
                power_needed = device.typical_power_draw
                if existing_index is not None:
                    devices_to_turn_on[existing_index] = (device_state, power_needed, None)
                else:
                    devices_to_turn_on.append((device_state, power_needed, None))
            
            optional_devices.append({
                'name': device.name,
                'power': power_needed,
                'reason': 'Free tariff mode - maximizing power'
            })
        
        self.debug_state.optional_devices = optional_devices

    def run_control_loop(self):
        """Main control loop - runs one iteration.

        Guarded by a lock: the background thread and the /api/control/run
        endpoint can both trigger it, and overlapping runs would race on
        device_states/debug_state and duplicate HA service calls."""
        if not self._loop_lock.acquire(blocking=False):
            logger.info("Control loop already running - skipping this iteration")
            return
        try:
            self._run_control_loop_iteration()
        finally:
            self._loop_lock.release()

    def _run_control_loop_iteration(self):
        try:
            # Initialize/update device states
            self.initialize_device_states()

            # Get current conditions
            grid_power = self.get_grid_power()
            voltage = self.get_grid_voltage()
            current_time = datetime.now(timezone.utc)

            # Refresh car SoC caches, road trip plans (auto-clears finished trips)
            self.refresh_car_states(voltage)
            
            # Load settings
            settings = self.load_settings()
            power_optimization_enabled = settings.get('power_optimization_enabled', True)
            
            # Load battery config once for the whole loop iteration
            try:
                self._current_battery = Battery.load(os.environ.get('DATA_DIR', '/data') + '/battery.json')
            except Exception as e:
                logger.error(f"Error loading battery config: {e}")
                self._current_battery = None

            # Get solar forecast and energy remaining information
            solar_forecast_remaining = self.get_solar_forecast_remaining()
            expected_energy_remaining = self.get_expected_energy_remaining(self._current_battery)
            hours_until_sunset = self.get_hours_until_sunset()

            # Get bring forward power for solar control mode
            bring_forward_power = None
            try:
                battery = self._current_battery
                if battery and battery.bring_forward_mode:
                    bring_forward_power = self.get_bring_forward_power(battery)
                    logger.debug(f"Bring forward power calculated: {bring_forward_power}W")
            except Exception as e:
                logger.error(f"Error getting bring forward power: {e}")
            
            # Initialize debug state
            self.debug_state = DebugState(
                timestamp=current_time,
                available_power=0,  # Will be set by control mode
                grid_voltage=voltage,
                grid_power=grid_power,
                power_optimization_enabled=power_optimization_enabled,
                manual_power_override=self.manual_power_override,
                solar_forecast_remaining=solar_forecast_remaining,
                expected_energy_remaining=expected_energy_remaining,
                hours_until_sunset=hours_until_sunset,
                bring_forward_power=bring_forward_power
            )

            # Phase 1: Handle mandatory devices (common to all control modes)
            mandatory_devices = []
            devices_to_turn_on = []
            
            # Update energy delivered tracking for each device
            for device_state in self.device_states.values():
                device = device_state.device
                if device.energy_sensor:
                    device.update_energy_delivered()
            
            for device_state in self.device_states.values():
                device = device_state.device

                # Clear stale completion if the sensor has gone off again — this
                # must run in every control mode, not just cheap/free tariff
                self.refresh_completion_status(device_state)

                # Check if device has completed its task
                if device.run_once and device_state.is_on:
                    if self.check_device_completion(device_state):
                        device_state.has_completed = True
                        logger.info(f"Device {device.name} has completed its task")
                        continue

                # Hands-off device: track its state above, but never add it to
                # the control lists — min on/off timers and the car protection
                # floor don't apply while the user is controlling it manually
                if not device_state.auto_control:
                    mandatory_devices.append({
                        'name': device.name,
                        'power': self.get_device_power(device_state) if device_state.is_on else 0,
                        'reason': 'Manual control - auto control disabled'
                    })
                    continue

                # Check minimum on/off times
                if device_state.last_state_change:
                    time_since_change = (current_time - device_state.last_state_change).total_seconds()

                    if device_state.is_on and time_since_change < device.min_on_time:
                        # Must stay on
                        power = self.get_device_power(device_state)
                        mandatory_devices.append({
                            'name': device.name,
                            'power': power,
                            'reason': 'Minimum on time not met'
                        })
                        logger.info(f"Device {device.name} must stay on due to minimum on time")
                        # Road trip final stretch keeps its planned amperage
                        if device.is_car and self.get_car_charge_tier(device_state) == 'departure':
                            amps, power = self._departure_amps_power(device_state, voltage)
                            devices_to_turn_on.append((device_state, power, amps))
                        # For variable amperage devices in tariff mode, set to maximum
                        elif device.has_variable_amperage and self.get_current_tariff_mode() in ['cheap', 'free']:
                            max_amperage = device.max_amperage
                            power = voltage * max_amperage
                            devices_to_turn_on.append((device_state, power, max_amperage))
                        else:
                            devices_to_turn_on.append((device_state, power, device_state.current_amperage))
                        continue
                        
                    if not device_state.is_on and time_since_change < device.min_off_time:
                        # Must stay off
                        mandatory_devices.append({
                            'name': device.name,
                            'power': 0,
                            'reason': 'Minimum off time not met'
                        })
                        logger.info(f"Device {device.name} must stay off due to minimum off time")
                        continue

                # Car protection floor: below car_floor_soc the car charges in any
                # mode and at any tariff, at maximum rate
                if device.is_car and self.get_car_charge_tier(device_state) == 'floor':
                    if device.has_variable_amperage:
                        floor_amperage = device.max_amperage
                        floor_power = voltage * floor_amperage
                    else:
                        floor_amperage = None
                        floor_power = self.get_device_power(device_state) if device_state.is_on else device.typical_power_draw
                    mandatory_devices.append({
                        'name': device.name,
                        'power': floor_power,
                        'reason': f'Car below protection floor ({device.car_floor_soc:.0f}%)'
                    })
                    devices_to_turn_on.append((device_state, floor_power, floor_amperage))
                    logger.info(f"Car {device.name} below protection floor "
                                f"(SoC {device_state.car_soc}%) - mandatory charge at max rate")
                    continue

                # Road trip final stretch / deadline: mandatory at any tariff,
                # at the planned amperage
                if device.is_car and self.get_car_charge_tier(device_state) == 'departure':
                    amps, power = self._departure_amps_power(device_state, voltage)
                    mandatory_devices.append({
                        'name': device.name,
                        'power': power,
                        'reason': f'Road trip: {device_state.departure_plan.status}'
                    })
                    devices_to_turn_on.append((device_state, power, amps))
                    logger.info(f"Car {device.name} road trip {device_state.departure_plan.phase} - "
                                f"mandatory charge at {amps}A")
                    continue

            self.debug_state.mandatory_devices = mandatory_devices

            # Determine control mode and run appropriate logic
            control_mode = self._determine_control_mode()
            logger.info(f"Selected control mode: {control_mode}")
            
            self.debug_state.control_mode = control_mode
            if control_mode == 'free':
                self._run_free_mode(voltage, devices_to_turn_on)
            elif control_mode == 'solar':
                available_power = self.get_available_power()
                self.debug_state.available_power = available_power
                self._run_solar_control(available_power, voltage, devices_to_turn_on)
            else:  # tariff mode
                self._run_tariff_control(voltage, devices_to_turn_on)

            # Only apply state changes if optimization is enabled
            if self.debug_state.power_optimization_enabled:
                self._apply_state_changes(devices_to_turn_on)
            else:
                logger.info("Power optimization is disabled - skipping state changes")

        except Exception as e:
            logger.error(f"Error in control loop: {e}")

    def _departure_amps_power(self, device_state: DeviceState, voltage: float):
        """(amperage, budgeted power) for a road-trip car in its final stretch."""
        device = device_state.device
        plan = device_state.departure_plan
        if device.has_variable_amperage:
            amps = plan.amps if plan is not None and plan.amps is not None else device.max_amperage
            return amps, voltage * amps
        power = self.get_device_power(device_state) if device_state.is_on else device.typical_power_draw
        return None, power

    def _car_skip_reason(self, device_state: DeviceState, car_tier: str) -> str:
        if car_tier == 'hold' and device_state.departure_plan is not None:
            return f'Road trip: {device_state.departure_plan.status}'
        return 'Car fully charged'

    def _determine_control_mode(self) -> str:
        """Determine which control mode to use based on tariff mode and time of day."""
        current_tariff_mode = self.get_current_tariff_mode()
        
        # Free tariff mode takes precedence
        if current_tariff_mode == 'free':
            logger.info("Selected control mode: free (based on tariff mode)")
            return 'free'
            
        # During daylight hours, use solar control
        if self.is_between_dawn_and_dusk():
            logger.info("Selected control mode: solar (daylight hours)")
            return 'solar'
            
        # Otherwise use tariff control
        logger.info("Selected control mode: tariff (night hours)")
        return 'tariff'

    def _run_solar_control(self, available_power: float, voltage: float, devices_to_turn_on: List[Tuple]):
        """Run solar-based power control logic"""
        logger.info(f"Running solar control mode with {available_power}W available")
        optional_devices = []
        
        # Check if bring forward mode is enabled and add bring forward power to available power
        bring_forward_power = self.debug_state.bring_forward_power
        if bring_forward_power is not None and bring_forward_power > 0:
            original_available_power = available_power
            available_power += bring_forward_power
            logger.info(f"Bring forward mode enabled - adding {bring_forward_power}W to available power: {original_available_power}W + {bring_forward_power}W = {available_power}W")
            if self.debug_state.power_breakdown is not None:
                self.debug_state.power_breakdown.append({
                    'label': f'+ Bring-forward power',
                    'value': available_power,
                    'note': f'{original_available_power:.0f}W + {bring_forward_power:.0f}W bring-forward = {available_power:.0f}W total available'
                })
        else:
            logger.debug("Bring forward mode not enabled or no bring forward power available")
        
        # Check battery priority - if battery is full enough or we have excess energy, allow normal control
        battery_priority_active = False
        try:
            battery = self._current_battery
            if battery and battery.expected_kwh_per_hour is not None:
                # Check if battery is full enough (>95%)
                if self.is_battery_full_enough(battery):
                    logger.info("Battery is full enough (>95%) - allowing normal device control")
                else:
                    # Check if we have excess energy remaining
                    expected_energy_remaining = self.get_expected_energy_remaining(battery)
                    if expected_energy_remaining is not None and expected_energy_remaining > 0:
                        logger.info(f"Excess energy available ({expected_energy_remaining:.2f}kWh) - allowing normal device control")
                    else:
                        logger.info("Battery priority active - reserving solar for battery charging")
                        battery_priority_active = True
            else:
                logger.debug("No battery configured - allowing normal device control")
        except Exception as e:
            logger.error(f"Error checking battery priority: {e}")
            # Default to allowing control if we can't determine battery status
        
        # First, handle mandatory devices that must stay on
        for device_state, power, amperage in devices_to_turn_on[:]:
            device = device_state.device
            # Cars below the protection floor keep the max-amperage decision from
            # phase 1 — don't downscale them to fit the solar budget
            car_tier = self.get_car_charge_tier(device_state) if device.is_car else None
            if car_tier in ('floor', 'departure'):
                available_power -= power
                logger.info(f"Mandatory car {device.name} ({car_tier}) - keeping planned rate")
                continue
            if device.has_variable_amperage:
                # Determine optimal amperage to set on the device
                if device_state.current_amperage is None:
                    # Not started by us — use max so we don't fight manual control
                    optimal_amperage = device.max_amperage
                    logger.info(f"Mandatory device {device.name} is externally controlled "
                                f"(no amperage tracked) - using max_amperage {optimal_amperage}A")
                else:
                    optimal_amperage = self.calculate_optimal_amperage(device, available_power)
                if optimal_amperage is None:
                    logger.info(f"Cannot calculate optimal amperage for {device.name}")
                    continue

                # For power budget accounting: use ratio from actual sensor if device is on,
                # so an unplugged/idle device doesn't consume phantom budget from other devices.
                # When current_amperage is None (externally controlled), use sensor or typical fallback.
                if device_state.current_amperage is None:
                    if device.current_power_sensor:
                        power_needed = self.get_device_power(device_state)
                    else:
                        power_needed = device.typical_power_draw
                else:
                    power_needed = self.estimate_variable_power(device, device_state, optimal_amperage, voltage)

                # Update the power in devices_to_turn_on
                for i, (d, p, a) in enumerate(devices_to_turn_on):
                    if d == device_state:
                        devices_to_turn_on[i] = (device_state, power_needed, optimal_amperage)
                        break

                logger.info(f"Mandatory device {device.name}: amperage={optimal_amperage}A, budgeted power={power_needed:.0f}W")
                available_power -= power_needed
            else:
                # For non-variable devices, we can't minimize power
                available_power -= power
        
        # Sort remaining devices by their order (priority)
        sorted_devices = sorted(
            [d for d in self.device_states.values() if not any(d == x[0] for x in devices_to_turn_on)],
            key=lambda x: x.device.order
        )
        
        # Process potential devices in priority order
        for device_state in sorted_devices:
            device = device_state.device
            logger.debug(f"Processing device {device.name} with {available_power}W available")

            # Hands-off device: already listed in the mandatory debug list
            if not device_state.auto_control:
                continue

            # Skip if device has completed its task
            if device.run_once and device_state.has_completed:
                logger.info(f"Skipping {device.name} - task completed")
                optional_devices.append({
                    'name': device.name,
                    'power': 0,
                    'reason': 'Task completed'
                })
                continue

            # Skip fully-charged cars and road-trip cars holding before the final stretch
            car_tier = self.get_car_charge_tier(device_state) if device.is_car else None
            if car_tier in ('full', 'hold'):
                reason = self._car_skip_reason(device_state, car_tier)
                logger.info(f"Skipping {device.name} - {reason}")
                optional_devices.append({
                    'name': device.name,
                    'power': 0,
                    'reason': reason
                })
                continue

            # Skip if device is in minimum off time
            if not device_state.is_on and device_state.last_state_change:
                time_since_change = (datetime.now(timezone.utc) - device_state.last_state_change).total_seconds()
                if time_since_change < device.min_off_time:
                    logger.info(f"Skipping {device.name} - in minimum off time")
                    optional_devices.append({
                        'name': device.name,
                        'power': 0,
                        'reason': 'Minimum off time not met'
                    })
                    continue
            
            # Calculate power needed based on current state of devices_to_turn_on
            if device.has_variable_amperage:
                # Determine optimal amperage to set on the device
                if device_state.is_on and device_state.current_amperage is None:
                    # Device is on but we didn't set the amperage — externally controlled
                    optimal_amperage = device.max_amperage
                    logger.info(f"Device {device.name} is externally controlled "
                                f"(no amperage tracked) - using max_amperage {optimal_amperage}A")
                else:
                    optimal_amperage = self.calculate_optimal_amperage(device, available_power)
                logger.debug(f"Calculated optimal amperage for {device.name}: {optimal_amperage}A")
                if optimal_amperage is None:
                    logger.info(f"Cannot calculate optimal amperage for {device.name}")
                    optional_devices.append({
                        'name': device.name,
                        'power': 0,
                        'reason': 'Cannot calculate optimal amperage'
                    })
                    continue

                # Power budget: use ratio from actual sensor if device is on (reflects real draw,
                # e.g. 0W if car is unplugged). Falls back to theoretical if device is off or
                # no sensor/amperage data available.
                power_needed = self.estimate_variable_power(device, device_state, optimal_amperage, voltage)
                logger.debug(f"Power needed for {device.name}: {power_needed:.0f}W at {optimal_amperage}A"
                             f" ({'sensor-ratioed' if device_state.is_on and device.current_power_sensor else 'theoretical'})")
            else:
                # For non-variable devices, use actual power if device is on
                if device_state.is_on:
                    power_needed = self.get_device_power(device_state)
                    logger.debug(f"Using actual power for {device.name}: {power_needed}W")
                else:
                    power_needed = device.typical_power_draw
                    logger.debug(f"Using typical power for {device.name}: {power_needed}W")
            
            # Check if we have enough power and battery priority allows it
            has_enough_power = power_needed <= available_power
            battery_allows_control = not battery_priority_active
            
            if has_enough_power and battery_allows_control:
                logger.info(f"Turning on {device.name} with {power_needed}W" + 
                          (f" at {optimal_amperage}A" if device.has_variable_amperage else ""))
                devices_to_turn_on.append((device_state, power_needed, optimal_amperage if device.has_variable_amperage else None))
                available_power -= power_needed
                
                optional_devices.append({
                    'name': device.name,
                    'power': power_needed,
                    'reason': 'Will be turned on'
                })
            else:
                if not has_enough_power:
                    reason = 'Not enough power available'
                else:
                    reason = 'Battery priority active - reserving solar for battery charging'
                
                logger.info(f"Not turning on {device.name} - {reason}")
                optional_devices.append({
                    'name': device.name,
                    'power': 0,
                    'reason': reason
                })
        
        self.debug_state.optional_devices = optional_devices

    def _run_tariff_control(self, voltage: float, devices_to_turn_on: List[Tuple]):
        """Run tariff-based power control logic"""
        logger.info("Running tariff control mode")
        optional_devices = []
        
        # Check if we're in cheap or free tariff mode
        current_mode = self.get_current_tariff_mode()
        if current_mode not in ['cheap', 'free']:
            logger.info(f"Skipping tariff control - current mode is {current_mode}, not 'cheap' or 'free'")
            for device_state in self.device_states.values():
                if not device_state.auto_control:
                    continue  # already listed in the mandatory debug list
                optional_devices.append({
                    'name': device_state.device.name,
                    'power': 0,
                    'reason': f'Not in cheap/free tariff mode (current: {current_mode})'
                })
            self.debug_state.optional_devices = optional_devices
            return
        
        # Process each device
        for device_state in self.device_states.values():
            device = device_state.device
            logger.debug(f"Processing device {device.name} in tariff control mode")

            # Hands-off device: already listed in the mandatory debug list
            if not device_state.auto_control:
                continue

            # Check if device is already in devices_to_turn_on
            existing_index = next((i for i, (d, _, _) in enumerate(devices_to_turn_on) if d == device_state), None)

            # Car SoC tier ('floor'/'cheap' means the car wants this power)
            car_tier = self.get_car_charge_tier(device_state) if device.is_car else None
            car_needs_charging = car_tier in ('floor', 'cheap')

            # Road trip final stretch: already scheduled in phase 1 at its planned amperage
            if car_tier == 'departure' and existing_index is not None:
                continue

            # Skip if no charging requirement of any kind applies
            has_one_off = device_state.one_off_charge_target is not None
            has_regular = bool(device.min_daily_power)

            if not has_one_off and not has_regular and not device.is_car:
                logger.info(f"Skipping {device.name} - no minimum daily power specified")
                optional_devices.append({
                    'name': device.name,
                    'power': 0,
                    'reason': 'No minimum daily power specified'
                })
                continue

            # Check if device has completed its task
            if device.completion_sensor:
                # Always check completion sensor to see if status has changed
                completion_status = self.check_device_completion(device_state)
                
                # If device was previously completed but completion sensor is now off, reset the flag
                if device_state.has_completed and not completion_status:
                    logger.info(f"Resetting completion status for {device.name} - completion sensor is now off")
                    device_state.has_completed = False
                
                # If device is currently completed, skip it
                if device_state.has_completed:
                    logger.info(f"Skipping {device.name} - task already completed")
                    optional_devices.append({
                        'name': device.name,
                        'power': 0,
                        'reason': 'Task completed'
                    })
                    if existing_index is not None:
                        devices_to_turn_on.pop(existing_index)
                    continue
                
                # Check if device just completed its task
                if device_state.is_on and completion_status:
                    logger.info(f"Turning off {device.name} - task completed")
                    device_state.has_completed = True
                    optional_devices.append({
                        'name': device.name,
                        'power': 0,
                        'reason': 'Task completed'
                    })
                    if existing_index is not None:
                        devices_to_turn_on.pop(existing_index)
                    continue
            
            # Skip if device is in minimum off time (and not already locked on by Phase 1)
            if existing_index is None and not device_state.is_on and device_state.last_state_change:
                time_since_change = (datetime.now(timezone.utc) - device_state.last_state_change).total_seconds()
                if time_since_change < device.min_off_time:
                    logger.info(f"Skipping {device.name} in tariff mode - minimum off time not met")
                    optional_devices.append({
                        'name': device.name,
                        'power': 0,
                        'reason': 'Minimum off time not met'
                    })
                    continue

            # Determine if charging is still needed
            needs_charging = False

            if has_one_off:
                start = device_state.one_off_charge_start_energy or 0
                # Handle dawn reset (energy_delivered_today resets to 0 at dawn)
                if device.energy_delivered_today < start:
                    device_state.one_off_charge_start_energy = 0
                    start = 0
                delivered = device.energy_delivered_today - start
                if delivered >= device_state.one_off_charge_target:
                    logger.info(f"One-off charge complete for {device.name}: {delivered:.2f}/{device_state.one_off_charge_target:.2f} kWh")
                    device_state.one_off_charge_target = None
                    device_state.one_off_charge_start_energy = None
                    has_one_off = False
                else:
                    needs_charging = True

            if not needs_charging and has_regular:
                if device.energy_delivered_today < device.min_daily_power:
                    needs_charging = True

            if not needs_charging and car_needs_charging:
                needs_charging = True
                logger.info(f"Car {device.name} needs charging on cheap/free power "
                            f"(SoC {device_state.car_soc}%, tier {car_tier})")

            if not needs_charging:
                if device.is_car and not has_one_off and not has_regular:
                    reason = (self._car_skip_reason(device_state, car_tier) if car_tier in ('full', 'hold')
                              else 'Car SoC target met - waiting for solar')
                elif not has_one_off and not has_regular:
                    reason = 'Charge target met'
                else:
                    reason = 'Minimum daily power requirement met'
                logger.info(f"Turning off {device.name} - {reason}")
                optional_devices.append({
                    'name': device.name,
                    'power': 0,
                    'reason': reason
                })
                if existing_index is not None:
                    devices_to_turn_on.pop(existing_index)
                continue

            # If we get here, we need to turn the device on
            logger.info(f"Turning on {device.name} - charge target not yet met")
            
            # For variable amperage devices, set to maximum
            if device.has_variable_amperage:
                max_amperage = device.max_amperage
                power_needed = voltage * max_amperage
                logger.debug(f"Setting {device.name} to maximum amperage: {max_amperage}A ({power_needed}W)")
                if existing_index is not None:
                    devices_to_turn_on[existing_index] = (device_state, power_needed, max_amperage)
                else:
                    devices_to_turn_on.append((device_state, power_needed, max_amperage))
            else:
                power_needed = device.typical_power_draw
                logger.debug(f"Using typical power for {device.name}: {power_needed}W")
                if existing_index is not None:
                    devices_to_turn_on[existing_index] = (device_state, power_needed, None)
                else:
                    devices_to_turn_on.append((device_state, power_needed, None))
                
            if car_needs_charging and not has_one_off and not has_regular:
                turn_on_reason = ('Car below protection floor' if car_tier == 'floor'
                                  else f'Car charging to road trip target ({self.road_trip_hold_soc(device):.0f}%)' if device_state.road_trip
                                  else f'Car charging on cheap power (target {device.car_cheap_soc:.0f}%)')
            else:
                turn_on_reason = 'Minimum daily power requirement not met'
            optional_devices.append({
                'name': device.name,
                'power': power_needed,
                'reason': turn_on_reason
            })

        self.debug_state.optional_devices = optional_devices

    def _apply_state_changes(self, devices_to_turn_on: List[Tuple]):
        """Apply state changes to devices"""
        for device_state in self.device_states.values():
            # Hands-off device: never send it commands. Without this guard a
            # manually-on device would be force-turned-off (anything not in
            # devices_to_turn_on gets switched off below).
            if not device_state.auto_control:
                continue

            # Find if this device should be on
            should_be_on = False
            power_needed = 0
            amperage = None
            
            for turn_on_device, power, amp in devices_to_turn_on:
                if turn_on_device == device_state:
                    should_be_on = True
                    power_needed = power
                    amperage = amp
                    break
            
            # Apply state changes
            if should_be_on:
                if not device_state.is_on or (device_state.device.has_variable_amperage and device_state.current_amperage != amperage):
                    self.set_device_state(device_state, True, amperage)
            else:
                if device_state.is_on:
                    self.set_device_state(device_state, False)

    def _handle_disabled_optimization(self):
        """Handle case when optimization is disabled - leave devices in their current state"""
        optional_devices = []
        for device_state in self.device_states.values():
            device = device_state.device
            current_power = self.get_device_power(device_state) if device_state.is_on else 0
            
            optional_devices.append({
                'name': device.name,
                'power': current_power,
                'reason': 'Optimization disabled - maintaining current state'
            })

        self.debug_state.optional_devices = optional_devices

    def start_control_loop(self):
        """Start the control loop in a separate thread"""
        import threading
        def loop():
            while True:
                self.run_control_loop()
                time.sleep(60)  # Sleep for a minute between iterations
                
        thread = threading.Thread(target=loop, daemon=True)
        thread.start()

    def update_config(self, new_config: dict):
        """Update configuration with new values"""
        try:
            # Load existing config
            current_config = self.load_config()
            
            # Update with new values
            current_config.update(new_config)
            
            # Save updated config
            with open(self.config_file, 'w') as f:
                json.dump(current_config, f, indent=4)
                
            logger.info(f"Configuration updated: {current_config}")
            
        except Exception as e:
            logger.error(f"Failed to update config: {e}")
            raise

if __name__ == "__main__":
    controller = SolarController(
        config_file=os.environ.get('DATA_DIR', '/data') + "/solar_config.json",
        devices_file=os.environ.get('DATA_DIR', '/data') + "/devices.json"
    )
    controller.start_control_loop() 