"""Coordinator for Zendure integration."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import traceback
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import Enum
from math import sqrt
from pathlib import Path
from typing import Any, cast

from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.auth.providers import homeassistant as auth_ha
from homeassistant.components import bluetooth
from homeassistant.components.number import NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, EventStateChangedData, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_entity_registry_updated_event, async_track_state_change_event
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.loader import async_get_integration

from .api import Api
from .const import (
    CONF_AUTO_MQTT_USER,
    CONF_P1METER,
    CONF_TOTAL_SOLAR,
    DOMAIN,
    EMPTY_SOC_STATES,
    LOW_SOC_STATES,
    PV_CHARGE_FIRST_STATES,
    AcMode,
    DeviceState,
    ManagerMode,
    ManagerState,
    SmartMode,
)
from .device import DeviceSettings, ZendureDevice, ZendureLegacy
from .entity import EntityDevice
from .fusegroup import FuseGroup
from .number import ZendureRestoreNumber
from .select import ZendureRestoreSelect, ZendureSelect
from .sensor import ZendureSensor
from .switch import ZendureSwitch

SCAN_INTERVAL = timedelta(seconds=60)
PRIMARY_DEVICE_DISABLED = "__disabled__"
TRANSFER_TARGET_DISABLED = "__disabled__"

_LOGGER = logging.getLogger(__name__)

PV_CHARGE_FIRST_OPERATIONS = {
    ManagerMode.MATCHING,
    ManagerMode.MATCHING_CHARGE,
    ManagerMode.TRANSFER,
}

P1_CHARGE_LAG_FAST_DEVIATION = 20
P1_EXPORT_TRIM_FAST_DEVIATION = 100
CHARGE_HOLDOFF_SECONDS = 1
PRIMARY_OUTPUT_EXPORT_TRIM_THRESHOLD = 10
MODE_SWITCH_POWER_FLOOR_W = 15
PRIMARY_INPUT_EXPORT_THRESHOLD = MODE_SWITCH_POWER_FLOOR_W
MODE_SWITCH_ENERGY_THRESHOLD_WS = 200
MODE_SWITCH_TO_INPUT_MIN_SECONDS = 10
MODE_SWITCH_TO_OUTPUT_MIN_SECONDS = 2
MODE_SWITCH_MAX_SAMPLE_GAP_SECONDS = 15

P1_CHARGE_LAG_FAST_OPERATIONS = {
    ManagerMode.MATCHING,
    ManagerMode.MATCHING_CHARGE,
    ManagerMode.TRANSFER,
}

P1_EXPORT_TRIM_FAST_OPERATIONS = {
    ManagerMode.MATCHING,
    ManagerMode.MATCHING_DISCHARGE,
    ManagerMode.TRANSFER,
}

type ZendureConfigEntry = ConfigEntry[ZendureManager]


class _OutputClamp(Enum):
    """How a manager mode may route power into home output."""

    NONE = "none"
    PRODUCED_ONLY = "produced_only"
    FULL = "full"


class _TransitionDirection(Enum):
    """Physical AC mode direction protected by a transition gate."""

    INPUT = "input"
    OUTPUT = "output"


@dataclass(slots=True)
class _TransitionCandidate:
    """Accumulated evidence for one device AC mode transition."""

    started_at: datetime
    last_evaluated_at: datetime
    last_power_w: int
    energy_ws: float = 0
    released: bool = False


@dataclass(frozen=True, slots=True)
class _P1RoutingSample:
    """Latest accepted P1 reading and its routing generation."""

    power: int
    observed_at: datetime
    generation: int
    fast_change: bool = False


@dataclass(frozen=True, slots=True)
class _RoutingPolicy:
    """
    Per-mode routing clamps applied after setpoint shaping.

    A charge path is device input. Home output is the inverter output into the
    house: FULL may use battery and PV, PRODUCED_ONLY may use only current PV or
    off-grid production, and NONE forces the output floor to zero.
    """

    charge_allowed: bool
    output_clamp: _OutputClamp
    selected_primary_charge: bool
    selected_primary_output: bool
    strict_output_stop: bool = False
    zero_uses_charge_path: bool = False


@dataclass(frozen=True, slots=True)
class _TransferPlan:
    """Prepared source and receiver targets for one transfer cycle."""

    source: ZendureDevice
    receiver: ZendureDevice
    source_output_target: int
    receiver_input_target: int


@dataclass(frozen=True, slots=True)
class _PowerRoutingIntent:
    """
    Per-cycle input and home-output intent after mode clamps are applied.

    Input is device charging. Home output is power commanded to the house and
    may be PV-only or battery-backed depending on the output clamp.
    """

    # Signed charging target. Negative watts mean device input; zero when not using the input path.
    input_budget: int
    # Non-negative home-output target after mode output clamps.
    home_output_budget: int
    # True when this cycle must use the input/charge executor, including zero-charge hold modes.
    route_input: bool
    # True when home output may use only current PV/off-grid production, not battery power.
    produced_only_output: bool
    # True when switching to input must stop current home output even if bypass is active.
    strict_home_output_stop: bool
    # True when charging should use the selected-primary executor ordering.
    selected_primary_input: bool
    # True when home output should use the selected-primary executor ordering.
    selected_primary_home_output: bool
    # True when selected-primary output may increase above its current reported output.
    selected_primary_output_growth_allowed: bool
    # True when the selected primary may be switched into input mode this cycle.
    selected_primary_input_allowed: bool
    # True when the cycle has proven source power that can justify input mode.
    input_source_available: bool
    # True when an output-mode device may physically switch into input mode.
    input_switch_allowed: bool
    # True when non-empty devices may keep or enter local-PV input handling.
    non_empty_local_input_allowed: bool
    # True when secondary charge may absorb export from a gated selected-primary taper floor.
    blocked_primary_taper_overflow_charge_allowed: bool
    # Measured export watts that should reduce selected-primary home output during input handling.
    primary_output_export_trim: int
    # True when a strong-export cycle may only trim output, never start input.
    trim_home_output_only: bool
    # Optional simultaneous source-output and receiver-input transfer targets.
    transfer_plan: _TransferPlan | None = None


DEFAULT_ROUTING_POLICY = _RoutingPolicy(
    charge_allowed=False,
    output_clamp=_OutputClamp.NONE,
    selected_primary_charge=False,
    selected_primary_output=False,
)

ROUTING_POLICIES = {
    ManagerMode.MATCHING: _RoutingPolicy(
        charge_allowed=True,
        output_clamp=_OutputClamp.FULL,
        selected_primary_charge=True,
        selected_primary_output=True,
    ),
    ManagerMode.MATCHING_DISCHARGE: _RoutingPolicy(
        charge_allowed=False,
        output_clamp=_OutputClamp.FULL,
        selected_primary_charge=False,
        selected_primary_output=True,
    ),
    ManagerMode.MATCHING_CHARGE: _RoutingPolicy(
        charge_allowed=True,
        output_clamp=_OutputClamp.PRODUCED_ONLY,
        selected_primary_charge=True,
        selected_primary_output=True,
        zero_uses_charge_path=True,
    ),
    ManagerMode.STORE_SOLAR: _RoutingPolicy(
        charge_allowed=True,
        output_clamp=_OutputClamp.NONE,
        selected_primary_charge=True,
        selected_primary_output=False,
        strict_output_stop=True,
        zero_uses_charge_path=True,
    ),
    ManagerMode.MANUAL: _RoutingPolicy(
        charge_allowed=True,
        output_clamp=_OutputClamp.FULL,
        selected_primary_charge=True,
        selected_primary_output=True,
        zero_uses_charge_path=True,
    ),
    ManagerMode.TRANSFER: _RoutingPolicy(
        charge_allowed=True,
        output_clamp=_OutputClamp.FULL,
        selected_primary_charge=True,
        selected_primary_output=True,
    ),
    ManagerMode.OFF: DEFAULT_ROUTING_POLICY,
}


def _pv_evidence_for_charge_replacement(device: ZendureDevice) -> int:
    """Return PV evidence safe for reducing selected-primary charge."""
    return max(0, device.solarInput.asInt, -device.pwr_produced)


def _pv_evidence_for_output_replacement(device: ZendureDevice) -> int:
    """Return explicit PV evidence safe for increasing selected-primary output."""
    return max(0, device.solarInput.asInt)


@dataclass(frozen=True, slots=True)
class _PowerRoutingDevice:
    """
    Per-cycle routing facts for one device.

    A produced floor is PV/off-grid power already serving home output. A
    charge floor is power already flowing into a device and should be reduced
    before switching direction. Charge surplus is local PV left for the same
    device's battery after current home output is covered.
    """

    device: ZendureDevice
    # Whether this cycle should send low-SOC PV to charging before preserving home output.
    pv_charge_first: bool
    # Whether polling classified the device as currently serving home output.
    discharging: bool
    # Production-backed output limit allowed for this device in this cycle.
    produced_limit: int
    # Portion of current home output already covered by PV/off-grid production.
    produced_home: int
    # Minimum home output required to keep local PV battery charge within taper.
    taper_output_floor: int
    # Whether the device has an active charge taper in this cycle.
    taper_active: bool
    # Maximum absolute AC input allowed by the device charge limit and taper headroom.
    effective_input_capacity: int
    # Maximum absolute AC input available within the current fuse-group flows.
    fuse_input_capacity: int
    # Current device input that should be reduced before switching direction.
    charge_floor: int
    # Current configured AC-input limit when the device is in input mode.
    requested_input_limit: int
    # Local production left for this device's own battery after current home output.
    charge_surplus: int
    # Explicit bypass production already passing through to home.
    bypass_passthrough: int
    # Whether a previously observed full-bypass supply remains lost while a peer is still charging.
    full_bypass_supply_lost: bool
    # Discharge capacity available after device, fusegroup, and primary-aware limits.
    available_discharge: int
    # Discharge capacity including production that can output even when battery discharge is blocked.
    available_discharge_with_produced: int
    # Current measured home output used as prepared evidence when retiring covered output.
    home_output: int
    # Meter import that would remain after stopping this device's input, as stop evidence.
    input_stop_residual_w: int
    # Prepared evidence for stopping this device's output.
    output_stop_evidence_w: int

    @property
    def active_produced_home(self) -> int:
        """Return current produced power that should remain serving home output."""
        if not self.discharging or self.device.state == DeviceState.SOCFULL:
            return 0
        if self.pv_charge_first:
            return 0
        return self.produced_home

    @property
    def home_output_is_only_produced(self) -> bool:
        """Return whether current home output is fully production-backed."""
        home_output = max(0, self.device.homeOutput.asInt)
        return home_output > 0 and self.produced_home >= home_output


@dataclass(frozen=True, slots=True)
class _PvFloorSummary:
    """Grouped PV floor facts used before a cycle is allowed to switch direction."""

    active_primary_produced_floor: int
    active_non_primary_produced_floor: int
    active_serving_pv_floor: int
    replaceable_non_primary_serving_pv: int
    uncovered_chargeable_serving_pv_floor: int


@dataclass(frozen=True, slots=True)
class _LocalChargeSummary:
    """Grouped local-PV charge facts shared by setpoint shaping and charge execution."""

    active_charge_local_surplus: int
    active_non_primary_local_surplus: int
    idle_non_primary_local_surplus: int
    active_pv_charge_first_home: int
    active_non_primary_empty_chargeable: int
    non_primary_local_chargeable_surplus: int
    selected_primary_local_surplus: int


@dataclass(frozen=True, slots=True)
class _InputSourceSummary:
    """Per-cycle evidence for allowing device input mode."""

    source_budget: int
    meter_export: int
    battery_trim_capacity: int

    @property
    def available(self) -> bool:
        """Return whether there is enough proven source to justify input mode."""
        return self.source_budget >= SmartMode.POWER_START


@dataclass(frozen=True, slots=True)
class _PowerRoutingSnapshot:
    """
    Per-cycle routing view shared by primary-aware manager paths.

    Replaceable secondary PV is secondary home-serving PV that may move to the
    secondary battery because selected-primary PV can cover that home load.
    Uncovered floor is home-serving PV that cannot be replaced yet and blocks
    charge-mode debounce.
    """

    selected_primary: ZendureDevice | None
    primary_aware: bool
    grid_power: int
    charge_devices: tuple[ZendureDevice, ...]
    discharge_devices: tuple[ZendureDevice, ...]
    idle_devices: tuple[ZendureDevice, ...]
    devices: dict[ZendureDevice, _PowerRoutingDevice]

    def route(self, device: ZendureDevice) -> _PowerRoutingDevice:
        """Return routing facts for a device."""
        return self.devices[device]

    def produced_limit(self, device: ZendureDevice) -> int:
        """Return the production-backed output limit for a device."""
        return self.route(device).produced_limit

    def charge_surplus(self, device: ZendureDevice) -> int:
        """Return local production surplus that can remain on the device for charging."""
        return self.route(device).charge_surplus

    def selected_primary_taper_overflow_receivers(self) -> tuple[ZendureDevice, ...]:
        """Return non-primary devices eligible to absorb selected-primary taper overflow."""
        if self.selected_primary is None:
            return ()
        return tuple(
            device
            for device, route in self.devices.items()
            if device is not self.selected_primary
            and (device in self.discharge_devices or route.charge_floor > 0)
            and route.taper_output_floor == 0
            and device.online
            and device.state not in {DeviceState.OFFLINE, DeviceState.SOCFULL, DeviceState.RESERVE_RECOVERY}
            and device.effective_charge_limit < 0
        )

    @property
    def selected_primary_full_bypass_supply_lost(self) -> bool:
        """Return whether the selected primary lost full bypass while peer input remains active."""
        return self.selected_primary is not None and self.route(self.selected_primary).full_bypass_supply_lost

    def active_taper_output_floor(self, devices: list[ZendureDevice]) -> int:
        """Return the total taper-driven output floor for active output devices."""
        return sum(self.route(device).taper_output_floor for device in devices)

    def chargeable_produced_home(self, device: ZendureDevice) -> int:
        """Return produced home output that can move into local charging."""
        route = self.route(device)
        if not route.discharging or not route.home_output_is_only_produced:
            return 0
        if route.device.state in {DeviceState.OFFLINE, DeviceState.SOCFULL} or route.device.charge_limit >= 0:
            return 0
        return min(route.produced_home, -route.device.effective_charge_limit)

    @property
    def selected_primary_bypass_passthrough(self) -> int:
        """Return selected-primary production already passed through explicit bypass."""
        if not self.primary_aware or self.selected_primary is None:
            return 0
        if self.selected_primary not in self.discharge_devices:
            return 0
        route = self.route(self.selected_primary)
        if (
            route.device.state == DeviceState.SOCFULL
            or route.device.is_discharge_blocked()
            or _pv_evidence_for_output_replacement(route.device) > 0
        ):
            return 0
        return route.bypass_passthrough

    @property
    def selected_primary_output_replacement_capacity(self) -> int:
        """Return extra selected-primary PV output that can replace non-primary home PV."""
        if not self.primary_aware or self.selected_primary is None:
            return 0
        if self.selected_primary not in self.discharge_devices:
            return 0

        route = self.route(self.selected_primary)
        device = route.device
        if not device.online or device.state in {DeviceState.OFFLINE, DeviceState.SOCFULL}:
            return 0

        pv_evidence = _pv_evidence_for_output_replacement(device)
        available_output = min(pv_evidence, route.available_discharge_with_produced)
        return max(0, available_output - route.produced_home)

    def non_primary_output_replacements(
        self,
        targets: dict[ZendureDevice, int],
        candidate_devices: list[ZendureDevice],
    ) -> dict[ZendureDevice, int]:
        """Return secondary output targets that selected-primary PV can replace."""
        if not self.primary_aware or self.selected_primary is None:
            return {}

        remaining = self.selected_primary_output_replacement_capacity
        replacements: dict[ZendureDevice, int] = {}
        for device in sorted(candidate_devices, key=lambda dev: dev.electricLevel.asInt):
            if device is self.selected_primary or remaining <= 0:
                continue
            if device.acMode.value == AcMode.INPUT:
                continue

            target = max(0, targets.get(device, 0))
            replacement = min(target, self.chargeable_produced_home(device), remaining)
            if replacement <= 0:
                continue

            replacements[device] = replacement
            remaining -= replacement

        return replacements

    def pv_floor_summary(self) -> _PvFloorSummary:
        """Return floor and replacement facts for one routing cycle."""
        active_primary = (
            self.route(self.selected_primary).active_produced_home
            if self.selected_primary in self.discharge_devices
            else 0
        )
        active_non_primary = sum(
            self.route(device).active_produced_home
            for device in self.discharge_devices
            if device is not self.selected_primary
        )
        active_serving = active_primary + active_non_primary
        primary_charge_replacement = 0
        if self.primary_aware and self.selected_primary is not None and self.selected_primary in self.charge_devices:
            route = self.route(self.selected_primary)
            device = route.device
            if (
                device.online
                and device.state not in {DeviceState.OFFLINE, DeviceState.SOCFULL}
                and device.effective_charge_limit < 0
            ):
                pv_evidence = _pv_evidence_for_charge_replacement(device)
                primary_charge_replacement = min(route.charge_floor, pv_evidence, -device.effective_charge_limit)
        replaceable_non_primary = min(
            active_non_primary,
            primary_charge_replacement + self.selected_primary_output_replacement_capacity,
        )
        return _PvFloorSummary(
            active_primary_produced_floor=active_primary,
            active_non_primary_produced_floor=active_non_primary,
            active_serving_pv_floor=active_serving,
            replaceable_non_primary_serving_pv=replaceable_non_primary,
            uncovered_chargeable_serving_pv_floor=max(0, active_serving - replaceable_non_primary),
        )

    def local_charge_summary(
        self,
        selected_charge_primary: ZendureDevice | None,
        *,
        include_charge_first_home: bool,
    ) -> _LocalChargeSummary:
        """Return local-PV charge facts using the same policy for all primary-aware paths."""
        active_charge_local_surplus = sum(
            self.charge_surplus(device) for device in self.charge_devices if device is not self.selected_primary
        )
        active_non_primary_local_surplus = sum(
            self.charge_surplus(device) for device in self.discharge_devices if device is not self.selected_primary
        )
        idle_non_primary_local_surplus = sum(
            self.charge_surplus(device) for device in self.idle_devices if device is not self.selected_primary
        )
        active_pv_charge_first_home = sum(
            self.chargeable_produced_home(device)
            for device in self.discharge_devices
            if self.route(device).pv_charge_first
        )
        active_non_primary_empty_chargeable = (
            sum(
                self.chargeable_produced_home(device)
                for device in self.discharge_devices
                if (
                    include_charge_first_home
                    and device is not self.selected_primary
                    and self.route(device).pv_charge_first
                )
            )
            if include_charge_first_home
            else 0
        )
        non_primary_local_chargeable_surplus = (
            active_charge_local_surplus
            + active_non_primary_local_surplus
            + idle_non_primary_local_surplus
            + active_non_primary_empty_chargeable
        )
        selected_primary_local_surplus = (
            self.charge_surplus(selected_charge_primary) if selected_charge_primary is not None else 0
        )
        return _LocalChargeSummary(
            active_charge_local_surplus=active_charge_local_surplus,
            active_non_primary_local_surplus=active_non_primary_local_surplus,
            idle_non_primary_local_surplus=idle_non_primary_local_surplus,
            active_pv_charge_first_home=active_pv_charge_first_home,
            active_non_primary_empty_chargeable=active_non_primary_empty_chargeable,
            non_primary_local_chargeable_surplus=non_primary_local_chargeable_surplus,
            selected_primary_local_surplus=selected_primary_local_surplus,
        )

    def input_source_summary(self, p1: int) -> _InputSourceSummary:
        """
        Return source evidence that is allowed to drive input mode.

        Normal, reserve, or near-full devices may have local PV, but that PV is
        not a system surplus source for AC/input mode. Input source evidence is
        limited to full-device bypass/pass-through.
        """
        source_budget = 0
        for route in self.devices.values():
            device = route.device
            if device.state == DeviceState.SOCFULL and device.online and device.reports_pv():
                source_budget += max(route.bypass_passthrough, 0, -device.pwr_produced, device.solarInput.asInt)
            elif (
                device is self.selected_primary
                and device in self.discharge_devices
                and device.state == DeviceState.SOCNEARLYFULL
            ):
                active_home_output = sum(max(0, active.homeOutput.asInt) for active in self.discharge_devices)
                household_demand = max(0, active_home_output + p1)
                source_budget += min(max(0, -p1), max(0, route.taper_output_floor - household_demand))

        battery_trim_capacity = sum(
            max(0, device.homeOutput.asInt - self.route(device).produced_home)
            for device in self.discharge_devices
            if device.reports_battery_backed_home_output()
        )
        return _InputSourceSummary(
            source_budget=source_budget,
            meter_export=max(0, -p1),
            battery_trim_capacity=battery_trim_capacity,
        )

    def has_active_local_input_source(self) -> bool:
        """Return whether an already-input device is consuming its own local production."""
        return any(
            device.acMode.value == AcMode.INPUT
            and device.state not in LOW_SOC_STATES
            and (self.route(device).charge_surplus > 0 or device.reports_active_pv_charge())
            for device in self.devices
        )

    def has_pv_charge_first_source(self) -> bool:
        """Return whether a device has local production that should charge first."""
        return any(
            self.route(device).pv_charge_first
            and (self.route(device).charge_surplus > 0 or self.chargeable_produced_home(device) > 0)
            for device in self.devices
        )

    @property
    def preserves_produced_floor(self) -> bool:
        """Return whether current discharge output should be treated as a production floor."""
        return self.primary_aware or all(
            self.route(device).home_output_is_only_produced for device in self.discharge_devices
        )

    def active_produced_targets(self, devices: list[ZendureDevice]) -> dict[ZendureDevice, int]:
        """Return per-device active produced home targets."""
        return {device: self.route(device).active_produced_home for device in devices}

    def positive_demand_charge_lag(self, setpoint: int) -> bool:
        """Return whether positive P1 should reduce stale charge instead of obeying holdoff."""
        active_charge_floor_total = sum(self.route(device).charge_floor for device in self.charge_devices)
        return setpoint < 0 and active_charge_floor_total > 0 and active_charge_floor_total + setpoint > 0

    def discharge_candidates(
        self,
        active_devices: list[ZendureDevice],
        idle_devices: list[ZendureDevice],
        *,
        promote_idle_devices: bool,
    ) -> list[ZendureDevice]:
        """Return active and promotable idle discharge candidates."""
        candidates = list(active_devices)
        candidates.extend(
            device
            for device in idle_devices
            if self.route(device).produced_limit > 0
            or (promote_idle_devices and self.route(device).available_discharge > 0)
        )
        return sorted(candidates, key=lambda device: device.electricLevel.asInt, reverse=False)


class ZendureManager(DataUpdateCoordinator[None], EntityDevice):
    """
    Coordinate Zendure devices and route P1 meter changes into power commands.

    P1 sensor events enter through _p1_changed(), which parses the
    HomeAssistant event, delegates to _route_p1_update(), and returns whether
    routing actually ran. _route_p1_update() writes simulation rows, applies the
    spike filter, fast-delay debounce, and fast-change checks, then owns the
    prepare/execute lifecycle when a route should be handled. Primary selection
    changes also use _route_p1_update(force=True) so they share simulation and
    reset/restore handling while bypassing event suppression.

    _route_p1_update() resets per-cycle state, calls
    _poll_devices_and_prepare_routing_state(), and passes that setpoint to
    _prepare_power_routing(). _prepare_power_routing() reads _routing_policy(),
    checks _selected_primary_routing_enabled(), builds _power_routing_snapshot(),
    shapes the signed setpoint in _shape_primary_aware_setpoint(), applies
    _clamp_setpoint_for_routing_policy(), and turns the result into
    _power_routing_intent(). _route_p1_update() then calls _execute_power_routing() and
    restores debounce timing after the cycle. _execute_power_routing() dispatches
    to _apply_standard_input(), _apply_primary_input(), _apply_standard_home_output(),
    or _apply_primary_home_output().

    The behavioral routing rules are documented in MANAGER_RULES.md.
    """

    devices: list[ZendureDevice] = []
    fuseGroups: list[FuseGroup] = []
    simulation: bool = False

    def __init__(self, hass: HomeAssistant, entry: ZendureConfigEntry) -> None:
        """Initialize Zendure Manager."""
        super().__init__(hass, _LOGGER, name="Zendure Manager", update_interval=SCAN_INTERVAL, config_entry=entry)
        EntityDevice.__init__(self, hass, "manager", "Zendure Manager", "", "", "")
        self.api = Api()
        self.operation: ManagerMode = ManagerMode.OFF
        self.zero_next = datetime.min
        self.zero_fast = datetime.min
        self.p1meterEvent: Callable[[], None] | None = None
        self._p1_registry_unsub: Callable[[], None] | None = None
        self.p1_history: deque[int] = deque([25, -25], maxlen=8)
        self.p1_factor = 1
        self.p1_charge_lag_last_update = datetime.min
        self.p1_export_trim_last_update = datetime.min
        self.p1_spike_baseline = 0
        self.p1_spike_started: datetime | None = None
        self._p1_routing_lock = asyncio.Lock()
        self._latest_p1: _P1RoutingSample | None = None
        self._p1_generation = 0
        self._p1_consumed_generation = 0
        self._p1_last_routed_power: int | None = None
        self._p1_last_route_finished = datetime.min
        self._p1_followup_task: asyncio.Task[None] | None = None
        self._p1_followup_wakeup = asyncio.Event()
        self._transition_gates_enabled = True
        self._transition_gates_bypassed = False
        self._routing_transition_time: datetime | None = None
        self._transition_candidates: dict[tuple[str, _TransitionDirection], _TransitionCandidate] = {}
        self._transition_candidates_seen: set[tuple[str, _TransitionDirection]] = set()
        self._full_bypass_device_ids: set[str] = set()
        self._full_bypass_loss_pending_ids: set[str] = set()
        self.update_count = 0

        self.charge: list[ZendureDevice] = []
        self.charge_time = datetime.max
        self.charge_debounce_since: datetime | None = None

        self.discharge: list[ZendureDevice] = []
        self.discharge_bypass = 0
        self.idle: list[ZendureDevice] = []
        self.produced = 0

    def _managed_routing_devices(self) -> list[ZendureDevice]:
        """Return devices that currently participate in manager routing."""
        return [device for device in self.devices if device.fuseGroup.value not in (None, 0)]

    def refresh_managed_device_count(self) -> None:
        """Refresh the number of devices configured for manager routing."""
        self.managedDeviceCount.update_value(len(self._managed_routing_devices()))

    def _reset_power_distribution_state(self) -> None:
        """Reset per-cycle distribution state before computing a new routing pass."""
        self.zero_fast = datetime.max
        self.charge.clear()
        self.discharge.clear()
        self.discharge_bypass = 0
        self.idle.clear()
        self.produced = 0
        for fg in self.fuseGroups:
            fg.initPower = True

    def _restore_p1_update_timing(self, time: datetime | None = None) -> None:
        """Restore P1 debounce timers after a routing update."""
        time = time or datetime.now()
        self.zero_next = time + timedelta(seconds=SmartMode.TIMEZERO)
        self.zero_fast = time + timedelta(seconds=SmartMode.TIMEFAST)

    def _update_spike_filter(self, entity: ZendureSwitch, value: int) -> None:
        """Update the automation-controlled spike filter switch."""
        entity.update_value(value)
        self.p1_spike_started = None

    def _spike_filter_settings(self) -> tuple[bool, int, timedelta]:
        """Return whether spike filtering is active, plus its threshold and duration."""
        spike_filter = getattr(self, "spike_filter", None)
        enabled = bool(getattr(spike_filter, "is_on", False))
        threshold = int(getattr(getattr(self, "spike_filter_threshold", None), "asNumber", 0))
        duration_seconds = float(getattr(getattr(self, "spike_filter_duration", None), "asNumber", 0))
        duration = timedelta(seconds=max(0.0, duration_seconds))
        return enabled and threshold > 0 and duration > timedelta(0), threshold, duration

    def _p1_history_average(self) -> int:
        """Return the current recent P1 baseline."""
        return int(sum(self.p1_history) / len(self.p1_history)) if self.p1_history else 0

    def _is_p1_spike_increase(self, p1: int, time: datetime) -> bool:
        """Return whether a short upward P1 increase should still be suppressed as a spike."""
        enabled, threshold, duration = self._spike_filter_settings()
        if not enabled:
            self.p1_spike_started = None
            return False

        if self.p1_spike_started is not None:
            above_threshold = p1 - self.p1_spike_baseline >= threshold
            if above_threshold and time - self.p1_spike_started < duration:
                _LOGGER.debug(
                    "P1 spike suppressed: p1=%sW baseline=%sW threshold=%sW duration=%s",
                    p1,
                    self.p1_spike_baseline,
                    threshold,
                    duration,
                )
                return True

            if above_threshold:
                _LOGGER.debug(
                    "P1 spike released after duration: p1=%sW baseline=%sW threshold=%sW duration=%s",
                    p1,
                    self.p1_spike_baseline,
                    threshold,
                    duration,
                )
            else:
                _LOGGER.debug(
                    "P1 spike ended before duration: p1=%sW baseline=%sW threshold=%sW",
                    p1,
                    self.p1_spike_baseline,
                    threshold,
                )
            self.p1_spike_started = None
            return False

        baseline = self._p1_history_average()
        if p1 - baseline >= threshold:
            self.p1_spike_baseline = baseline
            self.p1_spike_started = time
            _LOGGER.debug(
                "P1 spike candidate started: p1=%sW baseline=%sW threshold=%sW duration=%s",
                p1,
                baseline,
                threshold,
                duration,
            )
            return True

        return False

    @staticmethod
    def _p1_minimum_interval_elapsed(time: datetime, last_update: datetime) -> bool:
        """Return whether the P1 minimum interval elapsed across datetime forms."""
        if last_update == datetime.min:
            return True
        if (time.tzinfo is None) != (last_update.tzinfo is None):
            time = time.replace(tzinfo=None)
            last_update = last_update.replace(tzinfo=None)
        return time - last_update >= SmartMode.P1_MIN_UPDATE

    def _should_fast_track_charge_lag_p1(self, p1: int, time: datetime) -> bool:
        """Return whether P1 should bypass the normal debounce for charge-lag correction."""
        return (
            self._charge_lag_fast_eligible(p1)
            and self._p1_minimum_interval_elapsed(time, self.p1_charge_lag_last_update)
            and self._p1_minimum_interval_elapsed(time, self._p1_last_route_finished)
        )

    def _charge_lag_fast_eligible(self, p1: int) -> bool:
        """Return whether current routing state admits fast charge-lag correction."""
        if (
            abs(p1) <= P1_CHARGE_LAG_FAST_DEVIATION
            or self.operation not in P1_CHARGE_LAG_FAST_OPERATIONS
            or not self._selected_primary_routing_enabled()
        ):
            return False
        routing_devices = self._managed_routing_devices()
        if any(device.reports_active_pv_charge() for device in routing_devices):
            return True
        if any(device in routing_devices and device.reports_pv() for device in self.charge):
            return True

        return any(device.reports_full_bypass_pv() for device in routing_devices) and any(
            device.online and device.state not in {DeviceState.OFFLINE, DeviceState.SOCFULL} and device.charge_limit < 0
            for device in routing_devices
        )

    def _should_fast_track_export_trim_p1(self, p1: int, time: datetime) -> bool:
        """Return whether strong export should bypass debounce to trim battery output."""
        return (
            self._export_trim_fast_eligible(p1)
            and self._p1_minimum_interval_elapsed(time, self.p1_export_trim_last_update)
            and self._p1_minimum_interval_elapsed(time, self._p1_last_route_finished)
        )

    def _export_trim_fast_eligible(self, p1: int) -> bool:
        """Return whether current routing state admits fast export trimming."""
        if (
            p1 >= -P1_EXPORT_TRIM_FAST_DEVIATION
            or self.operation not in P1_EXPORT_TRIM_FAST_OPERATIONS
            or not self._selected_primary_routing_enabled()
        ):
            return False

        return any(device.reports_battery_backed_home_output() for device in self._managed_routing_devices())

    async def loadDevices(self) -> None:
        if (
            self.config_entry is None
            or (data := await Api.Connect(self.hass, dict(self.config_entry.data), True)) is None
        ):
            return
        if (mqtt := data.get("mqtt")) is None:
            return

        # get version number from integration
        integration = await async_get_integration(self.hass, DOMAIN)
        if integration is None:
            _LOGGER.error("Integration not found for domain: %s", DOMAIN)
            return
        self.attr_device_info["sw_version"] = integration.manifest.get("version", "unknown")

        self.operationmode = ZendureRestoreSelect(
            self,
            "Operation",
            {
                0: "off",
                1: "manual",
                2: "smart",
                3: "smart_discharging",
                4: "smart_charging",
                5: "store_solar",
                6: "transfer",
            },
            self.update_operation,
        )
        self.primarydevice = ZendureRestoreSelect(
            self,
            "primary_device",
            {PRIMARY_DEVICE_DISABLED: "none"},
            self.update_primary_device,
            PRIMARY_DEVICE_DISABLED,
        )
        self.transfertarget = ZendureRestoreSelect(
            self,
            "transfer_target_device",
            {TRANSFER_TARGET_DISABLED: "none"},
            self.update_transfer_target,
            TRANSFER_TARGET_DISABLED,
        )
        self.transfertargetsoc = ZendureRestoreNumber(
            self,
            "transfer_target_soc",
            self.update_transfer_target_soc,
            None,
            "%",
            "soc",
            100,
            5,
            NumberMode.BOX,
            True,
            initial_value=100,
        )
        self.operationstate = ZendureSensor(self, "operation_state")
        self.manualpower = ZendureRestoreNumber(
            self,
            "manual_power",
            self.update_manual_power,
            None,
            "W",
            "power",
            12000,
            -12000,
            NumberMode.BOX,
            True,
        )
        self.discharge_recovery_margin = ZendureRestoreNumber(
            self,
            "discharge_recovery_margin",
            self._refresh_discharge_recovery_margin,
            None,
            "%",
            "soc",
            100,
            0,
            NumberMode.BOX,
            True,
        )
        self.min_soc_safety_margin = ZendureRestoreNumber(
            self,
            "min_soc_safety_margin",
            self._refresh_min_soc_safety_margin,
            None,
            "%",
            "soc",
            100,
            0,
            NumberMode.BOX,
            True,
        )
        self.spike_filter = ZendureSwitch(self, "spike_filter", self._update_spike_filter, value=False)
        self.spike_filter_threshold = ZendureRestoreNumber(
            self,
            "spike_filter_threshold",
            None,
            None,
            "W",
            "power",
            3000,
            0,
            NumberMode.BOX,
            True,
            initial_value=800,
        )
        self.spike_filter_duration = ZendureRestoreNumber(
            self,
            "spike_filter_duration",
            None,
            None,
            "s",
            "duration",
            60,
            0,
            NumberMode.BOX,
            True,
            initial_value=3,
        )
        self.managedDeviceCount = ZendureSensor(self, "managed_device_count", state=0)
        self.availableKwh = ZendureSensor(self, "available_kwh", None, "kWh", "energy_storage", None, 1)
        self.totalAvailableKwh = ZendureSensor(self, "total_available_kwh", None, "kWh", "energy_storage", None, 1)
        self.totalKwh = ZendureSensor(self, "total_kwh", None, "kWh", "energy_storage", None, 2)
        self.power = ZendureSensor(self, "power", None, "W", "power", "measurement", 0)
        self.globalSoc = ZendureSensor(self, "global_soc", None, "%", "battery", "measurement", 1)

        # load devices
        for dev in data["deviceList"]:
            try:
                if (deviceId := dev["deviceKey"]) is None or (prodModel := dev["productModel"]) is None:
                    continue
                _LOGGER.info("Adding device: %s %s => %s", deviceId, prodModel, dev)

                init = Api.createdevice.get(prodModel.lower().strip(), None) or Api.createdevice.get(
                    prodModel.lower().replace(" ", "").strip(),
                    None,
                )
                if init is None:
                    _LOGGER.info("Device %s is not supported!", prodModel)
                    continue

                # create the device and mqtt server
                prodName = dev.get("deviceName") or prodModel
                device = init(self.hass, deviceId, prodName, dev)
                device.set_discharge_recovery_margin(self.discharge_recovery_margin.asNumber)
                device.set_min_soc_safety_margin(self.min_soc_safety_margin.asNumber)
                device.discharge_start = device.discharge_limit // 10
                device.discharge_optimal = device.discharge_limit // 4
                Api.devices[deviceId] = device
                device.register_pending_entities()

                auto_mqtt = self.config_entry.data.get(CONF_AUTO_MQTT_USER, False)
                if auto_mqtt and Api.localServer is not None and Api.localServer != "":
                    try:
                        psw = hashlib.md5(deviceId.encode()).hexdigest().upper()[8:24]  # noqa: S324
                        provider = cast("auth_ha.HassAuthProvider", auth_ha.async_get_provider(self.hass))
                        credentials = await provider.async_get_or_create_credentials({"username": deviceId.lower()})
                        user = await self.hass.auth.async_get_user_by_credentials(credentials)
                        if user is None:
                            user = await self.hass.auth.async_create_user(
                                deviceId,
                                group_ids=[GROUP_ID_USER],
                                local_only=True,
                            )
                            await cast("Any", provider).async_add_auth(deviceId.lower(), psw)
                            await self.hass.auth.async_link_user(user, credentials)
                        else:
                            await cast("Any", provider).async_change_password(deviceId.lower(), psw)

                        _LOGGER.info("Managed MQTT user for device: %s", deviceId)

                    except Exception as err:
                        _LOGGER.error("Failed to manage MQTT user for %s: %s", deviceId, err)
                elif auto_mqtt:
                    _LOGGER.debug("Skipping auto MQTT user creation for %s: Local server not configured.", deviceId)

            except Exception as e:
                _LOGGER.error("Unable to create device %s!", e)
                _LOGGER.error(traceback.format_exc())

        self.devices = list(Api.devices.values())
        for device in self.devices:
            device.on_available_kwh_changed = self.refresh_energy_kwh
        self._refresh_discharge_recovery_margin(None, None)
        self._refresh_min_soc_safety_margin(None, None)
        self.refresh_energy_kwh()
        _LOGGER.info("Loaded %s devices", len(self.devices))

        # initialize the api & p1 meter
        self.api.Init(self.config_entry.data, mqtt)
        await self.update_fusegroups()
        self.update_p1meter(self.config_entry.data.get(CONF_P1METER, "sensor.power_actual"))
        await asyncio.sleep(1)  # allow other tasks to run
        self.refresh_primary_device_options()
        self.refresh_transfer_target_options()
        self.register_pending_entities()

    async def update_fusegroups(self) -> None:
        _LOGGER.info("Update fusegroups")

        # updateFuseGroup callback
        async def updateFuseGroup(_entity: ZendureRestoreSelect, _value: Any) -> None:
            await self.update_fusegroups()

        fuseGroups: dict[str, FuseGroup] = {}
        for device in self.devices:
            try:
                if device.fuseGroup.onchanged is None:
                    device.fuseGroup.onchanged = updateFuseGroup

                fg: FuseGroup | None = None
                match device.fuseGroup.state:
                    case "owncircuit" | "group3600":
                        fg = FuseGroup(device.name, 3600, -3600)
                    case "group600_1200":
                        fg = FuseGroup(device.name, 600, -1200)
                    case "group600_2400":
                        fg = FuseGroup(device.name, 600, -2400)
                    case "group800":
                        fg = FuseGroup(device.name, 800, -1200)
                    case "group800_2400":
                        fg = FuseGroup(device.name, 800, -2400)
                    case "group1200":
                        fg = FuseGroup(device.name, 1200, -1200)
                    case "group2000":
                        fg = FuseGroup(device.name, 2000, -2000)
                    case "group2400":
                        fg = FuseGroup(device.name, 2400, -2400)
                    case "group4000":
                        fg = FuseGroup(device.name, 4000, -4000)
                    case "group5000":
                        fg = FuseGroup(device.name, 5000, -5000)
                    case "unused":
                        # only switch off, if Manager is used
                        if self.operation != ManagerMode.OFF:
                            await device.power_off()
                        continue
                    case _:
                        _LOGGER.debug(
                            "Device %s has unsupported fuseGroup state: %s",
                            device.name,
                            device.fuseGroup.state,
                        )
                        continue

                if fg is not None:
                    fg.devices.append(device)
                    fuseGroups[device.deviceId] = fg
            except AttributeError as err:
                _LOGGER.error("Device %s missing fuseGroup attribute: %s", device.name, err)
            except Exception:
                _LOGGER.exception(
                    "Unable to create fusegroup for device %s (%s)",
                    device.name,
                    device.deviceId,
                )

        # Update the fusegroups and select optins for each device
        for device in self.devices:
            try:
                fusegroups: dict[Any, str] = {
                    0: "unused",
                    1: "owncircuit",
                    2: "group600_1200",
                    3: "group600_2400",
                    4: "group800",
                    5: "group800_2400",
                    6: "group1200",
                    7: "group2000",
                    8: "group2400",
                    9: "group3600",
                    10: "group4000",
                    11: "group5000",
                }
                for deviceId, fg in fuseGroups.items():
                    if deviceId != device.deviceId:
                        fusegroups[deviceId] = f"Part of {fg.name} fusegroup"
                device.fuseGroup.setDict(fusegroups)
            except AttributeError as err:
                _LOGGER.error("Device %s missing fuseGroup attribute: %s", device.name, err)
            except Exception:
                _LOGGER.exception(
                    "Unable to update fusegroup options for device %s (%s)",
                    device.name,
                    device.deviceId,
                )

        # Add devices to fusegroups
        for device in self.devices:
            if fg := fuseGroups.get(device.fuseGroup.value):
                device.fuseGrp = fg
                fg.devices.append(device)
            device.setStatus()

        # check if we can split fuse groups
        self.fuseGroups.clear()
        for fg in fuseGroups.values():
            if (
                len(fg.devices) > 1
                and fg.maxpower >= sum(d.discharge_limit for d in fg.devices)
                and fg.minpower <= sum(d.charge_limit for d in fg.devices)
            ):
                for d in fg.devices:
                    self.fuseGroups.append(FuseGroup(d.name, d.discharge_limit, d.charge_limit, [d]))
            else:
                for d in fg.devices:
                    d.fuseGrp = fg
                self.fuseGroups.append(fg)
        self.refresh_primary_device_options()
        self.refresh_transfer_target_options()
        self.refresh_managed_device_count()

    async def _force_routing_update(self) -> None:
        """Force an immediate routing update using the current P1 meter value."""
        if self.config_entry is None or self.operation == ManagerMode.OFF:
            return

        p1meter = self.config_entry.data.get(CONF_P1METER, "sensor.power_actual")
        if p1meter is None or (state := self.hass.states.get(p1meter)) is None:
            return

        try:
            p1 = int(self._p1_factor_for_state(state) * float(state.state))
        except (TypeError, ValueError):
            return

        await self._route_p1_update(p1, datetime.now(), force=True, raise_on_error=True)

    async def update_manual_power(self, _entity: ZendureRestoreNumber, _value: Any) -> None:
        """Handle updates to the manual power setpoint."""
        if self.operation == ManagerMode.MANUAL:
            await self._force_routing_update()

    async def update_operation(self, entity: ZendureSelect, _operation: Any) -> None:
        operation = ManagerMode(entity.value)
        _LOGGER.info("Update operation: %s from: %s", operation, self.operation)

        self.operation = operation
        if operation == ManagerMode.TRANSFER:
            self.refresh_transfer_target_options()
        if operation == ManagerMode.OFF:
            self._cancel_p1_followup(clear_latest=True)
            self._transition_candidates.clear()
            self._transition_candidates_seen.clear()
        if self.p1meterEvent is not None:
            if operation != ManagerMode.OFF and not any(d.online for d in self._managed_routing_devices()):
                _LOGGER.warning("No devices online, not possible to start the operation")
                return

            match self.operation:
                case ManagerMode.OFF:
                    for d in self.devices:
                        await d.power_off()
                case _:
                    await self._force_routing_update()

    async def update_primary_device(self, entity: ZendureSelect, _device_id: Any) -> None:
        """Handle updates to the selected primary device."""
        if entity is not None:
            entity.update_value(_device_id)
        _LOGGER.info("Update primary device: %s", _device_id if _device_id is not None else None)
        self.refresh_transfer_target_options()
        if not self._operation_supports_selected_primary():
            return

        await self._force_routing_update()

    def refresh_primary_device_options(self) -> None:
        """Refresh the selectable primary device list."""
        if not hasattr(self, "primarydevice"):
            return

        options = {PRIMARY_DEVICE_DISABLED: "none"}
        for device in sorted(self._managed_routing_devices(), key=lambda dev: dev.name):
            options[device.deviceId] = device.name
        self.primarydevice.setDict(options)

    async def update_transfer_target(self, entity: ZendureSelect, device_id: Any) -> None:
        """Handle updates to the selected transfer receiver."""
        if entity is not None:
            entity.update_value(device_id)
        _LOGGER.info("Update transfer target device: %s", device_id if device_id is not None else None)
        if self.operation == ManagerMode.TRANSFER:
            await self._force_routing_update()

    async def update_transfer_target_soc(self, entity: ZendureRestoreNumber, value: Any) -> None:
        """Handle updates to the one-shot transfer cutoff."""
        if entity is not None:
            entity.update_value(value)
        if self.operation == ManagerMode.TRANSFER:
            await self._force_routing_update()

    def refresh_transfer_target_options(self) -> None:
        """Refresh transfer receivers, excluding the selected source device."""
        if not hasattr(self, "transfertarget"):
            return

        source = self._selected_primary_device()
        options = {TRANSFER_TARGET_DISABLED: "none"}
        for device in sorted(self._managed_routing_devices(), key=lambda candidate: candidate.name):
            if device is not source:
                options[device.deviceId] = device.name
        self.transfertarget.setDict(options)

    def _selected_transfer_target(self) -> ZendureDevice | None:
        """Return the configured managed transfer receiver."""
        if not hasattr(self, "transfertarget"):
            return None
        device_id = self.transfertarget.value
        if device_id in (None, TRANSFER_TARGET_DISABLED):
            return None
        return next(
            (candidate for candidate in self._managed_routing_devices() if candidate.deviceId == device_id),
            None,
        )

    def _selected_primary_device(self, charging: bool | None = None) -> ZendureDevice | None:
        """Return the selected primary device, optionally filtered by routing direction."""
        if not hasattr(self, "primarydevice"):
            return None

        device_id = self.primarydevice.value
        if device_id in (None, PRIMARY_DEVICE_DISABLED):
            return None

        device = next(
            (candidate for candidate in self._managed_routing_devices() if candidate.deviceId == device_id),
            None,
        )
        if charging is None or device is None:
            return device

        if not device.online or not self._operation_supports_selected_primary():
            return None

        if charging:
            return (
                device
                if device.state not in {DeviceState.OFFLINE, DeviceState.SOCFULL} and device.charge_limit < 0
                else None
            )
        return device if self._available_discharge_power(device, primary_aware=True) > 0 else None

    def _refresh_discharge_recovery_margin(self, _entity: Any, _value: Any) -> None:
        """Propagate the configured discharge recovery margin to all devices."""
        margin = max(0, self.discharge_recovery_margin.asNumber)
        for device in getattr(self, "devices", []):
            device.set_discharge_recovery_margin(margin)
        self.refresh_energy_kwh()

    def _refresh_min_soc_safety_margin(self, _entity: Any, _value: Any) -> None:
        """Propagate the configured min SoC safety margin to all devices."""
        margin = max(0, self.min_soc_safety_margin.asNumber)
        for device in getattr(self, "devices", []):
            device.set_min_soc_safety_margin(margin)
        self.refresh_energy_kwh()

    def refresh_energy_kwh(self) -> None:
        """Refresh all manager energy aggregates derived from device availability."""
        self.availableKwh.update_value(
            sum(device.available_kwh_contribution() for device in self.devices if device.state != DeviceState.OFFLINE),
        )
        self.totalAvailableKwh.update_value(sum(device.available_kwh_contribution() for device in self.devices))
        if hasattr(self, "globalSoc"):
            total_stored_kwh = sum(
                d.electricLevel.asNumber / 100 * d.kWh for d in self.devices if d.state != DeviceState.OFFLINE
            )
            online_kwh = sum(d.kWh for d in self.devices if d.state != DeviceState.OFFLINE)
            self.globalSoc.update_value((total_stored_kwh / online_kwh * 100) if online_kwh > 0 else 0)

    def _available_discharge_power(
        self,
        device: ZendureDevice,
        *,
        primary_aware: bool = False,
        allow_produced_only: bool = False,
    ) -> int:
        """Return the currently available discharge contribution for a device."""
        if not device.is_discharge_capable():
            if allow_produced_only and device.state == DeviceState.SOCRESERVE:
                return self._current_produced_output_limit(device, primary_aware=primary_aware)
            return 0
        if device.is_discharge_blocked():
            return (
                self._current_produced_output_limit(device, primary_aware=primary_aware) if allow_produced_only else 0
            )
        if primary_aware:
            return self._primary_discharge_limit(device)
        return max(0, device.fuseGrp.discharge_limit(device))

    def _current_produced_output_limit(self, device: ZendureDevice, *, primary_aware: bool = False) -> int:
        """Return the solar/off-grid contribution currently available without draining the battery."""
        if not device.online or device.discharge_limit <= 0:
            return 0

        limit = max(0, -device.pwr_produced)
        if primary_aware:
            return min(limit, self._primary_discharge_limit(device))
        return min(limit, max(0, device.fuseGrp.discharge_limit(device)))

    def _primary_charge_limit(self, device: ZendureDevice) -> int:
        """Return the maximum charge power for the primary within its fusegroup."""
        other_input = sum(max(0, other.homeInput.asInt) for other in device.fuseGrp.devices if other is not device)
        return min(0, max(device.effective_charge_limit, device.fuseGrp.minpower + other_input))

    def _primary_discharge_limit(self, device: ZendureDevice) -> int:
        """Return the maximum discharge power for the primary within its fusegroup."""
        other_output = sum(max(0, other.homeOutput.asInt) for other in device.fuseGrp.devices if other is not device)
        return max(0, min(device.discharge_limit, device.fuseGrp.maxpower - other_output))

    def _apply_charge_holdoff(self, setpoint: int, time: datetime, *, allow_charge: bool) -> int:
        """Apply legacy charge staging when transition gates are disabled."""
        if self.charge_time <= time:
            return setpoint

        if self.charge_time == datetime.max:
            self.charge_time = time + timedelta(seconds=CHARGE_HOLDOFF_SECONDS)

        if self._transition_gates_enabled:
            return setpoint
        return setpoint if allow_charge else 0

    @staticmethod
    def _allocate_capped_targets(
        setpoint: int,
        devices: list[ZendureDevice],
        capacities: dict[ZendureDevice, int],
        *,
        direction: int,
        targets: dict[ZendureDevice, int] | None = None,
    ) -> tuple[dict[ZendureDevice, int], int]:
        """Allocate a positive or negative budget across ordered per-device caps."""
        allocated = {device: targets.get(device, 0) if targets is not None else 0 for device in devices}
        if setpoint * direction <= 0:
            return allocated, setpoint

        remaining = abs(setpoint)
        for device in devices:
            if remaining <= 0:
                break
            target = min(max(0, capacities.get(device, 0)), remaining)
            if target <= 0:
                continue
            allocated[device] += direction * target
            remaining -= target

        return allocated, direction * remaining

    def _charge_metrics(self, devices: list[ZendureDevice]) -> tuple[int, int, int]:
        """Recalculate charge metrics for the active fallback devices."""
        for fg in self.fuseGroups:
            fg.initPower = True

        limit = 0
        optimal = 0
        weight = 0
        for device in devices:
            limit += device.fuseGrp.charge_limit(device, devices)
            optimal += device.charge_optimal
            weight += device.pwr_max * (100 - device.electricLevel.asInt)
        return limit, optimal, weight

    @staticmethod
    def _collect_charge_candidates(
        active_devices: list[ZendureDevice],
        idle_devices: list[ZendureDevice],
        *,
        promote_idle_devices: bool = False,
    ) -> tuple[list[ZendureDevice], list[ZendureDevice]]:
        """Promote blocked-low idle devices into the normal charge allocation set."""
        charge_devices = list(active_devices)
        remaining_idle: list[ZendureDevice] = []

        for device in idle_devices:
            if device.state in LOW_SOC_STATES or (promote_idle_devices and device.state != DeviceState.SOCFULL):
                charge_devices.append(device)
            else:
                remaining_idle.append(device)

        return charge_devices, remaining_idle

    @staticmethod
    def _idle_levels(devices: list[ZendureDevice]) -> tuple[int, int]:
        """Return idle SoC bounds for the provided devices."""
        if not devices:
            return 0, 100
        return (
            max(device.electricLevel.asInt for device in devices),
            min(device.electricLevel.asInt if device.state != DeviceState.SOCFULL else 100 for device in devices),
        )

    async def _command_home_output(
        self,
        device: ZendureDevice,
        power: int,
        *,
        allow_bypass_zero: bool = False,
        route: _PowerRoutingDevice | None = None,
        input_stop_residual_w: int | None = None,
        output_stop_evidence_w: int | None = None,
        protect_zero: bool = True,
    ) -> int:
        """Command home output while protecting an active flow from an automatic zero."""
        if route is not None:
            if input_stop_residual_w is None:
                input_stop_residual_w = route.input_stop_residual_w
            if output_stop_evidence_w is None:
                output_stop_evidence_w = route.output_stop_evidence_w
        if power == 0:
            return await self._command_zero_home_output(
                device,
                allow_bypass_zero=allow_bypass_zero,
                input_stop_residual_w=input_stop_residual_w,
                output_stop_evidence_w=output_stop_evidence_w,
                protect_zero=protect_zero,
            )

        if (
            device.acMode.value == AcMode.INPUT
            and self._actual_input_flow(device) > MODE_SWITCH_POWER_FLOOR_W
            and self._flow_protection_active(
                device,
                input_stop_residual_w,
                protect_zero=protect_zero,
            )
        ):
            if not self._flow_stop_allows(
                device,
                _TransitionDirection.OUTPUT,
                input_stop_residual_w,
                protect_zero=protect_zero,
            ):
                hold = self._flow_hold_target(self._actual_input_flow(device))
                await device.power_charge(-hold)
                return 0
            await device.power_charge(0)
        if power > 0 and not self._transition_gate_allows(
            device,
            _TransitionDirection.OUTPUT,
            power,
            self._transition_time(),
        ):
            # Stop grid charging immediately, but keep AC mode in input until
            # residual household demand passes the output transition gate.
            await device.power_charge(0)
            return 0
        return await device.power_discharge(power)

    async def _command_zero_home_output(
        self,
        device: ZendureDevice,
        *,
        allow_bypass_zero: bool,
        input_stop_residual_w: int | None,
        output_stop_evidence_w: int | None,
        protect_zero: bool,
    ) -> int:
        """Apply bypass and active-flow safeguards for a zero home-output target."""
        if allow_bypass_zero and device.can_bypass:
            if getattr(device, "byPass", None) is not None and device.byPass.is_on:
                return 0
            if device.acMode.value == AcMode.OUTPUT and not self._flow_stop_allows(
                device,
                _TransitionDirection.INPUT,
                output_stop_evidence_w,
                protect_zero=protect_zero,
            ):
                hold = self._flow_hold_target(device.homeOutput.asInt)
                result = await device.power_discharge(hold)
            else:
                result = await device.power_bypass()
            return result
        if (
            device.acMode.value == AcMode.INPUT
            and self._transition_gates_enabled
            and not self._transition_gates_bypassed
            and self.operation != ManagerMode.MANUAL
        ):
            return await self._command_input(
                device,
                0,
                input_stop_residual_w=input_stop_residual_w,
                protect_zero=protect_zero,
            )
        if not self._flow_stop_allows(
            device,
            _TransitionDirection.INPUT,
            output_stop_evidence_w,
            protect_zero=protect_zero,
        ):
            hold = self._flow_hold_target(device.homeOutput.asInt)
            return await device.power_discharge(hold)
        return await device.power_discharge(0)

    async def _command_input(
        self,
        device: ZendureDevice,
        power: int,
        *,
        route: _PowerRoutingDevice | None = None,
        input_stop_residual_w: int | None = None,
        output_stop_evidence_w: int | None = None,
        protect_zero: bool = True,
    ) -> int:
        """Command device input while protecting an active flow from an automatic zero."""
        if route is not None:
            if input_stop_residual_w is None:
                input_stop_residual_w = route.input_stop_residual_w
            if output_stop_evidence_w is None:
                output_stop_evidence_w = route.output_stop_evidence_w
        if power >= 0:
            if power == 0 and not self._flow_stop_allows(
                device,
                _TransitionDirection.OUTPUT,
                input_stop_residual_w,
                protect_zero=protect_zero,
            ):
                hold = self._flow_hold_target(self._actual_input_flow(device))
                return await device.power_charge(-hold)
            return await device.power_charge(power)
        if (
            device.acMode.value == AcMode.OUTPUT
            and device.homeOutput.asInt > MODE_SWITCH_POWER_FLOOR_W
            and self._flow_protection_active(
                device,
                output_stop_evidence_w,
                protect_zero=protect_zero,
            )
        ):
            if not self._flow_stop_allows(
                device,
                _TransitionDirection.INPUT,
                output_stop_evidence_w,
                protect_zero=protect_zero,
            ):
                hold = self._flow_hold_target(device.homeOutput.asInt)
                await device.power_discharge(hold)
                return 0
            await device.power_discharge(0)
        if not self._transition_gate_allows(
            device,
            _TransitionDirection.INPUT,
            -power,
            self._transition_time(),
        ):
            return 0
        return await device.power_charge(power)

    @staticmethod
    def _actual_input_flow(device: ZendureDevice) -> int:
        """Return measured AC input after excluding off-grid input."""
        return max(0, device.homeInput.asInt - max(0, device.pwr_offgrid))

    @staticmethod
    def _flow_hold_target(actual_flow_w: int) -> int:
        """Return the nonzero target used while stop evidence is pending."""
        return max(MODE_SWITCH_POWER_FLOOR_W + 1, min(60, max(0, actual_flow_w)))

    def _flow_stop_allows(
        self,
        device: ZendureDevice,
        direction: _TransitionDirection,
        residual_w: int | None,
        *,
        protect_zero: bool,
    ) -> bool:
        """Return whether an automatic command may stop an active same-direction flow."""
        actual_flow = (
            self._actual_input_flow(device)
            if direction is _TransitionDirection.OUTPUT
            else max(0, device.homeOutput.asInt)
        )
        if (
            residual_w is None
            or not self._flow_protection_active(device, residual_w, protect_zero=protect_zero)
            or actual_flow <= MODE_SWITCH_POWER_FLOOR_W
        ):
            self._reset_transition_candidate(device, direction)
            return True
        return self._transition_evidence_allows(
            device,
            direction,
            residual_w,
            self._transition_time(),
        )

    def _flow_protection_active(
        self,
        device: ZendureDevice,
        residual_w: int | None,
        *,
        protect_zero: bool,
    ) -> bool:
        """Return whether this command is subject to automatic flow-stop protection."""
        return (
            protect_zero
            and residual_w is not None
            and device.online
            and self._transition_gates_enabled
            and not self._transition_gates_bypassed
            and self.operation not in {ManagerMode.MANUAL, ManagerMode.OFF}
        )

    def _transition_time(self) -> datetime:
        """Return the timestamp used for transition evidence in this routing cycle."""
        return self._routing_transition_time or datetime.now()

    @staticmethod
    def _transition_elapsed_seconds(start: datetime, end: datetime) -> float:
        """Return non-negative elapsed seconds across naive and aware datetimes."""
        if (start.tzinfo is None) != (end.tzinfo is None):
            start = start.replace(tzinfo=None)
            end = end.replace(tzinfo=None)
        return max(0.0, (end - start).total_seconds())

    @staticmethod
    def _transition_target_mode(direction: _TransitionDirection) -> int:
        """Return the device AC mode represented by a transition direction."""
        return AcMode.INPUT if direction is _TransitionDirection.INPUT else AcMode.OUTPUT

    def _reset_transition_candidate(
        self,
        device: ZendureDevice,
        direction: _TransitionDirection | None = None,
    ) -> None:
        """Reset pending transition evidence for a device and optional direction."""
        for candidate_direction in _TransitionDirection:
            if direction is not None and candidate_direction is not direction:
                continue
            key = (device.deviceId, candidate_direction)
            if self._transition_candidates.pop(key, None) is not None:
                _LOGGER.debug(
                    "AC transition gate reset: device=%s direction=%s",
                    device.name,
                    candidate_direction.value,
                )

    def _transition_gate_allows(
        self,
        device: ZendureDevice,
        direction: _TransitionDirection,
        power_w: int,
        time: datetime,
    ) -> bool:
        """Return whether sustained power evidence permits an automatic AC mode change."""
        key = (device.deviceId, direction)
        self._transition_candidates_seen.add(key)
        target_mode = self._transition_target_mode(direction)
        if (
            not self._transition_gates_enabled
            or self._transition_gates_bypassed
            or self.operation == ManagerMode.MANUAL
            or device.acMode.value == target_mode
        ):
            self._reset_transition_candidate(device)
            return True

        opposite = (
            _TransitionDirection.OUTPUT if direction is _TransitionDirection.INPUT else _TransitionDirection.INPUT
        )
        self._reset_transition_candidate(device, opposite)

        # A stop gate may already be accumulating residual meter evidence for
        # this direction. Keep it while telemetry still shows the old flow.
        active_source_flow = (direction is _TransitionDirection.OUTPUT and self._actual_input_flow(device) > 0) or (
            direction is _TransitionDirection.INPUT
            and device.homeOutput.asInt > 0
            and device.reports_battery_backed_home_output()
        )
        candidate = self._transition_candidates.get(key)
        if active_source_flow:
            if candidate is None:
                self._reset_transition_candidate(device, direction)
            return candidate is not None and candidate.released
        return self._transition_evidence_allows(device, direction, power_w, time)

    def _transition_evidence_allows(
        self,
        device: ZendureDevice,
        direction: _TransitionDirection,
        power_w: int,
        time: datetime,
    ) -> bool:
        """Accumulate the shared duration and energy evidence for one direction."""
        key = (device.deviceId, direction)
        self._transition_candidates_seen.add(key)
        power_w = max(0, int(power_w))
        if power_w <= MODE_SWITCH_POWER_FLOOR_W:
            self._reset_transition_candidate(device, direction)
            return False

        candidate = self._transition_candidates.get(key)
        if candidate is None:
            self._transition_candidates[key] = _TransitionCandidate(time, time, power_w)
            _LOGGER.debug(
                "AC transition gate started: device=%s direction=%s power=%sW",
                device.name,
                direction.value,
                power_w,
            )
            return False
        if candidate.released:
            return True

        sample_gap = self._transition_elapsed_seconds(candidate.last_evaluated_at, time)
        if sample_gap > MODE_SWITCH_MAX_SAMPLE_GAP_SECONDS:
            candidate.started_at = time
            candidate.last_evaluated_at = time
            candidate.last_power_w = power_w
            candidate.energy_ws = 0
            _LOGGER.debug(
                "AC transition gate restarted after sample gap: device=%s direction=%s gap=%.3fs",
                device.name,
                direction.value,
                sample_gap,
            )
            return False

        candidate.energy_ws += min(candidate.last_power_w, power_w) * sample_gap
        candidate.last_evaluated_at = time
        candidate.last_power_w = power_w
        elapsed = self._transition_elapsed_seconds(candidate.started_at, time)
        minimum_seconds = (
            MODE_SWITCH_TO_INPUT_MIN_SECONDS
            if direction is _TransitionDirection.INPUT
            else MODE_SWITCH_TO_OUTPUT_MIN_SECONDS
        )
        candidate.released = (
            elapsed >= minimum_seconds and candidate.energy_ws + 1e-6 >= MODE_SWITCH_ENERGY_THRESHOLD_WS
        )
        _LOGGER.debug(
            "AC transition gate evaluated: device=%s direction=%s power=%sW elapsed=%.3fs energy=%.1fWs released=%s",
            device.name,
            direction.value,
            power_w,
            elapsed,
            candidate.energy_ws,
            candidate.released,
        )
        return candidate.released

    def _pending_transition_due(self) -> datetime | None:
        """Return the earliest release deadline among pending transition candidates."""
        deadlines: list[datetime] = []
        for (_device_id, direction), candidate in self._transition_candidates.items():
            if candidate.released or candidate.last_power_w <= MODE_SWITCH_POWER_FLOOR_W:
                continue
            minimum_seconds = (
                MODE_SWITCH_TO_INPUT_MIN_SECONDS
                if direction is _TransitionDirection.INPUT
                else MODE_SWITCH_TO_OUTPUT_MIN_SECONDS
            )
            duration_due = candidate.started_at + timedelta(seconds=minimum_seconds)
            remaining_ws = max(0.0, MODE_SWITCH_ENERGY_THRESHOLD_WS - candidate.energy_ws)
            energy_due = candidate.last_evaluated_at + timedelta(seconds=remaining_ws / candidate.last_power_w)
            deadlines.append(max(duration_due, energy_due))
        return min(deadlines) if deadlines else None

    def _finish_transition_cycle(self) -> None:
        """Drop candidates that no longer appeared in the prepared execution path."""
        unseen = set(self._transition_candidates) - self._transition_candidates_seen
        for key in unseen:
            self._transition_candidates.pop(key)
            _LOGGER.debug(
                "AC transition gate reset: device_id=%s direction=%s",
                key[0],
                key[1].value,
            )
        self._transition_candidates_seen.clear()

    async def _stop_home_output_for_input(
        self,
        device: ZendureDevice,
        *,
        allow_bypass_zero: bool,
        route: _PowerRoutingDevice | None = None,
        protect_zero: bool = True,
    ) -> None:
        """Stop home output before input, optionally using bypass as the zero-output command."""
        # pwr_offgrid devices may otherwise import from grid when stopped exactly at zero.
        if device.pwr_offgrid == 0:
            await self._command_home_output(
                device,
                0,
                allow_bypass_zero=allow_bypass_zero,
                route=route,
                protect_zero=protect_zero,
            )
        else:
            await device.power_discharge(-10)

    def _allocate_produced_floor(
        self,
        setpoint: int,
        devices: list[ZendureDevice],
        *,
        primary_aware: bool = False,
    ) -> tuple[dict[ZendureDevice, int], int]:
        """Assign the current solar/off-grid contribution before any battery-backed discharge."""
        targets = dict.fromkeys(devices, 0)
        if setpoint <= 0 or not devices:
            return targets, setpoint

        produced_caps = {
            device: self._current_produced_output_limit(device, primary_aware=primary_aware) for device in devices
        }
        total_cap = sum(produced_caps.values())
        if total_cap == 0:
            return targets, setpoint

        remaining = min(setpoint, total_cap)
        remaining_cap = total_cap
        for d in sorted(devices, key=lambda d: d.electricLevel.asInt):
            cap = produced_caps[d]
            if cap == 0:
                continue
            pwr = int(remaining * cap / remaining_cap) if remaining_cap != 0 else 0
            remaining_cap -= cap
            if remaining_cap < remaining - pwr:
                pwr = max(remaining - remaining_cap, 0)
            pwr = min(pwr, remaining, cap)
            targets[d] += pwr
            remaining -= pwr

        allocated = min(setpoint, total_cap) - remaining
        return targets, setpoint - allocated

    def _add_battery_remainder(
        self,
        targets: dict[ZendureDevice, int],
        setpoint: int,
        devices: list[ZendureDevice],
        idle_lvlmax: int,
        *,
        primary_aware: bool = False,
    ) -> int:
        """Distribute the battery-backed remainder on top of the solar floor."""
        if setpoint <= 0:
            return 0

        battery_limit = 0
        battery_optimal = 0
        battery_weight = 0
        battery_caps: dict[ZendureDevice, int] = {}
        for d in devices:
            total_limit = self._available_discharge_power(d, primary_aware=primary_aware, allow_produced_only=True)
            cap = 0 if d.is_discharge_blocked() else max(0, total_limit - targets[d])
            battery_caps[d] = cap
            battery_limit += cap
            battery_weight += cap * d.electricLevel.asInt
            if cap > 0:
                battery_optimal += d.discharge_optimal

        setpoint = min(setpoint, battery_limit)
        dev_start = max(0, setpoint - battery_optimal * 2) if setpoint > SmartMode.POWER_START else 0
        limit = battery_limit
        for d in devices:
            cap = battery_caps[d]
            if cap == 0:
                continue
            pwr = int(setpoint * (cap * d.electricLevel.asInt) / battery_weight) if battery_weight != 0 else 0
            battery_weight -= cap * d.electricLevel.asInt

            limit -= cap
            if limit < setpoint - pwr:
                pwr = max(setpoint - limit, 0)
            pwr = min(pwr, setpoint, cap)

            targets[d] += pwr
            setpoint -= pwr
            dev_start += 1 if pwr != 0 and d.electricLevel.asInt + 3 < idle_lvlmax else 0

        return dev_start

    async def _start_idle_discharge_devices(
        self,
        idle_devices: list[ZendureDevice],
        dev_start: int,
        *,
        primary_aware: bool = False,
    ) -> None:
        """Start additional idle devices when the remainder distribution requires it."""
        if dev_start <= 0 or not idle_devices:
            return

        idle_devices.sort(key=lambda d: d.electricLevel.asInt, reverse=True)
        for d in idle_devices:
            if self._available_discharge_power(d, primary_aware=primary_aware) > 0:
                if primary_aware:
                    await self._command_home_output(d, SmartMode.POWER_START, allow_bypass_zero=True)
                else:
                    await self._command_home_output(d, SmartMode.POWER_START)
                if (dev_start := dev_start - d.discharge_optimal * 2) <= 0:
                    break

    async def _async_update_data(self) -> None:

        def isBleDevice(device: ZendureDevice, si: bluetooth.BluetoothServiceInfoBleak) -> bool:
            for d in si.manufacturer_data.values():
                try:
                    if len(d) <= 1:
                        continue
                    sn = d.decode("utf8")[:-1]
                    if device.snNumber.endswith(sn):
                        _LOGGER.info("Found Zendure Bluetooth device: %s", si)
                        device.attr_device_info["connections"] = {("bluetooth", str(si.address))}
                        return True
                except Exception as e:
                    _LOGGER.debug("Error decoding bluetooth manufacturer data: %s", e)
                    continue
            return False

        time = datetime.now()
        kwh = 0
        for device in self.devices:
            kwh += device.kWh
            if isinstance(device, ZendureLegacy) and device.bleMac is None:
                for si in bluetooth.async_discovered_service_info(self.hass, False):
                    if isBleDevice(device, si):
                        break

            _LOGGER.debug("Update device: %s (%s)", device.name, device.deviceId)
            await device.dataRefresh(self.update_count)
            if device.hemsState.is_on and (time - device.hemsStateUpdated).total_seconds() > SmartMode.HEMSOFF_TIMEOUT:
                device.hemsState.update_value(0)
            device.setStatus()
            device.update_device_state()
        self.update_count += 1
        self.totalKwh.update_value(kwh)
        self.refresh_energy_kwh()

        # Manually update the timer
        if self.hass and self.hass.loop.is_running():
            self._schedule_refresh()

    def _get_total_solar_power(self) -> float:
        """Return total solar power in watts from configured sensor or Zendure PV sum."""
        total_solar_sensor = self.config_entry.data.get(CONF_TOTAL_SOLAR) if self.config_entry else None
        if total_solar_sensor:
            state = self.hass.states.get(total_solar_sensor)
            if state is not None and state.state not in (None, "", "unknown", "unavailable"):
                try:
                    uom = state.attributes.get("unit_of_measurement", "W")
                    if uom in ("kWh", "Wh", "MWh", "megawatt_hour"):
                        _LOGGER.warning(
                            "Configured total solar sensor %s reports energy (%s) instead of power (W/kW)",
                            total_solar_sensor,
                            uom,
                        )
                    else:
                        val = float(state.state)
                        factor = 1000 if uom in ("kW", "kilowatt", "kilowatts") else 1
                        return max(0.0, val * factor)
                except (ValueError, TypeError):
                    _LOGGER.debug("Could not parse total solar state: %s", state.state)

        return float(
            sum(
                max(0, d.solarInput.asInt, -d.pwr_produced)
                for d in getattr(self, "devices", [])
                if d.online and d.state != DeviceState.OFFLINE
            )
        )

    def _update_grid_charge_accounting(self, p1: int, time: datetime) -> None:
        """Attribute true AC grid charging energy across AC-capable devices."""
        devices = getattr(self, "devices", [])
        ac_devices = [d for d in devices if getattr(d, "aggrNetGridCharge", None) is not None]
        if not ac_devices:
            return

        def _ac_input(device: ZendureDevice) -> int:
            if not device.online or device.state == DeviceState.OFFLINE:
                return 0
            return max(0, device.homeInput.asInt - max(0, device.pwr_offgrid))

        charging_devices = [d for d in ac_devices if _ac_input(d) > 0]
        if not charging_devices:
            for d in ac_devices:
                if d.aggrNetGridCharge is not None:
                    d.aggrNetGridCharge.aggregate(time, 0)
            return

        primary = self._selected_primary_device()
        ordered_charging: list[ZendureDevice] = []
        if primary is not None and primary in charging_devices:
            ordered_charging.append(primary)
        ordered_charging.extend(d for d in charging_devices if d is not primary)

        solar_budget = self._get_total_solar_power()
        grid_import_budget = float(max(0, p1))

        # Phase A: Solar allocation (primary first, battery-first)
        grid_demands: dict[ZendureDevice, float] = {}
        for d in ordered_charging:
            ac_in = float(_ac_input(d))
            solar_alloc = min(ac_in, solar_budget)
            solar_budget -= solar_alloc
            grid_demands[d] = max(0.0, ac_in - solar_alloc)

        # Phase B: Grid import attribution (secondary first, bounded by physical P1 import)
        grid_charges: dict[ZendureDevice, float] = {}
        for d in ordered_charging:
            if d is not primary:
                charge = min(grid_demands[d], grid_import_budget)
                grid_charges[d] = charge
                grid_import_budget -= charge

        if primary in ordered_charging:
            charge = min(grid_demands[primary], grid_import_budget)
            grid_charges[primary] = charge
            grid_import_budget -= charge

        # Phase C: Update energy counters for all AC-capable devices
        for d in ac_devices:
            if d.aggrNetGridCharge is not None:
                try:
                    d.aggrNetGridCharge.aggregate(time, grid_charges.get(d, 0.0))
                except Exception as e:
                    _LOGGER.error("Error updating aggrNetGridCharge for %s: %s", d.name, e)

    def update_p1meter(self, p1meter: str | None) -> None:
        """Update the P1 meter sensor."""
        _LOGGER.debug("Updating P1 meter to: %s", p1meter)
        self._cancel_p1_followup(clear_latest=True)
        if self.p1meterEvent:
            self.p1meterEvent()
        if self._p1_registry_unsub is not None:
            self._p1_registry_unsub()
            self._p1_registry_unsub = None
        if p1meter:
            self.p1meterEvent = async_track_state_change_event(self.hass, [p1meter], self._p1_changed)
            total_solar = self.config_entry.data.get(CONF_TOTAL_SOLAR) if self.config_entry else None
            tracked_ids = list({eid for eid in (p1meter, total_solar) if isinstance(eid, str) and eid})
            self._p1_registry_unsub = async_track_entity_registry_updated_event(
                self.hass,
                tracked_ids,
                self._p1_entity_renamed,
            )
            if (entity := self.hass.states.get(p1meter)) is not None:
                self._p1_factor_for_state(entity)
        else:
            self.p1meterEvent = None

    async def _p1_entity_renamed(self, event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        """Update config entry and rebind P1 tracking when a configured meter or solar entity is renamed."""
        data = event.data
        if data.get("action") != "update" or "old_entity_id" not in data or self.config_entry is None:
            return
        old_id = data["old_entity_id"]
        new_id = data["entity_id"]
        new_data = dict(self.config_entry.data)
        updated = False
        for key in (CONF_P1METER, CONF_TOTAL_SOLAR):
            if new_data.get(key) == old_id:
                new_data[key] = new_id
                updated = True
        if updated:
            if self.hass.config_entries.async_get_entry(self.config_entry.entry_id) is not None:
                self.hass.config_entries.async_update_entry(self.config_entry, data=new_data)
            self.update_p1meter(new_data.get(CONF_P1METER, "sensor.power_actual"))

    def _p1_factor_for_state(self, state: Any) -> int:
        """Resolve and cache the watt multiplier from a state's unit_of_measurement."""
        attributes = getattr(state, "attributes", None)
        if isinstance(attributes, Mapping):
            uom = attributes.get("unit_of_measurement")
            if uom in ("kW", "kilowatt", "kilowatts"):
                self.p1_factor = 1000
            elif uom in ("W", "watt", "watts"):
                self.p1_factor = 1
        return self.p1_factor

    def writeSimulation(self, time: datetime, p1: int) -> None:
        if not Path("simulation.csv").exists():
            with Path("simulation.csv").open("w") as f:
                f.write(
                    "Time;P1;Operation;Battery;Solar;Home;SetPoint;--;"
                    + ";".join(
                        [
                            f"bat;Prod;Home;{
                                json.dumps(
                                    DeviceSettings(
                                        d.name,
                                        d.fuseGrp.name,
                                        d.charge_limit,
                                        d.discharge_limit,
                                        d.maxSolar,
                                        d.kWh,
                                        d.socSet.asNumber,
                                        d.minSoc.asNumber,
                                    ),
                                    default=vars,
                                )
                            }"
                            for d in self.devices
                        ],
                    )
                    + "\n",
                )

        with Path("simulation.csv").open("a") as f:
            data = ""
            tbattery = 0
            tsolar = 0
            thome = 0

            for d in self.devices:
                tbattery += (pwr_battery := d.batteryOutput.asInt - d.batteryInput.asInt)
                tsolar += (pwr_solar := d.solarInput.asInt)
                thome += (pwr_home := d.homeOutput.asInt - d.homeInput.asInt)
                data += f";{pwr_battery};{pwr_solar};{pwr_home};{d.electricLevel.asInt}"

            f.write(
                f"{time};{p1};{self.operation};{tbattery};{tsolar};{thome};{self.manualpower.asNumber};" + data + "\n",
            )

    def _p1_value_from_event(self, event: Event[EventStateChangedData]) -> int | None:
        """Return the P1 watt value from a HomeAssistant state-change event."""
        if not self.hass.is_running or (new_state := event.data["new_state"]) is None:
            return None

        try:
            return int(self._p1_factor_for_state(new_state) * float(new_state.state))
        except (TypeError, ValueError):
            return None

    def _is_fast_p1_change(self, p1: int) -> bool:
        """Return whether the new P1 value is a fast change without mutating history."""
        if len(self.p1_history) <= 1:
            return False

        avg = self._p1_history_average()
        stddev = SmartMode.P1_STDDEV_FACTOR * max(
            SmartMode.P1_STDDEV_MIN,
            sqrt(sum(pow(i - avg, 2) for i in self.p1_history) / len(self.p1_history)),
        )
        return abs(p1 - avg) > stddev or abs(p1 - self.p1_history[0]) > stddev

    def _record_p1_history(self, p1: int, *, reset: bool = False) -> None:
        """Append a P1 value to recent history, optionally starting a new window."""
        if reset:
            self.p1_history.clear()
        self.p1_history.append(p1)

    def _new_p1_sample(self, p1: int, time: datetime, *, fast_change: bool = False) -> _P1RoutingSample:
        """Publish the newest accepted P1 reading."""
        self._p1_generation += 1
        sample = _P1RoutingSample(p1, time, self._p1_generation, fast_change)
        self._latest_p1 = sample
        self._p1_followup_wakeup.set()
        return sample

    def _p1_followup_active(self) -> bool:
        """Return whether a trailing P1 worker is active."""
        return self._p1_followup_task is not None and not self._p1_followup_task.done()

    def _p1_followup_due(self, sample: _P1RoutingSample) -> datetime:
        """Return the earliest existing routing deadline for a pending sample."""
        route_floor = self._p1_last_route_finished + SmartMode.P1_MIN_UPDATE
        fast_deadlines: list[datetime] = []
        if self._charge_lag_fast_eligible(sample.power):
            fast_deadlines.append(self.p1_charge_lag_last_update + SmartMode.P1_MIN_UPDATE)
        if self._export_trim_fast_eligible(sample.power):
            fast_deadlines.append(self.p1_export_trim_last_update + SmartMode.P1_MIN_UPDATE)

        if fast_deadlines:
            sample_due: datetime | None = min(fast_deadlines)
        elif sample.generation <= self._p1_consumed_generation:
            sample_due = None
        else:
            sample_due = self.zero_fast if sample.fast_change else self.zero_next

        transition_due = self._pending_transition_due()
        if sample_due is not None and transition_due is not None:
            due = min(sample_due, transition_due)
        elif sample_due is not None:
            due = sample_due
        elif transition_due is not None:
            due = transition_due
        else:
            due = route_floor

        return max(route_floor, due)

    def _consume_p1_sample(self, sample: _P1RoutingSample, *, routed: bool = False) -> None:
        """Mark a P1 generation handled and optionally record its routed power."""
        self._p1_consumed_generation = max(self._p1_consumed_generation, sample.generation)
        if routed:
            self._p1_last_routed_power = sample.power

    def _p1_followup_needed(self, sample: _P1RoutingSample) -> bool:
        """Return whether a pending generation needs another routing cycle."""
        if self._pending_transition_due() is not None:
            return True
        if sample.generation <= self._p1_consumed_generation:
            return False
        if (
            self._p1_last_routed_power is not None
            and abs(sample.power - self._p1_last_routed_power) <= SmartMode.POWER_TOLERANCE
        ):
            _LOGGER.debug(
                "P1 follow-up consumed within tolerance: p1=%sW routed=%sW generation=%s",
                sample.power,
                self._p1_last_routed_power,
                sample.generation,
            )
            self._consume_p1_sample(sample)
            return False
        return True

    def _ensure_p1_followup(self) -> None:
        """Ensure one worker will process the latest pending P1 sample."""
        self._p1_followup_wakeup.set()
        if self._p1_followup_active():
            return
        latest = self._latest_p1
        if latest is None or (
            latest.generation <= self._p1_consumed_generation and self._pending_transition_due() is None
        ):
            return
        self._p1_followup_task = self.hass.async_create_task(self._run_p1_followup())

    def _cancel_p1_followup(self, *, clear_latest: bool = False) -> None:
        """Cancel pending trailing P1 routing work."""
        task = self._p1_followup_task
        self._p1_followup_task = None
        if task is not None and not task.done():
            task.cancel()
        self._p1_followup_wakeup.set()
        if clear_latest:
            self._latest_p1 = None
            self._p1_consumed_generation = self._p1_generation

    async def _wait_for_p1_followup(self, delay: float) -> None:
        """Wait until a pending deadline or a newer sample asks for recalculation."""
        self._p1_followup_wakeup.clear()
        with suppress(TimeoutError):
            await asyncio.wait_for(self._p1_followup_wakeup.wait(), timeout=delay)

    async def _run_p1_followup(self) -> None:
        """Route the latest pending P1 sample at its existing timing boundary."""
        current_task = asyncio.current_task()
        try:
            while True:
                if self._p1_routing_lock.locked():
                    async with self._p1_routing_lock:
                        pass
                    continue

                sample = self._latest_p1
                if sample is None or not self._p1_followup_needed(sample):
                    return

                due = self._p1_followup_due(sample)
                delay = (due - datetime.now()).total_seconds()
                if delay > 0:
                    _LOGGER.debug(
                        "P1 follow-up waiting %.3fs: p1=%sW generation=%s",
                        delay,
                        sample.power,
                        sample.generation,
                    )
                    await self._wait_for_p1_followup(delay)
                    continue

                async with self._p1_routing_lock:
                    sample = self._latest_p1
                    if sample is None or not self._p1_followup_needed(sample):
                        continue
                    if (self._p1_followup_due(sample) - datetime.now()).total_seconds() > 0:
                        continue
                    _LOGGER.debug(
                        "P1 follow-up routing: p1=%sW generation=%s",
                        sample.power,
                        sample.generation,
                    )
                    await self._run_p1_routing_update(
                        sample,
                        force=False,
                        raise_on_error=False,
                        scheduled=True,
                    )
        except asyncio.CancelledError:
            _LOGGER.debug("P1 follow-up cancelled")
            raise
        except Exception:
            _LOGGER.exception("P1 follow-up failed")
        finally:
            if self._p1_followup_task is current_task:
                self._p1_followup_task = None

    async def _p1_changed(self, event: Event[EventStateChangedData]) -> bool:
        """Parse a P1 sensor update and return whether it triggered routing."""
        if (p1 := self._p1_value_from_event(event)) is None:
            return False
        return await self._route_p1_update(p1, datetime.now())

    async def _route_p1_update(
        self,
        p1: int,
        time: datetime,
        *,
        force: bool = False,
        raise_on_error: bool = False,
    ) -> bool:
        """
        Run the high-level P1 routing pipeline and return whether routing ran.

        Normal P1 events pass through suppression and debounce first. Forced
        updates reuse the same simulation and routing lifecycle but bypass those
        filters; this is used when a primary selection change must immediately
        re-evaluate the current P1 value.
        """
        if ZendureManager.simulation:
            self.writeSimulation(time, p1)

        self._update_grid_charge_accounting(p1, time)

        input_mode_transition_possible = any(
            device.online and device.acMode.value == AcMode.INPUT for device in self._managed_routing_devices()
        )
        if not force and self._is_p1_spike_increase(p1, time):
            if not input_mode_transition_possible:
                return False
            # Charge reduction is the first stage of the output transition
            # gate, so an ingress spike candidate must not add another delay.
            self.p1_spike_started = None

        coalesced = not force and (self._p1_routing_lock.locked() or self._p1_followup_active())
        previous_sample = self._latest_p1
        pending_fast_change = (
            previous_sample is not None
            and previous_sample.generation > self._p1_consumed_generation
            and previous_sample.fast_change
        )
        fast_change = coalesced and (self._is_fast_p1_change(p1) or pending_fast_change)
        sample = self._new_p1_sample(p1, time, fast_change=fast_change)
        if coalesced:
            self._record_p1_history(p1)
            self._ensure_p1_followup()
            _LOGGER.debug(
                "P1 update coalesced for trailing route: p1=%sW generation=%s",
                p1,
                sample.generation,
            )
            return False

        async with self._p1_routing_lock:
            routed = await self._run_p1_routing_update(
                sample,
                force=force,
                raise_on_error=raise_on_error,
            )
        self._ensure_p1_followup()
        return routed

    async def _run_p1_routing_update(
        self,
        sample: _P1RoutingSample,
        *,
        force: bool,
        raise_on_error: bool,
        scheduled: bool = False,
    ) -> bool:
        """Run one serialized P1 routing cycle."""
        p1 = sample.power
        time = sample.observed_at
        consumed_sample = sample
        should_route = force or scheduled
        charge_lag_fast = False
        export_trim_fast = False

        if not force:
            fast_time = datetime.now() if scheduled else time
            charge_lag_fast = self._should_fast_track_charge_lag_p1(p1, fast_time)
            export_trim_fast = self._should_fast_track_export_trim_p1(p1, fast_time)

            if not scheduled:
                # Check for fast delay
                if time < self.zero_fast and not charge_lag_fast and not export_trim_fast:
                    _LOGGER.debug("P1 update suppressed by fast-delay (zero_fast=%s)", self.zero_fast)
                    self._record_p1_history(p1)
                    self._consume_p1_sample(sample)
                    return False

                fast_change = self._is_fast_p1_change(p1)
                self._record_p1_history(p1, reset=fast_change)
                # Check minimal time between updates aka debounce.
                should_route = fast_change or charge_lag_fast or export_trim_fast or time > self.zero_next

        if not should_route:
            self._consume_p1_sample(sample)
            return False

        routed = False
        try:
            self._reset_power_distribution_state()
            setpoint = await self._poll_devices_and_prepare_routing_state(p1)
            consumed_sample = self._latest_p1 or sample
            setpoint += consumed_sample.power - p1
            p1 = consumed_sample.power
            time = consumed_sample.observed_at
            if not force:
                fast_time = datetime.now() if scheduled else time
                charge_lag_fast = self._should_fast_track_charge_lag_p1(p1, fast_time)
                export_trim_fast = self._should_fast_track_export_trim_p1(p1, fast_time)
            if export_trim_fast:
                intent, routing, setpoint = self._prepare_power_routing(
                    p1,
                    time,
                    setpoint,
                    trim_home_output_only=True,
                )
            else:
                intent, routing, setpoint = self._prepare_power_routing(p1, time, setpoint)
            _LOGGER.info("P1 ======> p1:%s, setpoint:%sW stored:%sW", p1, setpoint, self.produced)
            self._transition_gates_bypassed = force or self.operation == ManagerMode.MANUAL
            execution_time = datetime.now() if scheduled else time
            await self._execute_power_routing(intent, execution_time, routing)
            routed = True
        except Exception as err:
            if raise_on_error:
                raise
            _LOGGER.error(err)
            _LOGGER.error(traceback.format_exc())
            return False
        finally:
            self._transition_gates_bypassed = False
            time = datetime.now()
            self._consume_p1_sample(consumed_sample, routed=routed)
            self._p1_last_route_finished = time
            if charge_lag_fast:
                self.p1_charge_lag_last_update = time
            if export_trim_fast:
                self.p1_export_trim_last_update = time
            self._restore_p1_update_timing(time)
        return True

    def _prepare_power_routing(
        self,
        p1: int,
        time: datetime,
        setpoint: int,
        *,
        trim_home_output_only: bool = False,
    ) -> tuple[_PowerRoutingIntent, _PowerRoutingSnapshot, int]:
        """Prepare one routing cycle from a polled P1 routing setpoint."""
        if self.operation == ManagerMode.TRANSFER:
            self._finish_transfer_at_cutoff()
        policy = self._routing_policy()
        selected_primary_routing = self._selected_primary_routing_enabled()
        pv_charge_first_mode = selected_primary_routing and self.operation in PV_CHARGE_FIRST_OPERATIONS
        selected_primary = self._selected_primary_device() if selected_primary_routing else None
        routing = self._power_routing_snapshot(
            selected_primary,
            primary_aware=selected_primary_routing,
            pv_charge_first=pv_charge_first_mode,
            p1=p1,
        )
        transfer_plan = self._prepare_transfer_plan(p1, routing)
        selected_charge_primary = self._selected_primary_device(charging=True)
        pv_floors = routing.pv_floor_summary()
        input_source = routing.input_source_summary(p1)
        unexplained_input_export = self._unexplained_export_for_primary_input(
            p1,
            routing,
            pv_floors,
            input_source,
        )
        matching_input_switch_allowed = (
            not self._uses_matching_routing()
            or not selected_primary_routing
            or routing.selected_primary is None
            or not routing.selected_primary.online
            or input_source.available
            or unexplained_input_export > PRIMARY_INPUT_EXPORT_THRESHOLD
            or (
                routing.selected_primary.state == DeviceState.SOCNEARLYFULL
                and routing.selected_primary.acMode.value == AcMode.INPUT
                and routing.has_active_local_input_source()
            )
            or routing.has_pv_charge_first_source()
        )
        non_empty_local_input_allowed = input_source.available or routing.has_active_local_input_source()
        input_source_available = matching_input_switch_allowed or non_empty_local_input_allowed
        selected_primary_input_allowed = self._selected_primary_input_allowed(
            routing,
            input_source,
            unexplained_input_export,
        )
        local_charge = routing.local_charge_summary(
            selected_charge_primary,
            include_charge_first_home=True,
        )
        setpoint = self._shape_primary_aware_setpoint(
            p1,
            setpoint,
            time,
            routing,
            pv_floors,
            local_charge,
            selected_primary_input_allowed=selected_primary_input_allowed,
        )
        if self.operation == ManagerMode.MANUAL:
            setpoint = int(self.manualpower.asNumber)

        if trim_home_output_only:
            selected_primary_produced_floor = (
                routing.route(routing.selected_primary).active_produced_home
                if routing.selected_primary is not None and routing.selected_primary in routing.discharge_devices
                else 0
            )
            setpoint = max(0, setpoint, selected_primary_produced_floor)

        requested_setpoint = setpoint
        setpoint, produced_only = self._clamp_setpoint_for_routing_policy(setpoint, policy)
        selected_primary_output_growth_allowed = not (
            selected_primary_routing and self._uses_matching_routing() and p1 <= 0
        )
        blocked_primary_taper_overflow_charge_allowed = self._blocked_primary_taper_overflow_charge_allowed(
            routing,
            requested_setpoint,
            selected_primary_input_allowed=selected_primary_input_allowed,
            local_charge=local_charge,
        )
        primary_output_export_trim = self._primary_output_export_trim_budget(p1, routing)
        intent = self._power_routing_intent(
            requested_setpoint,
            setpoint,
            policy,
            selected_primary_routing=selected_primary_routing,
            produced_only=produced_only,
            selected_primary_input_allowed=selected_primary_input_allowed,
            input_source_available=input_source_available,
            input_switch_allowed=matching_input_switch_allowed,
            non_empty_local_input_allowed=non_empty_local_input_allowed,
            blocked_primary_taper_overflow_charge_allowed=blocked_primary_taper_overflow_charge_allowed,
            selected_primary_output_growth_allowed=selected_primary_output_growth_allowed,
            primary_output_export_trim=primary_output_export_trim,
            trim_home_output_only=trim_home_output_only,
        )
        if transfer_plan is not None and not trim_home_output_only:
            intent = replace(intent, transfer_plan=transfer_plan)

        return intent, routing, setpoint

    def _primary_output_export_trim_budget(self, p1: int, routing: _PowerRoutingSnapshot) -> int:
        """Return measured export eligible to reduce selected-primary output."""
        if not self._uses_matching_routing() or not routing.primary_aware:
            return 0
        selected_primary = routing.selected_primary
        if selected_primary is None or selected_primary not in routing.discharge_devices:
            return 0

        meter_export = max(0, -p1)
        return meter_export if meter_export > PRIMARY_OUTPUT_EXPORT_TRIM_THRESHOLD else 0

    def _selected_primary_input_allowed(
        self,
        routing: _PowerRoutingSnapshot,
        input_source: _InputSourceSummary,
        unexplained_input_export: int,
    ) -> bool:
        """Return whether the selected primary may be switched into input mode."""
        primary = routing.selected_primary
        if not self._uses_matching_routing() or not routing.primary_aware or primary is None:
            return True

        if primary.acMode.value == AcMode.INPUT:
            return True

        route = routing.route(primary)
        if route.pv_charge_first and (route.charge_surplus > 0 or routing.chargeable_produced_home(primary) > 0):
            return True

        headroom = -self._primary_charge_limit(primary) - route.charge_surplus
        if headroom <= 0:
            return False

        return input_source.available or unexplained_input_export > PRIMARY_INPUT_EXPORT_THRESHOLD

    def _unexplained_export_for_primary_input(
        self,
        p1: int,
        routing: _PowerRoutingSnapshot,
        pv_floors: _PvFloorSummary,
        input_source: _InputSourceSummary,
    ) -> int:
        """Return meter export that cannot be explained by manager-controlled output."""
        meter_export = max(0, -p1)
        if meter_export == 0:
            return 0

        household_demand = max(0, p1 + pv_floors.active_serving_pv_floor)
        primary_needed_for_load = max(0, household_demand - pv_floors.active_non_primary_produced_floor)
        primary_produced_floor = pv_floors.active_primary_produced_floor
        if routing.selected_primary is not None:
            primary_produced_floor = min(
                primary_produced_floor,
                _pv_evidence_for_output_replacement(routing.selected_primary),
            )
        primary_produced_excess = max(0, primary_produced_floor - primary_needed_for_load)
        controlled_export = min(meter_export, primary_produced_excess)

        remaining_export = max(0, meter_export - controlled_export)
        controlled_export += min(remaining_export, input_source.battery_trim_capacity)

        return max(0, meter_export - controlled_export)

    @staticmethod
    def _blocked_primary_taper_overflow_charge_allowed(
        routing: _PowerRoutingSnapshot,
        requested_setpoint: int,
        *,
        selected_primary_input_allowed: bool,
        local_charge: _LocalChargeSummary,
    ) -> bool:
        """Return whether secondary charge may absorb a gated primary taper overflow."""
        selected_primary = routing.selected_primary
        return (
            not selected_primary_input_allowed
            and requested_setpoint < -local_charge.non_primary_local_chargeable_surplus
            and selected_primary is not None
            and selected_primary in routing.discharge_devices
            and routing.route(selected_primary).taper_output_floor > 0
        )

    async def _poll_devices_and_prepare_routing_state(self, p1: int) -> int:
        """Poll devices, classify active flows, and return the adjusted setpoint."""
        setpoint = p1
        power = 0

        devices = self._managed_routing_devices()
        poll_results = await asyncio.gather(
            *(device.power_get() for device in devices),
            return_exceptions=True,
        )
        online_results: list[bool] = []
        for poll_result in poll_results:
            if isinstance(poll_result, BaseException):
                raise poll_result
            online_results.append(poll_result)

        for d, online in zip(devices, online_results, strict=True):
            if online:
                # get power production
                d.pwr_produced = min(
                    0,
                    d.batteryOutput.asInt + d.homeInput.asInt - d.batteryInput.asInt - d.homeOutput.asInt,
                )
                self.produced -= d.pwr_produced

                # only positive pwr_offgrid must be taken into account, negative values count a solarInput
                if (home := -d.homeInput.asInt + max(0, d.pwr_offgrid)) < 0:
                    self.charge.append(d)
                    setpoint += home
                # Low-SOC states cannot discharge the battery, but can still
                # feed into the home using solar power or off-grid power.
                elif (home := d.homeOutput.asInt) > 0:
                    self.discharge.append(d)
                    if d.state == DeviceState.SOCFULL:
                        self.discharge_bypass -= d.pwr_produced
                    setpoint += home

                else:
                    self.idle.append(d)

                power += d.pwr_offgrid + home + d.pwr_produced

        full_bypass_device_ids = {device.deviceId for device in devices if device.reports_full_bypass_pv()}
        self._full_bypass_loss_pending_ids.update(self._full_bypass_device_ids - full_bypass_device_ids)
        self._full_bypass_loss_pending_ids.difference_update(full_bypass_device_ids)
        managed_device_ids = {device.deviceId for device in devices}
        self._full_bypass_loss_pending_ids.intersection_update(managed_device_ids)
        active_input_device_ids = {
            device.deviceId for device in self.charge if self._actual_input_flow(device) > MODE_SWITCH_POWER_FLOOR_W
        }
        for device_id in tuple(self._full_bypass_loss_pending_ids):
            if not any(peer_id != device_id for peer_id in active_input_device_ids):
                self._full_bypass_loss_pending_ids.remove(device_id)
        self._full_bypass_device_ids = full_bypass_device_ids

        # Update the power entities
        self.power.update_value(power)
        self.refresh_energy_kwh()
        self._update_grid_charge_accounting(p1, datetime.now())
        return setpoint

    def _routing_policy(self) -> _RoutingPolicy:
        """Return the mode-level input and home-output clamps for this cycle."""
        return ROUTING_POLICIES.get(self.operation, DEFAULT_ROUTING_POLICY)

    def _uses_matching_routing(self) -> bool:
        """Return whether this cycle uses normal Smart Matching policy."""
        return self.operation in {ManagerMode.MATCHING, ManagerMode.TRANSFER}

    def _finish_transfer_at_cutoff(self) -> None:
        """Complete the one-shot transfer when the online receiver reaches its cutoff."""
        source = self._selected_primary_device()
        receiver = self._selected_transfer_target()
        if (
            source is None
            or receiver is None
            or receiver is source
            or not receiver.online
            or receiver.state == DeviceState.OFFLINE
            or (
                receiver.state != DeviceState.SOCFULL
                and receiver.electricLevel.asInt < max(5, min(100, self.transfertargetsoc.asInt))
            )
        ):
            return

        _LOGGER.info(
            "Transfer target %s reached %s%%; switching to Smart Matching",
            receiver.name,
            self.transfertargetsoc.asInt,
        )
        self.operation = ManagerMode.MATCHING
        operationmode = getattr(self, "operationmode", None)
        if operationmode is not None:
            operationmode.update_value(ManagerMode.MATCHING.value)

    def _prepare_transfer_plan(
        self,
        p1: int,
        routing: _PowerRoutingSnapshot,
    ) -> _TransferPlan | None:
        """Build safe simultaneous output/input targets for an eligible transfer pair."""
        if self.operation != ManagerMode.TRANSFER:
            return None

        source = routing.selected_primary
        receiver = self._selected_transfer_target()
        if (
            source is None
            or receiver is None
            or receiver is source
            or source not in routing.devices
            or receiver not in routing.devices
            or not source.online
            or source.state in {DeviceState.OFFLINE, *LOW_SOC_STATES}
            or not receiver.online
            or receiver.state in {DeviceState.OFFLINE, DeviceState.SOCFULL}
        ):
            return None

        source_route = routing.route(source)
        receiver_route = routing.route(receiver)
        source_capacity = source_route.available_discharge
        receiver_input_capacity = min(
            receiver_route.effective_input_capacity,
            receiver_route.fuse_input_capacity,
        )
        if not receiver_route.taper_active:
            receiver_input_capacity = max(0, receiver_input_capacity - receiver_route.charge_surplus)
        if source_capacity <= 0 or receiver_input_capacity <= 0:
            return None

        managed_output = sum(route.home_output for route in routing.devices.values())
        managed_input = sum(route.charge_floor for route in routing.devices.values())
        household_balance = p1 + managed_output - managed_input
        household_demand = max(0, household_balance)
        external_export = max(0, -household_balance)
        peer_produced_output = sum(
            route.active_produced_home for device, route in routing.devices.items() if device not in {source, receiver}
        )

        source_output_target = min(
            source_capacity,
            max(
                0,
                household_demand + receiver_input_capacity - external_export - peer_produced_output,
            ),
        )
        desired_receiver_input = min(
            receiver_input_capacity,
            external_export + max(0, peer_produced_output + source_output_target - household_demand),
        )
        if source_output_target <= 0 or desired_receiver_input <= 0:
            return None

        # Only measured AC-visible source output can authorize new receiver
        # input. The requested source increase is picked up on a later cycle.
        proven_source_output = min(source_output_target, source_route.home_output)
        receiver_input_target = min(
            desired_receiver_input,
            external_export + max(0, peer_produced_output + proven_source_output - household_demand),
        )
        return _TransferPlan(
            source=source,
            receiver=receiver,
            source_output_target=source_output_target,
            receiver_input_target=receiver_input_target,
        )

    def _operation_supports_selected_primary(self) -> bool:
        """Return whether the active mode has any selected-primary route branch."""
        policy = self._routing_policy()
        return policy.selected_primary_charge or policy.selected_primary_output

    def _selected_primary_routing_enabled(self) -> bool:
        """Return whether selected-primary routing is active for this cycle."""
        return self._operation_supports_selected_primary() and self._selected_primary_device() is not None

    def _power_routing_snapshot(
        self,
        selected_primary: ZendureDevice | None,
        *,
        primary_aware: bool,
        pv_charge_first: bool = False,
        p1: int = 0,
    ) -> _PowerRoutingSnapshot:
        """
        Build immutable per-device route facts from the current classification.

        The snapshot is the shared source for produced floors, charge floors,
        local charge surplus, bypass passthrough, and primary-aware discharge
        capacity so shaping and execution do not recompute those facts.
        """
        devices = [*self.charge, *self.discharge, *self.idle]
        if selected_primary is not None and selected_primary not in devices:
            devices.append(selected_primary)

        routing_devices: dict[ZendureDevice, _PowerRoutingDevice] = {}
        for device in devices:
            produced_limit = self._current_produced_output_limit(device, primary_aware=primary_aware)
            home_output = max(0, device.homeOutput.asInt)
            produced_home = min(home_output, produced_limit)
            taper = device.taper_charge_limit
            local_production = max(0, -device.pwr_produced)
            if taper is None:
                taper_active = False
                taper_balance = 0
            else:
                taper_active = True
                taper_balance = taper - local_production
            effective_input_capacity = max(0, -device.effective_charge_limit)
            if taper_active:
                effective_input_capacity = min(effective_input_capacity, max(0, taper_balance))
            taper_output_floor = 0
            if taper_active and taper_balance < 0 and device.discharge_limit > 0:
                output_capacity = (
                    self._primary_discharge_limit(device)
                    if primary_aware
                    else max(0, device.fuseGrp.discharge_limit(device))
                )
                taper_output_floor = min(-taper_balance, output_capacity)
            bypass_passthrough = 0
            if (
                getattr(device, "byPass", None) is not None
                and device.byPass.is_on
                and home_output > 0
                and device.pwr_produced < 0
            ):
                bypass_passthrough = min(home_output, -device.pwr_produced)

            actual_ac_input = max(0, device.homeInput.asInt - max(0, device.pwr_offgrid))
            routing_devices[device] = _PowerRoutingDevice(
                device=device,
                pv_charge_first=pv_charge_first and device.state in PV_CHARGE_FIRST_STATES,
                discharging=device in self.discharge,
                produced_limit=produced_limit,
                produced_home=produced_home,
                taper_output_floor=taper_output_floor,
                taper_active=taper_active,
                effective_input_capacity=effective_input_capacity,
                fuse_input_capacity=max(0, -self._primary_charge_limit(device)),
                charge_floor=actual_ac_input,
                requested_input_limit=(max(0, device.limitInput.asInt) if device.acMode.value == AcMode.INPUT else 0),
                charge_surplus=device.current_charge_surplus_limit(),
                bypass_passthrough=bypass_passthrough,
                full_bypass_supply_lost=device.deviceId in self._full_bypass_loss_pending_ids,
                available_discharge=self._available_discharge_power(device, primary_aware=primary_aware),
                available_discharge_with_produced=self._available_discharge_power(
                    device,
                    primary_aware=primary_aware,
                    allow_produced_only=True,
                ),
                home_output=home_output,
                # Project the meter past this device's own AC flow so a stop cannot push P1 through zero.
                input_stop_residual_w=max(0, p1 - actual_ac_input),
                output_stop_evidence_w=max(0, -(p1 + home_output)),
            )

        return _PowerRoutingSnapshot(
            selected_primary=selected_primary,
            primary_aware=primary_aware,
            grid_power=p1,
            charge_devices=tuple(self.charge),
            discharge_devices=tuple(self.discharge),
            idle_devices=tuple(self.idle),
            devices=routing_devices,
        )

    def _shape_primary_aware_setpoint(
        self,
        p1: int,
        setpoint: int,
        time: datetime,
        routing: _PowerRoutingSnapshot,
        pv_floors: _PvFloorSummary,
        local_charge: _LocalChargeSummary,
        *,
        selected_primary_input_allowed: bool,
    ) -> int:
        """
        Shape the signed setpoint before manager-mode clamps are applied.

        This keeps already-serving PV on home output where required, moves safe
        local surplus into device input, and debounces direction changes that
        would otherwise zero an active produced floor too early.
        """
        selected_primary = routing.selected_primary
        matching_primary_aware = routing.primary_aware and self._uses_matching_routing()
        selected_primary_bypass_passthrough = routing.selected_primary_bypass_passthrough
        self.discharge_bypass += selected_primary_bypass_passthrough
        if p1 > 0 and self.charge and routing.preserves_produced_floor:
            self.discharge_bypass += max(
                0,
                pv_floors.active_serving_pv_floor - selected_primary_bypass_passthrough,
            )

        # discharge_bypass is already-served produced power. Removing it from
        # the setpoint prevents discharging battery for load that PV has covered.
        gross_discharge_setpoint = setpoint
        if self.discharge_bypass > 0:
            net_setpoint = setpoint - self.discharge_bypass
            setpoint = max(0, net_setpoint) if p1 > 0 and not self.charge else net_setpoint
            if (
                matching_primary_aware
                and p1 > 0
                and self.charge
                and pv_floors.active_serving_pv_floor > 0
                and setpoint >= 0
            ):
                setpoint = max(setpoint, gross_discharge_setpoint)
        discharge_candidate_setpoint = setpoint

        # Local PV already handled by an active output device without a selected
        # primary must not select the AC-input route. Meter export still remains
        # in the setpoint and can reduce or eventually stop that output.
        active_output_production_without_primary = (
            sum(max(0, -device.pwr_produced) for device in routing.discharge_devices)
            if self._uses_matching_routing() and selected_primary is None
            else 0
        )

        # Local PV already charging the selected primary must not be counted as
        # additional meter surplus. Keep production from other devices available
        # for the allocation layer to redistribute.
        selected_primary_charge_surplus = (
            routing.charge_surplus(selected_primary)
            if matching_primary_aware
            and selected_primary is not None
            and selected_primary in (*routing.charge_devices, *routing.idle_devices)
            else 0
        )

        # When a SOCFULL bypass device is present, all charging-device solar is
        # already captured by those devices and must also be excluded.
        if self.discharge_bypass > 0:
            charge_device_produced = sum(-d.pwr_produced for d in self.charge)
            discharge_device_battery_charge = sum(routing.route(d).charge_surplus for d in self.discharge)
            extra_surplus = max(
                0,
                self.produced - self.discharge_bypass - charge_device_produced - discharge_device_battery_charge,
            )
        else:
            extra_surplus = max(
                0,
                self.produced
                - self.discharge_bypass
                - selected_primary_charge_surplus
                - active_output_production_without_primary,
            )
        selected_primary_near_full_output = (
            matching_primary_aware
            and selected_primary is not None
            and selected_primary in routing.discharge_devices
            and selected_primary.state == DeviceState.SOCNEARLYFULL
        )
        selected_primary_near_full_device = selected_primary if selected_primary_near_full_output else None
        if selected_primary_near_full_device is not None:
            extra_surplus = max(0, extra_surplus - routing.charge_surplus(selected_primary_near_full_device))
        charge_transition_would_zero = self.charge_time > time
        protects_selected_primary_floor = (
            matching_primary_aware
            and selected_primary is not None
            and pv_floors.active_primary_produced_floor > 0
            and p1 > -pv_floors.active_primary_produced_floor
        )
        full_bypass_peer_passthrough = (
            sum(
                routing.route(device).bypass_passthrough
                for device in routing.discharge_devices
                if device is not selected_primary and device.state == DeviceState.SOCFULL
            )
            if matching_primary_aware and selected_primary is not None
            else 0
        )
        selected_primary_output_surplus_after_bypass = (
            max(
                0,
                pv_floors.active_primary_produced_floor
                - max(0, gross_discharge_setpoint - full_bypass_peer_passthrough),
            )
            if full_bypass_peer_passthrough > 0
            else 0
        )
        selected_primary_taper_overflow = 0
        if selected_primary_near_full_device is not None:
            primary_floor = routing.route(selected_primary_near_full_device).taper_output_floor
            active_home_output = sum(max(0, device.homeOutput.asInt) for device in routing.discharge_devices)
            household_demand = max(0, active_home_output + p1)
            meter_export = max(0, -p1)
            selected_primary_taper_overflow = min(
                meter_export,
                max(0, primary_floor - household_demand),
            )
        primary_keeps_local_surplus = (
            local_charge.selected_primary_local_surplus > 0
            and selected_primary is not None
            and not selected_primary.is_discharge_blocked()
            and (pv_floors.active_primary_produced_floor == 0 or not charge_transition_would_zero)
            and pv_floors.active_non_primary_produced_floor == 0
        )
        if p1 <= 0 and extra_surplus > 0:
            surplus_setpoint = setpoint - extra_surplus
            if protects_selected_primary_floor and selected_primary_output_surplus_after_bypass > 0:
                setpoint = max(0, discharge_candidate_setpoint)
            elif (
                setpoint <= 0
                or local_charge.active_charge_local_surplus > 0
                or local_charge.active_non_primary_local_surplus > 0
                or (
                    protects_selected_primary_floor
                    and (local_charge.idle_non_primary_local_surplus > 0 or selected_primary_input_allowed)
                )
                or (p1 < 0 and local_charge.active_non_primary_empty_chargeable > 0)
                or (primary_keeps_local_surplus and surplus_setpoint < -SmartMode.POWER_START)
            ):
                selected_primary_local_surplus = (
                    local_charge.selected_primary_local_surplus
                    if selected_primary_input_allowed
                    and (
                        selected_primary is None
                        or selected_primary not in routing.discharge_devices
                        or selected_primary_taper_overflow > 0
                    )
                    else 0
                )
                local_chargeable_surplus = (
                    local_charge.non_primary_local_chargeable_surplus + selected_primary_local_surplus
                )
                if protects_selected_primary_floor:
                    requested_charge = max(0, -surplus_setpoint)
                    if self._blocked_primary_taper_overflow_charge_allowed(
                        routing,
                        surplus_setpoint,
                        selected_primary_input_allowed=selected_primary_input_allowed,
                        local_charge=local_charge,
                    ):
                        uncovered_primary_floor = 0
                    else:
                        uncovered_primary_floor = max(
                            0,
                            pv_floors.active_primary_produced_floor - max(0, discharge_candidate_setpoint),
                        )
                    blocked_primary_local_surplus = (
                        0 if selected_primary_input_allowed else local_charge.selected_primary_local_surplus
                    )
                    charge_without_primary_floor = max(
                        local_chargeable_surplus,
                        requested_charge - uncovered_primary_floor - blocked_primary_local_surplus,
                    )
                    if uncovered_primary_floor == 0:
                        charge_without_primary_floor = max(
                            charge_without_primary_floor,
                            selected_primary_taper_overflow,
                        )
                    setpoint = (
                        -charge_without_primary_floor
                        if charge_without_primary_floor > 0 and surplus_setpoint <= 0
                        else max(0, discharge_candidate_setpoint, pv_floors.active_serving_pv_floor)
                    )
                else:
                    setpoint = surplus_setpoint

        if matching_primary_aware and p1 <= 0 and pv_floors.replaceable_non_primary_serving_pv > 0:
            setpoint = min(
                setpoint,
                -(local_charge.non_primary_local_chargeable_surplus + pv_floors.replaceable_non_primary_serving_pv),
            )

        if matching_primary_aware and p1 <= 0 and selected_primary_taper_overflow > 0:
            taper_overflow_receivers = routing.selected_primary_taper_overflow_receivers()
            active_secondary_charge_floor = sum(
                min(routing.route(device).charge_floor, routing.route(device).effective_input_capacity)
                for device in taper_overflow_receivers
            )
            active_secondary_taper_overflow_capacity = sum(
                max(
                    0,
                    routing.route(device).effective_input_capacity - routing.route(device).charge_floor,
                )
                for device in taper_overflow_receivers
            )
            selected_primary_taper_overflow = min(
                selected_primary_taper_overflow,
                active_secondary_taper_overflow_capacity,
            )
            if selected_primary_taper_overflow > 0:
                setpoint = min(
                    setpoint,
                    -(active_secondary_charge_floor + selected_primary_taper_overflow),
                )

        if local_charge.active_pv_charge_first_home > 0:
            setpoint = min(setpoint, -local_charge.active_pv_charge_first_home)

        positive_demand_charge_lag = p1 > 0 and routing.positive_demand_charge_lag(setpoint)
        non_primary_preservable_charge = (
            local_charge.non_primary_local_chargeable_surplus + pv_floors.replaceable_non_primary_serving_pv
        )
        charge_uses_only_non_primary_local_surplus = (
            matching_primary_aware
            and p1 <= 0
            and (p1 < 0 or pv_floors.replaceable_non_primary_serving_pv > 0)
            and non_primary_preservable_charge > 0
            and setpoint < 0
            and -setpoint <= non_primary_preservable_charge
        )
        blocked_primary_taper_overflow_charge_allowed = self._blocked_primary_taper_overflow_charge_allowed(
            routing,
            setpoint,
            selected_primary_input_allowed=selected_primary_input_allowed,
            local_charge=local_charge,
        )
        debounce_charge_flip = (
            matching_primary_aware
            and pv_floors.uncovered_chargeable_serving_pv_floor > 0
            and charge_transition_would_zero
            and setpoint < 0
            and not positive_demand_charge_lag
            and not charge_uses_only_non_primary_local_surplus
            and not blocked_primary_taper_overflow_charge_allowed
        )
        if debounce_charge_flip:
            if self.charge_debounce_since is None:
                self.charge_debounce_since = time
            if time - self.charge_debounce_since < timedelta(seconds=SmartMode.TIMEZERO):
                setpoint = max(0, discharge_candidate_setpoint, pv_floors.active_serving_pv_floor)
        else:
            self.charge_debounce_since = None

        return setpoint

    def _clamp_setpoint_for_routing_policy(self, setpoint: int, policy: _RoutingPolicy) -> tuple[int, bool]:
        """Apply manager-mode input/output permissions and identify PV-only output."""
        if setpoint < 0:
            return (setpoint if policy.charge_allowed else 0), False
        if setpoint == 0:
            return 0, False

        match policy.output_clamp:
            case _OutputClamp.FULL:
                return setpoint, False
            case _OutputClamp.PRODUCED_ONLY:
                return (min(self.produced, setpoint) if self.produced > SmartMode.POWER_START else 0), True
            case _OutputClamp.NONE:
                return 0, False
            case _:
                return 0, False

    def _power_routing_intent(
        self,
        requested_setpoint: int,
        setpoint: int,
        policy: _RoutingPolicy,
        *,
        selected_primary_routing: bool,
        produced_only: bool,
        selected_primary_input_allowed: bool,
        input_source_available: bool,
        input_switch_allowed: bool,
        non_empty_local_input_allowed: bool,
        blocked_primary_taper_overflow_charge_allowed: bool = False,
        selected_primary_output_growth_allowed: bool = True,
        primary_output_export_trim: int = 0,
        trim_home_output_only: bool = False,
    ) -> _PowerRoutingIntent:
        """Build the compact input-or-home-output decision consumed by the executor."""
        route_input = not trim_home_output_only and (
            setpoint < 0
            or (setpoint == 0 and policy.zero_uses_charge_path and requested_setpoint <= 0 and policy.charge_allowed)
        )
        return _PowerRoutingIntent(
            input_budget=setpoint if route_input else 0,
            home_output_budget=max(0, setpoint),
            route_input=route_input,
            produced_only_output=produced_only,
            strict_home_output_stop=policy.strict_output_stop,
            selected_primary_input=selected_primary_routing and policy.selected_primary_charge,
            selected_primary_home_output=selected_primary_routing and policy.selected_primary_output,
            selected_primary_output_growth_allowed=selected_primary_output_growth_allowed,
            selected_primary_input_allowed=selected_primary_input_allowed,
            input_source_available=input_source_available,
            input_switch_allowed=input_switch_allowed,
            non_empty_local_input_allowed=non_empty_local_input_allowed,
            blocked_primary_taper_overflow_charge_allowed=blocked_primary_taper_overflow_charge_allowed,
            primary_output_export_trim=primary_output_export_trim,
            trim_home_output_only=trim_home_output_only,
        )

    async def _execute_power_routing(
        self,
        intent: _PowerRoutingIntent,
        time: datetime,
        routing: _PowerRoutingSnapshot,
    ) -> None:
        """Dispatch the routing intent to the one matching input or home-output executor."""
        self._routing_transition_time = time
        self._transition_candidates_seen.clear()
        try:
            if self.operation == ManagerMode.OFF:
                self.operationstate.update_value(ManagerState.OFF.value)
                return

            if intent.transfer_plan is not None:
                await self._apply_transfer(intent.transfer_plan, routing)
                return

            if intent.route_input:
                if intent.selected_primary_input:
                    await self._apply_primary_input(
                        intent.input_budget,
                        time,
                        routing,
                        strict_output_stop=intent.strict_home_output_stop,
                        allow_selected_primary_input=intent.selected_primary_input_allowed,
                        input_source_available=intent.input_source_available,
                        input_switch_allowed=intent.input_switch_allowed,
                        non_empty_local_input_allowed=intent.non_empty_local_input_allowed,
                        allow_blocked_primary_taper_overflow_charge=intent.blocked_primary_taper_overflow_charge_allowed,
                        primary_output_export_trim=intent.primary_output_export_trim,
                    )
                else:
                    await self._apply_standard_input(
                        intent.input_budget,
                        time,
                        routing,
                        strict_output_stop=intent.strict_home_output_stop,
                    )
                return

            if intent.selected_primary_home_output:
                await self._apply_primary_home_output(
                    intent.home_output_budget,
                    routing,
                    produced_only=intent.produced_only_output,
                    selected_primary_output_growth_allowed=intent.selected_primary_output_growth_allowed,
                    input_source_available=intent.input_source_available,
                    trim_home_output_only=intent.trim_home_output_only,
                )
            else:
                await self._apply_standard_home_output(
                    intent.home_output_budget,
                    routing,
                    produced_only=intent.produced_only_output,
                )
        finally:
            self._finish_transition_cycle()
            self._routing_transition_time = None

    async def _apply_transfer(
        self,
        plan: _TransferPlan,
        routing: _PowerRoutingSnapshot,
    ) -> None:
        """Execute prepared transfer targets through the normal command gates."""
        source = plan.source
        receiver = plan.receiver
        receiver_target = max(0, plan.receiver_input_target)
        current_receiver_input = max(
            routing.route(receiver).charge_floor,
            routing.route(receiver).requested_input_limit,
        )

        # Retire obsolete charging first so rising household demand cannot turn
        # a previously safe transfer into deliberate grid import.
        if receiver_target < current_receiver_input:
            await self._command_input(receiver, -receiver_target, route=routing.route(receiver))
        for device in routing.charge_devices:
            if device not in {source, receiver}:
                await self._command_input(device, 0, route=routing.route(device))

        await self._command_home_output(
            source,
            plan.source_output_target,
            allow_bypass_zero=True,
            route=routing.route(source),
        )

        # Preserve only production-backed output from unrelated devices while
        # the source/receiver pair owns the battery transfer.
        for device in routing.discharge_devices:
            if device in {source, receiver}:
                continue
            route = routing.route(device)
            await self._command_home_output(
                device,
                route.active_produced_home,
                allow_bypass_zero=True,
                route=route,
            )

        if receiver_target >= current_receiver_input:
            await self._command_input(receiver, -receiver_target, route=routing.route(receiver))

        if plan.source_output_target > 0 and receiver_target > 0:
            state = ManagerState.TRANSFER
        elif plan.source_output_target > 0:
            state = ManagerState.DISCHARGE
        elif receiver_target > 0:
            state = ManagerState.CHARGE
        else:
            state = ManagerState.IDLE
        self.operationstate.update_value(state.value)

    async def _apply_standard_input(
        self,
        setpoint: int,
        time: datetime,
        routing: _PowerRoutingSnapshot,
        *,
        strict_output_stop: bool = False,
    ) -> None:
        """
        Apply an input budget without selected-primary ordering.

        Existing home output is stopped as required, charge holdoff is applied,
        and the remaining negative setpoint is allocated across active and
        promotable idle charge candidates.
        """
        _LOGGER.info("Input => setpoint %sW", setpoint)

        # stop discharging devices
        for d in self.discharge:
            if routing.route(d).taper_output_floor > 0:
                continue
            # full devices have nowhere to store PV; keep their pass-through running
            if strict_output_stop and d.state == DeviceState.SOCFULL:
                continue
            # avoid stopping bypassing devices
            if not strict_output_stop and d.byPass.is_on:
                continue
            await self._stop_home_output_for_input(
                d,
                allow_bypass_zero=False,
                route=routing.route(d),
                protect_zero=not strict_output_stop,
            )

        # prevent hysteria
        setpoint = self._apply_charge_holdoff(setpoint, time, allow_charge=False)
        self.operationstate.update_value(ManagerState.CHARGE.value if setpoint < 0 else ManagerState.IDLE.value)

        charge_devices, idle_devices = self._collect_charge_candidates(
            self.charge,
            self.idle,
            promote_idle_devices=setpoint < -SmartMode.POWER_START and not self.charge,
        )

        for candidates in (charge_devices, idle_devices):
            for d in list(candidates):
                if (floor := routing.route(d).taper_output_floor) > 0:
                    candidates.remove(d)
                    await self._command_home_output(
                        d,
                        floor,
                        allow_bypass_zero=False,
                        route=routing.route(d),
                    )

        dev_start = await self._apply_weighted_charge_allocation(
            setpoint,
            charge_devices,
            idle_devices,
            routing,
            input_capacities={device: routing.route(device).effective_input_capacity for device in charge_devices},
        )
        await self._start_idle_charge_devices(idle_devices, dev_start, routing)

    async def _apply_primary_input(
        self,
        setpoint: int,
        time: datetime,
        routing: _PowerRoutingSnapshot,
        *,
        strict_output_stop: bool = False,
        allow_selected_primary_input: bool = True,
        input_source_available: bool = True,
        input_switch_allowed: bool = True,
        non_empty_local_input_allowed: bool = True,
        allow_blocked_primary_taper_overflow_charge: bool = False,
        primary_output_export_trim: int = 0,
    ) -> None:
        """
        Apply an input budget while preserving selected-primary PV behavior.

        Current produced home output can be kept running unless strict stop is
        requested. Selected-primary charge, secondary local surplus, and active
        produced targets are then balanced before fallback charge allocation.
        """
        _LOGGER.info("Input (primary-aware) => setpoint %sW", setpoint)

        selected_primary = routing.selected_primary
        active_discharge_targets = routing.active_produced_targets(self.discharge)
        for d_route in routing.devices.values():
            if d_route.taper_output_floor > 0:
                active_discharge_targets[d_route.device] = max(
                    active_discharge_targets.get(d_route.device, 0),
                    d_route.taper_output_floor,
                )

        if strict_output_stop:
            active_discharge_targets = {d: t for d, t in active_discharge_targets.items() if t > 0}
            for d in self.discharge:
                if d not in active_discharge_targets:
                    active_discharge_targets[d] = 0
        requested_setpoint = setpoint
        positive_demand_charge_lag = routing.positive_demand_charge_lag(requested_setpoint)
        adjusts_active_charge = requested_setpoint < 0 and any(
            routing.route(device).charge_floor > 0 for device in self.charge
        )
        allow_home_pv_charge = not positive_demand_charge_lag
        primary = self._selected_primary_device(charging=True)
        blocked_primary_input = None
        if primary is not None and primary not in self.charge and not allow_selected_primary_input:
            blocked_primary_input = primary
            primary = None
        pv_floors = routing.pv_floor_summary()
        local_charge = routing.local_charge_summary(
            primary,
            include_charge_first_home=allow_home_pv_charge,
        )
        keeps_non_primary_local_charge = (
            requested_setpoint < 0
            and local_charge.non_primary_local_chargeable_surplus + pv_floors.replaceable_non_primary_serving_pv > 0
            and -requested_setpoint
            <= local_charge.non_primary_local_chargeable_surplus + pv_floors.replaceable_non_primary_serving_pv
        )
        # In surplus mode, SOCEMPTY devices should redirect their solar to their
        # own battery instead of continuing to pass it to the home.  Zero their
        # discharge targets so the stop-discharge loop below actually stops them.
        if allow_home_pv_charge:
            active_discharge_targets = {
                d: (0 if d.state in PV_CHARGE_FIRST_STATES and routing.chargeable_produced_home(d) > 0 else t)
                for d, t in active_discharge_targets.items()
            }

        # prevent hysteria
        setpoint = self._apply_charge_holdoff(
            setpoint,
            time,
            allow_charge=adjusts_active_charge
            or keeps_non_primary_local_charge
            or allow_blocked_primary_taper_overflow_charge,
        )

        if (
            setpoint < 0
            and primary_output_export_trim > 0
            and selected_primary is not None
            and selected_primary in active_discharge_targets
            and (primary is not selected_primary or keeps_non_primary_local_charge)
        ):
            primary_target = active_discharge_targets[selected_primary]
            trim_cap = max(0, primary_target - routing.route(selected_primary).taper_output_floor)
            trim = min(primary_output_export_trim, trim_cap)
            if trim > 0:
                active_discharge_targets[selected_primary] -= trim
                local_charge_budget = local_charge.non_primary_local_chargeable_surplus
                local_charge_budget += local_charge.selected_primary_local_surplus
                if allow_home_pv_charge:
                    local_charge_budget += pv_floors.replaceable_non_primary_serving_pv
                non_local_charge_budget = max(0, -setpoint - local_charge_budget)
                setpoint += min(trim, non_local_charge_budget)
                _LOGGER.info(
                    "Primary Output Export Trim: Trimming primary output %s by %sW to %sW for measured export",
                    selected_primary.name,
                    trim,
                    active_discharge_targets[selected_primary],
                )

        # OPTIMIZATION: Primary Output Self-Trimming under grid export
        if setpoint < 0 and selected_primary is not None and selected_primary in active_discharge_targets:
            primary_target = active_discharge_targets[selected_primary]
            if primary_target > 0 and selected_primary.state in EMPTY_SOC_STATES:
                secondary_local_surplus = sum(
                    max(0, routing.charge_surplus(device))
                    for device in routing.devices
                    if device is not selected_primary
                )
                leftover_export = max(0, -setpoint - secondary_local_surplus)
                if leftover_export > 0:
                    trim = min(leftover_export, primary_target)
                    active_discharge_targets[selected_primary] -= trim
                    setpoint += trim
                    _LOGGER.info(
                        "Primary Output Self-Trimming: Trimming primary solar output %s by %sW to %sW to absorb "
                        "export setpoint of %sW (secondary surplus: %sW)",
                        selected_primary.name,
                        trim,
                        active_discharge_targets[selected_primary],
                        setpoint - trim,
                        secondary_local_surplus,
                    )

        self.operationstate.update_value(ManagerState.CHARGE.value if setpoint < 0 else ManagerState.IDLE.value)

        def primary_input_excluded(device: ZendureDevice) -> bool:
            return device is primary or device is blocked_primary_input

        def device_may_use_input(device: ZendureDevice) -> bool:
            if device.acMode.value == AcMode.INPUT:
                return True
            if positive_demand_charge_lag:
                return True
            return input_switch_allowed

        def can_absorb_selected_primary_taper_overflow(device: ZendureDevice) -> bool:
            return (
                setpoint < 0
                and (input_source_available or allow_blocked_primary_taper_overflow_charge)
                and selected_primary is not None
                and selected_primary in routing.discharge_devices
                and routing.route(selected_primary).taper_output_floor > 0
                and device in routing.selected_primary_taper_overflow_receivers()
                and (device_may_use_input(device) or allow_blocked_primary_taper_overflow_charge)
            )

        charge_devices, idle_devices = self._collect_charge_candidates(
            [device for device in self.charge if not primary_input_excluded(device)],
            [
                device
                for device in self.idle
                if not primary_input_excluded(device)
                and (device_may_use_input(device) or can_absorb_selected_primary_taper_overflow(device))
            ],
            promote_idle_devices=(input_source_available or allow_blocked_primary_taper_overflow_charge)
            and (input_switch_allowed or positive_demand_charge_lag or allow_blocked_primary_taper_overflow_charge)
            and setpoint <= -SmartMode.POWER_START
            and not any(not primary_input_excluded(device) for device in self.charge),
        )

        for candidates in (charge_devices, idle_devices):
            for d in list(candidates):
                if routing.route(d).taper_output_floor > 0:
                    candidates.remove(d)

        active_secondary_charge_devices = [
            device
            for device in self.discharge
            if device is not selected_primary
            and routing.route(device).taper_output_floor == 0
            and (device_may_use_input(device) or can_absorb_selected_primary_taper_overflow(device))
            and (
                (
                    (input_switch_allowed or positive_demand_charge_lag or device.acMode.value == AcMode.INPUT)
                    and routing.charge_surplus(device) > 0
                )
                or (
                    allow_home_pv_charge
                    and routing.chargeable_produced_home(device) > 0
                    and (
                        input_switch_allowed
                        or device.acMode.value == AcMode.INPUT
                        or device.state in PV_CHARGE_FIRST_STATES
                    )
                )
                or can_absorb_selected_primary_taper_overflow(device)
            )
        ]
        pure_secondary_charge_devices = [
            device
            for device in charge_devices
            if device in self.charge and device.homeOutput.asInt == 0 and routing.charge_surplus(device) > 0
        ]
        idle_secondary_surplus_devices = [
            device
            for device in idle_devices
            if routing.charge_surplus(device) > 0
            and (
                input_switch_allowed
                or positive_demand_charge_lag
                or device.acMode.value == AcMode.INPUT
                or device.state in PV_CHARGE_FIRST_STATES
            )
        ]
        full_primary_bypass_handoff_promotions: list[ZendureDevice] = []
        if selected_primary is not None:
            full_primary_bypass_handoff_promotions = [
                device for device in idle_devices if device.state not in {DeviceState.OFFLINE, DeviceState.SOCFULL}
            ]
        full_primary_bypass_handoff = (
            requested_setpoint < -SmartMode.POWER_START
            and not strict_output_stop
            and self.charge_time > time
            and selected_primary is not None
            and selected_primary.online
            and selected_primary in self.discharge
            and selected_primary.state == DeviceState.SOCFULL
            and selected_primary.can_bypass
            and primary is None
            and bool(
                any(device.fuseGrp is not selected_primary.fuseGrp for device in charge_devices)
                or any(device.fuseGrp is not selected_primary.fuseGrp for device in active_secondary_charge_devices)
                or any(device.fuseGrp is not selected_primary.fuseGrp for device in idle_secondary_surplus_devices)
                or full_primary_bypass_handoff_promotions,
            )
        )
        primary_local_surplus = routing.charge_surplus(primary) if primary is not None else 0
        move_primary_charge_to_secondary = (
            primary is not None
            and primary in self.charge
            and primary_local_surplus == 0
            and (
                any(routing.charge_surplus(device) > 0 for device in charge_devices)
                or bool(idle_secondary_surplus_devices)
            )
        )
        if move_primary_charge_to_secondary and self.charge_time > time:
            setpoint = requested_setpoint
            self.operationstate.update_value(ManagerState.CHARGE.value if setpoint < 0 else ManagerState.IDLE.value)
        if full_primary_bypass_handoff:
            setpoint = requested_setpoint
            self.operationstate.update_value(ManagerState.CHARGE.value if setpoint < 0 else ManagerState.IDLE.value)
            charge_devices.extend(full_primary_bypass_handoff_promotions)
            idle_devices = [device for device in idle_devices if device not in full_primary_bypass_handoff_promotions]
            idle_secondary_surplus_devices = [
                device
                for device in idle_secondary_surplus_devices
                if device not in full_primary_bypass_handoff_promotions
            ]

        def active_charge_lag_capacity(device: ZendureDevice) -> int:
            return routing.route(device).charge_floor if positive_demand_charge_lag and device in self.charge else 0

        def local_charge_capacity(device: ZendureDevice) -> int:
            capacity = max(routing.charge_surplus(device), active_charge_lag_capacity(device))
            if allow_home_pv_charge:
                capacity += routing.chargeable_produced_home(device)
            if can_absorb_selected_primary_taper_overflow(device):
                capacity = max(capacity, routing.route(device).effective_input_capacity)
            return min(capacity, routing.route(device).effective_input_capacity)

        def split_pv_charge_first_target(device: ZendureDevice, target: int) -> tuple[int, int]:
            if target >= 0 or device.state not in PV_CHARGE_FIRST_STATES or not allow_home_pv_charge:
                return 0, target

            local_target = -min(-target, local_charge_capacity(device))
            return local_target, target - local_target

        output_secondary_input_candidates = {
            device
            for device in [*charge_devices, *active_secondary_charge_devices, *idle_secondary_surplus_devices]
            if device is not selected_primary
            and device.acMode.value != AcMode.INPUT
            and device.state not in PV_CHARGE_FIRST_STATES
        }
        selected_primary_taper_charge_source = (
            primary is not None
            and selected_primary is primary
            and primary.state == DeviceState.SOCNEARLYFULL
            and routing.route(primary).taper_output_floor > 0
            and (input_source_available or allow_blocked_primary_taper_overflow_charge)
        )
        primary_charge_target = 0
        primary_taper_input_target: int | None = None
        primary_taper_output_target: int | None = None
        if (
            self._uses_matching_routing()
            and primary is not None
            and selected_primary is primary
            and primary.acMode.value != AcMode.INPUT
            and input_switch_allowed
            and (output_secondary_input_candidates or selected_primary_taper_charge_source)
            and setpoint < 0
            and not positive_demand_charge_lag
        ):
            primary_route = routing.route(primary)
            if primary_route.taper_active:
                current_output_target = active_discharge_targets.get(primary, 0)
                output_reduction_capacity = max(0, current_output_target - primary_route.taper_output_floor)
                ac_input_capacity = min(primary_route.effective_input_capacity, -self._primary_charge_limit(primary))
                primary_absorption_capacity = output_reduction_capacity + ac_input_capacity
                primary_charge_target = -min(-setpoint, primary_absorption_capacity)

                output_reduction = min(-primary_charge_target, output_reduction_capacity)
                primary_taper_output_target = current_output_target - output_reduction
                primary_taper_input_target = -(max(0, -primary_charge_target - output_reduction))
            else:
                primary_charge_target = min(0, max(setpoint, self._primary_charge_limit(primary)))
            setpoint -= primary_charge_target

        primary_input_blocked = blocked_primary_input is not None
        active_secondary_local_pv_only_devices = [
            device
            for device in charge_devices
            if (
                primary_input_blocked
                and not allow_blocked_primary_taper_overflow_charge
                and device in self.charge
                and device.homeOutput.asInt == 0
                and routing.charge_surplus(device) > 0
                and device.state not in PV_CHARGE_FIRST_STATES
                and not (non_empty_local_input_allowed and device.acMode.value == AcMode.INPUT)
                and not positive_demand_charge_lag
            )
        ]
        idle_secondary_local_pv_only_devices = [
            device
            for device in idle_secondary_surplus_devices
            if (
                primary_input_blocked
                and not allow_blocked_primary_taper_overflow_charge
                and device.homeOutput.asInt == 0
                and routing.charge_surplus(device) > 0
                and device.state not in PV_CHARGE_FIRST_STATES
                and not (non_empty_local_input_allowed and device.acMode.value == AcMode.INPUT)
                and not positive_demand_charge_lag
            )
        ]
        promoted_secondary_local_pv_only_devices = [
            device
            for device in charge_devices
            if (
                primary_input_blocked
                and not allow_blocked_primary_taper_overflow_charge
                and device in self.idle
                and device.homeOutput.asInt == 0
                and routing.charge_surplus(device) > 0
                and device.state not in PV_CHARGE_FIRST_STATES
                and not (non_empty_local_input_allowed and device.acMode.value == AcMode.INPUT)
                and not positive_demand_charge_lag
            )
        ]
        secondary_local_pv_only_devices = [
            *active_secondary_local_pv_only_devices,
            *idle_secondary_local_pv_only_devices,
            *promoted_secondary_local_pv_only_devices,
        ]
        secondary_ac_input_to_stop = sum(
            routing.route(device).charge_floor for device in active_secondary_local_pv_only_devices
        )
        if (
            secondary_ac_input_to_stop > 0
            and selected_primary is not None
            and selected_primary in active_discharge_targets
        ):
            active_discharge_targets[selected_primary] = max(
                0,
                active_discharge_targets[selected_primary] - secondary_ac_input_to_stop,
            )
        secondary_output_replacements = (
            routing.non_primary_output_replacements(active_discharge_targets, list(self.discharge))
            if (
                self._uses_matching_routing()
                and selected_primary is not None
                and active_discharge_targets.get(selected_primary, 0) > 0
            )
            else {}
        )
        replaced_secondary_output = sum(secondary_output_replacements.values())
        if (
            replaced_secondary_output > 0
            and selected_primary is not None
            and selected_primary in active_discharge_targets
        ):
            for device, replacement in secondary_output_replacements.items():
                active_discharge_targets[device] -= replacement
            active_discharge_targets[selected_primary] += replaced_secondary_output
            if setpoint < 0:
                setpoint = min(0, setpoint + replaced_secondary_output)
        charge_surplus_devices = [device for device in charge_devices if device not in secondary_local_pv_only_devices]
        idle_secondary_charge_devices = [
            device for device in idle_secondary_surplus_devices if device not in secondary_local_pv_only_devices
        ]
        surplus_floor_devices = [
            *active_secondary_charge_devices,
            *charge_surplus_devices,
            *idle_secondary_charge_devices,
        ]
        charge_targets, setpoint = self._allocate_capped_targets(
            setpoint,
            surplus_floor_devices,
            {device: local_charge_capacity(device) for device in surplus_floor_devices},
            direction=-1,
        )
        pv_charge_first_local_targets: dict[ZendureDevice, int] = {}
        for device, target in list(charge_targets.items()):
            local_target, ac_target = split_pv_charge_first_target(device, target)
            if local_target != 0:
                pv_charge_first_local_targets[device] = local_target
                charge_targets[device] = ac_target
        if (
            not input_source_available
            and not positive_demand_charge_lag
            and not allow_blocked_primary_taper_overflow_charge
        ):
            setpoint = 0
        selected_primary_output_replacement_target = 0
        if not strict_output_stop and selected_primary is not None and selected_primary in active_discharge_targets:
            replaced_non_primary_home_pv = sum(
                min(
                    routing.chargeable_produced_home(device),
                    max(0, -charge_targets.get(device, 0) - routing.charge_surplus(device)),
                )
                for device in active_secondary_charge_devices
            )
            selected_primary_output_replacement_target = min(
                routing.selected_primary_output_replacement_capacity,
                replaced_non_primary_home_pv,
            )
            active_discharge_targets[selected_primary] += selected_primary_output_replacement_target
        if (move_primary_charge_to_secondary and not pure_secondary_charge_devices) or (
            primary_input_blocked and not allow_blocked_primary_taper_overflow_charge
        ):
            setpoint = 0

        for d in self.discharge:
            if pv_charge_first_local_targets.get(d, 0) != 0 and charge_targets.get(d, 0) == 0:
                await self._command_home_output(d, 0, route=routing.route(d))
                continue
            if charge_targets.get(d, 0) != 0:
                continue
            if not strict_output_stop and active_discharge_targets.get(d, 0) > 0:
                continue
            # full devices have nowhere to store PV; keep their pass-through running
            if strict_output_stop and d.state == DeviceState.SOCFULL:
                continue
            is_trimmed_primary = (
                d is selected_primary and primary_output_export_trim > 0 and active_discharge_targets.get(d, 0) == 0
            )
            await self._stop_home_output_for_input(
                d,
                allow_bypass_zero=not strict_output_stop,
                route=routing.route(d),
                protect_zero=not strict_output_stop and not is_trimmed_primary,
            )

        if move_primary_charge_to_secondary and primary is not None:
            await self._command_input(primary, 0, route=routing.route(primary))
        elif primary is not None:
            if primary_charge_target != 0:
                if primary_taper_input_target is not None and primary_taper_input_target < 0:
                    await self._command_input(primary, primary_taper_input_target, route=routing.route(primary))
                elif primary_taper_output_target is not None:
                    await self._command_home_output(
                        primary,
                        primary_taper_output_target,
                        allow_bypass_zero=True,
                        route=routing.route(primary),
                    )
                else:
                    await self._command_input(primary, primary_charge_target, route=routing.route(primary))
            elif setpoint < 0:
                primary_input_limit = self._primary_charge_limit(primary)
                primary_route = routing.route(primary)
                if self._uses_matching_routing() and primary_route.taper_active:
                    primary_input_limit = max(primary_input_limit, -primary_route.effective_input_capacity)
                primary_target = min(0, max(setpoint, primary_input_limit))
                if primary_target != 0:
                    setpoint -= await self._command_input(primary, primary_target, route=routing.route(primary))
                elif (
                    not strict_output_stop
                    and active_discharge_targets.get(primary, 0) > 0
                    and not positive_demand_charge_lag
                ):
                    await self._command_home_output(
                        primary,
                        active_discharge_targets[primary],
                        allow_bypass_zero=True,
                        route=routing.route(primary),
                    )
                elif (
                    self._uses_matching_routing()
                    and primary_route.taper_active
                    and primary_route.effective_input_capacity == 0
                    and primary in self.charge
                ):
                    await self._command_input(
                        primary,
                        0,
                        route=routing.route(primary),
                        protect_zero=False,
                    )
            elif (
                not strict_output_stop
                and active_discharge_targets.get(primary, 0) > 0
                and (not positive_demand_charge_lag or routing.route(primary).taper_output_floor > 0)
            ):
                await self._command_home_output(
                    primary,
                    active_discharge_targets[primary],
                    allow_bypass_zero=True,
                    route=routing.route(primary),
                )
            elif positive_demand_charge_lag and primary in self.charge:
                await self._command_input(primary, 0, route=routing.route(primary))
        elif (
            not strict_output_stop
            and selected_primary is not None
            and active_discharge_targets.get(selected_primary, 0) > 0
            and (not positive_demand_charge_lag or routing.route(selected_primary).taper_output_floor > 0)
        ):
            await self._command_home_output(
                selected_primary,
                active_discharge_targets[selected_primary],
                allow_bypass_zero=True,
                route=routing.route(selected_primary),
            )

        for d in active_secondary_local_pv_only_devices:
            await self._command_input(d, 0, route=routing.route(d))

        dev_start = await self._apply_weighted_charge_allocation(
            setpoint,
            charge_devices,
            idle_devices,
            routing,
            charge_targets=charge_targets,
            fallback_devices=set(pure_secondary_charge_devices) if move_primary_charge_to_secondary else None,
            input_capacities={device: routing.route(device).effective_input_capacity for device in charge_devices},
            command_zero_targets=False,
            subtract_actual_charge=False,
        )

        for d in idle_secondary_charge_devices:
            target = charge_targets.get(d, 0)
            if target != 0:
                await self._command_input(d, target, route=routing.route(d))

        for d in active_secondary_charge_devices:
            target = charge_targets.get(d, 0)
            if target != 0:
                await self._command_input(d, target, route=routing.route(d))
            elif not strict_output_stop and active_discharge_targets.get(d, 0) > 0:
                await self._command_home_output(
                    d,
                    active_discharge_targets[d],
                    allow_bypass_zero=True,
                    route=routing.route(d),
                )

        for d in pv_charge_first_local_targets:
            if d in self.discharge or charge_targets.get(d, 0) != 0:
                continue
            await self._command_home_output(d, 0, route=routing.route(d))

        if not strict_output_stop:
            for d, target in active_discharge_targets.items():
                if d is selected_primary or d in active_secondary_charge_devices:
                    continue
                if target > 0:
                    await self._command_home_output(
                        d,
                        target,
                        allow_bypass_zero=True,
                        route=routing.route(d),
                    )

        await self._start_idle_charge_devices(idle_devices, dev_start, routing)

    async def _apply_weighted_charge_allocation(
        self,
        setpoint: int,
        charge_devices: list[ZendureDevice],
        idle_devices: list[ZendureDevice],
        routing: _PowerRoutingSnapshot,
        *,
        charge_targets: dict[ZendureDevice, int] | None = None,
        fallback_devices: set[ZendureDevice] | None = None,
        input_capacities: dict[ZendureDevice, int] | None = None,
        command_zero_targets: bool = True,
        subtract_actual_charge: bool = True,
    ) -> int:
        """Apply the fallback weighted charge allocation and return the idle-start budget."""
        _idle_lvlmax, idle_lvlmin = self._idle_levels(idle_devices)
        charge_limit, charge_optimal, charge_weight = self._charge_metrics(charge_devices)

        dev_start = min(0, setpoint - charge_optimal * 2) if setpoint < -SmartMode.POWER_START else 0
        limit = charge_limit
        setpoint = max(limit, setpoint)
        for d in sorted(charge_devices, key=lambda d: d.electricLevel.asInt, reverse=True):
            pwr = (
                int(setpoint * (d.pwr_max * (100 - d.electricLevel.asInt)) / charge_weight) if charge_weight != 0 else 0
            )
            charge_weight -= d.pwr_max * (100 - d.electricLevel.asInt)

            limit -= d.pwr_max
            pwr = max(pwr, setpoint, d.pwr_max)
            if limit > setpoint - pwr:
                pwr = max(setpoint - limit, setpoint, d.pwr_max)

            base_target = charge_targets.get(d, 0) if charge_targets is not None else 0
            target = base_target
            if fallback_devices is None or d in fallback_devices:
                target += pwr
            else:
                pwr = 0

            if input_capacities is not None:
                target = max(target, -max(0, input_capacities.get(d, 0)))
                pwr = target - base_target

            if subtract_actual_charge:
                actual_target = await self._command_input(d, target, route=routing.route(d))
                setpoint -= actual_target - base_target
            else:
                setpoint -= pwr
                if command_zero_targets or target != 0:
                    await self._command_input(d, target, route=routing.route(d))
            dev_start += -1 if pwr != 0 and d.electricLevel.asInt > idle_lvlmin + 3 else 0

        return dev_start

    async def _start_idle_charge_devices(
        self,
        idle_devices: list[ZendureDevice],
        dev_start: int,
        routing: _PowerRoutingSnapshot,
    ) -> None:
        """Start idle devices when fallback charge allocation still needs capacity."""
        if dev_start >= 0 or not idle_devices:
            return

        idle_devices.sort(key=lambda d: d.electricLevel.asInt, reverse=False)
        for d in idle_devices:
            # Off-grid devices need at least off-grid power to be recognized as charging.
            target = (
                -SmartMode.POWER_START - max(0, d.pwr_offgrid)
                if d.state != DeviceState.SOCFULL
                else -max(0, d.pwr_offgrid)
            )
            if target < -routing.route(d).effective_input_capacity:
                continue
            await self._command_input(d, target, route=routing.route(d))
            if (dev_start := dev_start - d.charge_optimal * 2) >= 0:
                break

    async def _apply_standard_home_output(
        self,
        setpoint: int,
        routing: _PowerRoutingSnapshot,
        *,
        produced_only: bool = False,
    ) -> None:
        """
        Apply a home-output budget without selected-primary ordering.

        Active charging is stopped, produced output is assigned first, and any
        remaining demand may be filled from battery-backed discharge unless the
        route was clamped to produced-only output.
        """
        _LOGGER.info("Home output => setpoint %sW", setpoint)

        self._reset_home_output_charge_state()
        await self._stop_charging_for_home_output(routing)

        discharge_devices = routing.discharge_candidates(
            list(self.discharge),
            list(self.idle),
            promote_idle_devices=False,
        )
        setpoint = max(setpoint, routing.active_taper_output_floor(discharge_devices))
        idle_devices = [device for device in self.idle if device not in discharge_devices]
        idle_lvlmax, _idle_lvlmin = self._idle_levels(idle_devices)
        self.operationstate.update_value(
            ManagerState.DISCHARGE.value if setpoint > 0 and discharge_devices else ManagerState.IDLE.value,
        )
        targets, setpoint = self._allocate_produced_floor(setpoint, discharge_devices)

        dev_start = (
            0 if produced_only else self._add_battery_remainder(targets, setpoint, discharge_devices, idle_lvlmax)
        )

        await self._command_home_output_targets(discharge_devices, targets, routing)

        if produced_only:
            return

        await self._start_idle_discharge_devices(idle_devices, dev_start)

    async def _apply_primary_home_output(
        self,
        setpoint: int,
        routing: _PowerRoutingSnapshot,
        *,
        produced_only: bool = False,
        selected_primary_output_growth_allowed: bool = True,
        input_source_available: bool = True,
        trim_home_output_only: bool = False,
    ) -> None:
        """
        Apply a home-output budget with selected-primary ordering.

        The selected primary keeps or increases PV-backed home output first,
        secondary produced floors are preserved where possible, and battery
        remainder is added only when the route is not produced-only.
        """
        _LOGGER.info("Home output (primary-aware) => setpoint %sW", setpoint)
        requested_setpoint = setpoint
        setpoint = max(setpoint, routing.active_taper_output_floor(list(self.discharge)))

        self._reset_home_output_charge_state()

        selected_primary = routing.selected_primary
        input_exit_devices = {
            device
            for device in routing.devices
            if not input_source_available
            and device.acMode.value == AcMode.INPUT
            and (device.limitInput.asInt > 0 or device.homeInput.asInt > 0)
            and device not in self.charge
        }
        pv_floors = routing.pv_floor_summary()
        charge_produced_devices = [
            device
            for device in self.charge
            if (device is not selected_primary or pv_floors.active_non_primary_produced_floor == 0)
            and routing.produced_limit(device) > 0
        ]
        await self._stop_charging_for_home_output(
            routing,
            skip_devices=set(charge_produced_devices),
            allow_bypass_zero=True,
            protect_zero=not (routing.grid_power > 0 and routing.selected_primary_full_bypass_supply_lost),
        )

        primary_produced_cap = routing.produced_limit(selected_primary) if selected_primary is not None else 0
        if selected_primary in input_exit_devices:
            primary_produced_cap = 0
        primary_output_cap = None
        if (
            selected_primary is not None
            and not selected_primary_output_growth_allowed
            and routing.charge_surplus(selected_primary) > 0
        ):
            replaceable_non_primary_floor = sum(
                routing.route(device).active_produced_home
                for device in routing.discharge_devices
                if device is not selected_primary
            )
            primary_output_cap = max(
                max(0, selected_primary.homeOutput.asInt) + replaceable_non_primary_floor,
                routing.route(selected_primary).taper_output_floor,
            )
        primary_bypass_floor = 0
        if (
            selected_primary is not None
            and selected_primary in self.discharge
            and selected_primary.state == DeviceState.SOCFULL
        ):
            primary_bypass_floor = min(
                routing.route(selected_primary).bypass_passthrough,
                max(0, selected_primary.solarInput.asInt),
            )
        if primary_bypass_floor > 0:
            primary_produced_cap = 0
        if (
            not produced_only
            and selected_primary is not None
            and selected_primary.online
            and selected_primary in self.discharge
            and selected_primary.is_discharge_blocked()
            and primary_produced_cap == 0
        ):
            _LOGGER.info(
                "Primary device %s is currently blocked for discharge at floor %.1f%%; stopping discharge",
                selected_primary.name,
                selected_primary.discharge_floor_soc(),
            )
            await self._command_home_output(
                selected_primary,
                0,
                allow_bypass_zero=True,
                route=routing.route(selected_primary),
                protect_zero=False,
            )

        primary = (
            selected_primary
            if selected_primary is not None
            and selected_primary.online
            and (
                primary_produced_cap > 0
                if produced_only
                else routing.route(selected_primary).available_discharge_with_produced > 0
            )
            else None
        )
        remaining_active = [device for device in self.discharge if device is not primary]
        idle_devices = [device for device in self.idle if device is not primary and device not in input_exit_devices]
        idle_produced_devices = [device for device in idle_devices if routing.produced_limit(device) > 0]
        idle_battery_devices = [device for device in idle_devices if device not in idle_produced_devices]
        produced_devices = sorted(
            (
                device
                for device in [
                    *remaining_active,
                    *(device for device in charge_produced_devices if device is not primary),
                    *idle_produced_devices,
                ]
                if routing.produced_limit(device) > 0
            ),
            key=lambda device: device.electricLevel.asInt,
        )
        active_produced_floor, setpoint = self._allocate_capped_targets(
            setpoint,
            [device for device in remaining_active if device.state != DeviceState.RESERVE_RECOVERY],
            {
                device: routing.route(device).active_produced_home
                for device in remaining_active
                if device.state != DeviceState.RESERVE_RECOVERY
            },
            direction=1,
        )
        primary_output_replacements = (
            routing.non_primary_output_replacements(active_produced_floor, remaining_active)
            if self._uses_matching_routing()
            else {}
        )
        for device, replacement in primary_output_replacements.items():
            active_produced_floor[device] -= replacement
        primary_replacement_target = sum(primary_output_replacements.values())
        setpoint += primary_replacement_target

        primary_target = 0
        if primary is not None and primary_produced_cap > 0 and setpoint > 0:
            primary_target = min(setpoint, primary_produced_cap)
            if primary_output_cap is not None:
                primary_target = min(primary_target, primary_output_cap)
            setpoint -= primary_target

        produced_targets, setpoint = self._allocate_capped_targets(
            setpoint,
            produced_devices,
            {
                device: max(0, routing.produced_limit(device) - active_produced_floor.get(device, 0))
                for device in produced_devices
            },
            direction=1,
            targets=active_produced_floor,
        )

        if primary is not None and not produced_only and setpoint > 0:
            primary_cap = routing.route(primary).available_discharge_with_produced
            if primary_output_cap is not None:
                primary_cap = min(primary_cap, primary_output_cap)
            primary_floor = primary_bypass_floor if primary_target == 0 else primary_target
            primary_battery_cap = max(0, primary_cap - primary_floor)
            additional_primary = min(setpoint, primary_battery_cap)
            if additional_primary > 0:
                primary_target = primary_floor + additional_primary
                setpoint -= additional_primary

        discharge_devices = routing.discharge_candidates(
            remaining_active,
            idle_battery_devices,
            promote_idle_devices=not produced_only
            and (setpoint > SmartMode.POWER_START or (primary is None and requested_setpoint > SmartMode.POWER_START)),
        )
        self.operationstate.update_value(
            ManagerState.DISCHARGE.value
            if requested_setpoint > 0 and (primary is not None or produced_devices or discharge_devices)
            else ManagerState.IDLE.value,
        )
        command_devices = sorted({*produced_devices, *discharge_devices}, key=lambda device: device.electricLevel.asInt)
        targets = {device: produced_targets.get(device, 0) for device in command_devices}
        idle_battery_devices = [device for device in idle_battery_devices if device not in discharge_devices]
        idle_lvlmax, _idle_lvlmin = self._idle_levels(idle_battery_devices)

        dev_start = (
            0
            if produced_only
            else self._add_battery_remainder(
                targets,
                setpoint,
                discharge_devices,
                idle_lvlmax,
                primary_aware=True,
            )
        )

        covered_secondary_stop_evidence: dict[ZendureDevice, int] = {}
        if (
            self._uses_matching_routing()
            and primary is not None
            and requested_setpoint > 0
            and primary_target >= requested_setpoint
        ):
            # Reserve removable output across candidates so concurrent stops
            # cannot expose more household demand than the neutral deadband.
            removable_output = max(0, MODE_SWITCH_POWER_FLOOR_W - routing.grid_power)
            for device in command_devices:
                route = routing.route(device)
                if (
                    device is primary
                    or targets[device] != 0
                    or route.active_produced_home > 0
                    or route.taper_output_floor > 0
                    or route.bypass_passthrough > 0
                ):
                    continue

                evidence = route.home_output if route.home_output <= removable_output else 0
                covered_secondary_stop_evidence[device] = evidence
                removable_output -= evidence

        async def command_primary_aware_home_output(device: ZendureDevice, target: int) -> None:
            route = routing.route(device)
            if device.can_bypass and target <= route.bypass_passthrough:
                await self._command_home_output(
                    device,
                    0,
                    allow_bypass_zero=True,
                    route=route,
                )
            else:
                await self._command_home_output(
                    device,
                    target,
                    allow_bypass_zero=True,
                    route=route,
                    output_stop_evidence_w=covered_secondary_stop_evidence.get(device),
                )

        for device in input_exit_devices:
            await self._command_home_output(
                device,
                0,
                allow_bypass_zero=True,
                route=routing.route(device),
            )

        if primary is not None and primary_target > 0:
            await command_primary_aware_home_output(primary, primary_target)
        elif (
            trim_home_output_only
            and selected_primary is not None
            and selected_primary in self.discharge
            and requested_setpoint == 0
        ):
            await self._command_home_output(
                selected_primary,
                0,
                allow_bypass_zero=True,
                route=routing.route(selected_primary),
            )

        for device in command_devices:
            await command_primary_aware_home_output(device, targets[device])

        if produced_only:
            return

        await self._start_idle_discharge_devices(idle_battery_devices, dev_start, primary_aware=True)

    def _reset_home_output_charge_state(self) -> None:
        """Reset charge hysteresis state before switching to home output."""
        if self.charge_time != datetime.max:
            self.charge_time = datetime.max

    async def _stop_charging_for_home_output(
        self,
        routing: _PowerRoutingSnapshot,
        *,
        skip_devices: set[ZendureDevice] | None = None,
        allow_bypass_zero: bool = False,
        protect_zero: bool = True,
    ) -> None:
        """Stop active charging devices before assigning home output."""
        skip_devices = skip_devices or set()
        for device in self.charge:
            if device in skip_devices:
                continue
            # SF 2400 may show more gridInputPower than offGridPower and will be
            # recognized as charging, so set power to 10 instead of 0.
            if max(0, device.pwr_offgrid) > 0:
                await self._command_home_output(
                    device,
                    10,
                    allow_bypass_zero=allow_bypass_zero,
                    route=routing.route(device),
                    protect_zero=protect_zero,
                )
            elif allow_bypass_zero and device.can_bypass:
                await self._command_home_output(
                    device,
                    0,
                    allow_bypass_zero=allow_bypass_zero,
                    route=routing.route(device),
                    protect_zero=protect_zero,
                )
            else:
                # OPTIMIZATION: Stop charging by zeroing input limit instead of switching AC mode to output
                await self._command_input(
                    device,
                    0,
                    route=routing.route(device),
                    protect_zero=protect_zero,
                )

    async def _command_home_output_targets(
        self,
        devices: list[ZendureDevice],
        targets: dict[ZendureDevice, int],
        routing: _PowerRoutingSnapshot,
        *,
        allow_bypass_zero: bool = False,
    ) -> None:
        """Command home output targets for the provided devices."""
        for device in devices:
            await self._command_home_output(
                device,
                targets[device],
                allow_bypass_zero=allow_bypass_zero,
                route=routing.route(device),
            )
