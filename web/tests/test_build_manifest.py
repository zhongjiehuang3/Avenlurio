from datetime import datetime, timezone
import json
from pathlib import Path
import unittest

from build_manifest import render


class ExtensionBuildTest(unittest.TestCase):
    def test_only_the_internal_number_changes_at_midnight(self):
        for path in ("chrome-extension", "chrome-reader", "japan/extension"):
            with self.subTest(extension=path):
                source = Path(__file__).resolve().parents[1] / path / "manifest.json"
                before = json.loads(source.read_text())
                builds = []
                for instant in ("2026-12-31T23:59:59", "2027-01-01T00:00:00"):
                    moment = datetime.fromisoformat(instant).replace(tzinfo=timezone.utc)
                    actual = json.loads(render(source, moment))
                    number = tuple(map(int, actual.pop("version").split(".")))
                    self.assertEqual(4, len(number))
                    self.assertTrue(all(0 <= part <= 65535 for part in number))
                    self.assertEqual(before, actual)
                    builds.append(number)
                self.assertLess(*builds)
