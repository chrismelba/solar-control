"""Road-trip departure planning.

Pure functions and small state holders with no Home Assistant I/O, so the
scheduling maths can be unit-tested directly. The controller feeds in sensor
readings and acts on the returned DeparturePlan.

Timeline for a road trip with a departure time:

    waiting  - departure is more than LOOKAHEAD away: normal daily car rules
    bulk     - charge to the hold level (default 90%) on cheap/free/solar power
    hold     - at the hold level: don't charge at all, not even on solar
    final    - timed final stretch: amperage adjusted each loop so the car
               reaches 100% about FINISH_BUFFER before departure
    deadline - still below the hold level with no slack left: full rate,
               any tariff, so 100% is still reached by departure
    after_departure - departure time passed and the car isn't full
    complete - the car reached 100%
"""

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

import pytz

DEFAULT_HOLD_SOC = 90.0
DEFAULT_KWH_PER_PCT = 1.0
CHARGE_EFFICIENCY = 0.9            # wall energy -> battery energy, for the capacity seed
FULL_SOC = 99.5                    # treat as 100% (SoC sensors rarely report exactly 100)

LOOKAHEAD = timedelta(hours=24)    # road-trip charging starts this long before departure
FINISH_BUFFER = timedelta(minutes=15)   # aim to be full this long before departure
DEADLINE_SAFETY = timedelta(minutes=30)
PLAN_POWER_FRACTION = 0.75         # final stretch is scheduled at 75% of max power
AMP_DECREASE_INTERVAL = timedelta(minutes=5)
AFTER_DEPARTURE_GRACE = timedelta(hours=1)
AT_RISK_SOC = 98.0                 # alert if projected SoC at departure is below this

# kWh/% learning
LEARN_MIN_SOC_RISE = 3.0
LEARN_ALPHA = 0.3
KWH_PER_PCT_BOUNDS = (0.2, 2.0)
LEARN_IDLE_RESET = timedelta(minutes=10)
LEARN_MAX_INTERVAL = timedelta(minutes=5)   # cap one integration step after a gap
CHARGING_MIN_POWER_W = 300.0

# Ratio of measured power to commanded power (captures taper near 100%)
ACCEPT_RATIO_ALPHA = 0.3
ACCEPT_RATIO_BOUNDS = (0.3, 1.0)


def effective_kwh_per_pct(learned: Optional[float], battery_kwh: Optional[float]) -> float:
    """Best current estimate of wall kWh per 1% of SoC."""
    if learned:
        return learned
    if battery_kwh:
        return battery_kwh / 100.0 / CHARGE_EFFICIENCY
    return DEFAULT_KWH_PER_PCT


class KwhPerPctLearner:
    """Learns how many kWh (measured at the charger) move the car's SoC by 1%.

    Energy is integrated from the charger's power sensor each control loop,
    so it doesn't depend on energy sensors that reset at dawn or per session.
    A sample is taken only after SoC has risen at least LEARN_MIN_SOC_RISE
    since the anchor, which keeps the sensor's ~0.3% noise to ~10% error, and
    samples are smoothed with an EWMA.
    """

    def __init__(self, kwh_per_pct: Optional[float] = None):
        self.kwh_per_pct = kwh_per_pct
        self.anchor_soc: Optional[float] = None
        self.energy_since_anchor = 0.0      # kWh
        self.energy_since_reading = 0.0     # kWh since the last fresh SoC reading
        self.last_update: Optional[datetime] = None
        self.last_charging_at: Optional[datetime] = None
        self.last_reading_key = None

    def reset_anchor(self):
        self.anchor_soc = None
        self.energy_since_anchor = 0.0

    def update(self, now: datetime, power_w: float, soc: Optional[float],
               soc_updated_at: Optional[datetime]) -> None:
        # Integrate energy since the previous update
        if self.last_update is not None:
            dt = min(now - self.last_update, LEARN_MAX_INTERVAL)
            if dt.total_seconds() > 0 and power_w > 0:
                kwh = power_w * dt.total_seconds() / 3600.0 / 1000.0
                self.energy_since_anchor += kwh
                self.energy_since_reading += kwh
        self.last_update = now

        charging = power_w >= CHARGING_MIN_POWER_W
        if charging:
            self.last_charging_at = now
        elif (self.last_charging_at is not None
              and now - self.last_charging_at > LEARN_IDLE_RESET):
            # Charging stopped: SoC readings from here on are not explained by
            # the energy we counted
            self.reset_anchor()
            self.last_charging_at = None

        if soc is None:
            return
        reading_key = soc_updated_at if soc_updated_at is not None else soc
        fresh = reading_key != self.last_reading_key
        if not fresh:
            return
        self.last_reading_key = reading_key
        self.energy_since_reading = 0.0

        if self.anchor_soc is None:
            if charging:
                self.anchor_soc = soc
                self.energy_since_anchor = 0.0
            return
        if soc < self.anchor_soc - 1.0:
            # The car was driven (or the sensor jumped): start over
            self.anchor_soc = soc if charging else None
            self.energy_since_anchor = 0.0
            return
        rise = soc - self.anchor_soc
        if rise >= LEARN_MIN_SOC_RISE:
            sample = self.energy_since_anchor / rise
            lo, hi = KWH_PER_PCT_BOUNDS
            if lo <= sample <= hi:
                if self.kwh_per_pct is None:
                    self.kwh_per_pct = sample
                else:
                    self.kwh_per_pct += LEARN_ALPHA * (sample - self.kwh_per_pct)
            self.anchor_soc = soc
            self.energy_since_anchor = 0.0


