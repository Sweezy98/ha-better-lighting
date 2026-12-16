"""The per-room runtime: mode, the adaptive tick, and dispatch.

One :class:`RoomController` per room subentry. It owns that room's mode and is
the only thing that commands the room's member lights. There is deliberately no
shared manager: Adaptive Lighting keeps manual-control state, timers and
last-sent data in one global object keyed by light entity alone, and its own
source comments record the cross-talk that causes when two profiles share a
light. Here every fact is per-room by construction.

The controller decides *when* and *to whom*; :mod:`.render` decides *what*.
Keeping those apart is what makes the whole behaviour matrix testable without
an event loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import hashlib
import logging
import time
import zoneinfo
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import astral
from homeassistant.components.light import (
    ATTR_TRANSITION,
    LightEntityFeature,
)
from homeassistant.components.light import (
    DOMAIN as LIGHT_DOMAIN,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_SUPPORTED_FEATURES,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
    split_entity_id,
)
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.sun import get_astral_location
from homeassistant.util import dt as dt_util

from .activity import CAUSE, async_note, caused_by
from .adaptive import AdaptiveConfig, SunEventOrderError, compute_for_transition
from .conditions import Condition, Verdict, evaluate
from .const import (
    DOMAIN,
    NightBehavior,
    NightLook,
    PresenceOffAction,
    PresenceOnAction,
    PressAction,
    RestoreOnPowerCycle,
)
from .context import ContextRegistry
from .cycle import (
    ADAPTIVE,
    OFF,
    RoomCycleState,
    StepKind,
    scene_step,
)
from .cycle import (
    Step as CycleStep,
)
from .cycle import (
    press as cycle_press,
)
from .cycle import (
    press_previous as cycle_press_previous,
)
from .effects import EffectRequest
from .effects import frames as effect_frames
from .effects import resolve as resolve_effect
from .groups import flatten_scene, route
from .openings import WindowWatcher
from .presence import RoomPresence, ZoneOccupancy
from .profiles import Axis, LightCapabilities, LightProfile, Saturation
from .render import (
    LightCommand,
    LightSnapshot,
    RenderRequest,
    RoomMode,
    Trigger,
    batch,
    render_room,
)
from .scenes import ALL_LIGHTS, OthersPolicy, Scene
from .scripts import async_run_scripts
from .triggers import SensorTrigger
from .util import clamp
from .zones import Zone, ZonePlan, plan_units

if TYPE_CHECKING:
    from .light import RoomLight
    from .models import ControllerConfig, HubConfig, RoomConfig

_LOGGER = logging.getLogger(__name__)

EVENT_ROOM_MODE_CHANGED = f"{DOMAIN}_zone_mode_changed"

__all__ = ["EVENT_ROOM_MODE_CHANGED", "RoomController", "RoomMode", "Trigger"]

# Tolerances for "the light is already where we want it". Below these a command
# would be pure event-bus noise: many devices quantise brightness differently
# (Z-Wave uses 0-99), and colour temperature rounds hard in mired.
BRIGHTNESS_TOLERANCE = 2
MIRED_TOLERANCE = 3

# Give the tick a little room beyond the interval so a slow render cannot
# overlap the next one.
_TICK_PADDING = datetime.timedelta(seconds=0.5)

# How far a light must move, under someone else's hand, before we conclude a
# human meant it. Deliberately far looser than the "is this already right?"
# tolerances: a device rounding its own brightness must not read as a person
# reaching for the dimmer.
MANUAL_BRIGHTNESS_DELTA = 25
MANUAL_MIRED_DELTA = 20

# How long past the end of our own fade a light may still be reporting its
# way there. Zigbee lights report brightness and colour as they move, each
# report a fresh state with no link back to our command -- and every one of
# them, part of the way along a fade, is a long way from where we said to go.
MANUAL_SETTLE_GRACE = 3.0

_VALID_MEMBER_STATES = (STATE_ON, "off")

# Night helpers a press can switch on itself.
_SWITCHABLE_SOURCES = ("input_boolean", "switch")


class RoomController:
    """Owns one room's mode and drives its lights."""

    def __init__(
        self,
        hass: HomeAssistant,
        room: RoomConfig,
        hub: HubConfig,
        contexts: ContextRegistry,
        profiles: dict[str, LightProfile] | None = None,
        scenes: dict[str, Scene] | None = None,
    ) -> None:
        self.hass = hass
        self.room = room
        self.hub = hub
        self.contexts = contexts
        self.profiles = profiles or {}
        self.scenes = scenes or {}
        # Resolved once: the room's configuration does not change without the
        # entry reloading, and this is walked on every render.
        self.groups = room.group_tree()
        # Zones currently out of what the room is being told -- the desk,
        # while somebody is at it and the film is on. Empty is the normal
        # case, and an empty set costs a room without zones nothing.
        self._detached: set[str] = set()
        self._zone_watches: list[ZoneOccupancy] = []
        # What a zone is doing when its own switch is driving it, rather than
        # the room. Present only for zones somebody has pressed a switch for;
        # an empty dict is the normal case.
        self._zone_intent: dict[str, tuple[RoomMode, str | None]] = {}
        # Somebody reached for the switch, so the automatic turn-off stands
        # down until the lights are off again. The room, and each zone that
        # has its own trigger.
        self._held_by_hand = False
        self._zone_held: set[str] = set()

        # Tracked per axis: a room can follow the sun's colour while its
        # brightness stays put, or the other way round.
        self.adapt_brightness = room.adaptive_brightness_on
        self.adapt_color = room.adaptive_color_on
        self.night_active = False
        # Presence switched off for this room: its sensors count for nothing,
        # as though it had none. Restored by its switch across a restart.
        self.presence_enabled = True
        # A running effect: the timer for its next frame, which lights it is
        # playing on, and which of those were off when it started.
        self._effect_cancel: CALLBACK_TYPE | None = None
        self._effect_frames = None
        self._effect_request: EffectRequest | None = None
        self._effect_targets: tuple[str, ...] = ()
        self._effect_was_on: dict[str, bool] = {}
        # Night mode wants this room dark, but somebody is still in it.
        self._night_turn_off_pending = False
        self.mode: RoomMode = RoomMode.ADAPTIVE
        self.active_scene_id: str | None = None
        # A signed relative dim, in percentage points, applied on top of
        # whatever brightness source is active. Milestone 4 drives this.
        self.bias_pct = 0.0
        # Axes a human has taken over, per light. Per (room, light) by
        # construction, because this dict belongs to one room.
        self.manual: dict[str, Axis] = {}

        # Set while a cross-room mode is driving this room. A press clears it,
        # which is how requirement 2's "press a switch during the film and that
        # room goes back to normal" is expressed -- and it is scoped to the
        # session, so nothing needs a timeout to expire.
        self.session_owner: tuple[str, str] | None = None
        self._opt_out_callback: Callable[[str], None] | None = None
        # That mode set this room without lighting it, so whatever lights it
        # next -- a switch, presence, a lamp by hand -- should do so in the
        # mode's look rather than the room's own.
        self._set_by_mode = False
        # Every room in the house, this one included. Wired up by the hub;
        # alone until then, which is all a room on its own can speak for.
        self.house: Callable[[], Iterable[RoomController]] = lambda: (self,)
        # Presence, for modes that gate on whether a room is occupied.
        self.presence: RoomPresence | None = None
        self.windows: WindowWatcher | None = None
        # Whether the presence simulation is currently driving this room. Set
        # by the runner rather than worked out here: which rooms take part is
        # its decision, and a room that sat this one out should not say it is
        # taking part just because the house is empty.
        self.simulating = False
        # A window is open in this room.
        self.insect_active = False
        # A press has waved insect mode away until the window closes and is
        # opened again. Scoped like every other dismissal, so it needs no timer.
        self.insect_dismissed = False
        self._pre_insect: CycleStep | None = None

        # The room's own light entity, attached once its platform is up. It
        # owns the on-state memory, so turning the room off or back on has to
        # go through it rather than commanding members directly.
        self.light: RoomLight | None = None

        self._unsubscribers: list[CALLBACK_TYPE] = []
        self._listeners: list[CALLBACK_TYPE] = []
        # Where each controller last left off, for the remember-position policy.
        self._last_index: dict[str, int | None] = {}
        # The scene to resume after a power cycle, and when it was set.
        self._last_scene_id: str | None = None
        self._last_scene_at: datetime.datetime | None = None
        # What we last told each light, so a later change can be compared
        # against our intent rather than against its own previous state.
        self._last_commanded: dict[str, dict[str, Any]] = {}
        # Where each light was when we told it, and until when it may still be
        # on its way: a light half way through our own fade is not a person.
        self._fading: dict[str, tuple[float, dict[str, Any]]] = {}
        # Lights that reported something mid-fade we let pass, and the check
        # booked for when the fade is over: if they stopped somewhere we never
        # sent them, somebody stopped them there.
        self._settle_checks: dict[str, CALLBACK_TYPE] = {}
        # The colour each light reported before we last sent it one, kept
        # until it reports a different one. A light still showing exactly
        # that colour has ignored the command, not been changed by a person.
        self._colour_before: dict[str, tuple[Any, ...]] = {}
        self._manual_timers: dict[str, CALLBACK_TYPE] = {}
        # Serialises everything that mutates this room. Presses, presence, a
        # cinema mode and the interval tick all arrive independently, and two
        # of them interleaving would publish a state nobody asked for.
        self._lock = asyncio.Lock()
        self._lock_owner: asyncio.Task | None = None
        self._saturation: dict[str, Saturation] = {}
        self._sun_error_logged = False

    # -- lifecycle ---------------------------------------------------------

    async def async_setup(self) -> None:
        """Start the tick and follow the night-mode source entity."""
        if source := self.night_source:
            self.night_active = self._read_night_source(source)
            self._unsubscribers.append(
                async_track_state_change_event(
                    self.hass, [source], self._handle_night_source
                )
            )

        if guests := self.hub.guest_source_entity:
            self._unsubscribers.append(
                async_track_state_change_event(self.hass, [guests], self._handle_guests)
            )

        if self.room.lights:
            self._unsubscribers.append(
                async_track_state_change_event(
                    self.hass, list(self.room.lights), self._handle_member_change
                )
            )

        for zone in self.room.zones:
            if not zone.triggers:
                continue
            watch = ZoneOccupancy(
                self.hass,
                zone,
                on_occupied=self._zone_occupied(zone.zone_id),
                on_cleared=self._zone_cleared(zone.zone_id),
                on_countdown=self.async_notify,
                may_count=self.trigger_may_count,
            )
            watch.async_setup()
            self._zone_watches.append(watch)

        interval = (
            datetime.timedelta(seconds=self.room.effective_interval(self.hub))
            + _TICK_PADDING
        )

        # Stagger rooms deterministically so twenty rooms do not all render in
        # the same event-loop slot every interval.
        digest = hashlib.sha256(self.room.subentry_id.encode()).digest()
        fraction = int.from_bytes(digest[:8], "big") / 2**64

        @callback
        def _start(_now: datetime.datetime) -> None:
            self._unsubscribers.append(
                async_track_time_interval(self.hass, self._handle_tick, interval)
            )

        self._unsubscribers.append(
            async_call_later(self.hass, interval.total_seconds() * fraction, _start)
        )

    @callback
    def async_shutdown(self) -> None:
        for watch in self._zone_watches:
            watch.async_shutdown()
        self._zone_watches.clear()
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        for cancel in self._manual_timers.values():
            cancel()
        for cancel in self._settle_checks.values():
            cancel()
        self._settle_checks.clear()
        # A notification part-way through outlives a reload otherwise, and
        # comes back to a room that no longer exists.
        if self._effect_cancel is not None:
            self._effect_cancel()
            self._effect_cancel = None
        self._effect_frames = None
        self._effect_request = None
        self._manual_timers.clear()
        self._unsubscribers.clear()
        self._listeners.clear()

    @callback
    def set_session_owner(
        self,
        mode_id: str,
        session_id: str,
        on_opt_out: Callable[[str], None] | None = None,
    ) -> None:
        """Hand this room to a cross-room mode for the length of its session."""
        self.session_owner = (mode_id, session_id)
        self._opt_out_callback = on_opt_out
        # A desk that is already occupied when the film starts should never be
        # darkened in the first place, rather than darkened and then put back.
        self._detached |= {
            watch.zone.zone_id
            for watch in self._zone_watches
            if watch.zone.detach_on_mode and watch.occupied
        }

    @callback
    def release_session_owner(self) -> None:
        self.session_owner = None
        self._opt_out_callback = None
        self._set_by_mode = False
        # The room is its own again, so there is nothing left to stand apart
        # from. Whatever the zones were doing, they are back in the room.
        self._detached.clear()

    def _zone_occupied(self, zone_id: str) -> Callable[[SensorTrigger | None], None]:
        """Somebody is here, or the door has just opened.

        Two quite different things hang off the same signal. **Detaching** only
        matters while a cross-room mode is driving the room -- occupancy at
        other times is the room's own business, and detaching then would be a
        zone quietly ignoring its own room. **Lighting** is the motion-sensor
        and garage-door case, and applies whenever the zone was asked for it.
        """

        @callback
        def _occupied(trigger: SensorTrigger | None = None) -> None:
            changed = False
            if self.session_owner is not None and zone_id not in self._detached:
                self._detached.add(zone_id)
                changed = True

            # While the sensor is active these lights stay on. The clear timer
            # was cancelled by the watcher the moment it came back, which is
            # what makes a fresh trigger start the wait again.
            zone = self._zone_by_id(zone_id)
            lit: tuple[RoomMode, str | None] = (RoomMode.ADAPTIVE, None)
            if trigger is not None and trigger.scene_id in self.scenes:
                lit = (RoomMode.SCENE, trigger.scene_id)
            self._note(
                "zone_occupied",
                zone=zone.name if zone else zone_id,
                trigger=trigger.entity_id if trigger else None,
            )
            if (
                zone is not None
                and zone.light_on_trigger
                and self._zone_intent.get(zone_id) != lit
                and self._may_trigger(zone)
            ):
                self._zone_intent[zone_id] = lit
                changed = True
                self._note(
                    "zone_lit",
                    zone=zone.name,
                    scene=self._scene_name(lit[1]),
                )

            if changed:
                self.async_notify()
                self.hass.async_create_task(self.async_render(Trigger.ACTIVATE))

        return _occupied

    def _zone_cleared(self, zone_id: str) -> Callable[[], None]:
        """Nobody has been here for a while, or the door has been shut for one.

        Rejoining the room needs no memory of what the zone was doing: it goes
        back to whatever the room is being told. Switching off after a trigger
        does, because the room may well be lit -- so the zone stands apart,
        dark, until a room-wide command gathers it back in.
        """

        @callback
        def _cleared() -> None:
            changed = False
            if zone_id in self._detached:
                self._detached.discard(zone_id)
                changed = True

            zone = self._zone_by_id(zone_id)
            self._note("zone_cleared", zone=zone.name if zone else zone_id)
            if (
                zone is not None
                and zone.light_on_trigger
                and self._zone_intent.get(zone_id) is not None
            ):
                if zone.hold_when_set_by_hand and zone_id in self._zone_held:
                    # Somebody reached for the switch. The timer stands down
                    # until they turn these lights off themselves.
                    _LOGGER.debug("%s: held on by hand; not switching off", zone.name)
                    self._note("zone_kept", zone=zone.name, reason="held_by_hand")
                else:
                    self._zone_intent[zone_id] = (RoomMode.OFF, None)
                    changed = True
                    self._note("zone_off", zone=zone.name)

            if changed:
                self.async_notify()
                self.hass.async_create_task(self.async_render(Trigger.ACTIVATE))

        return _cleared

    @property
    def guests_present(self) -> bool:
        """Whether the guest helper says somebody is staying over."""
        source = self.hub.guest_source_entity
        state = self.hass.states.get(source) if source else None
        return state is not None and state.state == STATE_ON

    def _stands_aside(self, trigger: SensorTrigger) -> bool:
        """Whether night mode silences this sensor right now."""
        if not self.is_night:
            return False
        return trigger.ignore_at_night or (
            trigger.ignore_at_night_with_guests and self.guests_present
        )

    def trigger_may_count(self, trigger: SensorTrigger) -> bool:
        """Whether one sensor may speak for these lights as it goes active.

        Its own say, on top of the room's rules: the hallway sensor that
        lights the living room only while night mode is off, the one over the
        bed that stands aside at night.
        """
        if not self.presence_enabled:
            self._note(
                "trigger_ignored", trigger=trigger.entity_id, reason="presence_off"
            )
            return False
        if self._stands_aside(trigger):
            _LOGGER.debug("%s: %s ignored at night", self.room.name, trigger.entity_id)
            reason = "night" if trigger.ignore_at_night else "night_guests"
            self._note("trigger_ignored", trigger=trigger.entity_id, reason=reason)
            return False
        verdict = self.rules_allow(trigger.rules)
        if not verdict:
            _LOGGER.debug(
                "%s: %s blocked by %s",
                self.room.name,
                trigger.entity_id,
                verdict.blocked_by,
            )
            self._note(
                "trigger_ignored",
                trigger=trigger.entity_id,
                reason="rule",
                rule=str(verdict.blocked_by),
            )
            return False
        return True

    def _zone_by_id(self, zone_id: str) -> Zone | None:
        return next((z for z in self.room.zones if z.zone_id == zone_id), None)

    def _may_trigger(self, zone: Zone) -> bool:
        """Whether this zone's sensor is allowed to light it right now."""
        if zone.hold_when_set_by_hand and zone.zone_id in self._zone_held:
            # Already on by hand. Nothing to do, and nothing to take over.
            return False
        verdict = self.rules_allow(zone.rules)
        if not verdict:
            _LOGGER.debug("%s: trigger blocked by %s", zone.name, verdict.blocked_by)
            self._note("zone_blocked", zone=zone.name, rule=str(verdict.blocked_by))
            return False
        return True

    @property
    def detached_zones(self) -> frozenset[str]:
        """Zones currently standing apart from what the room is being told."""
        return frozenset(self._detached)

    @property
    def off_at(self) -> datetime.datetime | None:
        """When these lights are next due to switch themselves off.

        The soonest of the room's own wait and any of its zones', because a
        room lit by one corner of itself is still a room with a countdown
        running. None while nothing is waiting -- including while a sensor is
        still active, when the wait has not started.
        """
        pending = [
            watch.clear_at for watch in self._zone_watches if watch.clear_at is not None
        ]
        if self.presence is not None and self.presence.clear_at is not None:
            pending.append(self.presence.clear_at)
        return min(pending) if pending else None

    @property
    def held_by_hand(self) -> bool:
        """Whether somebody reached for the switch and the timer stood down."""
        return self._held_by_hand

    @property
    def zones_held_by_hand(self) -> frozenset[str]:
        """The same, for zones driven by their own switch."""
        return frozenset(self._zone_held)

    @callback
    def attach_light(self, light: RoomLight) -> None:
        """Register the room's light entity once its platform has come up."""
        self.light = light

    @callback
    def async_add_listener(self, listener: CALLBACK_TYPE) -> CALLBACK_TYPE:
        """Subscribe an entity to this room's state, returning an unsubscribe."""
        self._listeners.append(listener)

        @callback
        def _remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return _remove

    @callback
    def async_notify(self) -> None:
        """Tell subscribed entities that something they display has changed."""
        for listener in list(self._listeners):
            listener()

    @callback
    def _note(self, what: str, **detail: Any) -> None:
        """Put one of this room's decisions in the activity log."""
        async_note(
            self.hass,
            what,
            room_id=self.room.subentry_id,
            room=self.room.name,
            **detail,
        )

    def _scene_name(self, scene_id: str | None) -> str | None:
        if not scene_id:
            return None
        scene = self.scenes.get(scene_id)
        return scene.name if scene is not None else scene_id

    def _step_label(self, step: CycleStep) -> str:
        if step.kind is StepKind.SCENE and step.scene_id:
            return self._scene_name(step.scene_id) or step.scene_id
        return str(step.kind)

    @contextlib.asynccontextmanager
    async def _serialised(self):
        """Hold this room's lock, re-entrantly.

        Re-entrant because the public entry points call each other -- a press
        resolves to a mode change which renders -- and a plain lock would
        deadlock on the second hop.
        """
        task = asyncio.current_task()
        if self._lock_owner is task:
            yield
            return
        async with self._lock:
            self._lock_owner = task
            try:
                yield
            finally:
                self._lock_owner = None

    # -- inputs ------------------------------------------------------------

    @property
    def night_source(self) -> str | None:
        """The helper this room follows for night mode.

        House-wide, because "everyone is asleep" is a fact about the household.
        A room configured before the helper moved to the hub keeps its own
        until the global one is set, so an upgrade changes nothing on its own.
        """
        return self.hub.night_source_entity or self.room.night_source_entity

    def _read_night_source(self, entity_id: str) -> bool:
        state = self.hass.states.get(entity_id)
        return state is not None and state.state == STATE_ON

    @callback
    def _handle_night_source(self, event: Event[EventStateChangedData]) -> None:
        new_state = event.data["new_state"]
        if new_state is None or new_state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return
        active = new_state.state == STATE_ON
        if active == self.night_active:
            return
        self.night_active = active
        _LOGGER.debug("%s night mode -> %s", self.room.name, active)
        self.async_notify()
        # From the source entity, so the whole house is going to bed. That is
        # what may darken a room, unlike the room's own night switch.
        with caused_by("night_helper"):
            self._note("night", active=active, source=new_state.entity_id)
            self.hass.async_create_task(self._async_night_changed(from_source=True))

    @callback
    def _handle_tick(self, _now: datetime.datetime) -> None:
        with caused_by("interval"):
            self.hass.async_create_task(self.async_render(Trigger.TICK))

    @property
    def adaptive_axes(self) -> Axis:
        """Which axes this room still tracks the sun on."""
        axes = Axis.NONE
        if self.adapt_brightness:
            axes |= Axis.BRIGHTNESS
        if self.adapt_color:
            axes |= Axis.COLOR
        return axes

    @property
    def adaptive_enabled(self) -> bool:
        """Whether the sun still drives anything in this room."""
        return self.adaptive_axes is not Axis.NONE

    async def async_set_adaptive_axis(self, axis: Axis, enabled: bool) -> None:
        """Turn one axis of this room's adaptive engine on or off."""
        if axis is Axis.BRIGHTNESS:
            if enabled == self.adapt_brightness:
                return
            self.adapt_brightness = enabled
        else:
            if enabled == self.adapt_color:
                return
            self.adapt_color = enabled
        self._note("adaptive_axis", axis=str(axis), enabled=enabled)
        self.async_notify()
        if enabled:
            await self.async_render(Trigger.ACTIVATE, only_lit=True)

    @callback
    def _release(self, predicate: Callable[[SensorTrigger], bool]) -> None:
        """Let go of the sensors ``predicate`` names, quietly, room and zones."""
        if self.presence is not None:
            self.presence.async_release(predicate)
        for watch in self._zone_watches:
            watch.async_release(predicate)

    @callback
    def _handle_guests(self, event: Event[EventStateChangedData]) -> None:
        """Guests arriving mid-night: their room's sensor stands aside now."""
        new_state = event.data["new_state"]
        guests = new_state is not None and new_state.state == STATE_ON
        self._note("guests", present=guests)
        if guests:
            self._release(self._stands_aside)

    async def async_set_presence_enabled(self, enabled: bool) -> None:
        """Switch this room's presence detection on or off.

        Off, the room behaves as one with no sensors: nothing lights it or
        darkens it on presence, and night mode treats it as empty. Whatever
        presence had lit is left as it is.
        """
        if enabled == self.presence_enabled:
            return
        self.presence_enabled = enabled
        self._note("presence_enabled", enabled=enabled)
        if not enabled:
            self._release(lambda _trigger: True)
        self.async_notify()

    async def async_set_night(self, active: bool) -> None:
        """Set night mode from the room's own switch.

        Deliberately never darkens the room, even when the room is configured
        to switch off at night. Reaching for this switch is someone asking for
        night light *now*; the whole-house helper going on is the house going
        to bed, which is a different thing.
        """
        if active == self.night_active:
            return
        self.night_active = active
        self._note("night", active=active)
        self.async_notify()
        await self._async_night_changed(from_source=False)

    async def async_request_night_off(self) -> bool:
        """Ask again for what night mode asked for when it came on.

        The house goes to bed and the rooms that should go dark go dark. Then
        somebody gets up for a glass of water, puts a light on, and goes back
        to bed -- and the night switch is no help, because night mode never
        stopped being on. Nothing had changed, so nothing happened.

        This is the way to ask a second time. Only while night mode is on:
        it is not a way to switch the lights off, it is a way to repeat
        something that already happened, and outside the night it would mean
        nothing. Down the same path as the original, so a room somebody is
        standing in is left alone exactly as it was the first time.
        """
        if not self.night_active:
            return False
        await self._async_night_changed(from_source=True)
        return True

    async def _async_night_changed(self, *, from_source: bool) -> None:
        """Apply a change of night mode."""
        if self.is_night:
            # The sensors that stand aside at night stop holding the room now
            # rather than whenever they next go quiet, which for a presence
            # sensor over a bed is the morning.
            self._release(self._stands_aside)

        if not self.night_active:
            self._night_turn_off_pending = False
            await self.async_render(Trigger.ACTIVATE, only_lit=True)
            return

        if (
            from_source
            and self.room.night_behavior is NightBehavior.TURN_OFF
            and self._any_member_on()
        ):
            presence = self.presence
            if presence is not None and not presence.is_clear:
                # Somebody is still in here. Dim now rather than switching the
                # light off from under them; presence will call back when the
                # room empties. A room whose sensors have gone quiet is clear
                # already, whatever is left of its wait.
                self._night_turn_off_pending = True
                _LOGGER.debug(
                    "%s: night turn-off waiting for the room to empty",
                    self.room.name,
                )
                self._note("night_off_waiting")
                await self.async_render(Trigger.ACTIVATE, only_lit=True)
                return
            await self.async_set_mode(RoomMode.OFF)
            return

        await self.async_render(Trigger.ACTIVATE, only_lit=True)

    async def async_set_mode(
        self,
        mode: RoomMode,
        scene_id: str | None = None,
        *,
        light_dark: bool = True,
    ) -> None:
        """Change what this room is doing, and re-render once.

        ``light_dark`` False sets the room without lighting anything: lit
        lights take the new look, dark ones stay dark and take it when they
        come on. That is what a film does to the rooms around it.
        """
        async with self._serialised():
            await self._async_set_mode(mode, scene_id, light_dark=light_dark)

    async def _async_set_mode(
        self,
        mode: RoomMode,
        scene_id: str | None = None,
        *,
        light_dark: bool = True,
        command: bool = True,
    ) -> None:
        if mode is RoomMode.SCENE and scene_id not in self.scenes:
            _LOGGER.warning(
                "%s: scene %r is not defined; staying in %s",
                self.room.name,
                scene_id,
                self.mode,
            )
            return
        if not light_dark and self.session_owner is not None:
            self._set_by_mode = True
        if mode is RoomMode.OFF:
            # However the room went dark -- the switch, a mode ending, every
            # bulb turned off by hand -- the automation has its lights back.
            self._held_by_hand = False
            self._set_by_mode = False
            # And the wait for it to empty is over: there is nothing left for
            # it to switch off, and a countdown on a dark room reads as though
            # something were still about to happen.
            self._end_waits()
        # A room-wide command is the most recent deliberate thing anybody has
        # said, so the zones driven by their own switch or their own trigger
        # rejoin it. Zones detached by occupancy are not touched: that is a
        # fact about somebody standing there, not an instruction.
        self._zone_intent.clear()
        self._zone_held.clear()

        previous_mode = self.mode
        previous_scene_id = self.active_scene_id
        self.mode = mode
        self.active_scene_id = scene_id if mode is RoomMode.SCENE else None
        # A scene is not only its lights. Leaving one and entering another is
        # both things, in that order, and re-applying the same scene is
        # neither.
        if previous_scene_id != self.active_scene_id:
            if (leaving := self.scenes.get(previous_scene_id or "")) is not None:
                async_run_scripts(
                    self.hass, leaving.leave_scripts, f"{leaving.name} (leaving)"
                )
            if (entering := self.scenes.get(self.active_scene_id or "")) is not None:
                async_run_scripts(self.hass, entering.enter_scripts, entering.name)
        # A scene's effect belongs to the scene, so it starts and stops with
        # it -- and anything else the room does stops it too.
        if self.effect_playing:
            await self.async_stop_effect(restore=False)
        if mode is RoomMode.SCENE and scene_id:
            self._last_scene_id = scene_id
            self._last_scene_at = dt_util.utcnow()
        # A deliberate mode change is a fresh start: any relative dim the user
        # had layered on the previous look no longer applies.
        self.bias_pct = 0.0
        self.async_notify()
        self.hass.bus.async_fire(
            EVENT_ROOM_MODE_CHANGED,
            {
                # Both spellings: automations written against the old
                # word keep working, new ones read "room_id".
                "room_id": self.room.subentry_id,
                "room": self.room.name,
                "zone_id": self.room.subentry_id,
                "zone": self.room.name,
                "from_mode": previous_mode.value,
                "to_mode": mode.value,
                "effective_mode": self.effective_mode.value,
                "scene_id": self.active_scene_id,
                "scene": self._scene_name(self.active_scene_id),
                "cause": CAUSE.get() or None,
                # Set without lighting anything: dark lights stay dark.
                "lit": light_dark or self._any_member_on(),
            },
        )

        if mode is RoomMode.OFF:
            if not command:
                # Already dark: only our idea of the room had to follow.
                return
            # Through the light entity, so it captures which members were on
            # before the room went dark.
            if self.light is not None:
                await self.light.async_turn_off()
                return
            await self.async_render(Trigger.ACTIVATE)
            return

        if not light_dark:
            # Set, not lit: only what is already on takes the new look.
            await self.async_render(Trigger.ACTIVATE, only_lit=True)
            return

        if not self._any_member_on():
            # Coming back from dark, in one command.
            targets = self._turn_on_targets()
            if not await self.async_render(Trigger.TURN_ON, entity_ids=targets):
                # The engine had nothing to say -- adaptive is switched off, or
                # every light is already where it should be. Switching the
                # adaptive engine off means "stop managing my colour", not
                # "stop the light switch working", so the room still lights.
                await self._async_call(
                    "turn_on", {ATTR_ENTITY_ID: sorted(targets)}, Trigger.TURN_ON
                )
            await self._async_start_scene_effect()
            return

        await self.async_render(Trigger.ACTIVATE)
        await self._async_start_scene_effect()

    @callback
    def _end_waits(self) -> None:
        """Cancel every wait for this room or its zones to empty."""
        cancelled = False
        if self.presence is not None:
            cancelled = self.presence.async_cancel_wait()
        for watch in self._zone_watches:
            cancelled = watch.async_cancel_wait() or cancelled
        if cancelled:
            self._note("wait_cancelled")

    @callback
    def async_went_dark(self) -> None:
        """The room was switched off through its own light entity.

        The dashboard, a voice assistant, an automation: whoever it was, the
        lights are already off, so nothing is commanded -- only the room's own
        idea of itself follows, as it does for a switch press landing on off.
        A room a film set and left dark stays set for the film.
        """
        if self.mode is RoomMode.OFF:
            return
        if self._set_by_mode and self.mode is RoomMode.SCENE:
            self._end_waits()
            self.async_notify()
            return

        async def _follow() -> None:
            async with self._serialised():
                if self.mode is not RoomMode.OFF and not self._any_member_on():
                    await self._async_set_mode(RoomMode.OFF, command=False)

        self.hass.async_create_task(_follow())

    def _turn_on_targets(self) -> list[str]:
        """Which lights a room coming back from dark should light.

        The members that were on last time -- unless the scene it is coming
        back into names its lights, in which case those are lit, and the
        remembered ones only where the scene leaves the rest of the room
        adaptive. A night scene of two lamps lights two lamps.
        """
        remembered = (
            self.light.restore_targets()
            if self.light is not None
            else list(self.room.lights)
        )
        scene = self.active_scene()
        if scene is None or not scene.lights or ALL_LIGHTS in scene.lights:
            return remembered
        named = {
            entity_id
            for entity_id in self.room.lights
            if scene.targets(entity_id) and not scene.spec_for(entity_id).turn_off
        }
        if scene.others is OthersPolicy.ADAPTIVE:
            named |= {
                entity_id for entity_id in remembered if entity_id not in scene.lights
            }
        return [entity_id for entity_id in self.room.lights if entity_id in named] or (
            remembered
        )

    async def _async_start_scene_effect(self) -> None:
        """Play the current scene's effect, if it asked for one.

        After the render rather than instead of it: the scene decides the
        colour and which lights are lit, and the effect is what they then do
        with that.
        """
        scene = self.scenes.get(self.active_scene_id or "")
        effect = resolve_effect(scene.effect_id if scene else None, self.hub.effects)
        if scene is None or effect is None:
            return
        named = [light for light in scene.lights if light in self.room.lights]
        await self.async_play_effect(
            EffectRequest(effect=effect, brightness_pct=100.0),
            named or None,
            # Leaving the scene is what puts the room back, and it knows
            # where back is; a snapshot taken here would only fight it.
            restore=False,
        )

    async def async_activate_scene(self, scene_id: str) -> None:
        await self.async_set_mode(RoomMode.SCENE, scene_id)

    # -- effects -----------------------------------------------------------

    @property
    def effect_playing(self) -> bool:
        return self._effect_cancel is not None

    async def async_play_effect(
        self,
        request: EffectRequest,
        entity_ids: list[str] | None = None,
        *,
        restore: bool = True,
    ) -> None:
        """Play an effect on this room, or on some of its lights.

        ``restore`` remembers which of them were off, so a notification on a
        dark room leaves it dark afterwards rather than lighting it for good.
        A scene's own effect does not restore: leaving the scene is what puts
        the room back, and it has its own idea of where back is.
        """
        await self.async_stop_effect(restore=False)
        targets = [
            entity_id
            for entity_id in (entity_ids or self.room.lights)
            if entity_id in self.room.lights
        ]
        if not targets:
            return
        self._effect_targets = tuple(targets)
        self._effect_was_on = (
            {
                entity_id: (state := self.hass.states.get(entity_id)) is not None
                and state.state == STATE_ON
                for entity_id in targets
            }
            if restore
            else {}
        )
        self._effect_request = request
        self._effect_frames = iter(effect_frames(request))
        self._note(
            "effect",
            effect=request.effect.name or request.effect.effect_id,
            lights=len(targets),
        )
        await self._async_effect_frame()

    async def _async_effect_frame(self) -> None:
        """Send one frame and book the next."""
        request = self._effect_request
        if request is None:
            return
        frame = next(self._effect_frames, None)
        if frame is None:
            # A repeating effect with no duration runs until stopped, so the
            # cycle simply starts again.
            if request.duration or not request.effect.repeat:
                await self.async_stop_effect()
                return
            self._effect_frames = iter(effect_frames(request))
            frame = next(self._effect_frames, None)
            if frame is None:
                await self.async_stop_effect()
                return

        data: dict[str, Any] = {
            ATTR_ENTITY_ID: list(self._effect_targets),
            "brightness_pct": round(frame.brightness_pct, 1),
        }
        if frame.color:
            data.update(frame.color)
        if frame.transition:
            data[ATTR_TRANSITION] = frame.transition
        await self._async_call("turn_on", data, Trigger.ACTIVATE)

        @callback
        def _next(_now: datetime.datetime) -> None:
            self._effect_cancel = None
            self.hass.async_create_task(self._async_effect_frame())

        self._effect_cancel = async_call_later(self.hass, frame.wait, _next)

    async def async_stop_effect(self, *, restore: bool = True) -> None:
        """Stop whatever is playing and put the room back."""
        if self._effect_cancel is not None:
            self._effect_cancel()
            self._effect_cancel = None
        self._effect_frames = None
        self._effect_request = None
        was_on, self._effect_was_on = self._effect_was_on, {}
        targets, self._effect_targets = self._effect_targets, ()
        if not restore or not targets:
            return

        dark = [entity_id for entity_id, lit in was_on.items() if not lit]
        if dark:
            await self._async_call("turn_off", {ATTR_ENTITY_ID: dark}, Trigger.ACTIVATE)
        # And the rest back to whatever the room was doing before.
        await self.async_render(Trigger.ACTIVATE, only_lit=True)

    async def async_set_adaptive(self) -> None:
        """Return to plain adaptive lighting."""
        await self.async_set_mode(RoomMode.ADAPTIVE)

    # -- presses -----------------------------------------------------------

    def _current_step(self, zone: Zone | None = None) -> CycleStep | None:
        """The room's -- or one zone's -- mode, expressed as a cycle position."""
        if zone is not None:
            intent = self._zone_intent.get(zone.zone_id)
            if intent is None:
                # Following the room, so the room's position is the zone's.
                return self._current_step()
            mode, scene_id = intent
            if mode is RoomMode.OFF:
                return OFF
            if mode is RoomMode.SCENE and scene_id:
                return scene_step(scene_id)
            return ADAPTIVE
        mode = self.mode
        if mode is RoomMode.OFF:
            return OFF
        if mode is RoomMode.ADAPTIVE:
            return ADAPTIVE
        if mode is RoomMode.SCENE and self.active_scene_id:
            return scene_step(self.active_scene_id)
        # Insect, cinema and anything else are not cycle positions. Returning
        # None makes them "foreign", which is exactly right: the next press
        # restarts the pressed controller's own list.
        return None

    def _resume_step(self) -> CycleStep | None:
        """What the first press after a power cycle should resume, if anything."""
        if self.room.restore_on_power_cycle is not RestoreOnPowerCycle.LAST_SCENE:
            return None
        if not self._last_scene_id or self._last_scene_id not in self.scenes:
            return None
        max_age = self.room.resume_max_age_minutes
        if max_age and self._last_scene_at is not None:
            age = dt_util.utcnow() - self._last_scene_at
            if age > datetime.timedelta(minutes=max_age):
                # Off overnight should start the next morning in adaptive,
                # not in last night's dinner scene.
                return None
        return scene_step(self._last_scene_id)

    @property
    def pending_scene_id(self) -> str | None:
        """The scene the next press would resume, if this room is off."""
        step = self._resume_step()
        if step is not None and step.kind is StepKind.SCENE:
            return step.scene_id
        return None

    def _any_member_on(self, zone: Zone | None = None) -> bool:
        lights = zone.lights if zone is not None else self.room.lights
        return any(
            (state := self.hass.states.get(entity_id)) is not None
            and state.state == STATE_ON
            for entity_id in lights
        )

    def _dismiss(self) -> bool:
        """Clear whatever automatic layer is above the base intent.

        Returns whether anything was actually cleared, which is what makes the
        press land on adaptive without advancing.
        """
        dismissed = False
        if self._night_turn_off_pending:
            # Somebody reached for the switch while we were waiting to darken
            # the room. That is them saying they want it lit.
            self._night_turn_off_pending = False
        if self.manual:
            self.clear_manual()
            dismissed = True
        if self.session_owner is not None:
            # The user has reached for the switch during a film. This room
            # leaves the mode's control for the rest of the session.
            mode_id, _session_id = self.session_owner
            callback_fn, self._opt_out_callback = self._opt_out_callback, None
            self.session_owner = None
            self._set_by_mode = False
            if callback_fn is not None:
                callback_fn(mode_id)
            dismissed = True
        if self.insect_showing and self.room.insect_overridable_by_press:
            # Waved away until the window is closed and opened again.
            self.insect_dismissed = True
            dismissed = True
        return dismissed

    async def async_press(
        self, controller: ControllerConfig, kind: str = "press", *, steps: int = 1
    ) -> None:
        """Handle a press from ``controller``. ``steps`` counts a coalesced burst."""
        with caused_by(f"press:{controller.name}"):
            async with self._serialised():
                await self._async_press(controller, kind, steps=steps)

    async def _async_press(
        self, controller: ControllerConfig, kind: str = "press", *, steps: int = 1
    ) -> None:
        action = {
            "press": PressAction.CYCLE_NEXT,
            "double_press": controller.double_press_action,
            "long_press": controller.long_press_action,
            "down_press": controller.down_press_action,
            "down_double_press": controller.down_double_press_action,
            "down_long_press": controller.down_long_press_action,
        }.get(kind, PressAction.CYCLE_NEXT)

        _LOGGER.debug(
            "%s: %s from %s -> %s", self.room.name, kind, controller.name, action
        )
        self._note(
            "press",
            switch=controller.name,
            press=kind,
            action=str(action),
            steps=steps if steps > 1 else None,
        )

        match action:
            case PressAction.NONE:
                return
            case PressAction.CYCLE_NEXT:
                await self.async_cycle(controller, direction=1, steps=steps)
            case PressAction.CYCLE_PREVIOUS:
                await self.async_cycle(controller, direction=-1, steps=steps)
            case PressAction.RESET_ADAPTIVE:
                self._dismiss()
                await self.async_set_mode(RoomMode.ADAPTIVE)
            case PressAction.ROOM_OFF:
                await self.async_set_mode(RoomMode.OFF)
            case PressAction.TOGGLE_NIGHT:
                await self.async_set_night(not self.night_active)
            case PressAction.NIGHT_ON:
                await self._async_press_night()
            case PressAction.BRIGHTEN:
                await self._async_adjust_bias(controller.dim_step_pct * steps)
            case PressAction.DIM:
                await self._async_adjust_bias(-controller.dim_step_pct * steps)

    async def _async_press_night(self) -> None:
        """Send the house to bed, or, when it already is, ask again.

        Through the helper the house follows wherever it can be switched, so
        that every room goes to bed and not only this one. Asked again, every
        room repeats what night mode did when it came on -- the button for
        the light somebody left on after a glass of water.
        """
        if self.night_active:
            for room in self.house():
                await room.async_request_night_off()
            return
        source = self.night_source
        if source is not None and split_entity_id(source)[0] in _SWITCHABLE_SOURCES:
            await self.hass.services.async_call(
                split_entity_id(source)[0],
                "turn_on",
                {ATTR_ENTITY_ID: source},
                blocking=True,
            )
            return
        # A sensor or a schedule says when it is night; nothing here can.
        await self.async_set_night(True)

    async def _async_adjust_bias(self, delta: float) -> None:
        """Shift the whole room up or down, without leaving the curve.

        A bias rather than an absolute brightness, so a room held down two
        steps keeps following the sun all evening -- two steps below where it
        would otherwise be -- instead of freezing at whatever value the hold
        happened to land on.
        """
        self.bias_pct = clamp(self.bias_pct + delta, -100.0, 100.0)
        _LOGGER.debug("%s: brightness bias now %+.0f%%", self.room.name, self.bias_pct)
        if self.mode is RoomMode.OFF:
            # Holding the dimmer in a dark room sets where it will come back
            # on, rather than lighting it.
            self.async_notify()
            return
        await self.async_render(Trigger.DIM, only_lit=True)
        self.async_notify()

    async def async_cycle(
        self, controller: ControllerConfig, *, direction: int = 1, steps: int = 1
    ) -> None:
        """Advance (or retreat) this room along ``controller``'s list.

        ``steps`` greater than one comes from a burst of quick taps. They are
        resolved entirely in the pure layer and rendered **once**, so tapping
        three times moves three places without strobing the room through the
        two in between.
        """
        zone = self._zone_for(controller)
        if zone is None and direction > 0 and self._armed:
            # A film has set this room and left it dark. Switching it on is
            # asking for the room as the film has it, not leaving the film.
            self._held_by_hand = True
            self._note("cycle", switch=controller.name, reason="armed_by_mode")
            await self.async_set_mode(self.mode, self.active_scene_id)
            return
        cycle = controller.cycle(frozenset(self.scenes))
        state = RoomCycleState(
            current=self._current_step(zone),
            is_off=not self._any_member_on(zone),
            last_index=self._last_index.get(controller.subentry_id),
            # Resuming last night's scene is a room-level memory. A zone's
            # switch starts from where the zone actually is.
            resume=None if zone else self._resume_step(),
        )
        # Only the first press of a burst can dismiss; the rest are ordinary
        # advances from wherever that landed. A zone's switch dismisses
        # nothing: night mode, an open window and a film are all the room's,
        # and one corner of it does not get to wave them away for everyone.
        dismissed = self._dismiss() if direction > 0 and not zone else False

        result = None
        for step_number in range(max(steps, 1)):
            if direction < 0:
                result = cycle_press_previous(cycle, state)
            else:
                result = cycle_press(
                    cycle, state, dismissed=dismissed and step_number == 0
                )
            state = RoomCycleState(
                current=result.step,
                is_off=result.step.kind is StepKind.OFF,
                last_index=result.index,
                resume=state.resume,
            )

        assert result is not None
        # Somebody asked for this. Landing anywhere but off holds the lights
        # against the automatic turn-off; landing on off hands them back.
        held = result.step.kind is not StepKind.OFF
        if zone is not None:
            self._zone_held = (
                (self._zone_held | {zone.zone_id})
                if held
                else (self._zone_held - {zone.zone_id})
            )
        else:
            self._held_by_hand = held
        self._last_index[controller.subentry_id] = result.index
        self._note(
            "cycle",
            switch=controller.name,
            zone=zone.name if zone else None,
            landed=self._step_label(result.step),
            reason=result.reason,
        )
        _LOGGER.debug(
            "%s: %s x%d -> %s (%s)",
            zone.name if zone else self.room.name,
            controller.name,
            steps,
            result.step,
            result.reason,
        )
        await self.async_apply_step(result.step, zone=zone)

    def _zone_for(self, controller: ControllerConfig) -> Zone | None:
        """The part of the room this switch drives, if it drives only one."""
        if not controller.zone_id:
            return None
        return next(
            (z for z in self.room.zones if z.zone_id == controller.zone_id), None
        )

    async def async_apply_step(
        self, step: CycleStep, *, zone: Zone | None = None
    ) -> None:
        """Put the room -- or one zone of it -- into what a step describes."""
        if zone is not None:
            await self._async_set_zone_step(zone, step)
            return
        match step.kind:
            case StepKind.OFF:
                await self.async_set_mode(RoomMode.OFF)
            case StepKind.SCENE if step.scene_id:
                await self.async_set_mode(RoomMode.SCENE, step.scene_id)
            case _:
                await self.async_set_mode(RoomMode.ADAPTIVE)

    async def _async_set_zone_step(self, zone: Zone, step: CycleStep) -> None:
        """What one zone's own switch just asked for.

        Stepping a zone back to adaptive puts it back in the room rather than
        leaving it adaptive on its own: if the room is adaptive too they were
        identical anyway, and if the room is in a scene then rejoining is what
        "back to normal" means to somebody standing at the desk. Every other
        position is the zone speaking for itself, so it stands apart until it
        is stepped back.
        """
        match step.kind:
            case StepKind.OFF:
                self._zone_intent[zone.zone_id] = (RoomMode.OFF, None)
            case StepKind.SCENE if step.scene_id:
                self._zone_intent[zone.zone_id] = (RoomMode.SCENE, step.scene_id)
            case _:
                self._zone_intent.pop(zone.zone_id, None)
        self.async_notify()
        await self.async_render(Trigger.ACTIVATE, entity_ids=list(zone.lights))

    # -- presence and windows ---------------------------------------------

    def rules_allow(self, rules: Sequence[Condition]) -> Verdict:
        """Whether every rule holds right now.

        ANDed: another rule can only ever make an automation fire less often.
        An empty list is a verdict of yes, which is what makes this safe to
        call unconditionally.
        """
        if not rules:
            return Verdict(True)
        states = {
            rule.entity_id: (
                state.state
                if (state := self.hass.states.get(rule.entity_id)) is not None
                else None
            )
            for rule in rules
            if rule.entity_id
        }
        return evaluate(rules, dt_util.now(), states)

    @property
    def _armed(self) -> bool:
        """A cross-room mode has set this room but left it dark."""
        return (
            self._set_by_mode
            and self.session_owner is not None
            and self.mode in (RoomMode.ADAPTIVE, RoomMode.SCENE)
            and not self._any_member_on()
        )

    def _presence_blocked(self) -> str | None:
        """Why presence has no say in this room right now, or None if it has.

        Separate ways to silence it, all meaning the same thing, so the check
        is an OR rather than a precedence chain: the room's own rules, a
        scene that says so, and a room a cross-room mode is driving. Night is
        each trigger's own business now, decided before it ever gets here.
        """
        if self.session_owner is not None:
            # A mode is driving this room; its own presence rules apply there.
            return "mode_driving"
        return self._presence_gate_closed()

    def _presence_gate_closed(self) -> str | None:
        """The room's rules, and the scene's say, without asking about modes."""
        if not (verdict := self.rules_allow(self.room.rules)):
            _LOGGER.debug(
                "%s: presence blocked by %s", self.room.name, verdict.blocked_by
            )
            return f"rule:{verdict.blocked_by}"
        scene = self.active_scene()
        if scene is not None and scene.ignore_presence:
            return "scene_ignores_presence"
        return None

    def _presence_target(self, trigger: SensorTrigger | None = None) -> CycleStep:
        """Where presence should put the room when somebody walks in."""
        if trigger is not None and trigger.scene_id in self.scenes:
            # The sensor names its own scene: the toilet light from the one
            # under the bed, whatever the room would otherwise do.
            return scene_step(trigger.scene_id)
        match self.room.presence_on_action:
            case PresenceOnAction.SCENE if self.room.presence_on_scene_id:
                return scene_step(self.room.presence_on_scene_id)
            case PresenceOnAction.RESTORE:
                # Honour the room's own power-cycle setting, so presence and
                # the light switch agree about what "on" means here.
                return self._resume_step() or ADAPTIVE
            case _:
                return ADAPTIVE

    async def async_presence_detected(
        self, trigger: SensorTrigger | None = None
    ) -> None:
        """Somebody has walked in, noticed by ``trigger`` if we know which."""
        with caused_by("presence"):
            outcome = await self._async_presence_detected(trigger)
            self._note(
                "presence_detected",
                trigger=trigger.entity_id if trigger else None,
                outcome=outcome,
            )

    async def _async_presence_detected(self, trigger: SensorTrigger | None) -> str:
        """Act on somebody walking in, and say what was decided."""
        own_scene = trigger is not None and trigger.scene_id in self.scenes
        if self.room.presence_on_action is PresenceOnAction.NONE and not own_scene:
            return "presence_does_nothing"
        if self._armed:
            # A film set this room and left it dark: light it as the film has
            # it, which is how the hallway comes on dimmed rather than bright.
            if reason := self._presence_gate_closed() or self._covers_blocked():
                return reason
            await self.async_set_mode(self.mode, self.active_scene_id)
            return f"lit:{self._scene_name(self.active_scene_id) or self.mode}"
        if reason := self._presence_blocked() or self._covers_blocked():
            return reason
        if self.room.presence_on_only_when_off and self._any_member_on():
            return "already_on"
        target = self._presence_target(trigger)
        await self.async_apply_step(target)
        return f"lit:{self._step_label(target)}"

    def _covers_blocked(self) -> str | None:
        """Requirement 3: only when the blinds are down."""
        if self.presence is not None and not self.presence.covers_ok:
            _LOGGER.debug("%s: presence blocked by the cover gate", self.room.name)
            return "covers_open"
        return None

    async def async_darken(self) -> None:
        """Lights out, with what the room is set to kept for when they return.

        For a room a film has set: somebody walked through and has gone, and
        the next one through should get the same dim light, not a dark room
        that has forgotten.
        """
        async with self._serialised():
            lit = [
                entity_id
                for entity_id in self.room.lights
                if (state := self.hass.states.get(entity_id)) is not None
                and state.state == STATE_ON
            ]
            if lit:
                self._note("darkened", kept=self._scene_name(self.active_scene_id))
                await self._async_call(
                    "turn_off", {ATTR_ENTITY_ID: lit}, Trigger.ACTIVATE
                )

    async def async_presence_cleared(self) -> None:
        """The room has emptied."""
        with caused_by("presence"):
            outcome = await self._async_presence_cleared()
            self._note("presence_cleared", outcome=outcome)

    async def _async_presence_cleared(self) -> str:
        """Act on the room emptying, and say what was decided."""
        if self._night_turn_off_pending:
            self._night_turn_off_pending = False
            if self.night_active and self._any_member_on():
                _LOGGER.debug("%s: night turn-off released", self.room.name)
                await self.async_set_mode(RoomMode.OFF)
                return "night_turn_off"
            return "night_turn_off_dropped"
        if self.room.presence_off_action is PresenceOffAction.NONE:
            return "presence_does_nothing"
        if reason := self._presence_blocked():
            return reason
        if self.room.presence_respects_manual and self.manual:
            # Somebody set this room by hand. Switching it off behind them
            # would be the rudest possible reading of an empty room.
            return "set_by_hand"
        if self.room.hold_when_set_by_hand and self._held_by_hand:
            # Somebody reached for the switch. The timer stands down until
            # they turn the lights off themselves, and then takes over again.
            _LOGGER.debug("%s: held on by hand; not switching off", self.room.name)
            return "held_by_hand"
        if self.room.presence_off_action is PresenceOffAction.ADAPTIVE:
            await self.async_set_adaptive()
            return "adaptive"
        await self.async_set_mode(RoomMode.OFF)
        return "turned_off"

    async def async_cover_gate_opened(self) -> None:
        """The blinds came down while somebody was already in the room."""
        await self.async_presence_detected()

    async def async_window_opened(self) -> None:
        """Requirement 4: a window is open, so switch to the insect scene."""
        with caused_by("window"):
            await self._async_window_opened()

    async def _async_window_opened(self) -> None:
        if self.room.insect_scene(self.scenes) is None:
            self._note("window_opened", outcome="no_insect_scene")
            return
        if self.room.insect_only_when_on and not self._any_member_on():
            # An open window is no reason to light a dark room.
            self._note("window_opened", outcome="room_dark")
            return
        self._note("window_opened", outcome="insect_mode")
        self.insect_active = True
        self.insect_dismissed = False
        self._pre_insect = self._current_step()
        self.async_notify()
        await self.async_render(Trigger.ACTIVATE, only_lit=True)

    async def async_window_closed(self) -> None:
        """Put the room back to whatever it was doing before."""
        with caused_by("window"):
            self._note("window_closed", restored=self.insect_showing)
            await self._async_window_closed()

    async def _async_window_closed(self) -> None:
        was_showing = self.insect_showing
        self.insect_active = False
        self.insect_dismissed = False
        previous, self._pre_insect = self._pre_insect, None
        self.async_notify()
        if not was_showing:
            # A press had already waved it away, so the user's choice stands.
            return
        if previous is not None:
            await self.async_apply_step(previous)
            return
        await self.async_render(Trigger.ACTIVATE)

    # -- manual override ---------------------------------------------------

    @callback
    def _handle_member_change(self, event: Event[EventStateChangedData]) -> None:
        """Notice a human moving one of our lights.

        Compared against what *we* last commanded rather than against the
        light's own previous state. Adaptive Lighting compares old to new,
        which misses three slow dimmer taps that never individually cross the
        threshold, and misfires on lights that report their own settling.
        """
        entity_id = event.data["entity_id"]
        new_state = event.data["new_state"]
        ours = self.contexts.is_ours(event.context)
        if new_state is None or new_state.state != STATE_ON:
            self._colour_before.pop(entity_id, None)
            if new_state is not None and new_state.state == "off":
                # Switching a light off is the universal reset.
                self.clear_manual(entity_id)
                if not ours:
                    self._reconcile_power(on=False)
            return
        if ours:
            return
        old_state = event.data.get("old_state")
        self._reconcile_power(on=True)
        if old_state is None or old_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            # Back from unavailable, already on: the power came back, a wall
            # switch was flipped, the radio reconnected. Whatever it shows is
            # its own power-on default, not a person's choice, so it is
            # brought back to the room now rather than read as taken over and
            # left until the manual reset (Adaptive Lighting #1585). A light
            # somebody had already taken over keeps what they took.
            self._note("light_recovered", light=entity_id)
            self.hass.async_create_task(
                self.async_render(Trigger.TURN_ON, entity_ids=[entity_id])
            )
            return
        if (
            self.mode is RoomMode.SCENE
            and old_state is not None
            and old_state.state == "off"
        ):
            # Lit by something other than us while the room is in a scene --
            # a lamp's own switch, during a film. It takes the scene.
            self._note(
                "light_joined_scene",
                light=entity_id,
                scene=self._scene_name(self.active_scene_id),
            )
            self.hass.async_create_task(
                self.async_render(Trigger.TURN_ON, entity_ids=[entity_id])
            )
            return
        if not self.hub.take_over_control:
            return

        commanded = self._last_commanded.get(entity_id)
        if not commanded:
            return
        # No separate echo window is needed here: every delta below is measured
        # against what we actually commanded, so a light merely reporting back
        # what we asked for scores zero and is not mistaken for a person. The
        # window still guards the paths that have no commanded value to
        # compare against.
        #
        # A light reporting its own way along one of our fades is the one
        # exception, and only for reports nobody asked for: a change made from
        # the dashboard or by an automation carries who made it, and is judged
        # at once.
        context = event.context
        deliberate = context.user_id is not None or context.parent_id is not None
        origin = None if deliberate else self._fade_origin(entity_id)
        axes = self._without_ignored_colour(
            entity_id, new_state, manual_axes(new_state.attributes, commanded, origin)
        )
        if axes is not Axis.NONE:
            self.note_manual(entity_id, axes)
        elif origin is not None and manual_axes(new_state.attributes, commanded):
            self._book_settle_check(entity_id)

    def _without_ignored_colour(self, entity_id: str, state: State, axes: Axis) -> Axis:
        """Drop the colour axis when the light is showing its colour from before.

        Some lights take a colour command without changing what they report
        -- an effect running, a colour temperature they round to the one they
        already had. Nobody changed anything: the next adaptation is welcome
        to try again (Adaptive Lighting #1672).
        """
        before = self._colour_before.get(entity_id)
        if before is None:
            return axes
        if _reported_colour(state) != before:
            # It has moved since; from here on it is judged as usual.
            del self._colour_before[entity_id]
            return axes
        return axes & ~Axis.COLOR

    def _fade_origin(self, entity_id: str) -> dict[str, Any] | None:
        """Where this light set out from, while it may still be fading there."""
        fading = self._fading.get(entity_id)
        if fading is None:
            return None
        until, origin = fading
        if time.monotonic() > until:
            del self._fading[entity_id]
            return None
        return origin

    @callback
    def _book_settle_check(self, entity_id: str) -> None:
        """Look again once the fade is over, at where the light stopped."""
        if entity_id in self._settle_checks or entity_id not in self._fading:
            return
        until, _origin = self._fading[entity_id]
        commanded = self._last_commanded.get(entity_id)

        @callback
        def _check(_now: datetime.datetime) -> None:
            self._settle_checks.pop(entity_id, None)
            if commanded is not self._last_commanded.get(entity_id):
                # Told something new since; that command has its own fade.
                return
            state = self.hass.states.get(entity_id)
            if state is None or state.state != STATE_ON:
                return
            axes = self._without_ignored_colour(
                entity_id, state, manual_axes(state.attributes, commanded)
            )
            if axes is not Axis.NONE and self.hub.take_over_control:
                self.note_manual(entity_id, axes)

        self._settle_checks[entity_id] = async_call_later(
            self.hass, max(until - time.monotonic(), 0) + 0.1, _check
        )

    @callback
    def _reconcile_power(self, *, on: bool) -> None:
        """Follow the room when somebody bypasses us.

        Switching every bulb off individually -- at the wall, from the bulb's
        own card, from another automation -- leaves the room dark while we
        still believe it is in adaptive mode. The next press then resumes the
        cycle instead of starting it, and the Scenes selector reads as though
        the room were lit. Watching the members keeps our idea of the room and
        the room itself in step.
        """
        if on:
            if self.mode is RoomMode.OFF:
                # Somebody lit one by hand. Recorded, but not re-rendered:
                # touching the room now would undo what they just set. The
                # next tick adapts it, as it would any light we own.
                self.mode = RoomMode.ADAPTIVE
                self.async_notify()
            return
        if self.mode is RoomMode.OFF or self._any_member_on():
            return
        if self._set_by_mode and self.mode is RoomMode.SCENE:
            # Dark, but still set for the film: whatever comes on next
            # should come on in its scene.
            self.async_notify()
            return
        self.hass.async_create_task(self.async_set_mode(RoomMode.OFF))

    @callback
    def note_manual(self, entity_id: str, axes: Axis) -> None:
        """Record that a human owns these axes of this light, for now."""
        current = self.manual.get(entity_id, Axis.NONE)
        if axes in current:
            return
        self.manual[entity_id] = current | axes
        _LOGGER.debug(
            "%s: %s taken over manually (%s)", self.room.name, entity_id, axes
        )
        self._note("manual", light=entity_id, axes=str(axes))
        self._arm_manual_reset(entity_id)
        self.async_notify()

    @callback
    def _arm_manual_reset(self, entity_id: str) -> None:
        if (cancel := self._manual_timers.pop(entity_id, None)) is not None:
            cancel()
        seconds = self.hub.autoreset_manual_seconds
        if not seconds:
            return

        @callback
        def _reset(_now: datetime.datetime) -> None:
            self._manual_timers.pop(entity_id, None)
            if self.manual.pop(entity_id, None) is not None:
                _LOGGER.debug(
                    "%s: %s handed back to the engine", self.room.name, entity_id
                )
                self._note("manual_released", light=entity_id)
                self.async_notify()
                self.hass.async_create_task(self.async_render(Trigger.ACTIVATE))

        self._manual_timers[entity_id] = async_call_later(self.hass, seconds, _reset)

    @callback
    def clear_manual(self, entity_id: str | None = None) -> None:
        """Hand control back to the engine."""
        targets = [entity_id] if entity_id else list(self.manual)
        for target in targets:
            self.manual.pop(target, None)
            if (cancel := self._manual_timers.pop(target, None)) is not None:
                cancel()
        if targets:
            self.async_notify()

    # -- state -------------------------------------------------------------

    @property
    def presence_clear_delay(self) -> int:
        """How long the room waits once nobody is sensed any more."""
        night_delay = self.room.night_presence_clear_delay
        if night_delay is not None and self.is_night:
            return night_delay
        return self.room.presence_clear_delay

    @property
    def is_night(self) -> bool:
        """Whether night settings apply, honouring the room's night behaviour."""
        if self.room.night_behavior is NightBehavior.OFF:
            return False
        return self.night_active

    @property
    def effective_mode(self) -> RoomMode:
        """The mode as rendered, with night folded in.

        Night is a modifier rather than a mode of its own: it either warms and
        dims the curve, or swaps in a designated scene. Either way the render
        pipeline sees one mode and one optional scene.
        """
        if self.mode is RoomMode.OFF:
            return RoomMode.OFF
        if self.insect_showing:
            # An open window is a physical fact about *this* room, while a
            # cross-room mode is a house-wide preference, so the window wins.
            return RoomMode.INSECT
        if self.is_night and self.mode is RoomMode.ADAPTIVE:
            return RoomMode.NIGHT
        return self.mode

    @property
    def insect_showing(self) -> bool:
        """Whether insect mode is currently what this room should look like."""
        return (
            self.insect_active
            and not self.insect_dismissed
            and self.room.insect_scene(self.scenes) is not None
        )

    def active_scene(self) -> Scene | None:
        """The scene the current mode resolves to, if any.

        Resolved through the room's light groups on the way out, so "the whole
        ceiling amber" has already become nine per-light entries by the time
        anything renders. One funnel, so night and insect scenes get it too.
        """
        scene = self._active_scene()
        if scene is None:
            return None
        return flatten_scene(scene, self.groups, self.room.lights)

    def _active_scene(self) -> Scene | None:
        mode = self.effective_mode
        if mode is RoomMode.INSECT:
            return self.room.insect_scene(self.scenes)
        if mode is RoomMode.SCENE:
            return self.scenes.get(self.active_scene_id or "")
        if mode is RoomMode.NIGHT:
            # Only a scene for a look resolves to one; the brightness and
            # colour looks are handled inside the curve.
            if self.room.night_look is NightLook.SCENE:
                return self.scenes.get(self.room.night_scene_id or "")
            return None
        return None

    def adaptive_config(self, zone: Zone | None = None) -> AdaptiveConfig:
        location: astral.Location = get_astral_location(self.hass)[0]
        timezone = zoneinfo.ZoneInfo(self.hass.config.time_zone)
        return self.room.adaptive_config(self.hub, location.observer, timezone, zone)

    def _transition_for(self, trigger: Trigger) -> float:
        if trigger is Trigger.TURN_ON:
            return self.hub.initial_transition
        if trigger is Trigger.ACTIVATE:
            return (
                self.room.night_transition
                if self.is_night
                else self.hub.scene_transition
            )
        return self.room.effective_transition(self.hub)

    def _snapshot(self, entity_id: str) -> LightSnapshot | None:
        state = self.hass.states.get(entity_id)
        if state is None:
            return None
        features = state.attributes.get(ATTR_SUPPORTED_FEATURES) or 0
        return LightSnapshot(
            entity_id=entity_id,
            is_on=state.state == STATE_ON,
            available=state.state in _VALID_MEMBER_STATES,
            caps=LightCapabilities.from_attributes(
                entity_id,
                state.attributes,
                supports_transition=bool(features & LightEntityFeature.TRANSITION),
            ),
            brightness=state.attributes.get("brightness"),
            attributes=state.attributes,
        )

    # -- rendering ---------------------------------------------------------

    def commands_for(
        self,
        trigger: Trigger,
        entity_ids: list[str] | None = None,
        *,
        only_lit: bool = False,
    ) -> list[LightCommand]:
        """Decide what this room's lights should do, without sending anything."""
        if not self.adaptive_enabled and self.effective_mode is not RoomMode.SCENE:
            # Adaptive is off and nothing else is driving: leave the lights be.
            return []
        if trigger is Trigger.TICK and self._effect_cancel is not None:
            # Something is playing on these lights. The interval would step on
            # it every ninety seconds, which looks like the effect stuttering.
            return []

        candidates = entity_ids if entity_ids is not None else list(self.room.lights)

        try:
            settings = compute_for_transition(
                self.adaptive_config(),
                self._transition_for(trigger),
                is_night=self.is_night,
            )
        except SunEventOrderError as err:
            # Once per configuration, not once per tick: Adaptive Lighting logs
            # this every interval when a user's offset is bad.
            if not self._sun_error_logged:
                _LOGGER.error("%s: %s", self.room.name, err)
                self._sun_error_logged = True
            return []
        self._sun_error_logged = False

        # One plan for the room, plus one for each zone that has stepped out
        # of it. A room with no zones -- and a room whose zones are all
        # behaving -- yields exactly one plan holding every light, which is
        # the shape this was before zones existed.
        commands: list[LightCommand] = []
        saturation: dict[str, Saturation] = {}
        stepped_out = self._detached | set(self._zone_intent)
        for plan in plan_units(candidates, self.room.zones, stepped_out):
            mode, scene = self._intent_for(plan)
            # Hub, then room, then the part of the room. A zone that has not
            # asked for its own curve is not a layer, so this is the room's.
            plan_settings = settings
            if plan.zone is not None and plan.zone.own_curve:
                plan_settings = compute_for_transition(
                    self.adaptive_config(plan.zone),
                    self._transition_for(trigger),
                    is_night=self.is_night,
                )
            lights = list(plan.lights)
            if mode is RoomMode.ADAPTIVE:
                # "The lights, adaptively" -- and which lights that means is
                # the room's to say. Everything else it holds is left for a
                # scene to ask for by name.
                lights = [
                    entity_id for entity_id in lights if self.room.adapts(entity_id)
                ]
            members = [
                snapshot
                for entity_id in lights
                if (snapshot := self._snapshot(entity_id)) is not None
            ]
            if not members:
                continue

            result = render_room(
                RenderRequest(
                    mode=mode,
                    trigger=trigger,
                    settings=plan_settings,
                    members=members,
                    scene=scene,
                    profiles=self.profiles,
                    manual=self.manual,
                    bias_pct=self.bias_pct,
                    adaptive_axes=self.adaptive_axes,
                    transition=self._transition_for(trigger),
                    only_lit=only_lit,
                )
            )
            commands += result.commands
            saturation |= result.saturation

        self._saturation = saturation
        return commands

    def _intent_for(self, plan: ZonePlan) -> tuple[RoomMode, Scene | None]:
        """What one plan should be doing: the room's intent, or its own.

        A zone that is following the room shares the room's answer, which is
        what being part of a room means. A detached one carries on being
        itself: its own scene if it names one, and otherwise simply the
        lights, adaptively -- which is what a desk being worked at wants while
        the rest of the room is dark for a film.
        """
        if plan.zone is not None and plan.zone.zone_id in self._zone_intent:
            # Somebody pressed this zone's own switch. That outranks both the
            # room and the occupancy rule: it is the most recent thing a
            # person actually asked for.
            mode, scene_id = self._zone_intent[plan.zone.zone_id]
            if mode is RoomMode.SCENE and scene_id:
                own = self.scenes.get(scene_id)
                if own is not None:
                    return mode, flatten_scene(own, self.groups, self.room.lights)
            return mode, None

        if not plan.detached or plan.zone is None:
            return self.effective_mode, self.active_scene()

        scene_id = plan.zone.detached_scene_id
        if scene_id and (own := self.scenes.get(scene_id)) is not None:
            return RoomMode.SCENE, flatten_scene(own, self.groups, self.room.lights)
        return RoomMode.ADAPTIVE, None

    async def async_render(
        self,
        trigger: Trigger = Trigger.TICK,
        *,
        entity_ids: list[str] | None = None,
        only_lit: bool = False,
    ) -> bool:
        """Decide and send. Returns whether anything was actually issued."""
        async with self._serialised():
            # Routed before the redundancy filter, not after: a group is worth
            # using precisely when its bulbs must move together, and dropping
            # the two that happen to be right already would break it up again.
            commands = [
                command
                for command in route(
                    self.commands_for(trigger, entity_ids, only_lit=only_lit),
                    self.groups,
                )
                if not self._is_redundant(command)
            ]
            if not commands:
                return False

            sent = batch(commands)
            self._note(
                "lights",
                trigger=str(trigger),
                mode=str(self.effective_mode),
                scene=self._scene_name(self.active_scene_id),
                commands=[_summary(action, data) for action, data in sent],
            )
            for action, data in sent:
                await self._async_call(action, data, trigger)
            return True

    def _is_redundant(self, command: LightCommand) -> bool:
        """True when the light is already doing this, within tolerance.

        Without this the interval republishes every light every time, which is
        recorder churn and can visibly restart a transition.

        A group command is judged on its members rather than on the group
        entity: the group is how the command travels, the bulbs are what the
        question is about, and a group entity's own attributes are whatever
        the last thing to touch it left behind.
        """
        if command.members:
            return all(
                self._is_redundant(replace(command, entity_id=member, members=()))
                for member in command.members
            )
        state = self.hass.states.get(command.entity_id)
        if state is None:
            return False
        if command.action == "turn_off":
            return state.state != STATE_ON
        if state.state != STATE_ON:
            return False

        for key, value in command.data.items():
            if key == ATTR_TRANSITION:
                continue
            current = state.attributes.get(key)
            if current is None:
                return False
            if key == "brightness":
                if abs(int(current) - int(value)) > BRIGHTNESS_TOLERANCE:
                    return False
            elif key == "color_temp_kelvin":
                # Compare in mired: a fixed Kelvin tolerance is far too tight
                # at the warm end and far too loose at the cold end.
                if abs(1e6 / float(current) - 1e6 / float(value)) > MIRED_TOLERANCE:
                    return False
            elif tuple(current) != tuple(value):
                return False
        return True

    async def _async_call(
        self, action: str, data: dict[str, Any], trigger: Trigger
    ) -> None:
        entity_ids = data[ATTR_ENTITY_ID]
        context = self.contexts.new_context(self.room.subentry_id, str(trigger))
        for entity_id in entity_ids:
            self.contexts.note_command(entity_id)
        if action == "turn_on":
            payload = {
                key: value for key, value in data.items() if key != ATTR_ENTITY_ID
            }
            transition = float(payload.get(ATTR_TRANSITION) or 0)
            until = time.monotonic() + transition + MANUAL_SETTLE_GRACE
            for entity_id in entity_ids:
                self._last_commanded[entity_id] = payload
                if (cancel := self._settle_checks.pop(entity_id, None)) is not None:
                    cancel()
                state = self.hass.states.get(entity_id)
                lit = state is not None and state.state == STATE_ON
                if lit and any(key in payload for key in _COLOUR_KEYS):
                    self._colour_before[entity_id] = _reported_colour(state)
                elif not lit:
                    self._colour_before.pop(entity_id, None)
                self._fading[entity_id] = (
                    until,
                    {
                        # A dark light fades up from nothing, whatever it
                        # still remembers of the last time it was on.
                        "brightness": (
                            state.attributes.get("brightness") if lit else 0
                        ),
                        "color_temp_kelvin": (
                            state.attributes.get("color_temp_kelvin") if lit else None
                        ),
                    },
                )
        _LOGGER.debug("%s %s %s -> %s", self.room.name, trigger, action, data)
        await self.hass.services.async_call(
            LIGHT_DOMAIN,
            SERVICE_TURN_ON if action == "turn_on" else SERVICE_TURN_OFF,
            data,
            blocking=True,
            context=context,
        )

    # -- diagnostics -------------------------------------------------------

    @property
    def saturated_lights(self) -> dict[str, Saturation]:
        """Lights whose calibration is being clipped, for entity attributes."""
        return dict(self._saturation)


