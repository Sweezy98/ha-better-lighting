"""A light on its way is not a person at the dimmer.

Zigbee lights report as they fade: brightness and colour part of the way from
where they were to where we sent them, each report a fresh state with no link
back to our command. Judged against the target alone, every one of those is a
long way off -- and the room would be marked as set by hand with nobody
anywhere near it.
"""

from __future__ import annotations

import datetime

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.better_lighting.profiles import Axis
from custom_components.better_lighting.room import manual_axes
from tests.conftest import (
    MemberLight,
    hub_entry,
    room_subentry,
    setup_hub,
    setup_members,
)

ROOM = "light.kitchen"


async def lit_room(hass: HomeAssistant):
    await setup_members(hass, [MemberLight("One"), MemberLight("Two")])
    entry = await setup_hub(hass, hub_entry(subentries_data=[room_subentry()]))
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": ROOM}, blocking=True
    )
    await hass.async_block_till_done()
    return entry.runtime_data.controllers[next(iter(entry.runtime_data.rooms))]


async def report(hass: HomeAssistant, brightness: int) -> None:
    """The bulb says where it is, as a Zigbee bulb does: nobody's context."""
    state = hass.states.get("light.one")
    hass.states.async_set(
        "light.one", "on", {**state.attributes, "brightness": brightness}
    )
    await hass.async_block_till_done()


async def wait(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float):
    freezer.tick(datetime.timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


class TestAFadeInProgress:
    async def test_a_report_part_of_the_way_up_is_not_manual(
        self, hass: HomeAssistant
    ) -> None:
        controller = await lit_room(hass)
        target = hass.states.get("light.one").attributes["brightness"]

        await report(hass, target // 3)

        assert "light.one" not in controller.manual

    async def test_a_light_that_gets_there_is_never_manual(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        controller = await lit_room(hass)
        target = hass.states.get("light.one").attributes["brightness"]
        await report(hass, target // 3)
        await report(hass, target)

        await wait(hass, freezer, 30)

        assert "light.one" not in controller.manual

    async def test_a_light_stopped_part_of_the_way_is_manual_once_it_is_over(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        """A dimmer bound straight to the bulb, turned during our fade: it
        looks like the fade until the fade is over, and then it does not."""
        controller = await lit_room(hass)
        target = hass.states.get("light.one").attributes["brightness"]
        await report(hass, target // 3)
        assert "light.one" not in controller.manual

        await wait(hass, freezer, 30)

        assert controller.manual.get("light.one") == Axis.BRIGHTNESS

    async def test_after_the_fade_a_report_is_judged_as_before(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        controller = await lit_room(hass)
        target = hass.states.get("light.one").attributes["brightness"]
        await wait(hass, freezer, 30)

        await report(hass, target // 3)

        assert "light.one" in controller.manual


class TestWhatALightCanDo:
    def test_a_white_it_cannot_reach_is_compared_with_the_nearest_it_can(
        self,
    ) -> None:
        """Asked for 2200 K, a bulb that stops at 2700 K is doing its best."""
        attributes = {
            "color_mode": "color_temp",
            "color_temp_kelvin": 2702,
            "min_color_temp_kelvin": 2702,
            "max_color_temp_kelvin": 6535,
        }

        assert manual_axes(attributes, {"color_temp_kelvin": 2200}) is Axis.NONE

    def test_a_light_with_no_white_of_its_own_is_always_in_colour(self) -> None:
        attributes = {"color_mode": "xy", "supported_color_modes": ["xy"]}

        assert manual_axes(attributes, {"color_temp_kelvin": 3200}) is Axis.NONE

    def test_a_white_light_switched_to_colour_is_still_noticed(self) -> None:
        attributes = {"color_mode": "xy", "supported_color_modes": ["color_temp", "xy"]}

        assert manual_axes(attributes, {"color_temp_kelvin": 3200}) is Axis.COLOR

    def test_a_colour_temperature_on_its_way_is_not_manual(self) -> None:
        attributes = {"color_mode": "color_temp", "color_temp_kelvin": 3500}
        origin = {"color_temp_kelvin": 4500}

        assert manual_axes(attributes, {"color_temp_kelvin": 2700}, origin) is (
            Axis.NONE
        )
        assert manual_axes(attributes, {"color_temp_kelvin": 2700}) is Axis.COLOR


class TestALightBackFromUnavailable:
    """Ported from Adaptive Lighting #1585: power back, the bulb is on at its
    own default -- that is not somebody at the dimmer."""

    async def test_it_is_adapted_not_taken_over(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        controller = await lit_room(hass)
        await wait(hass, freezer, 30)
        before = dict(hass.states.get("light.one").attributes)
        hass.states.async_set("light.one", "unavailable", {})
        await hass.async_block_till_done()

        # Back at full brightness and its own white, as bulbs come back.
        hass.states.async_set(
            "light.one",
            "on",
            {**before, "brightness": 255, "color_temp_kelvin": 2700},
        )
        await hass.async_block_till_done()

        assert "light.one" not in controller.manual

    async def test_a_light_somebody_took_over_keeps_it(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        controller = await lit_room(hass)
        await wait(hass, freezer, 30)
        target = hass.states.get("light.one").attributes["brightness"]
        await report(hass, target // 3)
        assert "light.one" in controller.manual
        state = dict(hass.states.get("light.one").attributes)

        hass.states.async_set("light.one", "unavailable", {})
        await hass.async_block_till_done()
        hass.states.async_set("light.one", "on", state)
        await hass.async_block_till_done()

        assert "light.one" in controller.manual


class TestAColourCommandWithNoEffect:
    """Ported from Adaptive Lighting #1672: a light still showing the colour it
    had before our command ignored it; nobody changed anything."""

    async def test_it_is_not_taken_over(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        controller = await lit_room(hass)
        await wait(hass, freezer, 30)
        before = dict(hass.states.get("light.one").attributes)
        controller._last_commanded["light.one"] = {
            "brightness": before["brightness"],
            "color_temp_kelvin": 6000,
        }
        controller._colour_before["light.one"] = (
            before.get("color_mode"),
            before.get("color_temp_kelvin"),
            before.get("xy_color"),
            before.get("hs_color"),
        )

        # It reports again, colour untouched.
        hass.states.async_set("light.one", "on", {**before, "brightness": 200})
        await hass.async_block_till_done()

        assert controller.manual.get("light.one", Axis.NONE) & Axis.COLOR == 0

    async def test_a_colour_that_did_move_is_still_noticed(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        controller = await lit_room(hass)
        await wait(hass, freezer, 30)
        before = dict(hass.states.get("light.one").attributes)
        controller._last_commanded["light.one"] = {
            "brightness": before["brightness"],
            "color_temp_kelvin": 6000,
        }
        controller._colour_before["light.one"] = (
            before.get("color_mode"),
            before.get("color_temp_kelvin"),
            before.get("xy_color"),
            before.get("hs_color"),
        )

        hass.states.async_set("light.one", "on", {**before, "color_temp_kelvin": 2200})
        await hass.async_block_till_done()

        assert controller.manual.get("light.one") == Axis.COLOR
