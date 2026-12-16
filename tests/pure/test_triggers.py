"""Triggers: which sensors are asking for the lights."""

from __future__ import annotations

from custom_components.better_lighting.triggers import (
    SensorTrigger,
    active_entities,
    any_active,
    counted,
    is_active,
    pulsed,
)

MOTION = SensorTrigger("binary_sensor.motion")
DOOR = SensorTrigger("cover.garage")
TRACKER = SensorTrigger("device_tracker.phone")


class TestWhatCountsAsActive:
    def test_a_binary_sensor_that_is_on(self) -> None:
        assert is_active(MOTION, {"binary_sensor.motion": "on"})
        assert not is_active(MOTION, {"binary_sensor.motion": "off"})

    def test_a_cover_that_is_open(self) -> None:
        """A garage door is a trigger without anybody configuring what open means."""
        assert is_active(DOOR, {"cover.garage": "open"})
        assert not is_active(DOOR, {"cover.garage": "closed"})

    def test_somebody_who_is_home(self) -> None:
        assert is_active(TRACKER, {"device_tracker.phone": "home"})
        assert not is_active(TRACKER, {"device_tracker.phone": "not_home"})

    def test_case_does_not_matter(self) -> None:
        assert is_active(DOOR, {"cover.garage": "Open"})

    def test_a_state_named_outright(self) -> None:
        odd = SensorTrigger("sensor.radar", active_state="detected")

        assert is_active(odd, {"sensor.radar": "detected"})
        assert not is_active(odd, {"sensor.radar": "on"})

    def test_a_named_state_is_exact(self) -> None:
        """Naming one narrows it; the usual four no longer apply."""
        odd = SensorTrigger("binary_sensor.thing", active_state="off")

        assert is_active(odd, {"binary_sensor.thing": "off"})
        assert not is_active(odd, {"binary_sensor.thing": "on"})


class TestWhatCannotBeRead:
    def test_an_unavailable_sensor_is_not_asking(self) -> None:
        assert not is_active(MOTION, {"binary_sensor.motion": "unavailable"})

    def test_an_unknown_sensor_is_not_asking(self) -> None:
        assert not is_active(MOTION, {"binary_sensor.motion": "unknown"})

    def test_a_missing_entity_is_not_asking(self) -> None:
        assert not is_active(MOTION, {})


class TestCombining:
    def test_any_one_is_enough(self) -> None:
        """A porch with a motion sensor and a door: either is reason to light it."""
        states = {"binary_sensor.motion": "off", "cover.garage": "open"}

        assert any_active([MOTION, DOOR], states)

    def test_all_clear_is_not_asking(self) -> None:
        states = {"binary_sensor.motion": "off", "cover.garage": "closed"}

        assert not any_active([MOTION, DOOR], states)

    def test_no_triggers_is_not_asking(self) -> None:
        assert not any_active([], {"binary_sensor.motion": "on"})

    def test_one_sensor_down_does_not_silence_the_other(self) -> None:
        states = {"binary_sensor.motion": "unavailable", "cover.garage": "open"}

        assert any_active([MOTION, DOOR], states)


class TestWhatToSubscribeTo:
    def test_the_entities_in_order(self) -> None:
        assert active_entities([MOTION, DOOR]) == [
            "binary_sensor.motion",
            "cover.garage",
        ]

    def test_the_same_sensor_twice_is_watched_once(self) -> None:
        both = [MOTION, SensorTrigger("binary_sensor.motion", active_state="off")]

        assert active_entities(both) == ["binary_sensor.motion"]

    def test_a_trigger_with_no_entity_is_dropped(self) -> None:
        """A half-filled row in the editor should not subscribe to nothing."""
        assert active_entities([SensorTrigger(""), MOTION]) == ["binary_sensor.motion"]


class TestMediaPlayers:
    def test_a_player_that_is_playing_or_paused(self) -> None:
        tv = SensorTrigger("media_player.tv")
        assert is_active(tv, {"media_player.tv": "playing"})
        assert is_active(tv, {"media_player.tv": "paused"})
        assert not is_active(tv, {"media_player.tv": "idle"})


class TestWhichTriggersCount:
    """Asked once, as a sensor goes active, and then held."""

    def test_a_trigger_that_may_not_count_does_not(self) -> None:
        states = {"binary_sensor.motion": "on", "cover.garage": "open"}
        held = counted([MOTION, DOOR], states, (), lambda t: t is DOOR)
        assert held == (DOOR,)

    def test_once_counting_it_is_not_asked_again(self) -> None:
        """A lux rule re-read under the light it switched on would put it out."""
        states = {"binary_sensor.motion": "on"}
        held = counted([MOTION], states, (MOTION,), lambda _t: False)
        assert held == (MOTION,)

    def test_going_quiet_lets_go(self) -> None:
        states = {"binary_sensor.motion": "off"}
        assert counted([MOTION], states, (MOTION,), lambda _t: True) == ()


class TestAMomentaryTrigger:
    """A door that may be left open: only its opening means anything."""

    BEDROOM_DOOR = SensorTrigger("binary_sensor.bedroom_door", momentary=True)
    BED = SensorTrigger("binary_sensor.bed_presence")

    def _pulsed(self, before, now, may_count=lambda _t: True):
        return pulsed((self.BEDROOM_DOOR, self.BED), before, now, may_count)

    def test_opening_it_is_a_pulse(self) -> None:
        door = self.BEDROOM_DOOR.entity_id
        assert self._pulsed({door: "off"}, {door: "on"}) == (self.BEDROOM_DOOR,)

    def test_standing_open_is_not(self) -> None:
        door = self.BEDROOM_DOOR.entity_id
        assert self._pulsed({door: "on"}, {door: "on"}) == ()

    def test_closing_it_is_not(self) -> None:
        door = self.BEDROOM_DOOR.entity_id
        assert self._pulsed({door: "on"}, {door: "off"}) == ()

    def test_a_door_seen_for_the_first_time_open_is_not(self) -> None:
        """Open at start-up: that is history, not somebody walking through."""
        door = self.BEDROOM_DOOR.entity_id
        assert self._pulsed({}, {door: "on"}) == ()

    def test_a_door_coming_back_from_unavailable_is_not(self) -> None:
        door = self.BEDROOM_DOOR.entity_id
        assert self._pulsed({door: "unavailable"}, {door: "on"}) == ()

    def test_its_rules_still_have_their_say(self) -> None:
        door = self.BEDROOM_DOOR.entity_id
        assert self._pulsed({door: "off"}, {door: "on"}, lambda _t: False) == ()

    def test_it_never_holds_the_room(self) -> None:
        door = self.BEDROOM_DOOR.entity_id
        now = {door: "on", self.BED.entity_id: "off"}
        assert counted((self.BEDROOM_DOOR, self.BED), now, (), lambda _t: True) == ()

    def test_a_held_trigger_is_never_a_pulse(self) -> None:
        bed = self.BED.entity_id
        assert self._pulsed({bed: "off"}, {bed: "on"}) == ()
