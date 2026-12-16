from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from app.main import app


PROJECT_ROOT = Path(__file__).resolve().parents[2]


class VersionConsistencyTests(unittest.TestCase):
    def test_project_backend_and_extension_versions_match(self) -> None:
        project_version = (PROJECT_ROOT / "VERSION").read_text(encoding="utf-8").strip()
        manifest = json.loads(
            (PROJECT_ROOT / "extension" / "manifest.json").read_text(encoding="utf-8")
        )

        self.assertRegex(project_version, re.compile(r"^\d+\.\d+\.\d+$"))
        self.assertEqual(app.version, project_version)
        self.assertEqual(manifest["version"], project_version)


if __name__ == "__main__":
    unittest.main()
