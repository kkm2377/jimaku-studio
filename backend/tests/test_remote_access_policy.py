from __future__ import annotations

import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app


class RemoteAccessPolicyTests(unittest.TestCase):
    def test_remote_device_can_read_but_cannot_mutate(self) -> None:
        client = TestClient(app, client=("192.0.2.10", 50000))

        self.assertEqual(client.get("/").status_code, 200)
        blocked = client.post("/api/nonexistent")
        self.assertEqual(blocked.status_code, 403)
        self.assertIn("자막 조회만", blocked.json()["detail"])

    def test_loopback_device_keeps_authoring_access(self) -> None:
        client = TestClient(app, client=("127.0.0.1", 50000))

        # 미들웨어를 통과한 뒤 라우팅 단계의 404가 반환되면 로컬 쓰기가 허용된 것입니다.
        self.assertEqual(client.post("/api/nonexistent").status_code, 404)

    def test_remote_writes_can_be_explicitly_enabled(self) -> None:
        client = TestClient(app, client=("192.0.2.10", 50000))
        with patch("app.main.settings.allow_remote_writes", True):
            self.assertEqual(client.post("/api/nonexistent").status_code, 404)

    def test_own_lan_ip_is_treated_as_local(self) -> None:
        """같은 기기가 jimaku.local(mDNS 이름)로 붙으면 출발지 IP 가 본체의
        LAN IP 가 됩니다. 이때 쓰기가 막히면 같은 기기에서도 번역 시작이
        403이 되므로 로컬로 인정해야 합니다."""
        client = TestClient(app, client=("192.168.3.7", 50000))
        with patch("app.services.discovery.advertised_ip", return_value="192.168.3.7"):
            # 미들웨어를 통과한 뒤 라우팅 단계의 404가 반환되면 허용된 것입니다.
            self.assertEqual(client.post("/api/nonexistent").status_code, 404)

    def test_other_lan_ip_is_still_remote(self) -> None:
        client = TestClient(app, client=("192.168.3.99", 50000))
        with patch("app.services.discovery.advertised_ip", return_value="192.168.3.7"):
            blocked = client.post("/api/nonexistent")
            self.assertEqual(blocked.status_code, 403)
            self.assertIn("자막 조회만", blocked.json()["detail"])


class BrowserOriginPolicyTests(unittest.TestCase):
    EXTENSION_ORIGIN = "chrome-extension://" + "a" * 32

    def setUp(self) -> None:
        self.client = TestClient(app, client=("127.0.0.1", 50000))

    def test_website_in_local_browser_cannot_mutate(self) -> None:
        blocked = self.client.post(
            "/api/nonexistent", headers={"Origin": "https://evil.example"}
        )
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(
            self.client.post("/api/nonexistent", headers={"Origin": "null"}).status_code,
            403,
        )

    def test_rebound_host_with_matching_origin_cannot_mutate(self) -> None:
        blocked = self.client.post(
            "/api/nonexistent",
            headers={"Host": "evil.example:8000", "Origin": "http://evil.example:8000"},
        )
        self.assertEqual(blocked.status_code, 403)

    def test_malformed_origin_is_rejected_without_server_error(self) -> None:
        blocked = self.client.post(
            "/api/nonexistent", headers={"Origin": "http://[broken"},
        )
        self.assertEqual(blocked.status_code, 403)

    def test_extension_same_origin_dashboard_and_scripts_can_mutate(self) -> None:
        for headers in (
            {"Origin": self.EXTENSION_ORIGIN},
            {"Host": "localhost:8000", "Origin": "http://localhost:8000"},
            {"Host": "jimaku.local:8000", "Origin": "http://jimaku.local:8000"},
            {},
        ):
            with self.subTest(headers=headers):
                self.assertEqual(
                    self.client.post("/api/nonexistent", headers=headers).status_code,
                    404,
                )

    def test_cors_is_granted_only_to_extensions(self) -> None:
        allowed = self.client.get("/", headers={"Origin": self.EXTENSION_ORIGIN})
        self.assertEqual(
            allowed.headers.get("access-control-allow-origin"), self.EXTENSION_ORIGIN
        )
        denied = self.client.get("/", headers={"Origin": "https://evil.example"})
        self.assertNotIn("access-control-allow-origin", denied.headers)


if __name__ == "__main__":
    unittest.main()
