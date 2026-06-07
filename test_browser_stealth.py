import unittest
from unittest.mock import patch

from worker import browser_stealth


class BrowserStealthTests(unittest.TestCase):
    def test_build_profile_includes_runtime_and_webrtc_stealth(self) -> None:
        user_agent = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/123.0.6312.87 Safari/537.36"
        )

        profile = browser_stealth.build_browser_stealth_profile(
            locale="es-AR",
            user_agent=user_agent,
        )

        self.assertTrue(profile.enabled)
        self.assertIn("createChromeRuntime", profile.init_script)
        self.assertIn("RTCPeerConnection", profile.init_script)
        self.assertIn("spoofIpv4", profile.init_script)
        self.assertEqual(profile.metadata["languages"], ["es-AR", "es", "en-US", "en"])
        self.assertEqual(profile.metadata["webrtc_spoof_ipv4"], browser_stealth.DEFAULT_WEBRTC_SPOOF_IPV4)
        self.assertEqual(profile.metadata["webrtc_spoof_ipv6"], browser_stealth.DEFAULT_WEBRTC_SPOOF_IPV6)
        self.assertEqual(profile.metadata["chrome_runtime_extension_id"], browser_stealth.DEFAULT_CHROME_RUNTIME_EXTENSION_ID)
        self.assertEqual(profile.metadata["chrome_runtime_manifest"]["version"], "123.0.6312.87")

    def test_unsupported_launch_args_are_removed_by_default(self) -> None:
        args = ["--start-maximized", browser_stealth.AUTOMATION_CONTROLLED_FLAG]

        with patch.dict("os.environ", {}, clear=False):
            sanitized = browser_stealth.sanitize_chrome_launch_args(args)

        self.assertEqual(sanitized, ["--start-maximized"])

    def test_profile_can_be_disabled_via_env(self) -> None:
        with patch.dict("os.environ", {browser_stealth.STEALTH_ENABLE_ENV: "0"}, clear=False):
            profile = browser_stealth.build_browser_stealth_profile(locale="es-AR", user_agent="")

        self.assertFalse(profile.enabled)
        self.assertEqual(profile.init_script, "")


if __name__ == "__main__":
    unittest.main()
