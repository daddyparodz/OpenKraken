from unittest.mock import Mock

import pytest

from openkraken.backend.device import KRAKEN_Z3_PRODUCT_ID, KrakenDevice, _parse_lighting_info
from openkraken.backend.engine import ControlEngine
from openkraken.config import AppConfig, LightingChannelConfig, LightingConfig


@pytest.mark.parametrize(
    ("accessories", "count"),
    [([], 0), ([1, 1, 1], 30), ([1, 1, 1, 1, 1], 40)],
)
def test_z3_discovers_one_external_channel(accessories, count):
    reply = [0x21, 0x03] + [0] * 62
    reply[14] = 1
    reply[15 : 15 + len(accessories)] = accessories

    info = _parse_lighting_info(reply, external_only=True)

    assert info is not None
    assert info.accessories == {"fans": accessories}
    assert info.led_counts == {"fans": count}


def test_z3_lighting_goes_through_liquidctl_external_channel():
    device = KrakenDevice()
    driver = Mock()
    device._dev = driver
    device._connected = True
    device.product_id = KRAKEN_Z3_PRODUCT_ID
    reply = [0x21, 0x03] + [0] * 62
    reply[14:18] = [1, 1, 1, 1]
    device.lighting_info = _parse_lighting_info(reply, external_only=True)
    engine = ControlEngine(device, Mock(), AppConfig())

    engine._do_apply_lighting(
        LightingConfig(
            enabled=True,
            sync=True,
            ring=LightingChannelConfig(mode="fixed", colors=[(0, 0, 255)], brightness=100),
            fans=LightingChannelConfig(mode="fixed", colors=[(20, 40, 80)], brightness=100),
        )
    )

    driver.set_color.assert_called_once_with("external", "super-fixed", [(20, 40, 80)] * 30)
    assert not device.write_lighting_frame("ring", [(255, 0, 0)])
    driver.set_color.assert_called_once()


def test_z3_lcd_switch_ignores_success_from_a_different_command():
    device = KrakenDevice()
    unrelated_success = [0x33, 0x01] + [0] * 12 + [1]
    actual_rejection = [0x39, 0x01] + [0] * 13
    driver = Mock(_ok_lcd_reply_check_installed=False)
    driver._write_then_read.return_value = unrelated_success
    driver._read_until_first_match.side_effect = lambda parsers: parsers[b"\x39\x01"](
        actual_rejection
    )
    device._install_z3_lcd_reply_check(driver)

    assert driver._write_then_read([0x38, 0x01, 0x04, 0]) == actual_rejection


def test_z3_lcd_reply_check_leaves_non_lcd_exchanges_alone():
    device = KrakenDevice()
    driver = Mock(_ok_lcd_reply_check_installed=False)
    reply = [0x75, 0x01] + [0] * 13
    driver._write_then_read.return_value = reply
    device._install_z3_lcd_reply_check(driver)

    assert driver._write_then_read([0x74, 0x01]) == reply
    driver._read_until_first_match.assert_not_called()
