<!-- https://developers.home-assistant.io/docs/add-ons/presentation#keeping-a-changelog -->

## [1.8.19] - 2026-12-20
### Added
- **Road trip departure time.** Turn on the new "🕐 Depart" toggle on a car's card (or the `switch` "<car> target departure" in HA) and pick a departure time. Until 24 hours before departure the car follows its normal daily rules. It then charges to the road trip level (default 90%) on cheap/free/solar power and holds there (no solar top-up either). Finally it runs a timed final stretch, adjusting the charging amperage every minute so it reaches 100% about 15 minutes before you leave. The final stretch runs on any tariff. If the car is too low to make it on cheap power alone, it starts early at full rate. The departure can also be set from HA via a `text` entity ("07:30" = next 07:30, or "2026-12-27 06:15").
- **Learned kWh per %.** While charging, Solar Control measures how many kWh at the charger move the car's battery by 1% and uses that for planning. It needs the charger's power sensor; the new optional "Battery capacity" field gives it a starting guess. The learned value survives restarts.
- **Car charge limit handling.** New optional "Car Charge Limit Entity" (e.g. `number.zeekr_7x_charging_limit`). Road trip raises the car's own limit to the road trip level, then to 100% for the final stretch, and puts the original value back afterwards. If the car doesn't take the new limit within 5 minutes (e.g. it's asleep), you get an alert.
- **Alerts:**
  - the car stops accepting charge while road trip wants it to charge (10 minutes of charger-on with no draw); the alert names the car's own charge limit when that's the cause
  - the car can't make 100% by departure even at full rate
  - the car's limit couldn't be raised
  - the car's SoC stops updating during the final stretch
  - departure passed below 100%
  - the car is ready
  
  Alerts appear as Home Assistant notifications and clear themselves when resolved. The new optional "Notify Service" setting (grid settings) also sends them to e.g. your phone.
- "<car> road trip status" `sensor` in HA (e.g. "Holding at 90% · final charge 04:35 · depart 07:30"), with the plan in its attributes. The same line is shown on the car's card.

### Changed
- Road trip without a departure time now charges to the road trip level (default 90%, configurable per car) instead of 100%, then clears itself.
- Turning road trip off (e.g. your "car left home" automation) also clears the departure time and restores the car's charge limit. A departure that passed more than an hour ago clears road trip automatically, so the car won't charge to 100% at full rate when it gets home.

## [1.8.18] - 2026-11-12
### Fixed
- Grid power sensor reading `unknown`/`unavailable` (e.g. during a battery fault) is now explicitly treated as "no surplus": available power is 0W so optional loads are shed rather than switched on, and the debug page shows the sensor state and that the controller is failing safe. Previously this only happened as a side effect of a parse error. Note: if your grid sensor is a template that defaults missing inputs to 0 (`float(default=0)`), it will report a bogus number instead of `unknown` — give such templates an `availability:` so this protection can kick in.

## [1.8.17] - 2026-07-08
### Added
- Auto-control switch per device (MQTT discovery + a small "Auto" toggle on each device card): switch it off and Solar Control keeps its hands off that device — no turn-on, no turn-off, no amperage changes — so you or HA automations can control it manually. While off, the device's power draw is treated as ordinary household load (not reallocatable), the debug page lists it as "Manual control", and it overrides everything including the car protection floor and one-off charges. Survives restarts.
- Power optimization master switch as an HA entity (`switch` "Power optimization" under the Solar Control device) — pauses/resumes all device switching from automations. Stays in sync with the dashboard toggle both ways; the legacy `solar_control/optimization_enabled` topic is still published for existing automations.

### Changed
- Road trip button on the device card replaced with a proper toggle switch (green = on) that updates instantly on click — the old button gave almost no on/off feedback.

### Fixed
- `/api/status` reported a hardcoded version `1.0.0`; it now reports the real add-on version.
- Removed dead code (`update_device_states_mqtt` was never called).

## [1.8.16] - 2026-07-08
### Fixed
- MQTT client failed to start on paho-mqtt 2.x ("Unsupported callback API version"): the Dockerfile installed unpinned dependencies instead of requirements.txt, pulling in paho-mqtt 2.x which needs an explicit callback API version. The client now supports both paho 1.x and 2.x, and the image installs the pinned requirements.txt so it matches what the tests run against.

## [1.8.15] - 2026-07-08
### Fixed
- MQTT could never connect inside the HA container ("Failed to get MQTT settings"): the add-on never declared the `mqtt` service in config.yaml and the startup script never exported `IS_HA_ADDON`/`MQTTHOST`/`MQTTPORT`/`MQTTUSER`/`MQTTPASS`, so broker credentials were never handed to the app. The Supervisor services API now supplies them automatically; no MQTT settings need to be entered in the add-on configuration.

## [1.8.14] - 2026-07-08
### Added
- Road trip switches are now real Home Assistant entities via MQTT discovery: each car device gets a `switch` (e.g. `switch.solar_control_<car>_road_trip`) under a "Solar Control" device, usable in automations, dashboards and voice assistants. State stays in sync in both directions (HA switch, add-on UI button, and the automatic clear at 100% SoC), survives HA and add-on restarts, and the switch is removed from HA when a device stops being a car. Requires the MQTT integration (e.g. Mosquitto add-on).

### Fixed
- MQTT connection was silently dropped on the first web request (a Flask `teardown_appcontext` handler ran the shutdown disconnect after every request), so all MQTT publishing effectively died moments after startup. Disconnect now only happens at process exit.
- MQTT availability ("offline" will message) is now retained, so Home Assistant shows the correct availability even if it restarts after the add-on stopped uncleanly.

## [1.8.13] - 2026-07-07
### Added
- Climate entities can now be used as a device's switch entity — the entity picker lists `climate.*` alongside switches and input_booleans, with fans, humidifiers, water heaters and lights available under "Show all". Control already worked domain-generically (`climate/turn_on` / `turn_off`).

### Fixed
- On/off state reading now understands non-switch domains: a climate entity reporting `heat`/`cool`/`auto` etc. counts as on (previously anything that wasn't literally `on` read as off, which would have made the controller fight climate devices). `unavailable`/`unknown` states keep the last-known state instead of reading as off. Applies to the control loop and the dashboard toggles.

## [1.8.12] - 2026-07-06
### Fixed
- Completion sensor could not be removed (and selecting one on the Runtime tab could silently fail to save): the field exists on two tabs and both copies were submitted under the same name, synced only by `change` events that never fire for dropdown picks or programmatic updates — so a stale copy could win on save. Now only the Runtime copy is submitted and the two widgets are mirrored via select/clear callbacks. Verified in a headless browser: set and clear round-trip correctly from either tab.
- Device API now ignores unknown fields instead of failing, so stray form keys can never break a save.

## [1.8.11] - 2026-07-06
### Fixed
- Entity selector: clearing the text of a searchable select now clears the saved value too. Previously the hidden input kept the old entity id, so removing e.g. a completion sensor and saving brought it straight back. Applies to all entity fields on every form.

## [1.8.10] - 2026-07-06
### Added
- Car / EV device type: mark a device as a car (with a state-of-charge sensor) and set two SoC targets — "Always charge to X%" (protection floor: charges immediately at max rate on any tariff when below X%) and "Charge on cheap power to Y%" (topped up during cheap/free tariff windows). Above Y% the car charges on excess solar only, up to 100%.
- Road trip mode: 🧳 button on the car's device card charges to 100% on cheap/free power; automatically clears itself once the car reaches 100%. Survives add-on restarts (persisted in state.json alongside one-off charges).
- New API endpoint `POST /api/devices/<name>/road_trip`; `/api/devices` now includes `car_soc` and `road_trip`.
- Car settings tab in both device forms (dashboard modal and configure page); live SoC shown on the device card.

### Fixed
- Minimum on-time timer no longer resets whenever a variable-amperage device's amperage changes — previously an EV in fluctuating solar could re-arm its own min-on-time window indefinitely and never be shed. Switch commands are also no longer re-sent to devices already in the desired state.
- Run-once completion status now resets in every control mode when the completion sensor goes off. Previously it only reset during cheap/free tariff windows, so on solar-only setups a run-once device would never restart until the add-on was rebooted.
- Control loop is now guarded by a lock: the dashboard's `POST /api/control/run` (fired on page load) can no longer overlap the 60-second background loop and race on shared state.
- A failed Home Assistant API call is no longer treated as an external "device turned off" event — the last-known state is kept, so a brief HA outage can't flap devices or corrupt the power budget.
- `calculate_optimal_amperage` no longer floors the result below a fractional `min_amperage` (e.g. min 6.5A used to become 6A).
- Device add/update API now applies numeric conversions server-side (`Device.from_dict`), so values like `min_daily_power` are stored as numbers rather than strings.
- Device card live-update label corrected from "Wh" to "kWh" for energy delivered.

## [1.8.9] - 2026-03-24
### Added
- Debug page: "← Home" link in toolbar so you can exit debug view
- Debug page: "Available power calculation" breakdown table showing each step — grid power reading, controlled devices added back, raw available, site export limit (if triggered), and bring-forward addition

## [1.8.8] - 2026-03-24
### Fixed
- Min on-time power accounting for variable amperage devices: power budget now uses actual sensor-ratioed draw rather than theoretical `voltage × amperage`. An unplugged EV (drawing ~0W) no longer consumes phantom budget and starves other devices (e.g. HWS) during the min-on-time window.
- Externally-controlled variable amperage devices (`current_amperage is None`): power budget now uses actual sensor power if available, falling back to `typical_power_draw` instead of `max_amperage × voltage`.
- Added `estimate_variable_power()` helper used consistently for all variable amperage power budget calculations in solar mode.

## [1.8.7] - 2026-02-28
### Changed
- Further contrast improvements: sensor card labels, "Mode:" text, section headers, and modal titles bumped from #555/#777 to #999; sensor entity names and unconfigured values from #444 to #777

## [1.8.6] - 2026-02-28
### Changed
- Mobile responsiveness: dashboard collapses to single column on screens ≤640px; card/content/toolbar padding reduced on mobile; modal forms stack vertically; tab buttons wrap
- Improved text contrast: muted grey text lightened from #555→#777 and #666→#888 for better readability on dark background

## [1.8.4] - 2026-02-28
### Fixed
- CSS cache-busting: static asset URLs now include `?v=<version>` so HA ingress always loads fresh CSS after updates
- One-off charge state restore race condition: device states now initialised synchronously before loading saved state on startup
- One-off charge persistence: target and start energy saved to `state.json` every 60s and on set/cancel; restored on restart

## [1.8.3] - 2026-02-28
### Fixed
- Embedded full modal/form CSS in base.html to guarantee correct styling in HA ingress iframe regardless of external CSS caching

## [1.8.2] - 2026-02-28
### Fixed
- Embedded critical modal CSS inline in base.html to bypass HA ingress CSS loading issues
- Modal visibility: added inline `style="display:none"` to modal divs; open/close now uses `el.style.display` directly

## [1.8.0] - 2026-02-28
### Changed
- Dashboard UI redesign: modals for device/grid/battery config, energy chart, compact forms
- One-off charge: persist state to disk (state.json) so it survives restarts

## [1.7.0] - 2026-02-28
### Changed
- One-off charge: charge EV to a kWh target using cheap tariff power

## [1.4.6] - 2025-06-13
### Fixed
- Removed nginx logging to file (was breaking installs)
- Fixed bug where variable current devices would charge at minimum current overnight

## [1.3.70] - 2025-05-25
### Changed
- Added tooltips

## [1.2.11] - 2024-03-19
### Changed
- Added nginx

## [1.2.7] - 2024-03-19
### Changed
- Modified amperage rounding to always round down to nearest whole number
- Added detailed debug logging for amperage control operations

## [1.2.6] - 2024-03-19
### Changed
- Added voltage to config
- More work on variable amperage entities

## [1.2.5] - 2024-03-19
### Changed
- Modified amperage control logic to allow amperage changes during minimum on time
- Separated switch state and amperage control into distinct service calls
- When a device must stay on due to minimum on time, variable amperage devices will now be set to minimum amperage instead of keeping current amperage

## [1.2.4]
### Fixed
- Fix syntax error in control loop implementation
- Improve thread safety for control loop execution
- Fix duplicate method definition in solar controller

## [1.2.3]
### Fixed
- Fix webserver responsiveness when turning devices on/off
- Fix device state setting for variable load devices
- Run control loop in separate thread to prevent blocking
- Improve error handling for device state changes

## [1.2.2]
### Changed
- Refactor control loop for better power optimization
- Improve handling of device priorities
- Fix issue with devices being incorrectly skipped when already on
- Add proper handling of variable load devices in optimization

## [1.2.1]
### Fixed
- Fix data persistence issues
- Improve file handling and permissions
- Add detailed logging for debugging

## [1.2.0]
### Changed
- Add an apparmor profile
- Update to 3.15 base image with s6 v3
- Add a sample script to run as service and constrain in aa profile

## [1.1.0]
### Changed
- Updates

## [1.0.0]
- Initial release
