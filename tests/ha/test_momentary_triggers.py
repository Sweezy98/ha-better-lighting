"""A door that may stand open: its opening is somebody arriving, nothing more.

The bedroom door is the case. Open, it says nothing about whether anybody is in
there; opening it does. So it lights the room and starts the wait at once, and
the presence sensor in the room either takes over before the wait runs out or
the room goes dark again with the door still open.
"""

from __future__ import annotations

import datetime

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.better_lighting.models import _triggers
from tests.conftest import (
    MemberLight,
    hub_entry,
    room_subentry,
    setup_hub,
    setup_members,
)

DOOR = "binary_sensor.bedroom_door"
FRONT_DOOR = "binary_sensor.front_door"
RADAR = "binary_sensor.bedroom_presence"
WAIT = 60


async def build(
    hass: HomeAssistant, *, door: str = "off", front_door: bool = False
) -> None:
    hass.states.async_set(DOOR, door)
    hass.states.async_set(RADAR, "off")
    triggers = [
        {"trigger_entity": DOOR, "momentary": True},
        {"trigger_entity": RADAR},
    ]
    if front_door:
        hass.states.async_set(FRONT_DOOR, "off")
        triggers.append({"trigger_entity": FRONT_DOOR})
    await setup_members(hass, [MemberLight("One"), MemberLight("Two")])
    await setup_hub(
        hass,
        hub_entry(
            subentries_data=[
                room_subentry(triggers=triggers, presence_clear_delay=WAIT),
            ]
        ),
    )


async def set_state(hass: HomeAssistant, entity_id: str, state: str) -> None:
    hass.states.async_set(entity_id, state)
    await hass.async_block_till_done()


async def wait(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: int):
    freezer.tick(datetime.timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


def lit(hass: HomeAssistant) -> bool:
    return hass.states.get("light.one").state == "on"


class TestOpeningTheDoor:
    async def test_it_lights_the_room(self, hass: HomeAssistant) -> None:
        await build(hass)

        await set_state(hass, DOOR, "on")

        assert lit(hass)

    async def test_the_wait_starts_at_once(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        """Nobody stayed: the room goes dark with the door still open."""
        await build(hass)
        await set_state(hass, DOOR, "on")
        assert hass.states.get("light.kitchen").attributes["bl_off_at"] is not None

        await wait(hass, freezer, WAIT + 5)

        assert not lit(hass)
        assert hass.states.get(DOOR).state == "on"

    async def test_an_open_door_does_not_light_it_again(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        await build(hass)
        await set_state(hass, DOOR, "on")
        await wait(hass, freezer, WAIT + 5)

        await wait(hass, freezer, 3600)

        assert not lit(hass)

    async def test_the_presence_sensor_takes_over(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        await build(hass)
        await set_state(hass, DOOR, "on")
        await wait(hass, freezer, 10)

        await set_state(hass, RADAR, "on")
        await wait(hass, freezer, 3600)
        assert lit(hass)

        await set_state(hass, RADAR, "off")
        await wait(hass, freezer, WAIT + 5)
        assert not lit(hass)

    async def test_opening_it_again_starts_the_wait_again(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        await build(hass)
        await set_state(hass, DOOR, "on")
        await wait(hass, freezer, WAIT - 10)
        await set_state(hass, DOOR, "off")
        await set_state(hass, DOOR, "on")

        await wait(hass, freezer, WAIT - 10)

        assert lit(hass)

    async def test_closing_it_does_nothing(self, hass: HomeAssistant) -> None:
        await build(hass, door="on")

        await set_state(hass, DOOR, "off")

        assert not lit(hass)

    async def test_a_door_open_at_start_up_lights_nothing(
        self, hass: HomeAssistant
    ) -> None:
        await build(hass, door="on")

        assert not lit(hass)

    async def test_a_door_back_from_unavailable_lights_nothing(
        self, hass: HomeAssistant
    ) -> None:
        await build(hass)
        await set_state(hass, DOOR, "unavailable")

        await set_state(hass, DOOR, "on")

        assert not lit(hass)

    async def test_the_front_door_still_holds(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        """Left as it was, a door holds the room for as long as it is open."""
        await build(hass, front_door=True)

        await set_state(hass, FRONT_DOOR, "on")
        await wait(hass, freezer, 3600)

        assert lit(hass)


def test_the_setting_is_read_from_the_trigger() -> None:
    triggers = _triggers(
        {
            "triggers": [
                {"trigger_entity": DOOR, "momentary": True},
                {"trigger_entity": RADAR},
            ]
        }
    )

    assert [trigger.momentary for trigger in triggers] == [True, False]
