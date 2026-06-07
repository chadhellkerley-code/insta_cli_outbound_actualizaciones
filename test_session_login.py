import unittest
from unittest.mock import patch

from worker import database, session_manager
from worker.runtime_policy import normalize_desktop_user_agent


class SessionLoginSurfaceTests(unittest.TestCase):
    def test_tablet_app_landing_is_treated_as_login_surface(self) -> None:
        body_text = (
            "Disfruta de la experiencia completa con la app para tabletas. "
            "Abrir Instagram. Iniciar sesion o Registrarte."
        ).lower()

        self.assertTrue(
            session_manager._looks_like_login_page(
                url="https://www.instagram.com/",
                title="instagram",
                body_text=body_text,
                username_matches=[],
                password_matches=[],
                submit_matches=[],
                visible_inputs=[],
            )
        )
        self.assertTrue(
            session_manager._looks_like_interstitial_page(
                title="instagram",
                body_text=body_text,
            )
        )

    def test_login_launch_uses_real_window_viewport_and_screen_size(self) -> None:
        with patch.object(
            session_manager,
            "_resolve_desktop_window_size",
            return_value={"width": 1920, "height": 1040},
        ):
            config = session_manager._build_chrome_launch_config(
                profile_path="profiles/example",
                account={"instagram_username": "example"},
            )

        self.assertTrue(config["no_viewport"])
        self.assertIn("--start-maximized", config["args"])
        self.assertIn("--window-position=0,0", config["args"])
        self.assertIn("--window-size=1920,1040", config["args"])
        self.assertNotIn("viewport", config)
        self.assertNotIn("screen", config)
        self.assertNotIn("device_scale_factor", config)
        self.assertFalse(config["is_mobile"])
        self.assertFalse(config["has_touch"])

    def test_mobile_user_agent_is_not_applied_to_local_chrome(self) -> None:
        mobile_user_agent = (
            "Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
        )

        self.assertEqual(normalize_desktop_user_agent(mobile_user_agent), "")
        config = session_manager._build_chrome_launch_config(
            profile_path="profiles/example",
            account={"instagram_username": "example", "user_agent": mobile_user_agent},
        )
        self.assertNotIn("user_agent", config)

    def test_proxy_settings_preserve_configured_protocol(self) -> None:
        proxy = {
            "host": "proxy.example.com",
            "port": 1080,
            "username": "user",
            "password": "secret",
            "protocol": "socks5",
        }

        self.assertEqual(
            session_manager._proxy_settings(proxy),
            {
                "server": "socks5://proxy.example.com:1080",
                "username": "user",
                "password": "secret",
            },
        )

    def test_proxy_settings_normalize_host_with_scheme(self) -> None:
        proxy = {
            "host": "http://proxy.example.com:8080",
            "port": "",
            "username": "",
            "password": "",
        }

        self.assertEqual(
            session_manager._proxy_settings(proxy),
            {"server": "http://proxy.example.com:8080"},
        )

    def test_account_proxy_values_parse_protocol_and_port_from_endpoint(self) -> None:
        proxy = database._extract_account_proxy_values(
            {
                "host": "socks5://82.140.177.144:6668",
                "port": "",
                "proxy_username": "proxy-user",
                "proxy_password": "proxy-pass",
            }
        )

        self.assertEqual(proxy["host"], "82.140.177.144")
        self.assertEqual(proxy["port"], 6668)
        self.assertEqual(proxy["protocol"], "socks5")
        self.assertEqual(proxy["username"], "proxy-user")


if __name__ == "__main__":
    unittest.main()