_COLOUR_KEYS = (
    "color_temp_kelvin",
    "hs_color",
    "xy_color",
    "rgb_color",
    "rgbw_color",
    "rgbww_color",
)


def _reported_colour(state: State) -> tuple[Any, ...]:
    """The colour a light says it is showing, brightness aside."""
    attributes = state.attributes
    return tuple(
        attributes.get(key)
        for key in ("color_mode", "color_temp_kelvin", "xy_color", "hs_color")
    )


def manual_axes(
    attributes: Mapping[str, Any],
    commanded: Mapping[str, Any],
    origin: Mapping[str, Any] | None = None,
) -> Axis:
    """Which axes of a light somebody else has moved, judged against our intent.

    ``origin`` is where the light was when we told it, while it may still be
    fading from there: anything between the two is the light on its way, not
    a hand on the dimmer. A colour temperature the light cannot reach is
    compared with the nearest one it can, so a bulb that stops at 2700 K is
    not taken over every time the evening asks for 2200.
    """
    axes = Axis.NONE

    brightness = attributes.get("brightness")
    wanted_brightness = commanded.get("brightness")
    if brightness is not None and wanted_brightness is not None:
        low = high = int(wanted_brightness)
        if origin is not None and origin.get("brightness") is not None:
            low = min(low, int(origin["brightness"]))
            high = max(high, int(origin["brightness"]))
        if (
            not low - MANUAL_BRIGHTNESS_DELTA
            <= int(brightness)
            <= (high + MANUAL_BRIGHTNESS_DELTA)
        ):
            axes |= Axis.BRIGHTNESS

    kelvin = attributes.get("color_temp_kelvin")
    wanted_kelvin = commanded.get("color_temp_kelvin")
    if wanted_kelvin:
        wanted_kelvin = float(wanted_kelvin)
        if (floor := attributes.get("min_color_temp_kelvin")) and wanted_kelvin < floor:
            wanted_kelvin = float(floor)
        if (ceiling := attributes.get("max_color_temp_kelvin")) and (
            wanted_kelvin > ceiling
        ):
            wanted_kelvin = float(ceiling)
    if kelvin and wanted_kelvin:
        mired = 1e6 / float(kelvin)
        low = high = 1e6 / wanted_kelvin
        if origin is not None and origin.get("color_temp_kelvin"):
            start = 1e6 / float(origin["color_temp_kelvin"])
            low, high = min(low, start), max(high, start)
        if not low - MANUAL_MIRED_DELTA <= mired <= high + MANUAL_MIRED_DELTA:
            axes |= Axis.COLOR
    elif (
        wanted_kelvin
        and origin is None
        and "color_temp" in (attributes.get("supported_color_modes") or ("color_temp",))
        and attributes.get("color_mode") not in (None, "color_temp")
    ):
        # A scene on the bridge flipped it from white to colour. No numeric
        # threshold sees that, but the mode change itself is conclusive --
        # once the light has had time to get there, and only for a light that
        # can show a white at all: one that cannot is always in a colour mode.
        axes |= Axis.COLOR

    return axes


def _summary(action: str, data: dict[str, Any]) -> dict[str, Any]:
    """One service call, small enough to keep: who, and to what."""
    summary: dict[str, Any] = {"action": action, "lights": list(data[ATTR_ENTITY_ID])}
    if (brightness := data.get("brightness")) is not None:
        summary["brightness_pct"] = round(int(brightness) / 2.55)
    if (kelvin := data.get("color_temp_kelvin")) is not None:
        summary["kelvin"] = int(kelvin)
    for key in ("rgb_color", "hs_color", "xy_color", "rgbw_color", "rgbww_color"):
        if (value := data.get(key)) is not None:
            summary["color"] = list(value)
    return summary
