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
