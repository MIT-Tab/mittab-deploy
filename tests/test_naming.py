import importlib.util
from pathlib import Path
import re
import unittest

# Stdlib-only module; load it directly so these checks need no app config.
module_path = Path(__file__).resolve().parents[1] / "deployer" / "naming.py"
module_spec = importlib.util.spec_from_file_location("naming", module_path)
naming = importlib.util.module_from_spec(module_spec)
module_spec.loader.exec_module(naming)

APP_NAME = re.compile(r"[a-z][a-z0-9-]{0,30}[a-z0-9]")
DNS_LABEL = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)")


class TournamentNameTest(unittest.TestCase):
    def test_accepts_names_that_fit_every_digitalocean_resource(self):
        for raw in ["nats2026", "yale-iv", "Yale-IV", "a", "ab", "a" * naming.MAX_LENGTH]:
            with self.subTest(raw=raw):
                self.assertIsNone(naming.tournament_name_error(raw))
                name = raw.lower()
                for suffix in ("", "-test"):
                    self.assertTrue(APP_NAME.fullmatch("mittab-" + name + suffix))
                    self.assertTrue(DNS_LABEL.fullmatch(name + suffix))
                    self.assertLessEqual(len("mittab-db-" + name + suffix), 63)

    def test_rejects_names_digitalocean_would_refuse_after_payment(self):
        for raw in ["", "my_tourney", "-open-", "open-", "9open", "tourn\u00e9",
                    "\u212aent", "foo\n", "foo bar", "a--b", "a" * (naming.MAX_LENGTH + 1)]:
            with self.subTest(raw=raw):
                self.assertIsNotNone(naming.tournament_name_error(raw))

    def test_reserves_test_suffix_for_paired_test_sites(self):
        for raw in ["open-test", "OPEN-TEST"]:
            with self.subTest(raw=raw):
                self.assertIn("reserved", naming.tournament_name_error(raw))
        self.assertIsNone(naming.tournament_name_error("testopen"))


if __name__ == "__main__":
    unittest.main()
