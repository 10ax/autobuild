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

    def test_units_hide_the_docker_socket(self):
        """An unattended agent must not be able to reach the Docker socket.

        The daemon performs the mount as root, outside the unit's mount
        namespace, so ProtectSystem=strict does not apply to it. Measured on
        atlas on 2026-11-13: from a scope with these same properties,
        `docker run -v /:/host:ro` listed the real host root. Without
        InaccessiblePaths the runner has host root with no password at all.
        """
        for u in ALWAYS:
            text = unit_files(u).read_text()
            self.assertIn("InaccessiblePaths=/run/docker.sock", text,
                          f"{u} can still reach the Docker socket")


if __name__ == "__main__":
    unittest.main()
