import unittest
from unittest.mock import patch, AsyncMock

from app.main import health_check


class HealthLivenessTests(unittest.IsolatedAsyncioTestCase):
    async def test_health_does_not_wait_for_model_or_network_readiness(self):
        with patch('app.main._readiness_payload', new_callable=AsyncMock) as readiness:
            result = await health_check()
        readiness.assert_not_awaited()
        self.assertEqual(result['service'], 'jimaku')
        self.assertEqual(result['status'], 'healthy')
        self.assertIsNone(result['ready'])
        self.assertEqual(result['ollama'], 'not_checked')
