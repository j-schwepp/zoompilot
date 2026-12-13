"""
Copyright (c) 2026-, Zeph Leggett.

This file is part of zoompilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import pytest

from openpilot.cereal import log
from opendbc.car import structs
from openpilot.selfdrive.selfdrived.events import EVENTS
from openpilot.sunnypilot.selfdrive.car.tests.test_mazda_cruise_drop_event import _car_events, _cs, _run
from openpilot.sunnypilot.selfdrive.selfdrived.events_base import ET

EventName = log.OnroadEvent.EventName


def _fcw_cs(stock_fcw=True, v_ego=5.0, brake_pressed=False, **kwargs) -> structs.CarState:
  cs = _cs(brake=brake_pressed, **kwargs)
  cs.vEgo = v_ego
  cs.stockFcw = stock_fcw
  return cs


class TestMazdaStockFcw:
  """The car's collision warning (the radar's or the camera's, carState.stockFcw) shows openpilot's own
  FCW alert on a Mazda, engaged or not, and never takes control away."""

  @pytest.mark.parametrize("op_long, teardown, enabled", [(True, False, True), (True, True, True), (False, False, True),
                                                           (True, False, False)])
  def test_stock_fcw_is_openpilots_alert(self, op_long, teardown, enabled):
    events = _run(_car_events(op_long, teardown), [_fcw_cs(enabled=enabled)])[-1]
    assert events.has(EventName.fcw)
    assert not _run(_car_events(op_long, teardown), [_fcw_cs(stock_fcw=False, enabled=enabled)])[-1].has(EventName.fcw)

  @pytest.mark.parametrize("v_ego", [0.0, 1.04, 2.5])
  def test_stock_fcw_suppressed_at_or_below_parking_creep_speed(self, v_ego):
    events = _run(_car_events(True, False), [_fcw_cs(v_ego=v_ego)])[-1]
    assert not events.has(EventName.fcw)

  def test_stock_fcw_suppressed_while_braking(self):
    events = _run(_car_events(True, False), [_fcw_cs(v_ego=5.0, brake_pressed=True)])[-1]
    assert not events.has(EventName.fcw)

  def test_the_alert_never_disengages(self):
    assert set(EVENTS[EventName.fcw]) == {ET.PERMANENT}