def estimate_soc(soc: Optional[float], energy_since_reading_kwh: float,
                 kwh_per_pct: float) -> Optional[float]:
    """Dead-reckon SoC from the last reading plus energy delivered since then
    (the car's SoC sensor can be stale while it sleeps)."""
    if soc is None:
        return None
    if kwh_per_pct <= 0:
        return soc
    return min(100.0, soc + max(0.0, energy_since_reading_kwh) / kwh_per_pct)


def update_accept_ratio(prev: float, power_w: float, voltage: float,
                        amps: Optional[float]) -> float:
    """Smooth the ratio of measured to commanded power."""
    if not amps or amps <= 0 or voltage <= 0:
        return prev
    sample = power_w / (voltage * amps)
    lo, hi = ACCEPT_RATIO_BOUNDS
    sample = max(lo, min(hi, sample))
    return prev + ACCEPT_RATIO_ALPHA * (sample - prev)


@dataclass
class DeparturePlan:
    phase: str
    amps: Optional[float] = None          # amperage to command (variable chargers)
    final_start: Optional[datetime] = None
    eta: Optional[datetime] = None        # expected time of reaching 100%
    projected_soc: Optional[float] = None  # SoC at departure if charging at max from now
    status: str = ''
    committed: Optional[str] = None       # 'deadline' / 'final' once started (sticky)

    @property
    def wants_mandatory_charge(self) -> bool:
        return self.phase in ('final', 'deadline', 'after_departure')

    def to_dict(self) -> dict:
        return {
            'phase': self.phase,
            'amps': self.amps,
            'final_start': self.final_start.isoformat() if self.final_start else None,
            'eta': self.eta.isoformat() if self.eta else None,
            'projected_soc': round(self.projected_soc, 1) if self.projected_soc is not None else None,
            'status': self.status,
        }


def fmt_local(dt: Optional[datetime], tz, now: Optional[datetime] = None) -> str:
    """HH:MM in local time, with the weekday when it isn't today."""
    if dt is None:
        return '--:--'
    local = dt.astimezone(tz)
    if now is not None and local.date() != now.astimezone(tz).date():
        return local.strftime('%a %H:%M')
    return local.strftime('%H:%M')


def _clamp_amps(amps: float, min_amps: Optional[float], max_amps: float) -> float:
    lo = min_amps if min_amps is not None else 0
    return max(lo, min(max_amps, amps))


def rate_limit_amps(target: float, current: Optional[float],
                    last_change: Optional[datetime], now: datetime) -> float:
    """Avoid hammering the charger/car APIs: ignore sub-1A changes and only
    lower the rate every AMP_DECREASE_INTERVAL. Increases (behind schedule)
    apply immediately."""
    if current is None:
        return target
    if abs(target - current) < 1:
        return current
    if target < current and last_change is not None and now - last_change < AMP_DECREASE_INTERVAL:
        return current
    return target


