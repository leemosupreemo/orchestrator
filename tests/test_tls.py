"""One TLS context for every outgoing HTTPS call: verification always on, and a Python without certificate authorities
(python.org's, until its installer step is run) still works instead of refusing every site."""
from __future__ import annotations

import ssl
import sys
import unittest
from pathlib import Path
from unittest import mock

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from orchestrator import tls  # noqa: E402


def context(authorities: int):
    fake = mock.Mock(spec=ssl.SSLContext)
    fake.cert_store_stats.return_value = {"x509_ca": authorities}
    return fake


class VerifiedContextTests(unittest.TestCase):
    def test_the_system_certificates_are_used_when_python_has_them(self):
        full = context(120)
        with mock.patch("ssl.create_default_context", return_value=full) as make:
            self.assertIs(tls.verified_context(), full)
        make.assert_called_once_with()

    def test_a_python_with_none_uses_the_certifi_bundle_and_still_verifies(self):
        empty, bundled = context(0), context(1)
        bundled.verify_mode, bundled.check_hostname = ssl.CERT_REQUIRED, True
        made = []

        def fake(*args, **kwargs):
            made.append(kwargs)
            return bundled if kwargs.get("cafile") == "certifi.pem" else empty

        # certifi may not be installed where the tests run.
        certifi = mock.Mock(where=lambda: "certifi.pem")
        with mock.patch("ssl.create_default_context", side_effect=fake), mock.patch.dict(sys.modules, {"certifi": certifi}):
            got = tls.verified_context()
        self.assertEqual(made[-1].get("cafile"), "certifi.pem", "fell back to the certifi bundle")
        self.assertEqual(got.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(got.check_hostname)

    def test_without_certifi_it_tries_the_macos_bundle(self):
        empty = context(0)
        asked = []

        def fake(*args, **kwargs):
            asked.append(kwargs.get("cafile"))
            return empty if not kwargs else context(1)

        with mock.patch("ssl.create_default_context", side_effect=fake), \
             mock.patch.dict(sys.modules, {"certifi": None}), \
             mock.patch.object(tls, "MACOS_BUNDLE", mock.Mock(is_file=lambda: True, __str__=lambda self: "/etc/ssl/cert.pem")):
            tls.verified_context()
        self.assertEqual(asked[-1], "/etc/ssl/cert.pem")

    def test_with_no_authorities_anywhere_it_does_not_weaken_verification(self):
        empty = context(0)
        with mock.patch("ssl.create_default_context", return_value=empty), \
             mock.patch.dict(sys.modules, {"certifi": None}), \
             mock.patch.object(tls, "MACOS_BUNDLE", mock.Mock(is_file=lambda: False)):
            self.assertIs(tls.verified_context(), empty)

    def test_the_real_context_on_this_machine_verifies_certificates(self):
        got = tls.verified_context()
        self.assertEqual(got.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(got.check_hostname)
        self.assertGreater(got.cert_store_stats().get("x509_ca", 0), 0, "this machine can check a certificate")


class OneImplementationTests(unittest.TestCase):
    """Each module used to carry its own copy, some turning verification off. A copy is how this broke on one machine."""

    SOURCES = sorted((PACKAGE_ROOT / "orchestrator").rglob("*.py"))

    def test_nothing_turns_certificate_checking_off(self):
        offenders = [str(path.relative_to(PACKAGE_ROOT)) for path in self.SOURCES
                     if "_create_unverified_context" in path.read_text(encoding="utf-8", errors="ignore")
                     and path.name != "test_tls.py"]
        self.assertEqual(offenders, [])

    def test_modules_ask_this_one_for_their_context(self):
        bare = [str(path.relative_to(PACKAGE_ROOT)) for path in self.SOURCES
                if path.name != "tls.py" and "ssl.create_default_context(" in path.read_text(encoding="utf-8", errors="ignore")]
        self.assertEqual(bare, [], "use orchestrator.tls.verified_context()")


if __name__ == "__main__":
    unittest.main()
