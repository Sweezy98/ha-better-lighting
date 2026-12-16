"""A room switched off while it waits to empty: the wait is over.

Somebody leaves, the sensor goes quiet, the countdown starts -- and on the way
out they switch the room off themselves. There is nothing left for the
countdown to do, so it stops there and then, and the room forgets that it was
ever on by hand.
"""

from __future__ import annotations

import datetime

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from tests.conftest import (
    MemberLight,
    hub_entry,
    room_subentry,
    setup_hub,
    setup_members,
)

ROOM = "light.kitchen"
SENSOR = "binary_sensor.kitchen_radar"
WAIT = 300


async def build(hass: HomeAssistant, **room):
    hass.states.async_set(SENSOR, "off")
    await setup_members(hass, [MemberLight("One"), MemberLight("Two")])
    entry = await setup_hub(
        hass,
        hub_entry(
            subentries_data=[
                room_subentry(
                    triggers=[{"trigger_entity": SENSOR}],
                    presence_clear_delay=WAIT,
                    **room,
                )
            ]
        ),
    )
    return entry.runtime_data.controllers[next(iter(entry.runtime_data.rooms))]


async def set_state(hass: HomeAssistant, entity_id: str, state: str) -> None:
    hass.states.async_set(entity_id, state)
    await hass.async_block_till_done()


async def light(hass: HomeAssistant, service: str, entity_id: str = ROOM) -> None:
    await hass.services.async_call(
        "light", service, {"entity_id": entity_id}, blocking=True
    )
    await hass.async_block_till_done()


async def wait(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: int):
    freezer.tick(datetime.timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


async def left_the_room(hass: HomeAssistant) -> None:
    await set_state(hass, SENSOR, "on")
    await set_state(hass, SENSOR, "off")
    assert hass.states.get(ROOM).attributes["bl_off_at"] is not None


def off_at(hass: HomeAssistant):
    return hass.states.get(ROOM).attributes["bl_off_at"]


class TestSwitchedOffWhileWaiting:
    async def test_from_the_dashboard_the_countdown_stops(
        self, hass: HomeAssistant
    ) -> None:
        controller = await build(hass)
        await left_the_room(hass)

        await light(hass, "turn_off")

        assert off_at(hass) is None
        assert controller.presence.clear_at is None

    async def test_from_the_dashboard_the_room_is_off_and_not_held(
        self, hass: HomeAssistant
    ) -> None:
        """It used to stay adaptive and held by hand, so the next time presence
        lit it, the card said it was on by hand."""
        controller = await build(hass)
        await set_state(hass, SENSOR, "on")
        await light(hass, "turn_on")
        assert controller.held_by_hand
        await set_state(hass, SENSOR, "off")

        await light(hass, "turn_off")

        assert controller.mode.value == "off"
        assert not controller.held_by_hand

        await set_state(hass, SENSOR, "on")
        assert hass.states.get("light.one").state == "on"
        assert hass.states.get(ROOM).attributes["bl_held_by_hand"] is False

    async def test_every_bulb_off_by_hand_stops_it_too(
        self, hass: HomeAssistant
    ) -> None:
        await build(hass)
        await left_the_room(hass)

        await light(hass, "turn_off", "light.one")
        assert off_at(hass) is not None
        await light(hass, "turn_off", "light.two")

        assert off_at(hass) is None

    async def test_a_lamp_lit_again_by_hand_is_not_switched_off_by_the_old_wait(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        await build(hass)
        await left_the_room(hass)
        await light(hass, "turn_off")
        await wait(hass, freezer, 60)

        await light(hass, "turn_on", "light.one")
        await wait(hass, freezer, WAIT)

        assert hass.states.get("light.one").state == "on"

    async def test_somebody_coming_back_lights_it_as_before(
        self, hass: HomeAssistant
    ) -> None:
        await build(hass)
        await left_the_room(hass)
        await light(hass, "turn_off")

        await set_state(hass, SENSOR, "on")

        assert hass.states.get("light.one").state == "on"

    async def test_the_activity_log_says_so(self, hass: HomeAssistant) -> None:
        await build(hass)
        notes = []
        hass.bus.async_listen(
            "better_lighting_activity", lambda event: notes.append(event.data)
        )
        await left_the_room(hass)

        await light(hass, "turn_off")

        assert any(note.get("what") == "wait_cancelled" for note in notes)
