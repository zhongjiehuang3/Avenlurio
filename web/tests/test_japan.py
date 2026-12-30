import json
import re
import unittest
from pathlib import Path

from chrome_session import configure_languages


REGION = Path(__file__).resolve().parents[1] / "japan"
RULES = json.loads((REGION / "extension" / "region.json").read_text())


class RegionTests(unittest.TestCase):
    def test_other_workers_preserve_language_settings(self):
        for loc in (None, "uk", "de"):
            prefs = {}
            configure_languages(prefs, "en-GB", loc)
            self.assertEqual(prefs, {"intl": {"accept_languages": "en-GB,en"}})
            configure_languages(prefs, "zh-CN", loc)
            self.assertEqual(prefs, {"intl": {"accept_languages": "en-GB,en"}})

    def test_japanese_region_preserves_language_and_fallbacks(self):
        for ui, first in (("en-GB", "en-JP"), ("zh-CN", "zh-Hans-JP")):
            prefs = {"intl": {"selected_languages": ui + ",fr,de", "other": 1}}
            configure_languages(prefs, ui, "JP")
            languages = prefs["intl"]["accept_languages"].split(",")
            self.assertEqual(languages[:4], [first, ui, "fr", "de"])
            self.assertIn("ja-JP", languages)
            self.assertEqual(prefs["intl"]["other"], 1)
            original = json.dumps(prefs)
            configure_languages(prefs, ui, "JP")
            self.assertEqual(json.dumps(prefs), original)

    def test_extension_scope(self):
        manifest = json.loads((REGION / "extension" / "manifest.json").read_text())
        self.assertEqual(manifest["permissions"], ["declarativeNetRequestWithHostAccess"])
        self.assertNotIn("background", manifest)
        self.assertNotIn("content_scripts", manifest)
        self.assertEqual(
            set(manifest["host_permissions"]),
            {
                "https://" + host + "/*"
                for host in (
                    "youtube.com",
                    "www.youtube.com",
                    "m.youtube.com",
                    "google.com",
                    "www.google.com",
                    "google.co.jp",
                    "www.google.co.jp",
                    "maps.google.com",
                )
            },
        )
        for rule in RULES:
            cond = rule["condition"]
            self.assertEqual(cond["resourceTypes"], ["main_frame"])
            self.assertEqual(cond["requestMethods"], ["get"])
            if rule["action"]["type"] != "redirect":
                continue
            if rule["id"] == 5:
                dest = rule["action"]["redirect"]["url"]
                self.assertTrue(dest.startswith("https://www.google.com/maps/@?api=1&"))
                self.assertIn("center=35.6812%2C139.7671", dest)
                continue
            change = rule["action"]["redirect"]["transform"]
            fields = change["queryTransform"]["addOrReplaceParams"]
            self.assertEqual(len(fields), 1)
            self.assertEqual(fields[0]["key"], "gl")
            self.assertEqual(fields[0]["value"].upper(), "JP")

    def test_pages_and_explicit_overrides(self):
        def decision(url):
            for rule in sorted(RULES, key=lambda x: -x["priority"]):
                if re.search(rule["condition"]["regexFilter"], url, re.I):
                    return rule["action"]["type"]
            return None

        for url in (
            "https://www.youtube.com/",
            "https://youtube.com/watch?v=sample&t=2",
            "https://www.youtube.com/feed/history",
            "https://m.youtube.com/shorts/video",
            "https://www.youtube.com/@channel",
            "https://www.youtube.com/channel/abc",
            "https://maps.google.com/",
            "https://www.google.com/maps/",
            "https://www.google.com/",
            "https://google.co.jp/search?q=test",
        ):
            self.assertEqual(decision(url), "redirect", url)
        for url in ("https://www.youtube.com/?gl=KR", "https://www.google.com/search?q=cat&gl=GB"):
            self.assertEqual(decision(url), "allow", url)
        for url in (
            "https://chatgpt.com/",
            "https://accounts.google.com/",
            "https://www.google.com/sorry/",
            "https://www.youtube.com/signin",
            "https://www.youtube.com/youtubei/v1/player",
            "https://www.youtube.com/embed/x",
            "https://maps.google.com/?q=London",
            "https://www.google.com/maps/place/Osaka",
            "https://www.youtube.com/paid_memberships",
            "https://www.youtube.com.example.org/",
        ):
            self.assertIsNone(decision(url), url)
