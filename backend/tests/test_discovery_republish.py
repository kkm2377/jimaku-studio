"""Bonjour 광고가 DHCP IP 변경을 따라가는지 확인합니다.

실제로 재부팅 뒤 192.168.3.10 으로 광고해 두고 본체는 192.168.3.7 로
바뀌어, jimaku.local 이 죽은 주소를 가리킨 적이 있습니다. 시작 때 한 번만
광고하면 이 경우를 막을 수 없으므로, 주기 확인에서 바뀌었으면 다시
광고해야 합니다.
"""

from __future__ import annotations

import sys
import types
import unittest
from unittest.mock import patch

from app.services import discovery


class FakeServiceInfo:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs


class FakeZeroconf:
    instances: list["FakeZeroconf"] = []

    def __init__(self):
        self.registered: list = []
        self.unregistered = False
        self.closed = False
        FakeZeroconf.instances.append(self)

    def register_service(self, info, allow_name_change=True):
        self.registered.append(info)

    def unregister_all_services(self):
        self.unregistered = True

    def close(self):
        self.closed = True


def _install_fake_zeroconf(testcase: unittest.TestCase):
    module = types.ModuleType("zeroconf")
    module.ServiceInfo = FakeServiceInfo
    module.Zeroconf = FakeZeroconf
    patcher = patch.dict(sys.modules, {"zeroconf": module})
    patcher.start()
    testcase.addCleanup(patcher.stop)


class DiscoveryRepublishTests(unittest.TestCase):
    def setUp(self) -> None:
        _install_fake_zeroconf(self)
        FakeZeroconf.instances.clear()
        self._saved = (discovery._zeroconf, discovery._advertised, discovery._advertised_ip)

    def tearDown(self) -> None:
        with discovery._lock:
            if discovery._zeroconf is not None:
                try:
                    discovery._zeroconf.unregister_all_services()
                    discovery._zeroconf.close()
                except Exception:
                    pass
            discovery._zeroconf, discovery._advertised, discovery._advertised_ip = self._saved

    def test_ip_change_republishes_with_new_address(self) -> None:
        with patch.object(discovery, "_pick_ip", return_value="192.168.3.10"):
            self.assertTrue(discovery.check_and_refresh())
        self.assertEqual(discovery.advertised_ip(), "192.168.3.10")
        old = FakeZeroconf.instances[-1]

        with patch.object(discovery, "_pick_ip", return_value="192.168.3.7"):
            self.assertTrue(discovery.check_and_refresh())
        self.assertEqual(discovery.advertised_ip(), "192.168.3.7")
        self.assertTrue(old.unregistered, "바뀌기 전 광고는 내려야 합니다")
        self.assertTrue(old.closed)
        self.assertEqual(len(FakeZeroconf.instances), 2)

    def test_same_ip_does_not_republish(self) -> None:
        with patch.object(discovery, "_pick_ip", return_value="192.168.3.7"):
            self.assertTrue(discovery.check_and_refresh())
            self.assertTrue(discovery.check_and_refresh())
        self.assertEqual(len(FakeZeroconf.instances), 1)

    def test_no_ip_advertises_nothing(self) -> None:
        with patch.object(discovery, "_pick_ip", return_value=""):
            self.assertFalse(discovery.check_and_refresh())
        self.assertEqual(FakeZeroconf.instances, [])
        self.assertEqual(discovery.advertised_ip(), "")


if __name__ == "__main__":
    unittest.main()