def plan_departure(*, now: datetime, departure: datetime, soc: float, hold_soc: float,
                   kwh_per_pct: float, voltage: float, max_amps: Optional[float],
                   min_amps: Optional[float], fixed_power_w: float,
                   accept_ratio: float = 1.0, current_amps: Optional[float] = None,
                   last_amp_change: Optional[datetime] = None,
                   committed: Optional[str] = None, tz=pytz.utc) -> DeparturePlan:
    """Decide what a road-trip car with a departure time should do right now.

    max_amps is None for chargers without amperage control; fixed_power_w is
    then the charger's (typical) power.
    """
    variable = max_amps is not None and voltage > 0
    p_max_w = voltage * max_amps if variable else fixed_power_w
    p_max_w = max(p_max_w, 1.0)
    remaining_kwh = max(0.0, 100.0 - soc) * kwh_per_pct
    t_max = timedelta(hours=remaining_kwh * 1000.0 / p_max_w)
    depart_str = fmt_local(departure, tz, now)

    hours_to_departure = max(0.0, (departure - now).total_seconds() / 3600.0)
    projected_soc = min(100.0, soc + hours_to_departure * p_max_w / 1000.0 / kwh_per_pct)

    if soc >= FULL_SOC:
        return DeparturePlan('complete', status=f'Ready: {soc:.0f}% · depart {depart_str}',
                             projected_soc=soc)

    max_cmd = max_amps if variable else None
    if now >= departure:
        return DeparturePlan('after_departure', amps=max_cmd, projected_soc=soc,
                             status=f'Departure time passed - finishing charge ({soc:.0f}%)',
                             committed=committed)

    hold_kwh = max(0.0, 100.0 - max(soc, hold_soc)) * kwh_per_pct
    final_start = departure - FINISH_BUFFER - timedelta(
        hours=hold_kwh * 1000.0 / (PLAN_POWER_FRACTION * p_max_w))
    deadline_start = departure - FINISH_BUFFER - t_max - DEADLINE_SAFETY

    # Deadline: below the hold level with no slack left -> full rate
    if soc < hold_soc and (committed == 'deadline' or now >= deadline_start):
        eta = now + t_max
        return DeparturePlan('deadline', amps=max_cmd, final_start=final_start, eta=eta,
                             projected_soc=projected_soc, committed='deadline',
                             status=(f'Behind schedule - full rate on any tariff · '
                                     f'100% ~{fmt_local(eta, tz, now)} · depart {depart_str}'))

    # Final stretch (sticky once started, so SoC noise can't bounce it back to hold)
    if committed is not None or (soc >= hold_soc and now >= final_start):
        time_left_h = (departure - FINISH_BUFFER - now).total_seconds() / 3600.0
        if not variable:
            amps = None
            eta = now + t_max
        else:
            if time_left_h <= 0:
                target = max_amps
            else:
                required_w = remaining_kwh * 1000.0 / time_left_h
                target = math.ceil(required_w / (voltage * max(accept_ratio, 0.1)))
            target = _clamp_amps(target, min_amps, max_amps)
            amps = rate_limit_amps(target, current_amps, last_amp_change, now)
            delivered_w = voltage * amps * max(accept_ratio, 0.1)
            eta = now + timedelta(hours=remaining_kwh * 1000.0 / max(delivered_w, 1.0))
        rate = f'{amps:.0f}A' if amps is not None else 'full rate'
        return DeparturePlan('final', amps=amps, final_start=final_start, eta=eta,
                             projected_soc=projected_soc, committed='final',
                             status=(f'Final charge at {rate} · 100% ~{fmt_local(eta, tz, now)}'
                                     f' · depart {depart_str}'))

    if now < departure - LOOKAHEAD:
        return DeparturePlan('waiting', final_start=final_start, projected_soc=projected_soc,
                             status=(f'Trip planned · road-trip charging starts '
                                     f'{fmt_local(departure - LOOKAHEAD, tz, now)} · depart {depart_str}'))

    if soc < hold_soc:
        return DeparturePlan('bulk', final_start=final_start, projected_soc=projected_soc,
                             status=(f'Charging to {hold_soc:.0f}% on cheap power · final charge '
                                     f'~{fmt_local(final_start, tz, now)} · depart {depart_str}'))

    return DeparturePlan('hold', final_start=final_start, projected_soc=projected_soc,
                         status=(f'Holding at {hold_soc:.0f}% · final charge '
                                 f'{fmt_local(final_start, tz, now)} · depart {depart_str}'))


def parse_departure(value: str, tz, now: datetime) -> Optional[datetime]:
    """Parse a departure time entered by the user into an aware UTC datetime.

    'HH:MM' means the next occurrence of that local time. A full local
    datetime ('YYYY-MM-DDTHH:MM' or 'YYYY-MM-DD HH:MM') must be in the
    future. An empty string returns None (clear). Raises ValueError otherwise.
    """
    value = (value or '').strip()
    if not value:
        return None
    local_now = now.astimezone(tz)
    if len(value) <= 5 and ':' in value:
        hh, mm = value.split(':')
        hour, minute = int(hh), int(mm)
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(f"Invalid time: {value}")
        day = local_now.date()
        for _ in range(2):
            naive = datetime(day.year, day.month, day.day, hour, minute)
            candidate = tz.localize(naive).astimezone(timezone.utc)
            if candidate > now:
                return candidate
            day = day + timedelta(days=1)
        raise ValueError(f"Could not resolve time: {value}")
    naive = datetime.fromisoformat(value.replace(' ', 'T'))
    if naive.tzinfo is not None:
        result = naive.astimezone(timezone.utc)
    else:
        result = tz.localize(naive).astimezone(timezone.utc)
    if result <= now:
        raise ValueError("Departure time is in the past")
    return result


def resolve_tz(name: Optional[str]):
    """pytz timezone for a name, falling back to UTC."""
    if name:
        try:
            return pytz.timezone(name)
        except Exception:
            pass
    return pytz.utc
