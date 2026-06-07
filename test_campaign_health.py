import asyncio
import sqlite3
import tempfile
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from worker import campaign_runner, database, instagram_idle, metadata_store as metadata, session_manager


class SessionSelectorSafetyTests(unittest.TestCase):
    def test_profile_message_selectors_stay_scoped_to_profile_header(self) -> None:
        for selector in session_manager.PROFILE_MESSAGE_BUTTON_SELECTORS:
            self.assertTrue(
                selector.startswith(("main header ", "header ")),
                selector,
            )

    def test_profile_options_selectors_stay_scoped_to_profile_header(self) -> None:
        for selector in session_manager.PROFILE_OPTIONS_BUTTON_SELECTORS:
            self.assertTrue(
                selector.startswith(("main header ", "header ")),
                selector,
            )


class SessionOpenAccountStateTests(unittest.IsolatedAsyncioTestCase):
    async def _classify_url(self, url: str, *, body_text: str = "") -> tuple[str, str]:
        page = SimpleNamespace(url=url)
        with (
            patch.object(session_manager, "_read_body_text", AsyncMock(return_value=body_text.lower())),
            patch.object(session_manager, "_read_page_title", AsyncMock(return_value="")),
            patch.object(session_manager, "_collect_visible_selectors", AsyncMock(return_value=[])),
            patch.object(session_manager, "_describe_visible_inputs", AsyncMock(return_value=[])),
            patch.object(session_manager, "_wait_for_visible_locator", AsyncMock(return_value=None)),
        ):
            return await session_manager._classify_page_state(page)

    async def test_classify_page_state_marks_instagram_intermediate_pages_recoverable(self) -> None:
        for url in (
            "https://www.instagram.com/my_account/",
            "https://www.instagram.com/accounts/manage_access/",
            "https://www.instagram.com/accounts/onetap/",
        ):
            with self.subTest(url=url):
                page_state, detail = await self._classify_url(url)

            self.assertEqual(page_state, "intermediate_page")
            self.assertIn("recoverable intermediate page", detail)

    async def test_classify_page_state_marks_about_blank_failed(self) -> None:
        page_state, detail = await self._classify_url("about:blank")

        self.assertEqual(page_state, "failed")
        self.assertIn("about:blank", detail)

    async def test_classify_page_state_blocks_google_reputation_warning(self) -> None:
        page_state, detail = await self._classify_url(
            "https://www.google.com/sorry/index?continue=https://www.google.com/search",
            body_text=(
                "Nuestros sistemas han detectado trafico inusual procedente de tu red "
                "de ordenadores. No soy un robot."
            ),
        )

        self.assertEqual(page_state, "blocked")
        self.assertIn("network reputation", detail)

    async def test_open_failure_preserves_network_reputation_error_code(self) -> None:
        result = session_manager._classify_send_dm_open_failure(
            {
                "status": "blocked",
                "error_code": "network_reputation_warning",
                "status_detail": "trafico inusual procedente de tu red",
                "current_url": "https://www.google.com/sorry/index",
            }
        )

        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome_type"], "challenge")
        self.assertEqual(result["error_code"], "network_reputation_warning")
        self.assertEqual(result["failure_class"], "network_reputation")

    async def test_recover_open_account_from_intermediate_page_can_validate_inbox(self) -> None:
        page = SimpleNamespace(
            url="https://www.instagram.com/my_account/",
            wait_for_timeout=AsyncMock(),
        )

        async def goto(url: str, **_: object) -> None:
            page.url = url

        page.goto = AsyncMock(side_effect=goto)

        with patch.object(
            session_manager,
            "_wait_for_open_account_page_state",
            AsyncMock(
                side_effect=[
                    ("intermediate_page", "profile page"),
                    ("inbox", "instagram inbox verified"),
                ]
            ),
        ):
            page_state, detail, last_url = await session_manager._recover_open_account_from_intermediate_page(page)

        self.assertEqual(page_state, "inbox")
        self.assertEqual(detail, "Sesion valida detectada en inbox")
        self.assertEqual(last_url, session_manager.INBOX_URL)
        self.assertEqual(
            [call.args[0] for call in page.goto.await_args_list],
            [session_manager.FEED_URL, session_manager.INBOX_URL],
        )

    async def test_validate_open_account_session_does_not_leave_about_blank_silent(self) -> None:
        page = SimpleNamespace(
            url="about:blank",
            goto=AsyncMock(),
            wait_for_load_state=AsyncMock(),
            bring_to_front=AsyncMock(),
            wait_for_timeout=AsyncMock(),
        )
        handle = SimpleNamespace(page=page, context=object(), profile_path="profile-dir")
        account = {"id": 42, "instagram_username": "blank_user", "profile_key": "profile-42"}

        with patch.object(
            session_manager,
            "_wait_for_open_account_page_state",
            AsyncMock(return_value=("failed", "Chrome is still on about:blank")),
        ):
            result = await session_manager.validate_open_account_session(
                account,
                handle,
                profile_path="profile-dir",
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "feed_blank_page")
        self.assertEqual(result["open_account_state"], "failed")
        self.assertIn("about:blank", result["status_detail"])
        self.assertIn("profile_key=profile-42", result["status_detail"])


def _runtime_account(
    account_id: int,
    username: str,
    *,
    health_score: int,
    in_cooldown: bool = False,
    cooldown_reason: str = "",
    cooldown_remaining_seconds: int = 0,
) -> dict:
    return {
        "id": account_id,
        "instagram_username": username,
        "normalized_username": username,
        "is_active": True,
        "login_status": "connected",
        "assigned_proxy_id": None,
        "proxy": None,
        "health_score": health_score,
        "cooldown_until": "2099-01-01T00:00:00+00:00" if in_cooldown else None,
        "cooldown_reason": cooldown_reason,
        "in_cooldown": in_cooldown,
        "cooldown_remaining_seconds": cooldown_remaining_seconds,
        "restriction_count": 0,
        "status_detail": "",
    }


class AccountHealthPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.original_database_file = database.DATABASE_FILE
        database.DATABASE_FILE = Path(self.tempdir.name) / "instacli-test.db"
        await database.init_db()

    async def asyncTearDown(self) -> None:
        database.DATABASE_FILE = self.original_database_file
        self.tempdir.cleanup()

    async def test_silent_restrictions_apply_exponential_cooldown(self) -> None:
        account = await database.create_local_account(
            {
                "username": "health_restriction",
                "password": "secret",
            }
        )

        first = await database.mark_account_restricted(
            int(account["id"]),
            restriction_type="dm_thread_softban",
            status_detail="instagram returned a technical thread error",
        )
        second = await database.mark_account_restricted(
            int(account["id"]),
            restriction_type="dm_thread_softban",
            status_detail="instagram returned a technical thread error",
        )

        self.assertEqual(first["applied_cooldown_hours"], 6)
        self.assertEqual(second["applied_cooldown_hours"], 12)
        self.assertEqual(first["restriction_count"], 1)
        self.assertEqual(second["restriction_count"], 2)
        self.assertTrue(first["in_cooldown"])
        self.assertTrue(second["in_cooldown"])
        self.assertLess(second["health_score"], first["health_score"])

    async def test_challenge_cooldown_does_not_increment_restriction_count(self) -> None:
        account = await database.create_local_account(
            {
                "username": "health_challenge",
                "password": "secret",
            }
        )

        challenged = await database.mark_account_challenged(
            int(account["id"]),
            challenge_type="captcha",
            status_detail="captcha detected",
        )

        self.assertTrue(challenged["in_cooldown"])
        self.assertEqual(challenged["cooldown_reason"], "captcha")
        self.assertEqual(challenged["restriction_count"], 0)
        self.assertEqual(challenged["last_restriction_type"], "")

    async def test_success_recovers_health_and_clears_cooldown(self) -> None:
        account = await database.create_local_account(
            {
                "username": "health_recovery",
                "password": "secret",
            }
        )

        challenged = await database.mark_account_challenged(
            int(account["id"]),
            challenge_type="challenge",
            status_detail="challenge detected",
        )
        recovered = await database.record_account_dm_success(
            int(account["id"]),
            status_detail="dm delivered",
        )

        self.assertLess(challenged["health_score"], database.DEFAULT_ACCOUNT_HEALTH_SCORE)
        self.assertGreater(recovered["health_score"], challenged["health_score"])
        self.assertFalse(recovered["in_cooldown"])
        self.assertIsNone(recovered["cooldown_until"])

    async def test_ambiguous_dm_strikes_require_threshold_before_blocking(self) -> None:
        account = await database.create_local_account(
            {
                "username": "health_ambiguous",
                "password": "secret",
            }
        )

        first = await database.record_account_dm_ambiguous_strike(
            int(account["id"]),
            strike_type="dm_thread_technical_error",
            status_detail="something went wrong",
        )
        second = await database.record_account_dm_ambiguous_strike(
            int(account["id"]),
            strike_type="dm_thread_technical_error",
            status_detail="something went wrong",
        )
        third = await database.record_account_dm_ambiguous_strike(
            int(account["id"]),
            strike_type="dm_thread_technical_error",
            status_detail="something went wrong",
        )

        self.assertEqual(first["ambiguous_strike_count"], 1)
        self.assertEqual(second["ambiguous_strike_count"], 2)
        self.assertEqual(third["ambiguous_strike_count"], 3)
        self.assertFalse(first["ambiguous_strike_threshold_reached"])
        self.assertFalse(second["ambiguous_strike_threshold_reached"])
        self.assertTrue(third["ambiguous_strike_threshold_reached"])
        self.assertFalse(third["in_cooldown"])

    async def test_strategy_metrics_track_attempts_and_successes(self) -> None:
        account = await database.create_local_account(
            {
                "username": "health_strategy_metrics",
                "password": "secret",
            }
        )

        failed = await database.record_account_dm_failure(
            int(account["id"]),
            failure_type="normal_failure",
            status_detail="story reply unavailable",
            strategy="story_reply",
        )
        succeeded = await database.record_account_dm_success(
            int(account["id"]),
            status_detail="story reply delivered",
            strategy="story_reply",
        )

        self.assertEqual(failed["attempts_story_reply"], 1)
        self.assertEqual(failed["success_story_reply"], 0)
        self.assertEqual(succeeded["attempts_story_reply"], 2)
        self.assertEqual(succeeded["success_story_reply"], 1)

    async def test_health_events_store_failure_evidence_metadata(self) -> None:
        account = await database.create_local_account(
            {
                "username": "health_evidence",
                "password": "secret",
            }
        )

        await database.record_account_dm_failure(
            int(account["id"]),
            failure_type="strategy_timeout",
            status_detail="DM strategy profile_message timed out",
            strategy="profile_message",
            failure_class="navigation_failure",
            evidence_source="strategy_runtime",
            current_url="https://www.instagram.com/direct/inbox/",
            lead_username="lead_evidence",
        )

        with sqlite3.connect(database.DATABASE_FILE) as db:
            row = db.execute(
                """
                SELECT failure_class, evidence_source, current_url, lead_username
                FROM account_health_events
                WHERE account_id = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (int(account["id"]),),
            ).fetchone()

        self.assertEqual(
            row,
            (
                "navigation_failure",
                "strategy_runtime",
                "https://www.instagram.com/direct/inbox/",
                "lead_evidence",
            ),
        )


class SessionManagerDmStrategyTests(unittest.TestCase):
    def test_rotation_uses_story_reply_and_profile_message(self) -> None:
        self.assertEqual(
            session_manager.DM_CONTACT_METHOD_ROTATION,
            ("story_reply", "profile_message"),
        )
        self.assertNotIn("story_highlight_reply", session_manager.DM_CONTACT_METHOD_ROTATION)
        self.assertNotIn("inbox_new_message", session_manager.DM_CONTACT_METHOD_ROTATION)

    def test_preferred_dm_contact_methods_returns_all_rotating_methods(self) -> None:
        self.assertEqual(
            session_manager._preferred_dm_contact_methods(False),
            ["story_reply", "profile_message"],
        )

    def test_preferred_dm_contact_methods_stays_on_rotation_when_story_available(self) -> None:
        self.assertEqual(
            session_manager._preferred_dm_contact_methods(True, True),
            ["story_reply", "profile_message"],
        )

    def test_strategy_plan_rotates_without_story_context(self) -> None:
        session_manager.reset_dm_contact_method_rotation()

        first = session_manager.build_dm_strategy_plan(
            has_active_story=False,
            has_story_highlights=False,
        )
        second = session_manager.build_dm_strategy_plan(
            has_active_story=False,
            has_story_highlights=False,
        )

        self.assertEqual(
            first.ordered_strategies(),
            ["story_reply", "profile_message"],
        )
        self.assertEqual(
            second.ordered_strategies(),
            ["profile_message", "story_reply"],
        )

    def test_strategy_plan_rotates_when_active_story_detected(self) -> None:
        session_manager.reset_dm_contact_method_rotation()

        first = session_manager.build_dm_strategy_plan(
            has_active_story=True,
            has_story_highlights=False,
        )
        second = session_manager.build_dm_strategy_plan(
            has_active_story=True,
            has_story_highlights=False,
        )

        self.assertEqual(
            first.ordered_strategies(),
            ["story_reply", "profile_message"],
        )
        self.assertEqual(
            second.ordered_strategies(),
            ["profile_message", "story_reply"],
        )

    def test_strategy_plan_rotates_when_highlights_are_detected(self) -> None:
        session_manager.reset_dm_contact_method_rotation()

        first = session_manager.build_dm_strategy_plan(
            has_active_story=True,
            has_story_highlights=True,
        )
        second = session_manager.build_dm_strategy_plan(
            has_active_story=True,
            has_story_highlights=True,
        )

        self.assertEqual(
            first.ordered_strategies(),
            ["story_reply", "profile_message"],
        )
        self.assertEqual(
            second.ordered_strategies(),
            ["profile_message", "story_reply"],
        )

    def test_open_failure_preserves_navigation_errors_instead_of_disconnecting(self) -> None:
        result = session_manager._classify_send_dm_open_failure(
            {
                "status": "disconnected",
                "error_code": "local_browser_error",
                "status_detail": "local browser error: Target closed",
                "preserve_login_status": True,
            }
        )

        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome_type"], "navigation_failure")
        self.assertEqual(result["error_code"], "local_browser_error")

    def test_next_dm_contact_methods_rotates_primary_strategy(self) -> None:
        session_manager.reset_dm_contact_method_rotation()
        self.assertEqual(
            session_manager._next_dm_contact_methods(),
            ["story_reply", "profile_message"],
        )
        self.assertEqual(
            session_manager._next_dm_contact_methods(),
            ["profile_message", "story_reply"],
        )


class SessionManagerProfileNavigationTests(unittest.IsolatedAsyncioTestCase):
    async def test_open_lead_profile_reuses_loaded_profile_surface(self) -> None:
        page = SimpleNamespace(
            url="https://www.instagram.com/leadprofile/",
            goto=AsyncMock(),
            wait_for_load_state=AsyncMock(),
        )

        with (
            patch.object(session_manager, "_dismiss_instagram_prompts", AsyncMock()),
            patch.object(session_manager, "_wait_for_profile_surface_ready", AsyncMock(return_value=True)),
        ):
            await session_manager._open_lead_profile(page, "leadprofile")

        page.goto.assert_not_called()
        page.wait_for_load_state.assert_not_called()

    async def test_resolve_dm_strategy_plan_uses_full_rotation_when_probe_fails(self) -> None:
        page = SimpleNamespace()

        with patch.object(
            session_manager,
            "_open_lead_profile",
            AsyncMock(side_effect=RuntimeError("profile probe failed")),
        ):
            plan = await session_manager._resolve_dm_strategy_plan(page, "leadprofile")

        self.assertTrue(plan.probe_failed)
        self.assertEqual(
            set(plan.ordered_strategies()),
            set(session_manager.DM_CONTACT_METHOD_ROTATION),
        )

    async def test_story_viewer_username_match_accepts_highlight_profile_anchor(self) -> None:
        locator = SimpleNamespace(evaluate_all=AsyncMock(return_value=True))
        selectors = []

        def locator_factory(selector: str):
            selectors.append(selector)
            return locator

        page = SimpleNamespace(
            url="https://www.instagram.com/stories/highlights/18201939232276666/",
            locator=locator_factory,
        )

        result = await session_manager._story_viewer_matches_username(
            page,
            "simply_fitness_club",
        )

        self.assertTrue(result)
        self.assertEqual(selectors, ["a[href]"])
        locator.evaluate_all.assert_awaited_once()
        self.assertEqual(locator.evaluate_all.call_args.args[1], "simply_fitness_club")


class CampaignDmAttemptGuardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.original_database_file = database.DATABASE_FILE
        database.DATABASE_FILE = Path(self.tempdir.name) / "instacli-attempt-guard-test.db"
        await database.init_db()

    async def asyncTearDown(self) -> None:
        database.DATABASE_FILE = self.original_database_file
        self.tempdir.cleanup()

    async def test_send_dm_blocks_when_local_attempt_is_pending_confirmation(self) -> None:
        await database.upsert_campaign_dm_attempt(
            campaign_id="workspace-1",
            account_id="101",
            lead_id="lead-1",
            lead_username="LeadPending",
            selected_strategy="story_reply",
            status="pending_confirmation",
            sent_at="2026-04-24T00:00:00+00:00",
            confirmation_state="unconfirmed",
            failure_detail="message was submitted but Instagram did not confirm it visually",
        )

        with patch.object(session_manager, "open_local_account_feed", AsyncMock()) as open_mock:
            result = await session_manager.send_dm(
                {"id": 101, "instagram_username": "sender_one"},
                {"id": "lead-1", "username": "LeadPending"},
                "hola",
                campaign_id="workspace-1",
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome_type"], "already_pending_confirmation")
        open_mock.assert_not_called()

    async def test_send_dm_blocks_when_local_attempt_is_already_confirmed(self) -> None:
        await database.upsert_campaign_dm_attempt(
            campaign_id="workspace-1",
            account_id="101",
            lead_id="lead-1",
            lead_username="LeadConfirmed",
            selected_strategy="profile_message",
            status="sent_confirmed",
            sent_at="2026-04-24T00:00:00+00:00",
            confirmation_state="confirmed",
        )

        with patch.object(session_manager, "open_local_account_feed", AsyncMock()) as open_mock:
            result = await session_manager.send_dm(
                {"id": 101, "instagram_username": "sender_one"},
                {"id": "lead-1", "username": "LeadConfirmed"},
                "hola",
                campaign_id="workspace-1",
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome_type"], "already_sent")
        open_mock.assert_not_called()

    async def test_send_dm_blocks_duplicate_when_same_lead_id_arrives_with_new_username(self) -> None:
        await database.upsert_campaign_dm_attempt(
            campaign_id="workspace-1",
            account_id="101",
            lead_id="lead-stable",
            lead_username="old_username",
            selected_strategy="profile_message",
            status="pending_confirmation",
            sent_at="2026-04-24T00:00:00+00:00",
            confirmation_state="unconfirmed",
            failure_detail="message was submitted but the thread did not confirm it visually",
        )

        with patch.object(session_manager, "open_local_account_feed", AsyncMock()) as open_mock:
            result = await session_manager.send_dm(
                {"id": 101, "instagram_username": "sender_one"},
                {"id": "lead-stable", "username": "new_username"},
                "hola",
                campaign_id="workspace-1",
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome_type"], "already_pending_confirmation")
        open_mock.assert_not_called()

    async def test_send_dm_stops_after_story_reply_pre_send_failure(self) -> None:
        handle = SimpleNamespace(page=SimpleNamespace(url="https://www.instagram.com/direct/t/123/"))
        primary_strategy = AsyncMock(
            return_value=session_manager._build_dm_strategy_attempt_result(
                status="pre_send_failed",
                status_detail="lead has no active story available",
            )
        )
        fallback_strategy = AsyncMock(
            return_value=session_manager._build_dm_strategy_attempt_result(
                status="sent_confirmed",
                send_triggered=True,
                status_detail="message delivery was confirmed in the thread",
                evidence_source="thread_message_visible",
            )
        )

        with (
            patch.object(
                session_manager,
                "_resolve_dm_strategy_plan",
                AsyncMock(
                    return_value=session_manager.DmStrategyPlan(
                        ordered=("story_reply",),
                        has_active_story=True,
                    )
                ),
            ),
            patch.object(
                session_manager,
                "open_local_account_feed",
                AsyncMock(return_value={"ok": True, "handle": handle}),
            ),
            patch.object(session_manager, "_try_send_dm_via_story_reply", primary_strategy),
            patch.object(session_manager, "_try_send_dm_via_profile_message_button", fallback_strategy),
            patch.object(session_manager, "_classify_dm_failure_page_state", AsyncMock(return_value=None)),
            patch.object(session_manager, "_mark_lead_contacted_locally", AsyncMock(return_value=True)),
            patch.object(session_manager, "close_open_browser", AsyncMock()),
        ):
            result = await session_manager.send_dm(
                {"id": 101, "instagram_username": "sender_one"},
                {"id": "lead-2", "username": "LeadFallback"},
                "hola",
                campaign_id="workspace-1",
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["strategy"], "story_reply")
        self.assertEqual(result["error_code"], "strategy_pre_send_failed")
        primary_strategy.assert_awaited_once()
        fallback_strategy.assert_not_awaited()

    async def test_send_dm_falls_back_from_story_reply_to_profile_message_before_send(self) -> None:
        handle = SimpleNamespace(page=SimpleNamespace(url="https://www.instagram.com/direct/t/123/"))
        story_strategy = AsyncMock(
            return_value=session_manager._build_dm_strategy_attempt_result(
                status="pre_send_failed",
                status_detail="lead has no active story available",
            )
        )
        profile_strategy = AsyncMock(
            return_value=session_manager._build_dm_strategy_attempt_result(
                status="sent_confirmed",
                send_triggered=True,
                status_detail="message delivery was confirmed in the thread",
                evidence_source="thread_message_visible",
            )
        )

        with (
            patch.object(
                session_manager,
                "_resolve_dm_strategy_plan",
                AsyncMock(
                    return_value=session_manager.DmStrategyPlan(
                        ordered=("story_reply", "profile_message"),
                        has_active_story=True,
                    )
                ),
            ),
            patch.object(
                session_manager,
                "open_local_account_feed",
                AsyncMock(return_value={"ok": True, "handle": handle}),
            ),
            patch.object(session_manager, "_try_send_dm_via_story_reply", story_strategy),
            patch.object(session_manager, "_try_send_dm_via_profile_message_button", profile_strategy),
            patch.object(session_manager, "_classify_dm_failure_page_state", AsyncMock(return_value=None)),
            patch.object(session_manager, "_mark_lead_contacted_locally", AsyncMock(return_value=True)),
            patch.object(session_manager, "close_open_browser", AsyncMock()),
        ):
            result = await session_manager.send_dm(
                {"id": 101, "instagram_username": "sender_one"},
                {"id": "lead-2b", "username": "LeadFallbackProfile"},
                "hola",
                campaign_id="workspace-1",
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["strategy"], "profile_message")
        story_strategy.assert_awaited_once()
        profile_strategy.assert_awaited_once()

    async def test_send_dm_keeps_pending_confirmation_without_fallback_after_unconfirmed_send(self) -> None:
        handle = SimpleNamespace(page=SimpleNamespace(url="https://www.instagram.com/direct/t/123/"))
        primary_strategy = AsyncMock(
            return_value=session_manager._build_dm_strategy_attempt_result(
                status="sent_unconfirmed",
                send_triggered=True,
                status_detail="message was submitted but only weak UI evidence was observed (composer_cleared)",
                evidence_source="post_send_audit",
            )
        )
        fallback_strategy = AsyncMock()

        with (
            patch.object(
                session_manager,
                "_resolve_dm_strategy_plan",
                AsyncMock(
                    return_value=session_manager.DmStrategyPlan(
                        ordered=("story_reply", "profile_message"),
                        has_active_story=True,
                    )
                ),
            ),
            patch.object(
                session_manager,
                "open_local_account_feed",
                AsyncMock(return_value={"ok": True, "handle": handle}),
            ),
            patch.object(session_manager, "_try_send_dm_via_story_reply", primary_strategy),
            patch.object(session_manager, "_try_send_dm_via_profile_message_button", fallback_strategy),
            patch.object(session_manager, "close_open_browser", AsyncMock()),
        ):
            result = await session_manager.send_dm(
                {"id": 101, "instagram_username": "sender_one"},
                {"id": "lead-3", "username": "LeadPending"},
                "hola",
                campaign_id="workspace-1",
            )

        attempt = await database.get_campaign_dm_attempt(
            "workspace-1",
            "101",
            "LeadPending",
            lead_id="lead-3",
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome_type"], "pending_confirmation")
        self.assertIsNotNone(attempt)
        self.assertEqual(attempt["status"], "pending_confirmation")
        self.assertEqual(attempt["selected_strategy"], "story_reply")
        fallback_strategy.assert_not_called()

    async def test_send_dm_never_fallbacks_after_attempt_started_even_if_strategy_returns_pre_send_failed(self) -> None:
        handle = SimpleNamespace(page=SimpleNamespace(url="https://www.instagram.com/direct/t/123/"))

        async def _commit_then_fail(*args, **kwargs):
            await kwargs["on_send_committed"]()
            return session_manager._build_dm_strategy_attempt_result(
                status="pre_send_failed",
                send_triggered=True,
                status_detail="strategy lost the DOM right after pressing Enter",
                evidence_source="strategy_runtime",
            )

        fallback_strategy = AsyncMock()

        with (
            patch.object(
                session_manager,
                "_resolve_dm_strategy_plan",
                AsyncMock(
                    return_value=session_manager.DmStrategyPlan(
                        ordered=("story_reply", "profile_message"),
                        has_active_story=True,
                    )
                ),
            ),
            patch.object(
                session_manager,
                "open_local_account_feed",
                AsyncMock(return_value={"ok": True, "handle": handle}),
            ),
            patch.object(
                session_manager,
                "_try_send_dm_via_story_reply",
                AsyncMock(side_effect=_commit_then_fail),
            ),
            patch.object(session_manager, "_try_send_dm_via_profile_message_button", fallback_strategy),
            patch.object(session_manager, "close_open_browser", AsyncMock()),
        ):
            result = await session_manager.send_dm(
                {"id": 101, "instagram_username": "sender_one"},
                {"id": "lead-4", "username": "LeadCommitted"},
                "hola",
                campaign_id="workspace-1",
            )

        attempt = await database.get_campaign_dm_attempt(
            "workspace-1",
            "101",
            "LeadCommitted",
            lead_id="lead-4",
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome_type"], "pending_confirmation")
        self.assertIsNotNone(attempt)
        self.assertEqual(attempt["status"], "pending_confirmation")
        fallback_strategy.assert_not_called()

    async def test_story_viewer_message_only_uses_reply_textbox(self) -> None:
        page = SimpleNamespace()
        composer_result = session_manager._build_dm_strategy_attempt_result(
            status="pre_send_failed",
            status_detail="message composer was not visible",
        )

        with (
            patch.object(session_manager, "_reveal_story_viewer_controls", AsyncMock()),
            patch.object(
                session_manager,
                "_send_message_with_visible_composer",
                AsyncMock(return_value=composer_result),
            ) as send_with_composer,
            patch.object(session_manager, "_click_first_visible", AsyncMock()) as click_first_visible,
        ):
            result = await session_manager._try_send_story_viewer_message(
                page,
                message="hola",
            )

        self.assertEqual(result["status"], "pre_send_failed")
        send_with_composer.assert_awaited_once()
        self.assertTrue(send_with_composer.await_args.kwargs["accept_submit_as_confirmation"])
        click_first_visible.assert_not_called()

    async def test_send_message_with_visible_composer_treats_unsent_text_as_pre_send_failure(self) -> None:
        page = SimpleNamespace(
            keyboard=SimpleNamespace(press=AsyncMock()),
            wait_for_timeout=AsyncMock(),
        )
        composer = SimpleNamespace(click=AsyncMock())

        with (
            patch.object(
                session_manager,
                "_wait_for_visible_selector_match",
                AsyncMock(return_value=(composer, "div[role='textbox']")),
            ),
            patch.object(session_manager, "_type_text_humanly", AsyncMock()),
            patch.object(
                session_manager,
                "_message_remains_in_composer_after_submit",
                AsyncMock(return_value=True),
            ),
            patch.object(session_manager, "_verify_message_delivery_after_attempt", AsyncMock()),
        ):
            result = await session_manager._send_message_with_visible_composer(
                page,
                message="hola",
                composer_selectors=["div[role='textbox']"],
            )

        self.assertEqual(result["status"], "pre_send_failed")
        self.assertEqual(
            result["status_detail"],
            "message remained in the composer after the submit attempt",
        )

    async def test_send_message_with_visible_composer_can_accept_story_submit_as_confirmed(self) -> None:
        page = SimpleNamespace(
            keyboard=SimpleNamespace(press=AsyncMock()),
            wait_for_timeout=AsyncMock(),
        )
        composer = SimpleNamespace(click=AsyncMock())
        on_send_committed = AsyncMock()

        with (
            patch.object(
                session_manager,
                "_wait_for_visible_selector_match",
                AsyncMock(return_value=(composer, "div[role='textbox']")),
            ),
            patch.object(session_manager, "_type_text_humanly", AsyncMock()),
            patch.object(
                session_manager,
                "_message_remains_in_composer_after_submit",
                AsyncMock(return_value=False),
            ),
            patch.object(session_manager, "_verify_message_delivery_after_attempt", AsyncMock()) as verify_mock,
        ):
            result = await session_manager._send_message_with_visible_composer(
                page,
                message="hola",
                composer_selectors=["div[role='textbox']"],
                on_send_committed=on_send_committed,
                accept_submit_as_confirmation=True,
            )

        self.assertEqual(result["status"], "sent_confirmed")
        self.assertTrue(result["send_triggered"])
        self.assertEqual(result["evidence_source"], "story_reply_composer_cleared")
        on_send_committed.assert_awaited_once()
        verify_mock.assert_not_awaited()


class CampaignRunnerHealthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.original_database_file = database.DATABASE_FILE
        database.DATABASE_FILE = Path(self.tempdir.name) / "instacli-runner-test.db"
        await database.init_db()

    async def asyncTearDown(self) -> None:
        database.DATABASE_FILE = self.original_database_file
        self.tempdir.cleanup()

    async def test_resolve_runtime_accounts_skips_cooldowns_and_orders_by_health(self) -> None:
        runner = campaign_runner.CampaignRunner()
        local_rows = [
            {"id": 1, "instagram_username": "cooling", "profile_exists": True},
            {"id": 2, "instagram_username": "lowhealth", "profile_exists": True},
            {"id": 3, "instagram_username": "highhealth", "profile_exists": True},
        ]
        runtime_rows = {
            1: _runtime_account(
                1,
                "cooling",
                health_score=70,
                in_cooldown=True,
                cooldown_reason="dm_thread_softban",
                cooldown_remaining_seconds=7200,
            ),
            2: _runtime_account(2, "lowhealth", health_score=45),
            3: _runtime_account(3, "highhealth", health_score=92),
        }

        with (
            patch.object(campaign_runner.metadata, "list_local_accounts", AsyncMock(return_value=local_rows)),
            patch.object(
                campaign_runner.metadata,
                "get_local_account_runtime",
                AsyncMock(side_effect=lambda account_id: runtime_rows[account_id]),
            ),
        ):
            resolved = await runner._resolve_runtime_accounts([])

        self.assertEqual(
            [account["instagram_username"] for account in resolved],
            ["highhealth", "lowhealth"],
        )

    async def test_resolve_runtime_accounts_skips_missing_profiles(self) -> None:
        runner = campaign_runner.CampaignRunner()
        local_rows = [
            {"id": 1, "instagram_username": "missing_profile", "profile_exists": False, "profile_status": "missing"},
            {"id": 2, "instagram_username": "ready_profile", "profile_exists": True, "profile_status": "ok"},
        ]
        runtime_rows = {
            2: _runtime_account(2, "ready_profile", health_score=90),
        }

        with (
            patch.object(campaign_runner.metadata, "list_local_accounts", AsyncMock(return_value=local_rows)),
            patch.object(
                campaign_runner.metadata,
                "get_local_account_runtime",
                AsyncMock(side_effect=lambda account_id: runtime_rows[account_id]),
            ) as runtime_mock,
        ):
            resolved = await runner._resolve_runtime_accounts([])

        self.assertEqual([account["instagram_username"] for account in resolved], ["ready_profile"])
        runtime_mock.assert_awaited_once_with(2)

    async def test_open_browser_lock_does_not_cover_session_validation(self) -> None:
        runner = campaign_runner.CampaignRunner()
        worker_slot = campaign_runner.WorkerSlot(worker_id=1, capacity=2)
        validation_started = asyncio.Event()
        second_launch_started = asyncio.Event()

        async def launch_browser(account: dict, *, progress=None) -> dict:
            if account["id"] == 2 and validation_started.is_set():
                second_launch_started.set()
            return {
                "ok": True,
                "handle": SimpleNamespace(account_id=account["id"]),
                "created_handle": True,
                "profile_path": f"profile-{account['id']}",
            }

        async def validate_session(account: dict, handle: object, **_: object) -> dict:
            if account["id"] == 1:
                validation_started.set()
                await asyncio.wait_for(second_launch_started.wait(), timeout=1)
            return {
                "ok": True,
                "status": "connected",
                "status_detail": "feed opened",
                "handle": handle,
            }

        with (
            patch.object(
                campaign_runner.session_manager,
                "launch_local_account_browser",
                AsyncMock(side_effect=launch_browser),
            ),
            patch.object(
                campaign_runner.session_manager,
                "validate_open_account_session",
                AsyncMock(side_effect=validate_session),
            ),
            patch.object(campaign_runner.random, "uniform", return_value=0.0),
        ):
            first = asyncio.create_task(
                runner._open_browser_for_account(
                    worker_slot,
                    1,
                    {"id": 1, "instagram_username": "first"},
                )
            )
            await asyncio.wait_for(validation_started.wait(), timeout=1)
            second = asyncio.create_task(
                runner._open_browser_for_account(
                    worker_slot,
                    2,
                    {"id": 2, "instagram_username": "second"},
                )
            )
            first_result, second_result = await asyncio.gather(first, second)

        self.assertTrue(first_result["ok"])
        self.assertTrue(second_result["ok"])
        self.assertTrue(second_launch_started.is_set())

    async def test_navigation_failures_reject_lead_and_do_not_disconnect_account(self) -> None:
        created = await database.create_local_account(
            {
                "username": "runner_retry",
                "password": "secret",
            }
        )
        account_id = int(created["id"])
        runner = campaign_runner.CampaignRunner()
        runner.is_running = True
        runner.templates = ["hola {{username}}"]
        runner.messages_per_account = 1
        runner.delay_min = 0
        runner.delay_max = 0
        runner._pending_leads = deque([{"id": "lead-1", "username": "lead_retry"}])

        account = {
            "id": account_id,
            "instagram_username": "runner_retry",
            "health_score": database.DEFAULT_ACCOUNT_HEALTH_SCORE,
            "restriction_count": 0,
            "status_detail": "",
            "cooldown_until": None,
        }
        worker_slot = campaign_runner.WorkerSlot(worker_id=1, capacity=1)
        send_dm_result = {
            "ok": False,
            "outcome_type": "navigation_failure",
            "error_code": "strategy_timeout",
            "status_detail": "DM strategy profile_message timed out",
            "strategy": "profile_message",
        }

        with (
            patch.object(
                campaign_runner.session_manager,
                "send_dm",
                AsyncMock(return_value=send_dm_result),
            ),
            patch.object(
                runner,
                "_open_browser_for_account",
                AsyncMock(
                    return_value={
                        "ok": True,
                        "status": "connected",
                        "status_detail": "feed opened",
                        "handle": object(),
                    }
                ),
            ),
            patch.object(runner, "_mark_lead_rejected", AsyncMock(return_value=True)) as reject_mock,
            patch.object(runner, "_close_browser_for_state", AsyncMock()),
            patch.object(campaign_runner.random, "uniform", return_value=0.0),
        ):
            await runner._run_account_in_slot(worker_slot, 1, account)

        account_row = await database.get_local_account_record(account_id)
        self.assertEqual(account_row["login_status"], "connected")
        self.assertEqual(len(runner._pending_leads), 0)
        reject_mock.assert_awaited_once_with(
            {"id": "lead-1", "username": "lead_retry"},
            reason="DM strategy profile_message timed out",
        )

    async def test_pending_confirmation_does_not_requeue_lead_and_records_event(self) -> None:
        created = await database.create_local_account(
            {
                "username": "runner_pending",
                "password": "secret",
            }
        )
        account_id = int(created["id"])
        runner = campaign_runner.CampaignRunner()
        runner.is_running = True
        runner.workspace_owner_id = "workspace-1"
        runner.templates = ["hola {{username}}"]
        runner.messages_per_account = 1
        runner.delay_min = 0
        runner.delay_max = 0
        runner._pending_leads = deque([{"id": "lead-1", "username": "lead_pending"}])

        account = {
            "id": account_id,
            "instagram_username": "runner_pending",
            "health_score": database.DEFAULT_ACCOUNT_HEALTH_SCORE,
            "restriction_count": 0,
            "status_detail": "",
            "cooldown_until": None,
        }
        worker_slot = campaign_runner.WorkerSlot(worker_id=1, capacity=1)

        with (
            patch.object(
                campaign_runner.session_manager,
                "send_dm",
                AsyncMock(
                    return_value={
                        "ok": False,
                        "outcome_type": "pending_confirmation",
                        "error_code": "pending_confirmation",
                        "status_detail": "message was submitted but Instagram did not confirm it visually",
                        "strategy": "story_reply",
                        "failure_class": "pending_confirmation",
                        "evidence_source": "post_send_verification",
                        "current_url": "https://www.instagram.com/direct/t/123/",
                        "consume_quota": True,
                    }
                ),
            ),
            patch.object(
                runner,
                "_open_browser_for_account",
                AsyncMock(
                    return_value={
                        "ok": True,
                        "status": "connected",
                        "status_detail": "feed opened",
                        "handle": object(),
                    }
                ),
            ),
            patch.object(runner, "_close_browser_for_state", AsyncMock()),
            patch.object(campaign_runner.random, "uniform", return_value=0.0),
        ):
            await runner._run_account_in_slot(worker_slot, 1, account)

        self.assertEqual(len(runner._pending_leads), 0)
        snapshot = runner.get_daily_dm_activity_snapshot()
        self.assertEqual(snapshot["messagesSentToday"], 0)
        self.assertEqual(snapshot["messagesFailedToday"], 0)
        self.assertTrue(any(event["status"] == "pending_confirmation" for event in snapshot["events"]))

    async def test_inter_message_delay_uses_idle_browsing_when_browser_is_open(self) -> None:
        runner = campaign_runner.CampaignRunner()
        state = campaign_runner.WorkerAccountState(
            account={"id": 101, "instagram_username": "runner_idle"},
            slot_number=1,
            browser_handle=SimpleNamespace(page=object()),
        )

        with patch.object(
            campaign_runner.instagram_idle,
            "browse_during_delay",
            AsyncMock(
                return_value={
                    "ok": True,
                    "surface": "reels",
                    "elapsed_seconds": 12.0,
                    "status_detail": "delay consumed while browsing reels",
                }
            ),
        ) as browse_mock:
            await runner._consume_inter_message_delay(
                state,
                account_handle="runner_idle",
                delay_seconds=12.0,
            )

        browse_mock.assert_awaited_once()

    async def test_pending_confirmation_still_consumes_post_dm_delay(self) -> None:
        created = await database.create_local_account(
            {
                "username": "runner_pending_delay",
                "password": "secret",
            }
        )
        account_id = int(created["id"])
        runner = campaign_runner.CampaignRunner()
        runner.is_running = True
        runner.workspace_owner_id = "workspace-1"
        runner.templates = ["hola {{username}}"]
        runner.messages_per_account = 2
        runner.delay_min = 5
        runner.delay_max = 5
        runner._pending_leads = deque([{"id": "lead-1", "username": "lead_pending_delay"}])

        account = {
            "id": account_id,
            "instagram_username": "runner_pending_delay",
            "health_score": database.DEFAULT_ACCOUNT_HEALTH_SCORE,
            "restriction_count": 0,
            "status_detail": "",
            "cooldown_until": None,
        }
        worker_slot = campaign_runner.WorkerSlot(worker_id=1, capacity=1)

        with (
            patch.object(
                campaign_runner.session_manager,
                "send_dm",
                AsyncMock(
                    return_value={
                        "ok": False,
                        "outcome_type": "pending_confirmation",
                        "error_code": "pending_confirmation",
                        "status_detail": "message was submitted but Instagram did not confirm it visually",
                        "strategy": "story_reply",
                        "failure_class": "pending_confirmation",
                        "evidence_source": "post_send_verification",
                        "current_url": "https://www.instagram.com/direct/t/123/",
                        "consume_quota": True,
                    }
                ),
            ),
            patch.object(
                runner,
                "_open_browser_for_account",
                AsyncMock(
                    return_value={
                        "ok": True,
                        "status": "connected",
                        "status_detail": "feed opened",
                        "handle": object(),
                    }
                ),
            ),
            patch.object(runner, "_close_browser_for_state", AsyncMock()),
            patch.object(runner, "_consume_inter_message_delay", AsyncMock()) as delay_mock,
        ):
            await runner._run_account_in_slot(worker_slot, 1, account)

        delay_mock.assert_awaited_once()

    async def test_successful_last_dm_consumes_post_dm_delay_before_finishing(self) -> None:
        created = await database.create_local_account(
            {
                "username": "runner_success_delay",
                "password": "secret",
            }
        )
        account_id = int(created["id"])
        runner = campaign_runner.CampaignRunner()
        runner.is_running = True
        runner.workspace_owner_id = "workspace-1"
        runner.templates = ["hola {{username}}"]
        runner.messages_per_account = 1
        runner.delay_min = 5
        runner.delay_max = 5
        runner._pending_leads = deque([{"id": "lead-1", "username": "lead_success_delay"}])

        account = {
            "id": account_id,
            "instagram_username": "runner_success_delay",
            "health_score": database.DEFAULT_ACCOUNT_HEALTH_SCORE,
            "restriction_count": 0,
            "status_detail": "",
            "cooldown_until": None,
        }
        worker_slot = campaign_runner.WorkerSlot(worker_id=1, capacity=1)

        with (
            patch.object(
                campaign_runner.session_manager,
                "send_dm",
                AsyncMock(
                    return_value={
                        "ok": True,
                        "outcome_type": "success",
                        "status_detail": "message delivered",
                        "strategy": "profile_message",
                        "consume_quota": True,
                    }
                ),
            ),
            patch.object(
                runner,
                "_open_browser_for_account",
                AsyncMock(
                    return_value={
                        "ok": True,
                        "status": "connected",
                        "status_detail": "feed opened",
                        "handle": object(),
                    }
                ),
            ),
            patch.object(runner, "_close_browser_for_state", AsyncMock()),
            patch.object(runner, "_consume_inter_message_delay", AsyncMock()) as delay_mock,
        ):
            await runner._run_account_in_slot(worker_slot, 1, account)

        delay_mock.assert_awaited_once()


class InstagramIdleDelayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.original_database_file = database.DATABASE_FILE
        database.DATABASE_FILE = Path(self.tempdir.name) / "instacli-idle-test.db"
        await database.init_db()

    async def asyncTearDown(self) -> None:
        database.DATABASE_FILE = self.original_database_file
        self.tempdir.cleanup()

    async def test_browse_during_delay_falls_back_to_feed_when_reels_navigation_fails(self) -> None:
        page = SimpleNamespace(
            url="https://www.instagram.com/direct/inbox/",
            goto=AsyncMock(side_effect=[RuntimeError("reels failed"), None]),
            bring_to_front=AsyncMock(),
        )

        with (
            patch.object(instagram_idle, "_build_idle_surface_attempts", return_value=[
                ("reels", instagram_idle.REELS_URL),
                ("feed", instagram_idle.FEED_URL),
            ]),
            patch.object(instagram_idle, "_dismiss_prompts", AsyncMock()),
            patch.object(instagram_idle, "_consume_reels_delay", AsyncMock()) as reels_mock,
            patch.object(instagram_idle, "_consume_feed_delay", AsyncMock()) as feed_mock,
        ):
            result = await instagram_idle.browse_during_delay(page, 5.0)

        self.assertTrue(result["ok"])
        self.assertEqual(result["surface"], "feed")
        reels_mock.assert_not_called()
        feed_mock.assert_awaited_once()

    async def test_soft_cooldown_preserves_connected_login_status(self) -> None:
        created = await database.create_local_account(
            {
                "username": "runner_soft_cooldown",
                "password": "secret",
            }
        )
        account_id = int(created["id"])
        await database.set_local_account_execution_state(
            account_id,
            login_status="connected",
            status_detail="feed opened",
        )
        runner = campaign_runner.CampaignRunner()
        state = campaign_runner.WorkerAccountState(
            account={
                "id": account_id,
                "instagram_username": "runner_soft_cooldown",
                "login_status": "connected",
                "health_score": database.DEFAULT_ACCOUNT_HEALTH_SCORE,
                "restriction_count": 0,
                "status_detail": "",
                "cooldown_until": None,
            },
            slot_number=1,
        )

        await runner._apply_account_cooldown(
            state,
            kind="soft_restriction",
            status_detail="something went wrong in the thread",
            strategy="profile_message",
            worker_id=1,
            slot_number=1,
            failure_class="ambiguous_failure",
            evidence_source="direct_thread_error",
            current_url="https://www.instagram.com/direct/t/123/",
            lead_username="lead_soft",
        )

        account_row = await database.get_local_account_record(account_id)
        self.assertEqual(account_row["login_status"], "connected")
        self.assertEqual(state.status, "cooldown")
        self.assertEqual(account_row["status_detail"], "something went wrong in the thread")

    async def test_hard_challenge_sets_login_status_to_challenge(self) -> None:
        created = await database.create_local_account(
            {
                "username": "runner_hard_challenge",
                "password": "secret",
            }
        )
        account_id = int(created["id"])
        await database.set_local_account_execution_state(
            account_id,
            login_status="connected",
            status_detail="feed opened",
        )
        runner = campaign_runner.CampaignRunner()
        state = campaign_runner.WorkerAccountState(
            account={
                "id": account_id,
                "instagram_username": "runner_hard_challenge",
                "login_status": "connected",
                "health_score": database.DEFAULT_ACCOUNT_HEALTH_SCORE,
                "restriction_count": 0,
                "status_detail": "",
                "cooldown_until": None,
            },
            slot_number=1,
        )

        await runner._apply_account_cooldown(
            state,
            kind="challenge",
            status_detail="challenge detected",
            strategy="profile_message",
            worker_id=1,
            slot_number=1,
            failure_class="session_challenge",
            evidence_source="page_state",
            current_url="https://www.instagram.com/challenge/",
            lead_username="lead_hard",
        )

        account_row = await database.get_local_account_record(account_id)
        self.assertEqual(account_row["login_status"], "challenge")
        self.assertEqual(state.status, "cooldown")

    async def test_daily_dm_events_store_failure_evidence_metadata(self) -> None:
        runner = campaign_runner.CampaignRunner()
        runner._record_daily_dm_event(
            {
                "id": 7,
                "instagram_username": "daily_runner",
                "client_user_id": "owner-1",
            },
            "lead_daily",
            status="failed",
            failure_detail="DM strategy profile_message timed out",
            failure_class="navigation_failure",
            evidence_source="strategy_runtime",
            current_url="https://www.instagram.com/direct/inbox/",
            strategy="profile_message",
        )

        with sqlite3.connect(database.DATABASE_FILE) as db:
            row = db.execute(
                """
                SELECT failure_class, evidence_source, current_url, strategy
                FROM daily_dm_events
                ORDER BY id DESC
                LIMIT 1
                """
            ).fetchone()

        self.assertEqual(
            row,
            (
                "navigation_failure",
                "strategy_runtime",
                "https://www.instagram.com/direct/inbox/",
                "profile_message",
            ),
        )


if __name__ == "__main__":
    unittest.main()
