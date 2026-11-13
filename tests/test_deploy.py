"""Which systemd units belong to which provider.

The rate-limit oracle and the usage feed existed for one reason: to feed the governor a
live reading of the Claude subscription's weekly quota. The seat is retired, so the units
are gone; `seat_units()` survives only so `install.sh` can retire them on hosts that once
ran the seat.
"""
import unittest

from autobuild.deploy import units_for_provider, unit_files

# Units that only made sense against the seat's weekly quota. Files are deleted; the names
# remain so install.sh can retire stale units.
SEAT_METERING = ("usage-feed.service", "ratelimit-oracle.service", "ratelimit-oracle.timer")
ALWAYS = ("autobuild.service", "autobuild-web.service")


class TestDeployUnits(unittest.TestCase):
    def test_metered_provider_omits_the_metering_units(self):
        units = units_for_provider("opencode")
        for u in SEAT_METERING:
            self.assertNotIn(u, units)
        for u in ALWAYS:
            self.assertIn(u, units)

    def test_every_returned_unit_exists_on_disk(self):
        for u in units_for_provider("opencode"):
            self.assertTrue(unit_files(u).exists(), f"{u} missing")

    def test_unknown_provider_is_rejected(self):
        with self.assertRaises(ValueError):
            units_for_provider("nope")

    def test_retired_seat_provider_is_rejected(self):
        with self.assertRaises(ValueError):
            units_for_provider("claude")


if __name__ == "__main__":
    unittest.main()
