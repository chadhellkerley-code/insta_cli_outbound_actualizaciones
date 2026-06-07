"""
Playwright helpers for the local execution worker.

Campaign delivery is still intentionally out of scope here, but the Accounts
module now uses this file for real visible-browser login and "open account"
execution against the user's local runtime.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import pathlib
import random
import re
import subprocess
import struct
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

import psutil
from playwright.async_api import (
    BrowserContext,
    Page,
    Playwright,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

from . import browser_stealth
from .account_readiness import build_expected_browser_fingerprint
from . import database
from .dm_strategy import (
    DM_CONTACT_METHOD_ROTATION,
    DmStrategyPlan,
    available_dm_contact_methods as _available_dm_contact_methods,
    build_dm_strategy_plan,
    build_unknown_dm_strategy_plan,
    reset_dm_contact_method_rotation,
)
from .proxy_check import ProxyConnectivityError, parse_proxy_endpoint, verify_proxy_connectivity
from .runtime_policy import (
    normalize_desktop_user_agent,
    normalize_spanish_locale,
    resolve_runtime_timezone_id,
)


LOGGER = logging.getLogger(__name__)

LOGIN_URL = "https://www.instagram.com/accounts/login/"
INBOX_URL = "https://www.instagram.com/direct/inbox/"
FEED_URL = "https://www.instagram.com/"
PROFILE_EDIT_URL = "https://www.instagram.com/accounts/edit/"
INSTAGRAM_HOST = "www.instagram.com"
LOGIN_DELAY_MIN_MS = 500
LOGIN_DELAY_MAX_MS = 1450
STORY_REPLY_POST_SEND_SETTLE_MIN_MS = 1_500
STORY_REPLY_POST_SEND_SETTLE_MAX_MS = 3_500
LOGIN_TIMEOUT_MS = 45_000
FEED_NAVIGATION_TIMEOUT_MS = 45_000
OPEN_ACCOUNT_VISUAL_VALIDATION_TIMEOUT_SECONDS = 15
LOGIN_FIELD_TIMEOUT_MS = 12_000
POST_SUBMIT_TIMEOUT_SECONDS = 15
BROWSER_LAUNCH_TIMEOUT_SECONDS = 35
FEED_OPEN_ATTEMPTS = 2
INTERMEDIATE_PAGE_RECOVERY_ATTEMPTS = 2
INBOX_VERIFY_TIMEOUT_SECONDS = 20
STEP_POLL_INTERVAL_MS = 500
MAX_LOGIN_ATTEMPTS = 3
PROFILE_LOCK_FILENAMES = ("SingletonLock", "SingletonCookie", "SingletonSocket")
PROFILE_RELEASE_WAIT_SECONDS = 15.0
PROFILE_RELEASE_AFTER_BROWSER_CLOSE_WAIT_SECONDS = 30.0
PROFILE_RELEASE_POLL_INTERVAL_SECONDS = 0.5
BROWSER_CLOSE_POLL_INTERVAL_SECONDS = 1.0
BROWSER_CLOSE_WAIT_TIMEOUT_SECONDS = 15 * 60.0
PROFILE_IN_USE_ERROR_HINTS = (
    "user data directory is already in use",
    "profile appears to be in use",
    "failed to create a processsingleton",
    "processsingleton",
    "singletonlock",
    "profile is in use",
)
BASE_DIR = pathlib.Path(os.getenv("INSTA_CLI_BASE") or pathlib.Path(__file__).resolve().parent.parent).resolve()
SESSIONS_DIR = BASE_DIR / "profiles"
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
CHROME_LAUNCH_ARGS = [
    "--no-default-browser-check",
    "--no-first-run",
]
DEFAULT_DESKTOP_WINDOW_WIDTH = 1366
DEFAULT_DESKTOP_WINDOW_HEIGHT = 900
PLAYWRIGHT_DEFAULT_ARGS_TO_IGNORE = [
    "--disable-field-trial-config",
    "--disable-background-networking",
    "--enable-features=NetworkService,NetworkServiceInProcess",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-back-forward-cache",
    "--disable-breakpad",
    "--disable-client-side-phishing-detection",
    "--disable-component-extensions-with-background-pages",
    "--disable-component-update",
    "--disable-default-apps",
    "--disable-dev-shm-usage",
    "--disable-features=ImprovedCookieControls,LazyFrameLoading,GlobalMediaControls,DestroyProfileOnBrowserClose,MediaRouter,DialMediaRouteProvider,AcceptCHFrame,AutoExpandDetailsElement,CertificateTransparencyComponentUpdater,AvoidUnnecessaryBeforeUnloadCheckSync,Translate,HttpsUpgrades,PaintHolding",
    "--allow-pre-commit-input",
    "--disable-hang-monitor",
    "--disable-ipc-flooding-protection",
    "--disable-popup-blocking",
    "--disable-prompt-on-repost",
    "--disable-renderer-backgrounding",
    "--force-color-profile=srgb",
    "--metrics-recording-only",
    "--password-store=basic",
    "--use-mock-keychain",
    "--no-service-autorun",
    "--export-tagged-pdf",
    "--disable-search-engine-choice-screen",
    "--no-sandbox",
]

LOGIN_USERNAME_SELECTORS = [
    "form:has(input[type='password']) input[name='username']",
    "form:has(input[type='password']) input[autocomplete='username']",
    "form:has(input[type='password']) input[aria-label='Phone number, username, or email']",
    "form:has(input[type='password']) input[aria-label*='phone number' i]",
    "form:has(input[type='password']) input[aria-label*='username' i]",
    "form:has(input[type='password']) input[aria-label*='email' i]",
    "form:has(input[type='password']) input[placeholder='Phone number, username, or email']",
    "form:has(input[type='password']) input[placeholder*='phone number' i]",
    "form:has(input[type='password']) input[placeholder*='username' i]",
    "form:has(input[type='password']) input[placeholder*='email' i]",
    "form:has(input[type='password']) input[type='text']",
    "form:has(input[type='password']) input[type='email']",
    "form:has(input[type='password']) input[type='tel']",
    "form:has(input[type='password']) input:not([type])",
    "input[name='username']",
    "input[autocomplete='username']",
    "input[aria-label='Phone number, username, or email']",
    "input[aria-label*='phone number' i]",
    "input[aria-label*='username' i]",
    "input[aria-label*='email' i]",
    "input[placeholder='Phone number, username, or email']",
    "input[placeholder*='phone number' i]",
    "input[placeholder*='username' i]",
    "input[placeholder*='email' i]",
]
LOGIN_PASSWORD_SELECTORS = [
    "form input[name='password']",
    "form input[autocomplete='current-password']",
    "form input[type='password']",
    "input[name='password']",
    "input[autocomplete='current-password']",
    "input[type='password']",
]
LOGIN_SUBMIT_SELECTORS = [
    "button[type='submit']",
    "button:has-text('Log in')",
    "button:has-text('Log In')",
]
LOGIN_ENTRY_SELECTORS = [
    "a[href='/accounts/login/']",
    "a[href*='/accounts/login']",
    "button:has-text('Iniciar sesi')",
    "a:has-text('Iniciar sesi')",
    "div[role='button']:has-text('Iniciar sesi')",
    "button:has-text('Log in')",
    "a:has-text('Log in')",
    "div[role='button']:has-text('Log in')",
]
TWO_FACTOR_INPUT_SELECTORS = [
    "input[name='verificationCode']",
    "input[name='verification_code']",
    "input[autocomplete='one-time-code']",
    "input[aria-label*='code' i]",
    "input[placeholder*='code' i]",
    "input[inputmode='numeric']",
]
TWO_FACTOR_SUBMIT_SELECTORS = [
    "form button:has-text('Confirm')",
    "form button:has-text('Continue')",
    "form button:has-text('Next')",
    "form button:has-text('Verify')",
    "form div[role='button']:has-text('Confirm')",
    "form div[role='button']:has-text('Continue')",
    "form div[role='button']:has-text('Next')",
    "form div[role='button']:has-text('Verify')",
    "form button[type='submit']",
    "button:has-text('Confirm')",
    "button:has-text('Continue')",
    "button:has-text('Next')",
    "button:has-text('Verify')",
    "div[role='button']:has-text('Confirm')",
    "div[role='button']:has-text('Continue')",
    "div[role='button']:has-text('Next')",
    "div[role='button']:has-text('Verify')",
    "button[type='submit']",
]
DISMISS_BUTTON_SELECTORS = [
    "button:has-text('Ahora no')",
    "button:has-text('Not Now')",
    "button:has-text('Not now')",
    "button:has-text('Guardar info')",
    "button:has-text('Guardar información')",
    "button:has-text('Save info')",
    "button:has-text('Cancel')",
    "button:has-text('Cancelar')",
]
INBOX_READY_SELECTORS = [
    "a[href='/direct/new/']",
    "a[href='/direct/inbox/']",
    "button[aria-label*='Nuevo mensaje' i]",
    "div[role='button'][aria-label*='Nuevo mensaje' i]",
    "button[aria-label*='New message' i]",
    "div[role='button'][aria-label*='New message' i]",
    "button:has(svg[aria-label='Nuevo mensaje'])",
    "div[role='button']:has(svg[aria-label='Nuevo mensaje'])",
    "a:has(svg[aria-label='Nuevo mensaje'])",
    "button:has(svg[aria-label='New message'])",
    "div[role='button']:has(svg[aria-label='New message'])",
    "a:has(svg[aria-label='New message'])",
    "svg[aria-label='New message']",
    "svg[aria-label='Nuevo mensaje']",
    "div[role='textbox'][contenteditable='true']",
    "input[name='queryBox']",
]
CHAT_COMPOSER_SELECTORS = [
    "div[role='textbox']",
    "div[contenteditable='true'][data-lexical-editor='true']",
    "textarea[placeholder*='Message' i]",
    "textarea[placeholder*='Mensaje' i]",
    "div[placeholder*='Message' i]",
    "div[placeholder*='Mensaje' i]",
    "div[role='textbox'][aria-label*='Message' i]",
    "div[role='textbox'][aria-label*='Mensaje' i]",
    "div[contenteditable='true'][aria-label*='Message' i]",
    "div[contenteditable='true'][aria-label*='Mensaje' i]",
]
PROFILE_MESSAGE_BUTTON_SELECTORS = [
    "main header button[aria-label*='Mensaje' i]",
    "main header div[role='button'][aria-label*='Mensaje' i]",
    "main header a[aria-label*='Mensaje' i]",
    "main header button[aria-label*='Message' i]",
    "main header div[role='button'][aria-label*='Message' i]",
    "main header a[aria-label*='Message' i]",
    "main header button:has-text('Mensaje')",
    "main header div[role='button']:has-text('Mensaje')",
    "main header a:has-text('Mensaje')",
    "main header button:has-text('Enviar mensaje')",
    "main header div[role='button']:has-text('Enviar mensaje')",
    "main header a:has-text('Enviar mensaje')",
    "main header button:has-text('Message')",
    "main header div[role='button']:has-text('Message')",
    "main header a:has-text('Message')",
    "main header button:has-text('Send message')",
    "main header div[role='button']:has-text('Send message')",
    "main header a:has-text('Send message')",
    "header button[aria-label*='Mensaje' i]",
    "header div[role='button'][aria-label*='Mensaje' i]",
    "header a[aria-label*='Mensaje' i]",
    "header button[aria-label*='Message' i]",
    "header div[role='button'][aria-label*='Message' i]",
    "header a[aria-label*='Message' i]",
    "header button:has-text('Mensaje')",
    "header div[role='button']:has-text('Mensaje')",
    "header a:has-text('Mensaje')",
    "header button:has-text('Enviar mensaje')",
    "header div[role='button']:has-text('Enviar mensaje')",
    "header a:has-text('Enviar mensaje')",
    "header button:has-text('Message')",
    "header div[role='button']:has-text('Message')",
    "header a:has-text('Message')",
    "header button:has-text('Send message')",
    "header div[role='button']:has-text('Send message')",
    "header a:has-text('Send message')",
]
PROFILE_OPTIONS_BUTTON_SELECTORS = [
    "main header button[aria-label*='More options' i]",
    "main header div[role='button'][aria-label*='More options' i]",
    "main header button[aria-label*='Mas opciones' i]",
    "main header div[role='button'][aria-label*='Mas opciones' i]",
    "main header button[aria-label*='Más opciones' i]",
    "main header div[role='button'][aria-label*='Más opciones' i]",
    "main header button[aria-label='Opciones']",
    "main header div[role='button'][aria-label='Opciones']",
    "main header button[aria-label='Options']",
    "main header div[role='button'][aria-label='Options']",
    "main header button:has(svg[aria-label='Opciones'])",
    "main header div[role='button']:has(svg[aria-label='Opciones'])",
    "main header button:has(svg[aria-label='Options'])",
    "main header div[role='button']:has(svg[aria-label='Options'])",
    "header button[aria-label*='More options' i]",
    "header div[role='button'][aria-label*='More options' i]",
    "header button[aria-label*='Mas opciones' i]",
    "header div[role='button'][aria-label*='Mas opciones' i]",
    "header button[aria-label*='Más opciones' i]",
    "header div[role='button'][aria-label*='Más opciones' i]",
    "header button[aria-label='Opciones']",
    "header div[role='button'][aria-label='Opciones']",
    "header button[aria-label='Options']",
    "header div[role='button'][aria-label='Options']",
    "header button:has(svg[aria-label='Opciones'])",
    "header div[role='button']:has(svg[aria-label='Opciones'])",
    "header button:has(svg[aria-label='Options'])",
    "header div[role='button']:has(svg[aria-label='Options'])",
]
PROFILE_OPTIONS_MESSAGE_SELECTORS = [
    "[role='menuitem'][aria-label*='Mensaje' i]",
    "[role='menuitem'][aria-label*='Message' i]",
    "[role='menuitem']:has-text('Mensaje')",
    "button:has-text('Mensaje')",
    "div[role='button']:has-text('Mensaje')",
    "a:has-text('Mensaje')",
    "[role='menuitem']:has-text('Enviar mensaje')",
    "button:has-text('Enviar mensaje')",
    "div[role='button']:has-text('Enviar mensaje')",
    "a:has-text('Enviar mensaje')",
    "[role='menuitem']:has-text('Message')",
    "button:has-text('Message')",
    "div[role='button']:has-text('Message')",
    "a:has-text('Message')",
    "[role='menuitem']:has-text('Send message')",
    "button:has-text('Send message')",
    "div[role='button']:has-text('Send message')",
    "a:has-text('Send message')",
    "button:has(svg[aria-label='Mensaje'])",
    "div[role='button']:has(svg[aria-label='Mensaje'])",
    "button:has(svg[aria-label='Message'])",
    "div[role='button']:has(svg[aria-label='Message'])",
]
PROFILE_RELATIONSHIP_BUTTON_SELECTORS = [
    "header button:has-text('Seguir')",
    "header div[role='button']:has-text('Seguir')",
    "header button:has-text('Siguiendo')",
    "header div[role='button']:has-text('Siguiendo')",
    "header button:has-text('Solicitado')",
    "header div[role='button']:has-text('Solicitado')",
    "header button:has-text('Follow')",
    "header div[role='button']:has-text('Follow')",
    "header button:has-text('Following')",
    "header div[role='button']:has-text('Following')",
    "header button:has-text('Requested')",
    "header div[role='button']:has-text('Requested')",
    "button:has-text('Seguir')",
    "div[role='button']:has-text('Seguir')",
    "button:has-text('Siguiendo')",
    "div[role='button']:has-text('Siguiendo')",
    "button:has-text('Solicitado')",
    "div[role='button']:has-text('Solicitado')",
    "button:has-text('Follow')",
    "div[role='button']:has-text('Follow')",
    "button:has-text('Following')",
    "div[role='button']:has-text('Following')",
    "button:has-text('Requested')",
    "div[role='button']:has-text('Requested')",
]
PROFILE_SURFACE_BASE_SELECTORS = [
    "main header img",
    "header img",
    "main img[alt*='profile picture' i]",
    "main img[alt*='foto del perfil' i]",
    "main a[href$='/followers/']",
    "main a[href$='/following/']",
]
PROFILE_EDIT_USERNAME_SELECTORS = [
    "input[name='username']",
    "input[autocomplete='username']",
]
STORY_VIEWER_READY_SELECTORS = [
    "button[aria-label*='Close' i]",
    "div[role='button'][aria-label*='Close' i]",
    "button[aria-label*='Cerrar' i]",
    "div[role='button'][aria-label*='Cerrar' i]",
    "button[aria-label*='Next' i]",
    "div[role='button'][aria-label*='Next' i]",
    "button[aria-label*='Siguiente' i]",
    "div[role='button'][aria-label*='Siguiente' i]",
    "textarea[placeholder*='Reply' i]",
    "textarea[placeholder*='Responde' i]",
    "textarea[placeholder*='Responder' i]",
    "div[contenteditable='true'][aria-label*='Reply' i]",
    "div[contenteditable='true'][aria-label*='Responde' i]",
    "div[contenteditable='true'][aria-label*='Responder' i]",
]
STORY_VIEWER_COMPOSER_SELECTORS = [
    "textarea[placeholder*='Reply' i]",
    "textarea[placeholder*='Responde' i]",
    "textarea[placeholder*='Responder' i]",
    "textarea[aria-label*='Reply' i]",
    "textarea[aria-label*='Responde' i]",
    "textarea[aria-label*='Responder' i]",
    "div[role='textbox'][aria-label*='Reply' i]",
    "div[role='textbox'][aria-label*='Responde' i]",
    "div[role='textbox'][aria-label*='Responder' i]",
    "div[contenteditable='true'][aria-label*='Reply' i]",
    "div[contenteditable='true'][aria-label*='Responde' i]",
    "div[contenteditable='true'][aria-label*='Responder' i]",
]
STORY_NEXT_SELECTORS = [
    "button[aria-label*='Next' i]",
    "div[role='button'][aria-label*='Next' i]",
    "button[aria-label*='Siguiente' i]",
    "div[role='button'][aria-label*='Siguiente' i]",
]
POST_SEND_COMPOSER_SELECTORS = [*CHAT_COMPOSER_SELECTORS, *STORY_VIEWER_COMPOSER_SELECTORS]
DIRECT_THREAD_ERROR_HINTS = (
    "algo no funciona",
    "something went wrong",
    "error técnico",
    "technical error",
)
BLOCKED_URL_HINTS = {
    "captcha": "captcha detected",
    "recaptcha": "captcha detected",
    "/challenge/": "challenge detected",
    "challenge": "challenge detected",
    "/checkpoint/": "checkpoint detected",
    "checkpoint": "checkpoint detected",
    "suspended": "account suspended",
}
BLOCKED_BODY_HINTS = (
    "challenge required",
    "security checkpoint",
    "captcha",
    "recaptcha",
    "confirm it's you",
    "confirm it is you",
    "your account has been disabled",
    "account has been disabled",
    "account disabled",
    "suspended",
)
NETWORK_REPUTATION_BODY_HINTS = (
    "our systems have detected unusual traffic",
    "nuestros sistemas han detectado trafico inusual",
    "nuestros sistemas han detectado tráfico inusual",
    "trafico inusual procedente de tu red",
    "tráfico inusual procedente de tu red",
    "unusual traffic from your computer network",
    "automated queries",
    "no soy un robot",
    "i'm not a robot",
)
INVALID_CREDENTIAL_HINTS = (
    "incorrect password",
    "password was incorrect",
    "we can't find an account with that username",
    "the username you entered doesn't belong to an account",
    "invalid username",
)
LOGIN_BODY_HINTS = (
    "log in",
    "iniciar sesi",
    "phone number, username, or email",
    "telefono, usuario",
    "usuario o correo",
    "forgot password",
    "forgotten your password",
    "continue with facebook",
    "continuar con facebook",
)
TABLET_APP_BODY_HINTS = (
    "abrir instagram",
    "app para tabletas",
    "experiencia completa con la app",
)
TWO_FACTOR_BODY_HINTS = (
    "two-factor",
    "security code",
    "authentication app",
    "enter the 6-digit code",
    "verification code",
)
INVALID_TWO_FACTOR_HINTS = (
    "incorrect code",
    "check the code",
    "invalid code",
    "enter a valid code",
    "please check the code",
    "the code you entered is incorrect",
    "the code you entered doesn't match",
)
INTERSTITIAL_BODY_HINTS = (
    "allow all cookies",
    "allow essential and optional cookies",
    "allow optional cookies",
    "only allow essential cookies",
    "cookie preferences",
    "save your login info",
    "save login info",
    "turn on notifications",
    "open app",
    "abrir instagram",
    "use the app",
    "app para tabletas",
    "experiencia completa con la app",
    "continue as",
)
TWO_FACTOR_URL_HINTS = (
    "/accounts/login/two_factor",
    "two_factor",
    "two-factor",
)
INBOX_URL_HINT = "/direct/inbox"
POST_LOGIN_URL_HINTS = (
    "/accounts/onetap/",
    "/accounts/one_tap/",
)
INTERMEDIATE_ACCOUNT_URL_HINTS = (
    "/accounts/manage_access/",
    "/accounts/onetap/",
    "/accounts/one_tap/",
)
SAVE_LOGIN_INFO_HINTS = (
    "save your login info",
    "save login info",
)
OPEN_ACCOUNT_FLOW_STATES = {
    "launching_chrome",
    "chrome_ready",
    "navigating_feed",
    "validating_session",
    "opened",
    "needs_login",
    "intermediate_page",
    "failed",
}
OPEN_ACCOUNT_SUCCESS_PAGE_STATES = {"feed", "inbox", "inbox_navigation", "post_login"}
OPEN_ACCOUNT_NEEDS_LOGIN_PAGE_STATES = {
    "login_form",
    "login_navigation",
    "two_factor",
    "disconnected",
}
OPEN_ACCOUNT_INTERMEDIATE_PAGE_STATES = {
    "intermediate_page",
    "unexpected_instagram",
    "interstitial",
    "unknown",
}
ProgressCallback = Callable[[str], Awaitable[None]]


@dataclass
class OpenBrowserHandle:
    playwright: Playwright
    context: BrowserContext
    page: Page
    profile_path: str = ""
    active_browser_pids: list[int] = field(default_factory=list)
    launched_by_agent: bool = True


@dataclass
class ProfileRuntimeState:
    profile_path: str
    lock_files: list[str] = field(default_factory=list)
    active_browser_pids: list[int] = field(default_factory=list)
    browser_process_active: bool = False
    inspection_ok: bool = True
    inspection_source: str = "process_scan"
    inspection_error: str = ""
    owned_by_agent: bool = False

    @property
    def profile_locked(self) -> bool:
        return bool(self.lock_files)


@dataclass
class BrowserCloseWaitResult:
    closed_by_user: bool
    timed_out: bool = False
    status_detail: str = ""


@dataclass
class ProfileProcessInspection:
    active_browser_pids: list[int] = field(default_factory=list)
    inspection_ok: bool = True
    inspection_source: str = "process_scan"
    inspection_error: str = ""


@dataclass
class LoginPageInspection:
    url: str
    title: str
    body_text: str
    page_state: str
    page_detail: str
    username_matches: list[str]
    password_matches: list[str]
    submit_matches: list[str]
    visible_inputs: list[str]
    looks_like_login: bool
    looks_like_interstitial: bool


@dataclass
class TwoFactorSubmissionAttempt:
    submit_url: str
    enter_used: bool
    verify_button_found: bool
    verify_button_clicked: bool
    verify_button_selector: Optional[str]


@dataclass
class TwoFactorPostSubmitObservation:
    final_url: str
    final_state: str
    final_detail: str
    page_stayed_on_two_factor: bool
    invalid_code_hint_visible: bool
    navigation_occurred: bool
    state_transition_occurred: bool
    save_login_prompt_visible: bool


class ChromeRuntimeError(RuntimeError):
    """Raised when the runtime cannot launch the required Google Chrome binary."""


def _normalize_path_for_match(value: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(value)))


def _list_profile_lock_files(profile_path: str) -> list[str]:
    base_path = pathlib.Path(profile_path)
    return [str((base_path / name).resolve()) for name in PROFILE_LOCK_FILENAMES if (base_path / name).exists()]


def _inspect_chrome_processes_for_profile(profile_path: str) -> ProfileProcessInspection:
    if os.name != "nt":
        return ProfileProcessInspection(
            active_browser_pids=[],
            inspection_ok=True,
            inspection_source="unsupported_platform",
        )

    normalized_profile_path = _normalize_path_for_match(profile_path)
    try:
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                (
                    "Get-CimInstance Win32_Process -Filter \"Name = 'chrome.exe'\" | "
                    "Select-Object ProcessId, CommandLine | ConvertTo-Json -Compress"
                ),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except subprocess.TimeoutExpired:
        LOGGER.warning(
            "PowerShell timeout al inspeccionar procesos Chrome para perfil %s",
            profile_path,
        )
        return ProfileProcessInspection(
            active_browser_pids=[],
            inspection_ok=False,
            inspection_source="powershell_timeout",
            inspection_error="PowerShell timeout while inspecting Chrome processes.",
        )
    except Exception:
        LOGGER.exception("Failed to inspect active Chrome processes for profile %s", profile_path)
        return ProfileProcessInspection(
            active_browser_pids=[],
            inspection_ok=False,
            inspection_source="powershell_exception",
            inspection_error="Unexpected error while inspecting Chrome processes.",
        )

    raw_output = (completed.stdout or "").strip()
    if completed.returncode != 0:
        return ProfileProcessInspection(
            active_browser_pids=[],
            inspection_ok=False,
            inspection_source="powershell_exit_code",
            inspection_error=f"PowerShell returned exit code {completed.returncode}.",
        )
    if not raw_output:
        return ProfileProcessInspection(
            active_browser_pids=[],
            inspection_ok=True,
            inspection_source="powershell_cim",
        )

    try:
        parsed = json.loads(raw_output)
    except json.JSONDecodeError:
        LOGGER.warning(
            "Unable to parse Chrome process inspection output for profile %s: %s",
            profile_path,
            raw_output,
        )
        return ProfileProcessInspection(
            active_browser_pids=[],
            inspection_ok=False,
            inspection_source="powershell_parse_error",
            inspection_error="Unable to parse Chrome process inspection output.",
        )

    records = parsed if isinstance(parsed, list) else [parsed]
    matching_pids: list[int] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        command_line = str(record.get("CommandLine") or "")
        command_line_normalized = os.path.normcase(command_line.replace("/", "\\"))
        if normalized_profile_path not in command_line_normalized:
            continue
        process_id = record.get("ProcessId")
        try:
            matching_pids.append(int(process_id))
        except (TypeError, ValueError):
            continue
    return ProfileProcessInspection(
        active_browser_pids=matching_pids,
        inspection_ok=True,
        inspection_source="powershell_cim",
    )


def _list_chrome_processes_for_profile(profile_path: str) -> list[int]:
    return _inspect_chrome_processes_for_profile(profile_path).active_browser_pids


def _owned_browser_pids_match(active_browser_pids: list[int], owned_browser_pids: Optional[list[int]]) -> bool:
    if not owned_browser_pids or not active_browser_pids:
        return False
    return set(active_browser_pids) == set(owned_browser_pids)


def _inspect_profile_runtime_state(
    profile_path: str,
    *,
    owned_browser_pids: Optional[list[int]] = None,
) -> ProfileRuntimeState:
    lock_files = _list_profile_lock_files(profile_path)
    process_inspection = _inspect_chrome_processes_for_profile(profile_path)
    return ProfileRuntimeState(
        profile_path=profile_path,
        lock_files=lock_files,
        active_browser_pids=process_inspection.active_browser_pids,
        browser_process_active=bool(process_inspection.active_browser_pids),
        inspection_ok=process_inspection.inspection_ok,
        inspection_source=process_inspection.inspection_source,
        inspection_error=process_inspection.inspection_error,
        owned_by_agent=_owned_browser_pids_match(
            process_inspection.active_browser_pids,
            owned_browser_pids,
        ),
    )


def _profile_runtime_log_payload(state: ProfileRuntimeState) -> Dict[str, Any]:
    return {
        "profile_path": state.profile_path,
        "profile_locked": state.profile_locked,
        "lock_files": state.lock_files,
        "browser_process_active": state.browser_process_active,
        "active_browser_pids": state.active_browser_pids,
        "inspection_ok": state.inspection_ok,
        "inspection_source": state.inspection_source,
        "inspection_error": state.inspection_error,
        "owned_by_agent": state.owned_by_agent,
    }


def _is_target_closed_error(error: Exception) -> bool:
    try:
        from playwright.impl._errors import TargetClosedError as PlaywrightTargetClosedError
    except ImportError:
        try:
            from playwright._impl._errors import TargetClosedError as PlaywrightTargetClosedError
        except ImportError:
            PlaywrightTargetClosedError = None

    return (
        (PlaywrightTargetClosedError is not None and isinstance(error, PlaywrightTargetClosedError))
        or "Target page, context or browser has been closed" in str(error)
    )


def _looks_like_profile_in_use_error(error: Exception) -> bool:
    message = str(error).lower()
    return any(hint in message for hint in PROFILE_IN_USE_ERROR_HINTS)


def should_preserve_login_status(result: Dict[str, Any]) -> bool:
    return bool(result.get("preserve_login_status"))


def _build_local_operation_failure_result(
    error_code: str,
    status_detail: str,
    *,
    status: str = "disconnected",
    login_job_state: str = "idle",
) -> Dict[str, Any]:
    return {
        "status": status,
        "login_job_state": login_job_state,
        "error_code": error_code,
        "status_detail": status_detail,
        "preserve_login_status": True,
    }


def _profile_state_is_available(state: ProfileRuntimeState, *, require_inspection_ok: bool = True) -> bool:
    if state.profile_locked or state.browser_process_active:
        return False
    if require_inspection_ok and not state.inspection_ok:
        return False
    return True


def _build_profile_busy_detail(state: ProfileRuntimeState) -> str:
    if not state.inspection_ok and state.profile_locked:
        return "Chrome profile is still locked and its runtime state could not be verified yet. Retry in a few seconds."
    if not state.inspection_ok:
        return "Chrome profile state could not be verified yet. Retry in a few seconds."
    if state.browser_process_active and state.profile_locked:
        return "Chrome profile is still in use and the browser is still closing. Retry in a few seconds."
    if state.browser_process_active:
        return "Chrome is still running with this persistent profile. Retry in a few seconds."
    if state.profile_locked:
        return "Chrome profile is still locked while the browser finishes closing. Retry in a few seconds."
    return "Chrome profile is still in use. Retry in a few seconds."


def _build_profile_in_use_result(state: ProfileRuntimeState) -> Dict[str, Any]:
    return _build_local_operation_failure_result(
        "profile_in_use",
        _build_profile_busy_detail(state),
    )


async def _wait_for_profile_release(profile_path: str) -> ProfileRuntimeState:
    return await _wait_for_profile_release_with_timeout(profile_path, timeout_seconds=PROFILE_RELEASE_WAIT_SECONDS)


async def _wait_for_profile_release_with_timeout(
    profile_path: str,
    *,
    timeout_seconds: float,
    require_inspection_ok: bool = True,
    owned_browser_pids: Optional[list[int]] = None,
) -> ProfileRuntimeState:
    deadline = time.monotonic() + timeout_seconds
    last_state = _inspect_profile_runtime_state(profile_path, owned_browser_pids=owned_browser_pids)
    while time.monotonic() < deadline:
        if _profile_state_is_available(last_state, require_inspection_ok=require_inspection_ok):
            return last_state
        await asyncio.sleep(PROFILE_RELEASE_POLL_INTERVAL_SECONDS)
        last_state = _inspect_profile_runtime_state(profile_path, owned_browser_pids=owned_browser_pids)
    return last_state


def _kill_active_browser_processes(active_browser_pids: list[int]) -> None:
    for pid in active_browser_pids:
        try:
            psutil.Process(pid).kill()
        except Exception:
            pass


async def _ensure_profile_available_for_launch(
    profile_path: str,
    *,
    account_id: Optional[Any] = None,
    operation_label: str,
    stale_handle_target_closed: bool = False,
    owned_browser_pids: Optional[list[int]] = None,
    release_timeout_seconds: float = PROFILE_RELEASE_WAIT_SECONDS,
    allow_force_kill_owned_processes: bool = False,
) -> Optional[ProfileRuntimeState]:
    state_before_wait = _inspect_profile_runtime_state(profile_path, owned_browser_pids=owned_browser_pids)
    if _profile_state_is_available(state_before_wait):
        return None

    if (
        state_before_wait.browser_process_active
        and stale_handle_target_closed
        and allow_force_kill_owned_processes
        and state_before_wait.owned_by_agent
    ):
        LOGGER.warning(
            "Chrome profile had active browser processes but the tracked page was already closed before %s for account %s; killing profile processes: %s",
            operation_label,
            account_id,
            state_before_wait.active_browser_pids,
        )
        _kill_active_browser_processes(state_before_wait.active_browser_pids)
        state_before_wait = await _wait_for_profile_release_with_timeout(
            profile_path,
            timeout_seconds=release_timeout_seconds,
            owned_browser_pids=owned_browser_pids,
        )
        if _profile_state_is_available(state_before_wait):
            return None

    LOGGER.warning(
        "Chrome profile is busy before %s for account %s: %s",
        operation_label,
        account_id,
        json.dumps(_profile_runtime_log_payload(state_before_wait), sort_keys=True),
    )
    state_after_wait = await _wait_for_profile_release_with_timeout(
        profile_path,
        timeout_seconds=release_timeout_seconds,
        owned_browser_pids=owned_browser_pids,
    )
    if not _profile_state_is_available(state_after_wait):
        LOGGER.warning(
            "Chrome profile remained busy before %s for account %s: %s",
            operation_label,
            account_id,
            json.dumps(_profile_runtime_log_payload(state_after_wait), sort_keys=True),
        )
        return state_after_wait
    return None


async def _close_open_browser_safely(handle: OpenBrowserHandle, *, account_id: Optional[Any] = None) -> None:
    setattr(handle, "_close_account_id", account_id)
    try:
        await close_open_browser(handle)
    except Exception:
        if account_id is None:
            LOGGER.exception("Failed to close open browser handle cleanly")
        else:
            LOGGER.exception("Failed to close open browser handle cleanly for account %s", account_id)
    finally:
        if hasattr(handle, "_close_account_id"):
            delattr(handle, "_close_account_id")


async def _close_context_and_playwright_safely(
    context: BrowserContext,
    playwright: Playwright,
    *,
    account_id: Optional[Any] = None,
) -> None:
    context_error: Optional[Exception] = None
    try:
        await context.close()
    except Exception as error:
        context_error = error
        if account_id is None:
            LOGGER.warning("Browser context close raised an error: %s", error)
        else:
            LOGGER.warning("Browser context close raised an error for account %s: %s", account_id, error)
    finally:
        try:
            await playwright.stop()
        except Exception as error:
            if account_id is None:
                LOGGER.warning("Playwright stop raised an error: %s", error)
            else:
                LOGGER.warning("Playwright stop raised an error for account %s: %s", account_id, error)
            if context_error is None:
                raise
    if context_error is not None:
        raise context_error


async def _is_open_browser_handle_usable(handle: OpenBrowserHandle) -> bool:
    try:
        if handle.page.is_closed():
            return False
        await handle.page.title()
        return True
    except Exception:
        return False


async def _is_open_browser_handle_target_closed(handle: OpenBrowserHandle) -> bool:
    try:
        if handle.page.is_closed():
            return True
        await handle.page.title()
        return False
    except Exception as error:
        return _is_target_closed_error(error)


def _existing_path(candidate: Optional[str]) -> Optional[str]:
    if not candidate:
        return None
    path = pathlib.Path(candidate).expanduser()
    if path.is_file():
        return str(path.resolve())
    return None


def _read_windows_chrome_app_path() -> Optional[str]:
    try:
        import winreg
    except ImportError:
        return None

    key_path = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"
    access_modes = (
        winreg.KEY_READ,
        getattr(winreg, "KEY_WOW64_32KEY", 0) | winreg.KEY_READ,
        getattr(winreg, "KEY_WOW64_64KEY", 0) | winreg.KEY_READ,
    )
    roots = (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE)

    for root in roots:
        for access in access_modes:
            try:
                with winreg.OpenKey(root, key_path, 0, access) as key:
                    value, _ = winreg.QueryValueEx(key, None)
                    resolved = _existing_path(value)
                    if resolved:
                        return resolved
            except OSError:
                continue

    return None


def _resolve_bundled_chromium_path() -> Optional[str]:
    bundled_path = os.getenv("INSTA_CLI_BUNDLED_BROWSER_EXECUTABLE_PATH") or os.getenv(
        "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"
    )
    return _existing_path(bundled_path or "")


def resolve_google_chrome_path() -> str:
    explicit_path = os.getenv("INSTA_CLI_BROWSER_EXECUTABLE_PATH")
    resolved_explicit_path = _existing_path(explicit_path or "")
    if resolved_explicit_path:
        return resolved_explicit_path

    if os.name != "nt":
        raise ChromeRuntimeError(
            "Local login requires the installed Google Chrome for Windows. No bundled Chromium fallback is allowed."
        )

    candidates = []
    registry_path = _read_windows_chrome_app_path()
    if registry_path:
        candidates.append(registry_path)

    candidates.extend(
        [
            pathlib.Path(os.getenv("LOCALAPPDATA") or "")
            / "Google"
            / "Chrome"
            / "Application"
            / "chrome.exe",
            pathlib.Path(os.getenv("PROGRAMFILES") or "")
            / "Google"
            / "Chrome"
            / "Application"
            / "chrome.exe",
            pathlib.Path(os.getenv("PROGRAMFILES(X86)") or "")
            / "Google"
            / "Chrome"
            / "Application"
            / "chrome.exe",
        ]
    )

    for candidate in candidates:
        resolved = _existing_path(str(candidate))
        if resolved:
            return resolved

    bundled_path = _resolve_bundled_chromium_path()
    if bundled_path:
        raise ChromeRuntimeError(
            "Google Chrome for Windows was not found. A bundled Chromium runtime is available, but persistent local profiles require the installed Google Chrome."
        )

    raise ChromeRuntimeError(
        "Google Chrome for Windows was not found and no bundled Chromium runtime is available."
    )


def _proxy_settings(proxy: Optional[Dict[str, Any]]) -> Optional[Dict[str, str]]:
    endpoint = parse_proxy_endpoint(proxy)
    if endpoint is None:
        return None

    settings: Dict[str, str] = {"server": f"{endpoint.protocol}://{endpoint.host}:{endpoint.port}"}
    if endpoint.username:
        settings["username"] = endpoint.username
    if endpoint.password:
        settings["password"] = endpoint.password

    return settings


def _looks_like_proxy_launch_error(error: Exception) -> bool:
    message = str(error).lower()
    proxy_keywords = ("proxy", "407", "connect", "err_proxy", "tunnel")
    return any(keyword in message for keyword in proxy_keywords)


def _proxy_launch_failure_result(status_detail: Optional[str] = None) -> Dict[str, Any]:
    return _build_local_operation_failure_result(
        "proxy_unreachable",
        status_detail or "el proxy configurado no responde o rechazo la conexion",
    )


def _proxy_launch_failure_result_from_error(error: Exception) -> Dict[str, Any]:
    if isinstance(error, ProxyConnectivityError):
        return _proxy_launch_failure_result(error.result.detail)
    return _proxy_launch_failure_result()


def _browser_closed_failure_result() -> Dict[str, Any]:
    return _build_local_operation_failure_result(
        "browser_closed",
        "Chrome se cerro antes de terminar la operacion local. La sesion de Instagram no se marco como desconectada.",
    )


def _browser_timeout_failure_result(status_detail: str) -> Dict[str, Any]:
    return _build_local_operation_failure_result("browser_timeout", status_detail)


def _local_browser_failure_result(error: Exception, *, error_code: str = "local_browser_error") -> Dict[str, Any]:
    return _build_local_operation_failure_result(
        error_code,
        f"local browser error: {error}",
    )


def _build_browser_fingerprint(account: Dict[str, Any]) -> Dict[str, str]:
    return build_expected_browser_fingerprint(account)


def _resolve_desktop_window_size() -> Dict[str, int]:
    if os.name != "nt":
        return {"width": DEFAULT_DESKTOP_WINDOW_WIDTH, "height": DEFAULT_DESKTOP_WINDOW_HEIGHT}

    try:
        import ctypes
        from ctypes import wintypes

        class Rect(ctypes.Structure):
            _fields_ = [
                ("left", wintypes.LONG),
                ("top", wintypes.LONG),
                ("right", wintypes.LONG),
                ("bottom", wintypes.LONG),
            ]

        work_area = Rect()
        system_parameters_info = ctypes.windll.user32.SystemParametersInfoW
        if system_parameters_info(0x0030, 0, ctypes.byref(work_area), 0):
            width = int(work_area.right - work_area.left)
            height = int(work_area.bottom - work_area.top)
            if width > 0 and height > 0:
                return {"width": width, "height": height}

        user32 = ctypes.windll.user32
        width = int(user32.GetSystemMetrics(0))
        height = int(user32.GetSystemMetrics(1))
        if width > 0 and height > 0:
            return {"width": width, "height": height}
    except Exception:
        LOGGER.debug("Could not resolve Windows desktop work area for Chrome window sizing", exc_info=True)

    return {"width": DEFAULT_DESKTOP_WINDOW_WIDTH, "height": DEFAULT_DESKTOP_WINDOW_HEIGHT}


def _build_chrome_launch_config(
    profile_path: str,
    account: Dict[str, Any],
    proxy_settings: Optional[Dict[str, str]] = None,
    *,
    use_account_locale_and_timezone: bool = True,
) -> Dict[str, Any]:
    fingerprint = _build_browser_fingerprint(account)
    desktop_user_agent = normalize_desktop_user_agent(fingerprint["user_agent"])
    stealth_profile = browser_stealth.build_browser_stealth_profile(
        locale=fingerprint["locale"],
        user_agent=desktop_user_agent,
    )
    desktop_window = _resolve_desktop_window_size()
    launch_config: Dict[str, Any] = {
        "user_data_dir": profile_path,
        "headless": False,
        "no_viewport": True,
        "is_mobile": False,
        "has_touch": False,
        "proxy": proxy_settings,
        "args": [
            "--start-maximized",
            "--window-position=0,0",
            f"--window-size={desktop_window['width']},{desktop_window['height']}",
        ],
        "chromium_sandbox": True,
        "ignore_default_args": PLAYWRIGHT_DEFAULT_ARGS_TO_IGNORE.copy(),
    }
    if use_account_locale_and_timezone and fingerprint["locale"]:
        launch_config["locale"] = fingerprint["locale"]
    if use_account_locale_and_timezone and fingerprint["timezone_id"]:
        launch_config["timezone_id"] = fingerprint["timezone_id"]
    if desktop_user_agent:
        launch_config["user_agent"] = desktop_user_agent
    launch_config = browser_stealth.apply_stealth_launch_overrides(launch_config, stealth_profile)
    return launch_config


def _redacted_proxy_log_value(proxy_settings: Optional[Dict[str, str]]) -> Optional[Dict[str, str]]:
    if not proxy_settings:
        return None

    redacted = {"server": proxy_settings["server"]}
    if proxy_settings.get("username"):
        redacted["username"] = proxy_settings["username"]
    if proxy_settings.get("password"):
        redacted["password"] = "***"
    return redacted


def _build_final_chrome_launch_args(launch_config: Dict[str, Any]) -> list[str]:
    final_args = CHROME_LAUNCH_ARGS.copy()
    final_args.extend(launch_config.get("args") or [])
    proxy_settings = launch_config.get("proxy")

    if proxy_settings:
        final_args.append(f"--proxy-server={proxy_settings['server']}")
        final_args.append("--proxy-bypass-list=<-loopback>")

    final_args.append(f"--user-data-dir={launch_config['user_data_dir']}")
    final_args.append("--remote-debugging-pipe")
    final_args.append("about:blank")
    return final_args


async def _log_chrome_launch_config(
    progress: Optional[ProgressCallback],
    *,
    chrome_path: str,
    launch_config: Dict[str, Any],
) -> None:
    proxy_log_value = _redacted_proxy_log_value(launch_config.get("proxy"))
    final_args = _build_final_chrome_launch_args(launch_config)
    no_sandbox_present = "--no-sandbox" in final_args
    stealth_profile = browser_stealth.build_browser_stealth_profile(
        locale=str(launch_config.get("locale") or ""),
        user_agent=str(launch_config.get("user_agent") or ""),
    )
    log_payload = {
        "executable_path": chrome_path,
        "user_data_dir": launch_config["user_data_dir"],
        "headless": launch_config["headless"],
        "no_viewport": launch_config.get("no_viewport", False),
        "viewport": launch_config.get("viewport"),
        "screen": launch_config.get("screen"),
        "device_scale_factor": launch_config.get("device_scale_factor"),
        "is_mobile": launch_config.get("is_mobile"),
        "has_touch": launch_config.get("has_touch"),
        "locale": launch_config.get("locale") or "(browser default)",
        "timezone_id": launch_config.get("timezone_id") or "(browser default)",
        "user_agent": launch_config.get("user_agent") or "(browser default)",
        "proxy": proxy_log_value,
        "args": launch_config["args"],
        "chromium_sandbox": launch_config["chromium_sandbox"],
        "ignore_default_args": launch_config["ignore_default_args"],
        "final_args": final_args,
        "contains_no_sandbox": no_sandbox_present,
        "stealth": {
            "enabled": stealth_profile.enabled,
            "launch_args": list(stealth_profile.launch_args),
            "ignore_default_args": list(stealth_profile.ignore_default_args),
            "metadata": stealth_profile.metadata,
        },
    }
    LOGGER.info("Google Chrome launch config: %s", json.dumps(log_payload, sort_keys=True))
    await _report_progress(progress, "chrome launch config registrada en logs internos")
    await _report_progress(progress, f"google chrome executable path: {chrome_path}")
    await _report_progress(progress, f"chrome locale: {launch_config.get('locale') or '(browser default)'}")
    await _report_progress(
        progress,
        f"chrome timezone_id: {launch_config.get('timezone_id') or '(browser default)'}",
    )
    await _report_progress(
        progress,
        f"chrome user_agent: {launch_config.get('user_agent') or '(browser default)'}",
    )
    await _report_progress(progress, f"browser stealth active: {json.dumps(stealth_profile.enabled)}")
    await _report_progress(progress, f"chrome launch contains --no-sandbox: {json.dumps(no_sandbox_present)}")


async def _launch_persistent_context(
    playwright: Playwright,
    *,
    chrome_path: str,
    profile_path: str,
    account: Dict[str, Any],
    proxy_settings: Optional[Dict[str, str]] = None,
    progress: Optional[ProgressCallback] = None,
    use_account_locale_and_timezone: bool = True,
) -> BrowserContext:
    launch_config = _build_chrome_launch_config(
        profile_path=profile_path,
        account=account,
        proxy_settings=proxy_settings,
        use_account_locale_and_timezone=use_account_locale_and_timezone,
    )
    stealth_profile = browser_stealth.build_browser_stealth_profile(
        locale=str(launch_config.get("locale") or ""),
        user_agent=str(launch_config.get("user_agent") or ""),
    )
    await _log_chrome_launch_config(
        progress,
        chrome_path=chrome_path,
        launch_config=launch_config,
    )
    if proxy_settings:
        await _report_progress(progress, "validando conectividad del proxy asignado")
        proxy_probe = await verify_proxy_connectivity(account.get("proxy"))
        if not proxy_probe.ok:
            raise ProxyConnectivityError(proxy_probe)
        await _report_progress(progress, "proxy asignado conectado correctamente")
    await _report_progress(progress, "starting Chrome runtime")
    try:
        context = await asyncio.wait_for(
            playwright.chromium.launch_persistent_context(
                executable_path=chrome_path,
                **launch_config,
            ),
            timeout=BROWSER_LAUNCH_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError as error:
        raise ChromeRuntimeError(
            f"Google Chrome did not finish launching within {BROWSER_LAUNCH_TIMEOUT_SECONDS} seconds."
        ) from error
    try:
        await browser_stealth.apply_stealth_to_context(context, stealth_profile)
    except Exception as error:
        await context.close()
        raise ChromeRuntimeError("Google Chrome launched, but the browser stealth layer could not be installed.") from error
    if stealth_profile.enabled:
        await _report_progress(progress, "browser stealth init script installed")
    await _report_progress(progress, "chrome runtime launched")
    return context


async def _get_active_page(context: BrowserContext) -> Page:
    pages = [page for page in context.pages if not page.is_closed()]
    if pages:
        best_page = pages[-1]
        best_score = -1

        for index, page in enumerate(pages):
            score = 0
            normalized_url = _normalized_page_url(page)
            if _is_instagram_page(normalized_url):
                score += 40
            elif _is_blank_page_url(normalized_url):
                score -= 20
            elif normalized_url:
                score += 5
            if index == len(pages) - 1:
                score += 2

            try:
                if await page.evaluate("() => document.visibilityState === 'visible'"):
                    score += 4
            except Exception:
                pass

            try:
                if await page.evaluate("() => document.hasFocus()"):
                    score += 6
            except Exception:
                pass

            if score >= best_score:
                best_page = page
                best_score = score

        return best_page
    return await context.new_page()


async def _read_body_text(page: Page) -> str:
    try:
        return (await page.locator("body").inner_text(timeout=2_000)).lower()
    except Exception:
        return ""


async def _read_page_title(page: Page) -> str:
    try:
        return (await page.title()).strip().lower()
    except Exception:
        return ""


async def _wait_for_visible_selector_match(
    page: Page, selectors: list[str], timeout_ms: int = 1_500
) -> tuple[Optional[Any], Optional[str]]:
    deadline = time.monotonic() + max(timeout_ms, 50) / 1000
    while time.monotonic() < deadline:
        remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
        attempt_timeout = min(300, remaining_ms)
        for selector in selectors:
            locator = page.locator(selector).first
            try:
                await locator.wait_for(state="visible", timeout=attempt_timeout)
                return locator, selector
            except Exception:
                continue
        if time.monotonic() < deadline:
            await page.wait_for_timeout(150)
    return None, None


async def _wait_for_visible_selector_match_in_root(
    root: Any, selectors: list[str], timeout_ms: int = 1_500
) -> tuple[Optional[Any], Optional[str]]:
    deadline = time.monotonic() + max(timeout_ms, 50) / 1000
    while time.monotonic() < deadline:
        remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
        attempt_timeout = min(300, remaining_ms)
        for selector in selectors:
            locator = root.locator(selector).first
            try:
                await locator.wait_for(state="visible", timeout=attempt_timeout)
                return locator, selector
            except Exception:
                continue
        if time.monotonic() < deadline:
            await asyncio.sleep(0.15)
    return None, None


async def _wait_for_visible_root_with_child_match(
    page: Page,
    root_selectors: list[str],
    child_selectors: list[str],
    timeout_ms: int = 1_500,
) -> tuple[Optional[Any], Optional[str], Optional[Any], Optional[str]]:
    deadline = time.monotonic() + max(timeout_ms, 50) / 1000
    while time.monotonic() < deadline:
        remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
        child_timeout = min(300, remaining_ms)

        for root_selector in root_selectors:
            roots = page.locator(root_selector)
            try:
                root_count = await roots.count()
            except Exception:
                continue

            for index in range(min(root_count, 8)):
                root = roots.nth(index)
                try:
                    if not await root.is_visible():
                        continue
                except Exception:
                    continue

                child, child_selector = await _wait_for_visible_selector_match_in_root(
                    root,
                    child_selectors,
                    child_timeout,
                )
                if child is not None:
                    return root, root_selector, child, child_selector

        if time.monotonic() < deadline:
            await page.wait_for_timeout(150)

    return None, None, None, None


async def _wait_for_visible_locator(
    page: Page, selectors: list[str], timeout_ms: int = 1_500
) -> Optional[Any]:
    locator, _ = await _wait_for_visible_selector_match(page, selectors, timeout_ms)
    return locator


async def _collect_visible_selectors(page: Page, selectors: list[str]) -> list[str]:
    visible: list[str] = []
    for selector in selectors:
        locator = page.locator(selector).first
        try:
            if await locator.is_visible():
                visible.append(selector)
        except Exception:
            continue
    return visible


async def _describe_visible_inputs(page: Page, limit: int = 6) -> list[str]:
    try:
        descriptors = await page.locator("input").evaluate_all(
            """
            (elements, maxItems) =>
              elements
                .filter((element) => {
                  const style = window.getComputedStyle(element);
                  const rect = element.getBoundingClientRect();
                  return (
                    style &&
                    style.display !== 'none' &&
                    style.visibility !== 'hidden' &&
                    rect.width > 0 &&
                    rect.height > 0
                  );
                })
                .slice(0, maxItems)
                .map((element) => {
                  const parts = [];
                  const push = (label, value) => {
                    if (value) {
                      parts.push(`${label}=${String(value).trim()}`);
                    }
                  };
                  push('name', element.getAttribute('name'));
                  push('type', element.getAttribute('type') || 'text');
                  push('autocomplete', element.getAttribute('autocomplete'));
                  push('aria-label', element.getAttribute('aria-label'));
                  push('placeholder', element.getAttribute('placeholder'));
                  return parts.join('|');
                })
            """,
            limit,
        )
        return [str(item) for item in descriptors if str(item).strip()]
    except Exception:
        return []


def _contains_any(text: str, hints: tuple[str, ...]) -> bool:
    return any(hint in text for hint in hints)


def _bool_flag(value: bool) -> str:
    return "yes" if value else "no"


def _has_invalid_two_factor_hint(*parts: str) -> bool:
    combined_text = " ".join(part for part in parts if part)
    return _contains_any(combined_text, INVALID_TWO_FACTOR_HINTS)


def _has_save_login_info_prompt(*parts: str) -> bool:
    combined_text = " ".join(part for part in parts if part)
    return _contains_any(combined_text, SAVE_LOGIN_INFO_HINTS)


def _append_runtime_detail(base_detail: str, runtime_detail: Optional[str]) -> str:
    if not runtime_detail:
        return base_detail
    return f"{base_detail}; {runtime_detail}"


def _looks_like_login_page(
    *,
    url: str,
    title: str,
    body_text: str,
    username_matches: list[str],
    password_matches: list[str],
    submit_matches: list[str],
    visible_inputs: list[str],
) -> bool:
    combined_text = " ".join(part for part in (title, body_text) if part)
    if "/accounts/login" in url:
        return True
    if username_matches and password_matches:
        return True
    if password_matches and (submit_matches or _contains_any(combined_text, LOGIN_BODY_HINTS)):
        return True
    if _contains_any(combined_text, LOGIN_BODY_HINTS):
        return True
    return any(
        any(hint in descriptor.lower() for hint in ("username", "phone number", "email"))
        for descriptor in visible_inputs
    )


def _looks_like_interstitial_page(*, title: str, body_text: str) -> bool:
    combined_text = " ".join(part for part in (title, body_text) if part)
    return _contains_any(combined_text, INTERSTITIAL_BODY_HINTS)


async def _report_progress(progress: Optional[ProgressCallback], detail: str) -> None:
    if progress is None:
        return
    await progress(detail)


async def _fill_visible_locator(page: Page, locator: Any, value: str) -> None:
    await locator.click()
    await locator.fill("")
    await page.keyboard.type(value, delay=random.randint(35, 90))


async def _fill_first_visible(page: Page, selectors: list[str], value: str) -> bool:
    locator = await _wait_for_visible_locator(page, selectors)
    if not locator:
        return False
    await _fill_visible_locator(page, locator, value)
    return True


async def _click_locator(locator: Any, *, timeout_ms: int = 2_500) -> bool:
    candidates = [
        locator,
        locator.locator("xpath=ancestor-or-self::*[self::a or self::button or @role='button'][1]").first,
    ]

    for candidate in candidates:
        try:
            await candidate.scroll_into_view_if_needed(timeout=min(timeout_ms, 1_000))
        except Exception:
            pass

        try:
            await candidate.click(timeout=timeout_ms)
            return True
        except Exception:
            continue

    return False


async def _click_first_visible(root: Any, selectors: list[str], timeout_ms: int = 1_500) -> bool:
    locator, _ = await _wait_for_visible_selector_match_in_root(root, selectors, timeout_ms)
    if not locator:
        return False
    return await _click_locator(locator)


async def _recover_instagram_login_surface(
    page: Page,
    inspection: LoginPageInspection,
    progress: Optional[ProgressCallback] = None,
) -> bool:
    if inspection.username_matches or inspection.password_matches:
        return False
    if not _is_instagram_page(inspection.url):
        return False

    body_text = inspection.body_text or ""
    can_recover = (
        inspection.page_state in {"login_navigation", "interstitial", "unexpected_instagram"}
        or _contains_any(body_text, TABLET_APP_BODY_HINTS)
        or _is_feed_url(inspection.url)
    )
    if not can_recover:
        return False

    if await _click_first_visible(page, LOGIN_ENTRY_SELECTORS, timeout_ms=900):
        await _report_progress(progress, "instagram landing login link clicked")
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=LOGIN_TIMEOUT_MS)
        except Exception:
            pass
        await page.wait_for_timeout(700)
        return True

    if _contains_any(body_text, TABLET_APP_BODY_HINTS) or _is_feed_url(inspection.url):
        await _report_progress(progress, "instagram tablet landing detected; reopening desktop login url")
        await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=LOGIN_TIMEOUT_MS)
        await page.wait_for_timeout(700)
        return True

    return False


async def _dismiss_instagram_prompts(page: Page) -> None:
    for _ in range(3):
        clicked = await _click_first_visible(page, DISMISS_BUTTON_SELECTORS)
        if not clicked:
            break
        await page.wait_for_timeout(400)


def _classify_blocked_url(url: str) -> Optional[str]:
    normalized = url.lower()
    for hint, detail in BLOCKED_URL_HINTS.items():
        if hint in normalized:
            return detail
    return None


def _classify_blocked_body_detail(body_text: str) -> Optional[str]:
    normalized = body_text.strip().lower()
    if not normalized:
        return None
    if "captcha" in normalized or "recaptcha" in normalized:
        return "captcha detected"
    if "checkpoint" in normalized:
        return "checkpoint detected"
    if "disabled" in normalized:
        return "account disabled"
    if "suspended" in normalized:
        return "account suspended"
    if (
        "challenge" in normalized
        or "challenge required" in normalized
        or "security checkpoint" in normalized
        or "confirm it's you" in normalized
        or "confirm it is you" in normalized
    ):
        return "challenge detected"
    return None


def _classify_network_reputation_url(url: str) -> Optional[str]:
    normalized = (url or "").strip().lower()
    if not normalized:
        return None
    parsed = urlparse(normalized)
    host = parsed.netloc.lower()
    path = parsed.path.lower()
    if host.endswith("google.com") and path.startswith("/sorry"):
        return "network reputation warning detected on Google"
    return None


def _classify_network_reputation_body(body_text: str) -> Optional[str]:
    normalized = (body_text or "").strip().lower()
    if not normalized:
        return None
    if _contains_any(normalized, NETWORK_REPUTATION_BODY_HINTS):
        return "network reputation warning detected in browser profile"
    return None


def _network_reputation_failure_result(
    account: Dict[str, Any],
    profile_path: str,
    *,
    detail: str,
    current_url: str,
) -> Dict[str, Any]:
    status_detail = _append_open_account_diagnostics(
        (
            f"{detail}. La campana se freno antes de enviar DMs porque el perfil/red "
            "ya aparece marcado por trafico inusual."
        ),
        account,
        profile_path,
        "failed",
    )
    return {
        "ok": False,
        "status": "blocked",
        "error_code": "network_reputation_warning",
        "login_job_state": "idle",
        "status_detail": status_detail,
        "current_url": current_url,
        "preserve_login_status": True,
        "open_account_state": "failed",
    }


async def _detect_context_network_reputation_warning(
    context: BrowserContext,
    *,
    selected_page: Optional[Page] = None,
) -> Optional[Dict[str, str]]:
    pages: list[Page] = []
    if selected_page is not None and not selected_page.is_closed():
        pages.append(selected_page)
    for page in getattr(context, "pages", []) or []:
        if page.is_closed() or page in pages:
            continue
        pages.append(page)

    for page in pages:
        current_url = _normalized_page_url(page)
        detail = _classify_network_reputation_url(current_url)
        if detail:
            return {"detail": detail, "current_url": current_url}

        body_text = await _read_body_text(page)
        body_detail = _classify_network_reputation_body(body_text)
        if body_detail:
            return {
                "detail": body_detail,
                "current_url": current_url,
            }

    return None


def _normalized_page_url(page: Page) -> str:
    return (page.url or "").strip().lower()


def _is_instagram_page(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.netloc.lower().endswith(INSTAGRAM_HOST)


def _is_two_factor_url(url: str) -> bool:
    return any(hint in url for hint in TWO_FACTOR_URL_HINTS)


def _is_inbox_url(url: str) -> bool:
    return INBOX_URL_HINT in url


def _is_feed_url(url: str) -> bool:
    parsed = urlparse(url)
    normalized_path = (parsed.path or "/").rstrip("/") or "/"
    return parsed.netloc.lower().endswith(INSTAGRAM_HOST) and normalized_path == "/"


def _is_instagram_profile_like_url(url: str) -> bool:
    parsed = urlparse(url or "")
    if not parsed.netloc.lower().endswith(INSTAGRAM_HOST):
        return False
    path_parts = [part for part in (parsed.path or "").strip("/").split("/") if part]
    if len(path_parts) != 1:
        return False
    reserved_roots = {
        "accounts",
        "api",
        "challenge",
        "checkpoint",
        "direct",
        "explore",
        "oauth",
        "p",
        "privacy",
        "reel",
        "reels",
        "stories",
        "terms",
        "web",
    }
    return path_parts[0].lower() not in reserved_roots


def _is_open_account_intermediate_url(url: str) -> bool:
    normalized = (url or "").lower()
    return any(hint in normalized for hint in INTERMEDIATE_ACCOUNT_URL_HINTS) or _is_instagram_profile_like_url(url)


def _is_blank_page_url(url: str) -> bool:
    normalized = (url or "").strip().lower()
    return not normalized or normalized == "about:blank"


def _normalize_username_for_path(value: str = "") -> str:
    return value.strip().replace("@", "").replace(" ", "").lower()


def _profile_url_for_username(username: str) -> str:
    return f"https://www.instagram.com/{_normalize_username_for_path(username)}/"


def _is_profile_page_for_username(url: str, username: str) -> bool:
    normalized_username = _normalize_username_for_path(username)
    if not normalized_username:
        return False

    parsed = urlparse(url or "")
    normalized_path = (parsed.path or "/").strip("/").lower()
    return parsed.netloc.lower().endswith(INSTAGRAM_HOST) and normalized_path == normalized_username


def _build_profile_surface_ready_selectors(username: str) -> list[str]:
    normalized_username = _normalize_username_for_path(username)
    return [
        *PROFILE_MESSAGE_BUTTON_SELECTORS,
        *PROFILE_OPTIONS_BUTTON_SELECTORS,
        *PROFILE_RELATIONSHIP_BUTTON_SELECTORS,
        *PROFILE_SURFACE_BASE_SELECTORS,
        f"a[href='/{normalized_username}/followers/']",
        f"a[href='/{normalized_username}/following/']",
    ]


def _next_dm_contact_methods() -> list[str]:
    plan = build_unknown_dm_strategy_plan()
    return plan.ordered_strategies()


def _preferred_dm_contact_methods(
    has_active_story: bool,
    has_story_highlights: bool = False,
) -> list[str]:
    return _available_dm_contact_methods(
        has_active_story=has_active_story,
        has_story_highlights=has_story_highlights,
    )


def _build_account_profile_slug(value: str = "") -> str:
    normalized = _normalize_username_for_path(value)
    safe = []
    for char in normalized:
        if char.isalnum() or char in "._-":
            safe.append(char)
        else:
            safe.append("-")
    slug = "".join(safe).strip("-")
    return slug or "account"


def _stable_account_profile_path(account: Dict[str, Any]) -> pathlib.Path:
    profile_key = str(account.get("profile_key") or "").strip()
    if profile_key:
        return SESSIONS_DIR / _build_account_profile_slug(profile_key)
    username = (
        account.get("normalized_username")
        or account.get("instagram_username")
        or account.get("username")
        or ""
    )
    return SESSIONS_DIR / _build_account_profile_slug(str(username))


def _legacy_account_profile_candidates(
    account: Dict[str, Any], stable_profile_path: pathlib.Path
) -> list[pathlib.Path]:
    candidates: list[pathlib.Path] = []
    configured_path = (account.get("browser_profile_path") or "").strip()
    if configured_path:
        candidates.append(pathlib.Path(configured_path))

    account_id = account.get("id")
    if account_id is not None:
        legacy_path = SESSIONS_DIR / f"{account_id}-{stable_profile_path.name}"
        candidates.append(legacy_path)

    unique_candidates: list[pathlib.Path] = []
    seen_paths: set[str] = set()
    for candidate in candidates:
        candidate_key = str(candidate.resolve()) if candidate.exists() else str(candidate)
        if candidate_key in seen_paths or candidate == stable_profile_path:
            continue
        seen_paths.add(candidate_key)
        unique_candidates.append(candidate)
    return unique_candidates


def _migrate_legacy_account_profile(account: Dict[str, Any], stable_profile_path: pathlib.Path) -> None:
    if stable_profile_path.exists():
        return

    # La persistencia real vive en el perfil de Chrome. Si antes el directorio
    # estaba nombrado con el id interno, lo renombramos al nombre estable del
    # usuario para conservar exactamente la misma sesión.
    for legacy_profile_path in _legacy_account_profile_candidates(account, stable_profile_path):
        if not legacy_profile_path.exists():
            continue
        stable_profile_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            legacy_profile_path.rename(stable_profile_path)
        except OSError as error:
            raise ChromeRuntimeError(
                "No se pudo migrar el perfil persistente de Chrome a la ruta estable del usuario."
            ) from error
        LOGGER.info(
            "Migrated legacy Chrome profile for account %s: %s -> %s",
            account.get("id"),
            legacy_profile_path,
            stable_profile_path,
        )
        return


def _resolve_account_profile_path(account: Dict[str, Any]) -> str:
    profile_path = _stable_account_profile_path(account)
    _migrate_legacy_account_profile(account, profile_path)
    profile_path.mkdir(parents=True, exist_ok=True)
    return str(profile_path.resolve())


def _normalize_totp_secret(secret: str) -> str:
    candidate = secret.strip()
    if candidate.lower().startswith("otpauth://"):
        parsed = urlparse(candidate)
        query = parse_qs(parsed.query)
        candidate = query.get("secret", [""])[0]
    return candidate.replace(" ", "").replace("-", "").upper()


def resolve_totp_code(secret: str, timestamp: Optional[int] = None) -> str:
    normalized = _normalize_totp_secret(secret)
    if not normalized:
        raise ValueError("Missing TOTP secret.")

    padded = normalized + "=" * ((8 - len(normalized) % 8) % 8)
    key = base64.b32decode(padded, casefold=True)
    counter = int((timestamp or time.time()) // 30)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    token = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{token % 1_000_000:06d}"


async def _inspect_login_page(page: Page) -> LoginPageInspection:
    url = _normalized_page_url(page)
    body_text = await _read_body_text(page)
    title = await _read_page_title(page)
    username_matches = await _collect_visible_selectors(page, LOGIN_USERNAME_SELECTORS)
    password_matches = await _collect_visible_selectors(page, LOGIN_PASSWORD_SELECTORS)
    submit_matches = await _collect_visible_selectors(page, LOGIN_SUBMIT_SELECTORS)
    visible_inputs = await _describe_visible_inputs(page)
    looks_like_login = _looks_like_login_page(
        url=url,
        title=title,
        body_text=body_text,
        username_matches=username_matches,
        password_matches=password_matches,
        submit_matches=submit_matches,
        visible_inputs=visible_inputs,
    )
    looks_like_interstitial = _looks_like_interstitial_page(title=title, body_text=body_text)
    network_url_detail = _classify_network_reputation_url(url)
    network_body_detail = _classify_network_reputation_body(body_text)
    blocked_detail = _classify_blocked_url(url)

    if network_url_detail or network_body_detail:
        return LoginPageInspection(
            url=url,
            title=title,
            body_text=body_text,
            page_state="blocked",
            page_detail=network_url_detail or network_body_detail or "network reputation warning detected",
            username_matches=username_matches,
            password_matches=password_matches,
            submit_matches=submit_matches,
            visible_inputs=visible_inputs,
            looks_like_login=looks_like_login,
            looks_like_interstitial=looks_like_interstitial,
        )

    if _is_blank_page_url(url):
        return LoginPageInspection(
            url=url,
            title=title,
            body_text=body_text,
            page_state="failed",
            page_detail="Chrome is still on about:blank; Instagram has not loaded yet",
            username_matches=username_matches,
            password_matches=password_matches,
            submit_matches=submit_matches,
            visible_inputs=visible_inputs,
            looks_like_login=looks_like_login,
            looks_like_interstitial=looks_like_interstitial,
        )

    if blocked_detail:
        return LoginPageInspection(
            url=url,
            title=title,
            body_text=body_text,
            page_state="blocked",
            page_detail=blocked_detail,
            username_matches=username_matches,
            password_matches=password_matches,
            submit_matches=submit_matches,
            visible_inputs=visible_inputs,
            looks_like_login=looks_like_login,
            looks_like_interstitial=looks_like_interstitial,
        )

    blocked_body_detail = _classify_blocked_body_detail(body_text)
    if blocked_body_detail and any(hint in body_text for hint in BLOCKED_BODY_HINTS):
        return LoginPageInspection(
            url=url,
            title=title,
            body_text=body_text,
            page_state="blocked",
            page_detail=blocked_body_detail,
            username_matches=username_matches,
            password_matches=password_matches,
            submit_matches=submit_matches,
            visible_inputs=visible_inputs,
            looks_like_login=looks_like_login,
            looks_like_interstitial=looks_like_interstitial,
        )

    if any(hint in body_text for hint in INVALID_CREDENTIAL_HINTS):
        return LoginPageInspection(
            url=url,
            title=title,
            body_text=body_text,
            page_state="disconnected",
            page_detail="invalid credentials",
            username_matches=username_matches,
            password_matches=password_matches,
            submit_matches=submit_matches,
            visible_inputs=visible_inputs,
            looks_like_login=looks_like_login,
            looks_like_interstitial=looks_like_interstitial,
        )

    if _is_inbox_url(url):
        inbox_locator = await _wait_for_visible_locator(page, INBOX_READY_SELECTORS, 1_200)
        if inbox_locator:
            page_state = "inbox"
            page_detail = "instagram inbox verified"
        else:
            page_state = "inbox_navigation"
            page_detail = "instagram inbox opened; waiting for direct controls"
        return LoginPageInspection(
            url=url,
            title=title,
            body_text=body_text,
            page_state=page_state,
            page_detail=page_detail,
            username_matches=username_matches,
            password_matches=password_matches,
            submit_matches=submit_matches,
            visible_inputs=visible_inputs,
            looks_like_login=looks_like_login,
            looks_like_interstitial=looks_like_interstitial,
        )

    if _is_two_factor_url(url):
        if _has_invalid_two_factor_hint(title, body_text):
            page_state = "disconnected"
            page_detail = "2fa code was rejected"
        else:
            page_state = "two_factor"
            page_detail = "instagram two-factor challenge detected"
        return LoginPageInspection(
            url=url,
            title=title,
            body_text=body_text,
            page_state=page_state,
            page_detail=page_detail,
            username_matches=username_matches,
            password_matches=password_matches,
            submit_matches=submit_matches,
            visible_inputs=visible_inputs,
            looks_like_login=looks_like_login,
            looks_like_interstitial=looks_like_interstitial,
        )

    two_factor_input = await _wait_for_visible_locator(page, TWO_FACTOR_INPUT_SELECTORS, 250)
    if two_factor_input and not (username_matches and password_matches):
        if _has_invalid_two_factor_hint(title, body_text):
            page_state = "disconnected"
            page_detail = "2fa code was rejected"
        elif any(hint in body_text for hint in TWO_FACTOR_BODY_HINTS) or _is_instagram_page(url):
            page_state = "two_factor"
            page_detail = "instagram two-factor code entry detected"
        else:
            page_state = "unknown"
            page_detail = "unexpected page during login: two-factor-like input detected"
        return LoginPageInspection(
            url=url,
            title=title,
            body_text=body_text,
            page_state=page_state,
            page_detail=page_detail,
            username_matches=username_matches,
            password_matches=password_matches,
            submit_matches=submit_matches,
            visible_inputs=visible_inputs,
            looks_like_login=looks_like_login,
            looks_like_interstitial=looks_like_interstitial,
        )

    if username_matches and password_matches:
        return LoginPageInspection(
            url=url,
            title=title,
            body_text=body_text,
            page_state="login_form",
            page_detail="instagram login form ready",
            username_matches=username_matches,
            password_matches=password_matches,
            submit_matches=submit_matches,
            visible_inputs=visible_inputs,
            looks_like_login=looks_like_login,
            looks_like_interstitial=looks_like_interstitial,
        )

    if looks_like_login:
        if looks_like_interstitial and not username_matches:
            page_detail = "instagram consent/interstitial page is visible before the login form"
            page_state = "interstitial"
        elif password_matches and not username_matches:
            page_detail = "instagram login page shows the password field but the username field is still unavailable"
            page_state = "login_navigation"
        elif username_matches and not password_matches:
            page_detail = "instagram login page shows the username field but the password field is still unavailable"
            page_state = "login_navigation"
        else:
            page_detail = "instagram login page opened but the form is still loading"
            page_state = "login_navigation"
        return LoginPageInspection(
            url=url,
            title=title,
            body_text=body_text,
            page_state=page_state,
            page_detail=page_detail,
            username_matches=username_matches,
            password_matches=password_matches,
            submit_matches=submit_matches,
            visible_inputs=visible_inputs,
            looks_like_login=looks_like_login,
            looks_like_interstitial=looks_like_interstitial,
        )

    if _is_feed_url(url):
        return LoginPageInspection(
            url=url,
            title=title,
            body_text=body_text,
            page_state="feed",
            page_detail="instagram home feed reached",
            username_matches=username_matches,
            password_matches=password_matches,
            submit_matches=submit_matches,
            visible_inputs=visible_inputs,
            looks_like_login=looks_like_login,
            looks_like_interstitial=looks_like_interstitial,
        )

    if _is_open_account_intermediate_url(url):
        return LoginPageInspection(
            url=url,
            title=title,
            body_text=body_text,
            page_state="intermediate_page",
            page_detail=f"instagram opened a recoverable intermediate page: {urlparse(url).path or '/'}",
            username_matches=username_matches,
            password_matches=password_matches,
            submit_matches=submit_matches,
            visible_inputs=visible_inputs,
            looks_like_login=looks_like_login,
            looks_like_interstitial=looks_like_interstitial,
        )

    if any(hint in url for hint in POST_LOGIN_URL_HINTS):
        return LoginPageInspection(
            url=url,
            title=title,
            body_text=body_text,
            page_state="post_login",
            page_detail="instagram post-login confirmation page detected",
            username_matches=username_matches,
            password_matches=password_matches,
            submit_matches=submit_matches,
            visible_inputs=visible_inputs,
            looks_like_login=looks_like_login,
            looks_like_interstitial=looks_like_interstitial,
        )

    if looks_like_interstitial and _is_instagram_page(url):
        return LoginPageInspection(
            url=url,
            title=title,
            body_text=body_text,
            page_state="interstitial",
            page_detail="instagram consent/interstitial page is blocking the login form",
            username_matches=username_matches,
            password_matches=password_matches,
            submit_matches=submit_matches,
            visible_inputs=visible_inputs,
            looks_like_login=looks_like_login,
            looks_like_interstitial=looks_like_interstitial,
        )

    if _is_instagram_page(url):
        return LoginPageInspection(
            url=url,
            title=title,
            body_text=body_text,
            page_state="unexpected_instagram",
            page_detail=f"instagram redirected to {urlparse(url).path or '/'} before the login form was ready",
            username_matches=username_matches,
            password_matches=password_matches,
            submit_matches=submit_matches,
            visible_inputs=visible_inputs,
            looks_like_login=looks_like_login,
            looks_like_interstitial=looks_like_interstitial,
        )

    return LoginPageInspection(
        url=url,
        title=title,
        body_text=body_text,
        page_state="unknown",
        page_detail=f"unexpected page during login: {url or 'blank page'}",
        username_matches=username_matches,
        password_matches=password_matches,
        submit_matches=submit_matches,
        visible_inputs=visible_inputs,
        looks_like_login=looks_like_login,
        looks_like_interstitial=looks_like_interstitial,
    )


async def _classify_page_state(page: Page) -> tuple[str, str]:
    inspection = await _inspect_login_page(page)
    return inspection.page_state, inspection.page_detail


def _build_two_factor_runtime_detail(
    submit_attempt: TwoFactorSubmissionAttempt,
    observation: TwoFactorPostSubmitObservation,
) -> str:
    return (
        f"2fa_submit_url={submit_attempt.submit_url or 'blank'}; "
        f"final_url={observation.final_url or 'blank'}; "
        f"enter_used={_bool_flag(submit_attempt.enter_used)}; "
        f"verify_button_found={_bool_flag(submit_attempt.verify_button_found)}; "
        f"verify_button_clicked={_bool_flag(submit_attempt.verify_button_clicked)}; "
        f"verify_button_selector={submit_attempt.verify_button_selector or 'none'}; "
        f"page_stayed_on_2fa={_bool_flag(observation.page_stayed_on_two_factor)}; "
        f"invalid_code_hint_visible={_bool_flag(observation.invalid_code_hint_visible)}; "
        f"navigation_occurred={_bool_flag(observation.navigation_occurred)}; "
        f"state_transition_occurred={_bool_flag(observation.state_transition_occurred)}; "
        f"save_login_prompt_visible={_bool_flag(observation.save_login_prompt_visible)}; "
        f"final_state={observation.final_state}; "
        f"final_detail={observation.final_detail}"
    )


async def _observe_two_factor_post_submit_state(
    page: Page,
    submit_attempt: TwoFactorSubmissionAttempt,
    progress: Optional[ProgressCallback] = None,
) -> tuple[str, TwoFactorPostSubmitObservation]:
    deadline = time.monotonic() + POST_SUBMIT_TIMEOUT_SECONDS
    fallback_enter_allowed = submit_attempt.verify_button_clicked and not submit_attempt.enter_used
    fallback_enter_at = time.monotonic() + 2.5
    last_inspection = await _inspect_login_page(page)
    saw_save_login_prompt = _has_save_login_info_prompt(
        last_inspection.title,
        last_inspection.body_text,
    )
    navigation_occurred = bool(
        last_inspection.url and last_inspection.url != submit_attempt.submit_url
    )
    state_transition_occurred = last_inspection.page_state != "two_factor" or saw_save_login_prompt

    while time.monotonic() < deadline:
        await _dismiss_instagram_prompts(page)
        inspection = await _inspect_login_page(page)
        last_inspection = inspection
        invalid_code_hint_visible = _has_invalid_two_factor_hint(
            inspection.title,
            inspection.body_text,
        )
        save_login_prompt_visible = _has_save_login_info_prompt(
            inspection.title,
            inspection.body_text,
        )
        if save_login_prompt_visible:
            saw_save_login_prompt = True
        if inspection.url and inspection.url != submit_attempt.submit_url:
            navigation_occurred = True
        if inspection.page_state != "two_factor" or saw_save_login_prompt:
            state_transition_occurred = True

        if invalid_code_hint_visible and (
            inspection.page_state in {"two_factor", "disconnected"} or _is_two_factor_url(inspection.url)
        ):
            return "invalid_code", TwoFactorPostSubmitObservation(
                final_url=inspection.url,
                final_state=inspection.page_state,
                final_detail="2fa code was rejected",
                page_stayed_on_two_factor=True,
                invalid_code_hint_visible=True,
                navigation_occurred=navigation_occurred,
                state_transition_occurred=state_transition_occurred,
                save_login_prompt_visible=saw_save_login_prompt,
            )

        if inspection.page_state == "blocked":
            return "blocked", TwoFactorPostSubmitObservation(
                final_url=inspection.url,
                final_state=inspection.page_state,
                final_detail=inspection.page_detail,
                page_stayed_on_two_factor=False,
                invalid_code_hint_visible=False,
                navigation_occurred=navigation_occurred,
                state_transition_occurred=state_transition_occurred,
                save_login_prompt_visible=saw_save_login_prompt,
            )

        if inspection.page_state in {
            "inbox",
            "inbox_navigation",
            "feed",
            "post_login",
            "unexpected_instagram",
        } or saw_save_login_prompt:
            final_state = "save_login_prompt" if saw_save_login_prompt else inspection.page_state
            final_detail = (
                "instagram save login info prompt detected after 2fa submit"
                if saw_save_login_prompt
                else inspection.page_detail
            )
            return "verify_inbox", TwoFactorPostSubmitObservation(
                final_url=inspection.url,
                final_state=final_state,
                final_detail=final_detail,
                page_stayed_on_two_factor=False,
                invalid_code_hint_visible=False,
                navigation_occurred=navigation_occurred,
                state_transition_occurred=True,
                save_login_prompt_visible=saw_save_login_prompt,
            )

        if inspection.page_state == "disconnected":
            return "disconnected", TwoFactorPostSubmitObservation(
                final_url=inspection.url,
                final_state=inspection.page_state,
                final_detail=inspection.page_detail,
                page_stayed_on_two_factor=False,
                invalid_code_hint_visible=False,
                navigation_occurred=navigation_occurred,
                state_transition_occurred=state_transition_occurred,
                save_login_prompt_visible=saw_save_login_prompt,
            )

        if (
            inspection.page_state == "two_factor"
            and fallback_enter_allowed
            and time.monotonic() >= fallback_enter_at
            and not navigation_occurred
            and not invalid_code_hint_visible
        ):
            await page.keyboard.press("Enter")
            submit_attempt.enter_used = True
            fallback_enter_allowed = False
            await _report_progress(
                progress,
                "two-factor verify button did not trigger navigation yet; sending Enter fallback",
            )
            await page.wait_for_timeout(400)
            continue

        await page.wait_for_timeout(STEP_POLL_INTERVAL_MS)

    timeout_invalid_code_hint = _has_invalid_two_factor_hint(
        last_inspection.title,
        last_inspection.body_text,
    )
    timeout_save_login_prompt = saw_save_login_prompt or _has_save_login_info_prompt(
        last_inspection.title,
        last_inspection.body_text,
    )
    timeout_stayed_on_two_factor = (
        last_inspection.page_state == "two_factor" or _is_two_factor_url(last_inspection.url)
    )
    return "timeout", TwoFactorPostSubmitObservation(
        final_url=last_inspection.url,
        final_state=last_inspection.page_state,
        final_detail=last_inspection.page_detail,
        page_stayed_on_two_factor=timeout_stayed_on_two_factor,
        invalid_code_hint_visible=timeout_invalid_code_hint,
        navigation_occurred=navigation_occurred,
        state_transition_occurred=state_transition_occurred,
        save_login_prompt_visible=timeout_save_login_prompt,
    )


async def _complete_two_factor_step(
    page: Page, account: Dict[str, Any], progress: Optional[ProgressCallback] = None
) -> Dict[str, Any]:
    secret = (account.get("secret_totp") or "").strip()
    if not secret:
        return {
            "result": {
                "status": "disconnected",
                "login_job_state": "idle",
                "status_detail": "instagram requested 2fa but no local TOTP secret is saved",
            }
        }

    try:
        code = resolve_totp_code(secret)
    except Exception:
        return {
            "result": {
                "status": "disconnected",
                "login_job_state": "idle",
                "status_detail": "local TOTP secret is invalid and cannot generate a 6-digit code",
            }
        }

    await _report_progress(progress, "entering two-factor code")
    locator = await _wait_for_visible_locator(page, TWO_FACTOR_INPUT_SELECTORS, LOGIN_FIELD_TIMEOUT_MS)
    if not locator:
        return {
            "result": {
                "status": "disconnected",
                "login_job_state": "idle",
                "status_detail": "instagram requested 2fa but the code input was not found",
            }
        }

    await _fill_visible_locator(page, locator, code)
    await page.wait_for_timeout(random.randint(LOGIN_DELAY_MIN_MS, LOGIN_DELAY_MAX_MS))
    await _report_progress(progress, "submitting two-factor code")
    submit_url = _normalized_page_url(page)
    verify_button, verify_button_selector = await _wait_for_visible_selector_match(
        page,
        TWO_FACTOR_SUBMIT_SELECTORS,
        2_000,
    )
    verify_button_found = verify_button is not None
    verify_button_clicked = False
    if verify_button:
        try:
            await verify_button.click()
            verify_button_clicked = True
        except Exception:
            verify_button_clicked = False
    enter_used = False
    if not verify_button_clicked:
        await page.keyboard.press("Enter")
        enter_used = True

    submit_attempt = TwoFactorSubmissionAttempt(
        submit_url=submit_url,
        enter_used=enter_used,
        verify_button_found=verify_button_found,
        verify_button_clicked=verify_button_clicked,
        verify_button_selector=verify_button_selector,
    )
    await _report_progress(
        progress,
        (
            "two-factor code submitted; "
            f"enter_used={_bool_flag(submit_attempt.enter_used)}; "
            f"verify_button_found={_bool_flag(submit_attempt.verify_button_found)}; "
            f"verify_button_clicked={_bool_flag(submit_attempt.verify_button_clicked)}; "
            f"verify_button_selector={submit_attempt.verify_button_selector or 'none'}"
        ),
    )
    transition, observation = await _observe_two_factor_post_submit_state(
        page,
        submit_attempt,
        progress,
    )
    runtime_detail = _build_two_factor_runtime_detail(submit_attempt, observation)
    await _report_progress(progress, f"two-factor submit settled; {runtime_detail}")

    if transition == "verify_inbox":
        return {"verify_inbox": True, "runtime_detail": runtime_detail}

    if transition == "blocked":
        status = "challenge"
        base_detail = observation.final_detail
    elif transition == "invalid_code":
        status = "disconnected"
        base_detail = observation.final_detail
    elif transition == "timeout":
        status = "disconnected"
        if observation.page_stayed_on_two_factor:
            base_detail = "instagram 2fa remained unresolved after submitting the code"
        else:
            base_detail = f"instagram 2fa submit did not settle before timeout: {observation.final_detail}"
    else:
        status = "disconnected"
        base_detail = observation.final_detail

    return {
        "result": {
            "status": status,
            "login_job_state": "idle",
            "status_detail": _append_runtime_detail(base_detail, runtime_detail),
        }
    }


async def _verify_inbox(
    page: Page,
    context: BrowserContext,
    account: Dict[str, Any],
    progress: Optional[ProgressCallback] = None,
    runtime_detail: Optional[str] = None,
) -> Dict[str, Any]:
    await _report_progress(progress, "navigating to inbox")
    try:
        await page.goto(INBOX_URL, wait_until="domcontentloaded", timeout=LOGIN_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        return {
            "status": "disconnected",
            "login_job_state": "idle",
            "status_detail": _append_runtime_detail(
                "instagram inbox verification timed out while opening the inbox",
                runtime_detail,
            ),
        }

    await _dismiss_instagram_prompts(page)
    deadline = time.monotonic() + INBOX_VERIFY_TIMEOUT_SECONDS
    last_detail = "instagram inbox verification is still in progress"

    while time.monotonic() < deadline:
        page_state, detail = await _classify_page_state(page)
        last_detail = detail
        if page_state == "inbox":
            result = {
                "status": "connected",
                "login_job_state": "idle",
                "status_detail": _append_runtime_detail(
                    (
                        "instagram inbox verified; la persistencia se delega "
                        "completamente al perfil de Chrome en user_data_dir"
                    ),
                    runtime_detail,
                ),
            }
            return await _attach_runtime_snapshot(result, context, page, account)
        if page_state == "blocked":
            return {
                "status": "challenge",
                "login_job_state": "idle",
                "status_detail": _append_runtime_detail(detail, runtime_detail),
            }
        if page_state == "disconnected":
            return {
                "status": "disconnected",
                "login_job_state": "idle",
                "status_detail": _append_runtime_detail(detail, runtime_detail),
            }
        if page_state in {"login_form", "login_navigation", "two_factor"}:
            return {
                "status": "disconnected",
                "login_job_state": "idle",
                "status_detail": _append_runtime_detail(
                    f"instagram login did not reach the inbox: {detail}",
                    runtime_detail,
                ),
            }
        await page.wait_for_timeout(STEP_POLL_INTERVAL_MS)
        await _dismiss_instagram_prompts(page)

    return {
        "status": "disconnected",
        "login_job_state": "idle",
        "status_detail": _append_runtime_detail(
            f"instagram inbox could not be verified within 20 seconds: {last_detail}",
            runtime_detail,
        ),
    }


async def _read_runtime_browser_fingerprint(page: Page, account: Dict[str, Any]) -> Dict[str, str]:
    try:
        payload = await page.evaluate(
            """
            () => ({
              user_agent: navigator.userAgent || '',
              locale:
                (Array.isArray(navigator.languages) && navigator.languages.length
                  ? navigator.languages[0]
                  : navigator.language) || '',
              timezone_id: Intl.DateTimeFormat().resolvedOptions().timeZone || '',
            })
            """
        )
    except Exception:
        payload = {}

    account_fingerprint = _build_browser_fingerprint(account)
    user_agent = str((payload or {}).get("user_agent") or account_fingerprint["user_agent"]).strip()
    locale = normalize_spanish_locale((payload or {}).get("locale") or account_fingerprint["locale"])
    timezone_id = resolve_runtime_timezone_id(
        (payload or {}).get("timezone_id") or account_fingerprint["timezone_id"],
        ((account.get("proxy") or {}) if isinstance(account.get("proxy"), dict) else {}).get("timezone_id"),
    )
    return {
        "runtime_user_agent": user_agent,
        "runtime_locale": locale,
        "runtime_timezone_id": timezone_id,
    }


async def _capture_runtime_snapshot(
    context: BrowserContext,
    page: Page,
    account: Dict[str, Any],
) -> Dict[str, Any]:
    snapshot_at = datetime.now(timezone.utc).isoformat()
    cookies = await context.cookies([LOGIN_URL, FEED_URL, INBOX_URL])
    instagram_cookies = [
        cookie
        for cookie in cookies
        if "instagram.com" in str(cookie.get("domain") or "").lower()
    ]
    storage_state = await context.storage_state()
    runtime_fingerprint = await _read_runtime_browser_fingerprint(page, account)
    profile_key = _build_browser_fingerprint(account)["profile_key"]
    return {
        "session_cookies": instagram_cookies,
        "cookies_extracted_at": snapshot_at,
        "session_storage_state": storage_state,
        "session_state_extracted_at": snapshot_at,
        "runtime_user_agent": runtime_fingerprint["runtime_user_agent"],
        "runtime_locale": runtime_fingerprint["runtime_locale"],
        "runtime_timezone_id": runtime_fingerprint["runtime_timezone_id"],
        "runtime_fingerprint_checked_at": snapshot_at,
        "profile_key": profile_key,
        "last_login_error_code": "",
    }


async def _attach_runtime_snapshot(
    result: Dict[str, Any],
    context: BrowserContext,
    page: Page,
    account: Dict[str, Any],
) -> Dict[str, Any]:
    if result.get("status") != "connected":
        return result

    enriched = dict(result)
    try:
        enriched.update(await _capture_runtime_snapshot(context, page, account))
    except Exception as error:
        LOGGER.warning(
            "Failed to capture session snapshot for account %s: %s",
            account.get("id"),
            error,
        )
        runtime_fingerprint = await _read_runtime_browser_fingerprint(page, account)
        profile_key = _build_browser_fingerprint(account)["profile_key"]
        enriched.update(
            {
                "runtime_user_agent": runtime_fingerprint["runtime_user_agent"],
                "runtime_locale": runtime_fingerprint["runtime_locale"],
                "runtime_timezone_id": runtime_fingerprint["runtime_timezone_id"],
                "runtime_fingerprint_checked_at": datetime.now(timezone.utc).isoformat(),
                "profile_key": profile_key,
                "last_login_error_code": "",
            }
        )
    return enriched


def _format_selector_candidates(selectors: list[str]) -> str:
    return "[" + ", ".join(selectors) + "]"


def _format_match_list(matches: list[str]) -> str:
    return "[" + ", ".join(matches) + "]" if matches else "[]"


def _format_visible_inputs(inputs: list[str]) -> str:
    return "[" + "; ".join(inputs) + "]" if inputs else "[]"


def _build_login_readiness_failure_detail(
    inspection: LoginPageInspection, timeout_ms: int
) -> str:
    timeout_seconds = max(1, int(timeout_ms / 1000))

    if inspection.page_state == "blocked":
        base_detail = inspection.page_detail
    elif inspection.page_state == "interstitial":
        base_detail = (
            f"instagram consent/interstitial page blocked the login form within {timeout_seconds} seconds"
        )
    elif inspection.page_state in {"feed", "inbox", "inbox_navigation", "post_login"}:
        base_detail = (
            f"instagram reached an already authenticated page before the login form appeared within {timeout_seconds} seconds"
        )
    elif inspection.page_state == "unexpected_instagram":
        base_detail = (
            f"unexpected instagram page prevented login form detection within {timeout_seconds} seconds"
        )
    elif inspection.page_state == "login_navigation":
        if inspection.password_matches and not inspection.username_matches:
            base_detail = (
                f"instagram login page showed the password field but not the username field within {timeout_seconds} seconds"
            )
        elif inspection.username_matches and not inspection.password_matches:
            base_detail = (
                f"instagram login page showed the username field but not the password field within {timeout_seconds} seconds"
            )
        else:
            base_detail = f"instagram login page did not fully load within {timeout_seconds} seconds"
    else:
        base_detail = f"instagram username field was not found within {timeout_seconds} seconds"

    return (
        f"{base_detail}; final_url={inspection.url or 'blank'}; "
        f"page_state={inspection.page_state}; page_detail={inspection.page_detail}; "
        f"looks_like_login={'yes' if inspection.looks_like_login else 'no'}; "
        f"looks_like_interstitial={'yes' if inspection.looks_like_interstitial else 'no'}; "
        f"username_selectors_tried={_format_selector_candidates(LOGIN_USERNAME_SELECTORS)}; "
        f"visible_username_selectors={_format_match_list(inspection.username_matches)}; "
        f"visible_password_field={'yes' if bool(inspection.password_matches) else 'no'}; "
        f"visible_password_selectors={_format_match_list(inspection.password_matches)}; "
        f"visible_submit_selectors={_format_match_list(inspection.submit_matches)}; "
        f"visible_inputs={_format_visible_inputs(inspection.visible_inputs)}"
    )


async def _wait_for_login_form_ready(
    page: Page,
    progress: Optional[ProgressCallback] = None,
    timeout_ms: int = LOGIN_FIELD_TIMEOUT_MS,
) -> Dict[str, Any]:
    await _report_progress(progress, "waiting for instagram login page")
    deadline = time.monotonic() + timeout_ms / 1000
    last_inspection = LoginPageInspection(
        url="",
        title="",
        body_text="",
        page_state="unknown",
        page_detail="instagram login form is still loading",
        username_matches=[],
        password_matches=[],
        submit_matches=[],
        visible_inputs=[],
        looks_like_login=False,
        looks_like_interstitial=False,
    )

    recovery_attempted = False
    while time.monotonic() < deadline:
        await _dismiss_instagram_prompts(page)
        inspection = await _inspect_login_page(page)
        last_inspection = inspection
        page_state = inspection.page_state
        detail = inspection.page_detail

        if page_state == "blocked":
            return {
                "ok": False,
                "result": {"status": "challenge", "login_job_state": "idle", "status_detail": detail},
            }

        if page_state in {"inbox", "inbox_navigation", "feed", "post_login"}:
            return {"ok": False, "verify_inbox": True}

        if page_state == "two_factor":
            return {"ok": False, "resume_post_submit": True}

        if inspection.username_matches and inspection.password_matches:
            username_locator = page.locator(inspection.username_matches[0]).first
            password_locator = page.locator(inspection.password_matches[0]).first
            await _report_progress(
                progress,
                (
                    "login form ready; "
                    f"username_selector={inspection.username_matches[0]}; "
                    f"password_selector={inspection.password_matches[0]}"
                ),
            )
            return {
                "ok": True,
                "username_locator": username_locator,
                "password_locator": password_locator,
                "username_selector": inspection.username_matches[0],
                "password_selector": inspection.password_matches[0],
            }

        if not recovery_attempted and await _recover_instagram_login_surface(
            page,
            inspection,
            progress,
        ):
            recovery_attempted = True
            continue

        await page.wait_for_timeout(STEP_POLL_INTERVAL_MS)

    failure_detail = _build_login_readiness_failure_detail(last_inspection, timeout_ms)
    await _report_progress(progress, failure_detail)
    return {
        "ok": False,
        "result": {
            "status": "disconnected",
            "login_job_state": "idle",
            "status_detail": failure_detail,
        },
    }

async def _submit_login_form(page: Page) -> None:
    await page.wait_for_timeout(random.randint(LOGIN_DELAY_MIN_MS, LOGIN_DELAY_MAX_MS))
    submitted = await _click_first_visible(page, LOGIN_SUBMIT_SELECTORS)
    if not submitted:
        await page.keyboard.press("Enter")


async def _wait_for_post_submit_outcome(
    page: Page,
    context: BrowserContext,
    account: Dict[str, Any],
    progress: Optional[ProgressCallback] = None,
) -> Dict[str, Any]:
    deadline = time.monotonic() + POST_SUBMIT_TIMEOUT_SECONDS
    two_factor_attempted = False
    last_detail = "instagram login submission is still in progress"

    while time.monotonic() < deadline:
        await _dismiss_instagram_prompts(page)
        page_state, detail = await _classify_page_state(page)
        last_detail = detail

        if page_state == "two_factor":
            two_factor_attempted = True
            await _report_progress(progress, "two-factor challenge detected")
            two_factor_result = await _complete_two_factor_step(page, account, progress)
            if two_factor_result.get("verify_inbox"):
                await _report_progress(progress, "two-factor passed; verifying inbox")
                return {
                    "final": True,
                    "result": await _verify_inbox(
                        page,
                        context,
                        account,
                        progress,
                        runtime_detail=two_factor_result.get("runtime_detail"),
                    ),
                }
            return {"final": True, "result": two_factor_result["result"]}

        if page_state == "blocked":
            return {
                "final": True,
                "result": {"status": "challenge", "login_job_state": "idle", "status_detail": detail},
            }

        if page_state == "disconnected":
            if two_factor_attempted or "2fa" in detail:
                return {
                    "final": True,
                    "result": {
                        "status": "disconnected",
                        "login_job_state": "idle",
                        "status_detail": detail,
                    },
                }
            return {
                "final": False,
                "result": {
                    "status": "disconnected",
                    "login_job_state": "idle",
                    "status_detail": detail,
                },
            }

        if page_state in {"inbox", "inbox_navigation", "feed", "post_login"}:
            await _report_progress(progress, "login passed; verifying inbox")
            return {
                "final": True,
                "result": await _verify_inbox(page, context, account, progress),
            }

        await page.wait_for_timeout(STEP_POLL_INTERVAL_MS)

    return {
        "final": two_factor_attempted,
        "result": {
            "status": "disconnected",
            "login_job_state": "idle",
            "status_detail": (
                "instagram 2fa verification did not complete successfully"
                if two_factor_attempted
                else f"instagram login did not complete after submit: {last_detail}"
            ),
        },
    }


async def _check_existing_authenticated_session(
    page: Page,
    context: BrowserContext,
    account: Dict[str, Any],
    progress: Optional[ProgressCallback] = None,
) -> Optional[Dict[str, Any]]:
    await _report_progress(progress, "verificando sesión existente")
    await page.goto(FEED_URL, wait_until="domcontentloaded", timeout=LOGIN_TIMEOUT_MS)
    await _dismiss_instagram_prompts(page)

    page_state, detail = await _classify_page_state(page)
    if page_state == "blocked":
        return {"status": "challenge", "login_job_state": "idle", "status_detail": detail}

    if page_state in {"feed", "inbox", "inbox_navigation", "post_login"}:
        await _report_progress(progress, "sesión activa detectada")
        return await _verify_inbox(page, context, account, progress)

    return None


async def login_local_account(
    account: Dict[str, Any], progress: Optional[ProgressCallback] = None
) -> Dict[str, Any]:
    playwright: Optional[Playwright] = None
    context: Optional[BrowserContext] = None
    proxy_settings: Optional[Dict[str, str]] = None

    try:
        chrome_path = resolve_google_chrome_path()
        profile_path = _resolve_account_profile_path(account)
        proxy_settings = _proxy_settings(account.get("proxy"))
        profile_busy_state = await _ensure_profile_available_for_launch(
            profile_path,
            account_id=account.get("id"),
            operation_label="login launch",
        )
        if profile_busy_state is not None:
            return _build_profile_in_use_result(profile_busy_state)

        playwright = await async_playwright().start()
        await _report_progress(progress, f"google chrome executable found: {chrome_path}")
        await _report_progress(progress, f"using persistent chrome profile: {profile_path}")
        if proxy_settings:
            await _report_progress(progress, "launching Google Chrome with assigned proxy")
        else:
            await _report_progress(progress, "launching Google Chrome")
        try:
            context = await _launch_persistent_context(
                playwright,
                chrome_path=chrome_path,
                profile_path=profile_path,
                account=account,
                proxy_settings=proxy_settings,
                progress=progress,
            )
        except Exception as error:
            state_after_failure = _inspect_profile_runtime_state(profile_path)
            if _looks_like_profile_in_use_error(error) or (
                state_after_failure.profile_locked or state_after_failure.browser_process_active
            ):
                LOGGER.warning(
                    "Login launch failed because the Chrome profile is busy for account %s: %s; error=%s",
                    account.get("id"),
                    json.dumps(_profile_runtime_log_payload(state_after_failure), sort_keys=True),
                    error,
                )
                return _build_profile_in_use_result(state_after_failure)
            if _looks_like_proxy_launch_error(error):
                return _proxy_launch_failure_result_from_error(error)
            raise
        page = await _get_active_page(context)
        existing_session_result = await _check_existing_authenticated_session(
            page,
            context,
            account,
            progress,
        )
        if existing_session_result is not None:
            return existing_session_result
        await _report_progress(progress, "opening instagram login")
        await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=LOGIN_TIMEOUT_MS)
        await _dismiss_instagram_prompts(page)

        last_retry_detail = "login could not pass the required stage"

        for attempt_number in range(1, MAX_LOGIN_ATTEMPTS + 1):
            readiness = await _wait_for_login_form_ready(page, progress)
            if readiness.get("verify_inbox"):
                return await _verify_inbox(page, context, account, progress)
            if readiness.get("resume_post_submit"):
                outcome = await _wait_for_post_submit_outcome(page, context, account, progress)
                if outcome["final"]:
                    return outcome["result"]
                last_retry_detail = outcome["result"]["status_detail"]
                if attempt_number >= MAX_LOGIN_ATTEMPTS:
                    break
                await _report_progress(
                    progress,
                    f"login attempt {attempt_number}/{MAX_LOGIN_ATTEMPTS} did not pass; retrying",
                )
                await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=LOGIN_TIMEOUT_MS)
                continue

            if not readiness.get("ok"):
                result = readiness.get("result")
                if result:
                    return result
                return {
                    "status": "disconnected",
                    "login_job_state": "idle",
                    "status_detail": "login form unavailable",
                }

            username_locator = readiness["username_locator"]
            password_locator = readiness["password_locator"]

            await _report_progress(progress, f"entering username and password (attempt {attempt_number}/{MAX_LOGIN_ATTEMPTS})")
            await _fill_visible_locator(page, username_locator, account["instagram_username"])
            await _report_progress(progress, f"username entered; waiting for password field (attempt {attempt_number}/{MAX_LOGIN_ATTEMPTS})")
            await _fill_visible_locator(page, password_locator, account["password"])
            await _report_progress(progress, f"submitting login attempt {attempt_number}/{MAX_LOGIN_ATTEMPTS}")
            await _submit_login_form(page)

            outcome = await _wait_for_post_submit_outcome(page, context, account, progress)
            if outcome["final"]:
                return outcome["result"]

            last_retry_detail = outcome["result"]["status_detail"]
            if attempt_number >= MAX_LOGIN_ATTEMPTS:
                break

            await _report_progress(
                progress,
                f"login attempt {attempt_number}/{MAX_LOGIN_ATTEMPTS} did not pass; retrying",
            )
            await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=LOGIN_TIMEOUT_MS)

        if last_retry_detail == "invalid credentials":
            final_detail = "invalid credentials after 3 attempts"
        else:
            final_detail = f"{last_retry_detail} after 3 attempts"
        return {"status": "disconnected", "login_job_state": "idle", "status_detail": final_detail}
    except ChromeRuntimeError as error:
        return _build_local_operation_failure_result("chrome_runtime_error", str(error))
    except PlaywrightTimeoutError:
        if proxy_settings:
            return _proxy_launch_failure_result("instagram no cargo usando el proxy asignado")
        return _browser_timeout_failure_result(
            "instagram login timed out while waiting for the browser"
        )
    except Exception as error:
        if _is_target_closed_error(error):
            return _browser_closed_failure_result()
        return _local_browser_failure_result(error)
    finally:
        if context is not None and playwright is not None:
            try:
                await _close_context_and_playwright_safely(
                    context,
                    playwright,
                    account_id=account.get("id"),
                )
            except Exception as error:
                LOGGER.warning("Login cleanup raised an error for account %s: %s", account.get("id"), error)
        elif playwright is not None:
            try:
                await playwright.stop()
            except Exception as error:
                LOGGER.warning("Playwright stop raised an error for account %s: %s", account.get("id"), error)


async def refresh_local_account_runtime_metadata(
    account: Dict[str, Any],
    progress: Optional[ProgressCallback] = None,
) -> Dict[str, Any]:
    playwright: Optional[Playwright] = None
    context: Optional[BrowserContext] = None

    try:
        chrome_path = resolve_google_chrome_path()
        profile_path = _resolve_account_profile_path(account)
        proxy_settings = _proxy_settings(account.get("proxy"))
        profile_busy_state = await _ensure_profile_available_for_launch(
            profile_path,
            account_id=account.get("id"),
            operation_label="runtime metadata refresh",
        )
        if profile_busy_state is not None:
            return _build_profile_in_use_result(profile_busy_state)

        playwright = await async_playwright().start()
        await _report_progress(progress, f"google chrome executable found: {chrome_path}")
        await _report_progress(progress, f"using persistent chrome profile: {profile_path}")
        if proxy_settings:
            await _report_progress(progress, "launching Google Chrome with assigned proxy for metadata refresh")
        else:
            await _report_progress(progress, "launching Google Chrome for metadata refresh")
        try:
            context = await _launch_persistent_context(
                playwright,
                chrome_path=chrome_path,
                profile_path=profile_path,
                account=account,
                proxy_settings=proxy_settings,
                progress=progress,
                use_account_locale_and_timezone=True,
            )
        except Exception as error:
            state_after_failure = _inspect_profile_runtime_state(profile_path)
            if _looks_like_profile_in_use_error(error) or (
                state_after_failure.profile_locked or state_after_failure.browser_process_active
            ):
                LOGGER.warning(
                    "Runtime metadata refresh failed because the Chrome profile is busy for account %s: %s; error=%s",
                    account.get("id"),
                    json.dumps(_profile_runtime_log_payload(state_after_failure), sort_keys=True),
                    error,
                )
                return _build_profile_in_use_result(state_after_failure)
            if _looks_like_proxy_launch_error(error):
                return _proxy_launch_failure_result_from_error(error)
            raise

        page = await _get_active_page(context)
        existing_session_result = await _check_existing_authenticated_session(
            page,
            context,
            account,
            progress,
        )
        if existing_session_result is not None:
            return existing_session_result

        return {
            "status": "disconnected",
            "login_job_state": "idle",
            "status_detail": "no active instagram session was detected in the local profile",
        }
    except ChromeRuntimeError as error:
        return _build_local_operation_failure_result("chrome_runtime_error", str(error))
    except PlaywrightTimeoutError:
        return _browser_timeout_failure_result(
            "instagram session verification timed out while opening the local profile"
        )
    except Exception as error:
        if _is_target_closed_error(error):
            return _browser_closed_failure_result()
        return _local_browser_failure_result(error)
    finally:
        if context is not None and playwright is not None:
            try:
                await _close_context_and_playwright_safely(
                    context,
                    playwright,
                    account_id=account.get("id"),
                )
            except Exception as error:
                LOGGER.warning(
                    "Runtime metadata refresh cleanup raised an error for account %s: %s",
                    account.get("id"),
                    error,
                )
        elif playwright is not None:
            try:
                await playwright.stop()
            except Exception as error:
                LOGGER.warning("Playwright stop raised an error for account %s: %s", account.get("id"), error)


def _append_open_account_diagnostics(
    status_detail: str,
    account: Dict[str, Any],
    profile_path: str,
    validation_state: str,
) -> str:
    account_label = str(
        account.get("instagram_username")
        or account.get("username")
        or account.get("normalized_username")
        or account.get("id")
        or "unknown"
    ).strip()
    profile_key = _build_browser_fingerprint(account).get("profile_key", "").strip() or "default"
    return (
        f"{status_detail}; account={account_label}; profile_key={profile_key}; "
        f"profile_folder={profile_path}; validation={validation_state}"
    )


async def launch_local_account_browser(
    account: Dict[str, Any],
    existing_handle: Optional[OpenBrowserHandle] = None,
    *,
    progress: Optional[ProgressCallback] = None,
) -> Dict[str, Any]:
    account_id = account.get("id")
    profile_path = _resolve_account_profile_path(account)
    handle = existing_handle
    stale_handle_target_closed = False
    stale_handle_owned_pids: list[int] = []

    if handle is not None and not await _is_open_browser_handle_usable(handle):
        stale_handle_target_closed = await _is_open_browser_handle_target_closed(handle)
        stale_handle_owned_pids = list(handle.active_browser_pids)
        LOGGER.warning(
            "Existing browser handle is stale before open attempt for account %s; closing it",
            account_id,
        )
        await _report_progress(progress, "existing browser handle is stale; reopening Chrome")
        await _close_open_browser_safely(handle, account_id=account_id)
        handle = None

    if handle is not None:
        try:
            handle.page = await _get_active_page(handle.context)
            network_warning = await _detect_context_network_reputation_warning(
                handle.context,
                selected_page=handle.page,
            )
            if network_warning is not None:
                result = _network_reputation_failure_result(
                    account,
                    profile_path,
                    detail=network_warning["detail"],
                    current_url=network_warning["current_url"],
                )
                return result
            await _report_progress(progress, "chrome_ready: Chrome abierto, validando sesion")
            return {
                "ok": True,
                "handle": handle,
                "created_handle": False,
                "profile_path": profile_path,
                "open_account_state": "chrome_ready",
            }
        except Exception:
            stale_handle_target_closed = await _is_open_browser_handle_target_closed(handle)
            LOGGER.warning(
                "Existing browser handle could not refresh its active page for account %s; closing it",
                account_id,
            )
            await _report_progress(
                progress,
                "existing browser page could not be refreshed; reopening Chrome",
            )
            await _close_open_browser_safely(handle, account_id=account_id)
            handle = None

    await _report_progress(progress, f"using persistent chrome profile: {profile_path}")
    profile_busy_state = await _ensure_profile_available_for_launch(
        profile_path,
        account_id=account_id,
        operation_label="open launch",
        stale_handle_target_closed=stale_handle_target_closed,
        owned_browser_pids=stale_handle_owned_pids,
        allow_force_kill_owned_processes=bool(stale_handle_target_closed and stale_handle_owned_pids),
    )
    if profile_busy_state is not None:
        result = {"ok": False, **_build_profile_in_use_result(profile_busy_state)}
        result["status_detail"] = _append_open_account_diagnostics(
            str(result.get("status_detail") or ""),
            account,
            profile_path,
            "failed",
        )
        result["open_account_state"] = "failed"
        return result

    playwright = await async_playwright().start()
    chrome_path = resolve_google_chrome_path()
    await _report_progress(progress, "launching_chrome: launching Google Chrome")
    try:
        context = await _launch_persistent_context(
            playwright,
            chrome_path=chrome_path,
            profile_path=profile_path,
            account=account,
            proxy_settings=_proxy_settings(account.get("proxy")),
            progress=progress,
        )
    except Exception as error:
        state_after_failure = _inspect_profile_runtime_state(profile_path)
        if _looks_like_profile_in_use_error(error) or (
            state_after_failure.profile_locked or state_after_failure.browser_process_active
        ):
            LOGGER.warning(
                "Open account launch failed because the Chrome profile is busy for account %s: %s; error=%s",
                account_id,
                json.dumps(_profile_runtime_log_payload(state_after_failure), sort_keys=True),
                error,
            )
            await playwright.stop()
            result = {"ok": False, **_build_profile_in_use_result(state_after_failure)}
            result["status_detail"] = _append_open_account_diagnostics(
                str(result.get("status_detail") or ""),
                account,
                profile_path,
                "failed",
            )
            result["open_account_state"] = "failed"
            return result
        if _looks_like_proxy_launch_error(error):
            await playwright.stop()
            result = {"ok": False, **_proxy_launch_failure_result_from_error(error)}
            result["status_detail"] = _append_open_account_diagnostics(
                str(result.get("status_detail") or ""),
                account,
                profile_path,
                "failed",
            )
            result["open_account_state"] = "failed"
            return result
        await playwright.stop()
        raise

    try:
        page = await _get_active_page(context)
        network_warning = await _detect_context_network_reputation_warning(
            context,
            selected_page=page,
        )
        if network_warning is not None:
            LOGGER.warning(
                "Open account blocked before Instagram navigation because profile/network reputation warning was visible for account %s: %s",
                account_id,
                json.dumps(network_warning, sort_keys=True),
            )
            await _close_context_and_playwright_safely(
                context,
                playwright,
                account_id=account_id,
            )
            return _network_reputation_failure_result(
                account,
                profile_path,
                detail=network_warning["detail"],
                current_url=network_warning["current_url"],
            )
    except Exception:
        await _close_context_and_playwright_safely(
            context,
            playwright,
            account_id=account_id,
        )
        raise

    launched_state = _inspect_profile_runtime_state(profile_path)
    handle = OpenBrowserHandle(
        playwright=playwright,
        context=context,
        page=page,
        profile_path=profile_path,
        active_browser_pids=launched_state.active_browser_pids,
        launched_by_agent=True,
    )
    await _report_progress(progress, "chrome_ready: Chrome abierto, validando sesion")
    return {
        "ok": True,
        "handle": handle,
        "created_handle": True,
        "profile_path": profile_path,
        "open_account_state": "chrome_ready",
    }


async def _wait_for_open_account_page_state(
    page: Page,
    *,
    timeout_seconds: float = OPEN_ACCOUNT_VISUAL_VALIDATION_TIMEOUT_SECONDS,
) -> tuple[str, str]:
    deadline = time.monotonic() + timeout_seconds
    page_state = "failed"
    detail = "instagram session validation did not finish"

    while time.monotonic() < deadline:
        await _dismiss_instagram_prompts(page)
        page_state, detail = await _classify_page_state(page)
        if page_state in (
            OPEN_ACCOUNT_SUCCESS_PAGE_STATES
            | OPEN_ACCOUNT_NEEDS_LOGIN_PAGE_STATES
            | {"blocked", "intermediate_page"}
        ):
            return page_state, detail
        await page.wait_for_timeout(STEP_POLL_INTERVAL_MS)

    return page_state, detail


async def _recover_open_account_from_intermediate_page(
    page: Page,
    *,
    progress: Optional[ProgressCallback] = None,
) -> tuple[str, str, str]:
    page_state = "intermediate_page"
    detail = "instagram opened a recoverable intermediate page"
    last_url = _normalized_page_url(page) or "blank"

    for attempt_number in range(1, INTERMEDIATE_PAGE_RECOVERY_ATTEMPTS + 1):
        await _report_progress(
            progress,
            (
                "intermediate_page: Instagram abrio una pagina intermedia, "
                f"reintentando feed ({attempt_number}/{INTERMEDIATE_PAGE_RECOVERY_ATTEMPTS})"
            ),
        )
        try:
            await page.goto(FEED_URL, wait_until="domcontentloaded", timeout=FEED_NAVIGATION_TIMEOUT_MS)
            page_state, detail = await _wait_for_open_account_page_state(page)
        except PlaywrightTimeoutError:
            page_state = "failed"
            detail = "instagram feed recovery timed out"
        last_url = _normalized_page_url(page) or "blank"

        if page_state in OPEN_ACCOUNT_SUCCESS_PAGE_STATES | OPEN_ACCOUNT_NEEDS_LOGIN_PAGE_STATES | {"blocked"}:
            return page_state, detail, last_url

        await _report_progress(progress, "validating_session: feed no confirmo sesion; probando inbox")
        try:
            await page.goto(INBOX_URL, wait_until="domcontentloaded", timeout=FEED_NAVIGATION_TIMEOUT_MS)
            page_state, detail = await _wait_for_open_account_page_state(page)
        except PlaywrightTimeoutError:
            page_state = "failed"
            detail = "instagram inbox recovery timed out"
        last_url = _normalized_page_url(page) or "blank"

        if page_state in OPEN_ACCOUNT_SUCCESS_PAGE_STATES:
            return page_state, "Sesion valida detectada en inbox", last_url
        if page_state in OPEN_ACCOUNT_NEEDS_LOGIN_PAGE_STATES | {"blocked"}:
            return page_state, detail, last_url

        await page.wait_for_timeout(1_200)

    return page_state, detail, last_url


async def validate_open_account_session(
    account: Dict[str, Any],
    handle: OpenBrowserHandle,
    *,
    progress: Optional[ProgressCallback] = None,
    close_on_failure: bool = False,
    profile_path: Optional[str] = None,
) -> Dict[str, Any]:
    account_id = account.get("id")
    resolved_profile_path = profile_path or handle.profile_path or _resolve_account_profile_path(account)

    selected_page_url = _normalized_page_url(handle.page) or "blank"
    await _report_progress(progress, f"active chrome page selected: {selected_page_url}")

    page_state = "failed"
    detail = "instagram feed did not finish opening"
    last_url = selected_page_url
    for attempt_number in range(1, FEED_OPEN_ATTEMPTS + 1):
        await _report_progress(
            progress,
            f"navigating_feed: navigating to instagram feed ({attempt_number}/{FEED_OPEN_ATTEMPTS})",
        )
        try:
            await handle.page.goto(FEED_URL, wait_until="domcontentloaded", timeout=FEED_NAVIGATION_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            if attempt_number >= FEED_OPEN_ATTEMPTS:
                raise
            await _report_progress(
                progress,
                f"feed navigation attempt {attempt_number} timed out; retrying",
            )
            continue

        try:
            await handle.page.wait_for_load_state("domcontentloaded", timeout=5_000)
        except PlaywrightTimeoutError:
            pass
        await handle.page.bring_to_front()

        await _report_progress(progress, "validating_session: Chrome abierto, validando sesion")
        page_state, detail = await _wait_for_open_account_page_state(handle.page)
        last_url = _normalized_page_url(handle.page) or "blank"
        await _report_progress(
            progress,
            f"feed page state: {page_state} ({detail}); url={last_url}",
        )

        if page_state in OPEN_ACCOUNT_SUCCESS_PAGE_STATES:
            break

        if page_state in OPEN_ACCOUNT_INTERMEDIATE_PAGE_STATES:
            page_state, detail, last_url = await _recover_open_account_from_intermediate_page(
                handle.page,
                progress=progress,
            )
            await _report_progress(
                progress,
                f"recovery page state: {page_state} ({detail}); url={last_url}",
            )
            if page_state in OPEN_ACCOUNT_SUCCESS_PAGE_STATES:
                break

        if page_state == "blocked":
            if close_on_failure:
                await _close_open_browser_safely(handle, account_id=account_id)
            return {
                "ok": False,
                "status": "challenge",
                "status_detail": _append_open_account_diagnostics(
                    "Cuenta bloqueada por challenge" if "challenge" in detail else detail,
                    account,
                    resolved_profile_path,
                    "failed",
                ),
                "current_url": last_url,
                "open_account_state": "failed",
            }

        if page_state in OPEN_ACCOUNT_NEEDS_LOGIN_PAGE_STATES:
            if close_on_failure:
                await _close_open_browser_safely(handle, account_id=account_id)
            return {
                "ok": False,
                "status": "disconnected",
                "status_detail": _append_open_account_diagnostics(
                    f"Cuenta requiere login: {detail}",
                    account,
                    resolved_profile_path,
                    "needs_login",
                ),
                "current_url": last_url,
                "open_account_state": "needs_login",
            }

        should_retry_open = attempt_number < FEED_OPEN_ATTEMPTS and (
            page_state in OPEN_ACCOUNT_INTERMEDIATE_PAGE_STATES
            or page_state == "failed"
            or _is_blank_page_url(last_url)
        )
        if should_retry_open:
            await _report_progress(
                progress,
                f"feed open attempt {attempt_number} did not confirm a session; retrying",
            )
            await handle.page.wait_for_timeout(1_200)
            continue

        break

    if page_state not in OPEN_ACCOUNT_SUCCESS_PAGE_STATES:
        if close_on_failure:
            await _close_open_browser_safely(handle, account_id=account_id)
        if _is_blank_page_url(last_url):
            status_detail = "Chrome stayed on about:blank after launch and could not reach Instagram."
            error_code = "feed_blank_page"
        else:
            status_detail = f"account session opened an intermediate page instead of the feed: {detail}"
            error_code = "feed_intermediate_page"
        return {
            "ok": False,
            "current_url": last_url,
            "open_account_state": "failed",
            **_build_local_operation_failure_result(
                error_code,
                _append_open_account_diagnostics(
                    status_detail,
                    account,
                    resolved_profile_path,
                    "failed",
                ),
            ),
        }

    return await _attach_runtime_snapshot(
        {
            "ok": True,
            "status": "connected",
            "status_detail": _append_open_account_diagnostics(
                "feed opened" if page_state == "feed" else detail,
                account,
                resolved_profile_path,
                "opened",
            ),
            "current_url": last_url,
            "handle": handle,
            "open_account_state": "opened",
        },
        handle.context,
        handle.page,
        account,
    )


async def open_local_account_feed(
    account: Dict[str, Any],
    existing_handle: Optional[OpenBrowserHandle] = None,
    *,
    progress: Optional[ProgressCallback] = None,
) -> Dict[str, Any]:
    account_id = account.get("id")
    profile_path = _resolve_account_profile_path(account)
    handle: Optional[OpenBrowserHandle] = None
    created_handle = False

    try:
        launch_result = await launch_local_account_browser(
            account,
            existing_handle=existing_handle,
            progress=progress,
        )
        if not launch_result.get("ok"):
            return launch_result

        handle = launch_result["handle"]
        created_handle = bool(launch_result.get("created_handle"))
        profile_path = str(launch_result.get("profile_path") or profile_path)
        return await validate_open_account_session(
            account,
            handle,
            progress=progress,
            close_on_failure=created_handle,
            profile_path=profile_path,
        )
    except PlaywrightTimeoutError:
        LOGGER.warning(
            "Open account timed out for account %s with profile %s",
            account_id,
            profile_path,
        )
        await _report_progress(progress, "opening the feed timed out")
        if created_handle and handle is not None:
            await _close_open_browser_safely(handle, account_id=account_id)
        return {
            "ok": False,
            **_browser_timeout_failure_result("opening the Instagram feed timed out"),
        }
    except ChromeRuntimeError as error:
        state = _inspect_profile_runtime_state(profile_path)
        if state.profile_locked or state.browser_process_active:
            LOGGER.warning(
                "Open account failed with Chrome runtime error while profile was busy for account %s: %s; error=%s",
                account_id,
                json.dumps(_profile_runtime_log_payload(state), sort_keys=True),
                error,
            )
            if created_handle and handle is not None:
                await _close_open_browser_safely(handle, account_id=account_id)
            return {"ok": False, **_build_profile_in_use_result(state)}
        LOGGER.exception(
                "Open account failed with Chrome runtime error for account %s and profile %s",
                account_id,
                profile_path,
            )
        if created_handle and handle is not None:
            await _close_open_browser_safely(handle, account_id=account_id)
        await _report_progress(progress, f"chrome runtime error while opening the feed: {error}")
        return {
            "ok": False,
            **_build_local_operation_failure_result("chrome_runtime_error", str(error)),
        }
    except Exception as error:
        if _is_target_closed_error(error):
            LOGGER.info(
                "Open account stopped because the browser target closed for account %s and profile %s",
                account_id,
                profile_path,
            )
            if created_handle and handle is not None:
                await _close_open_browser_safely(handle, account_id=account_id)
            await _report_progress(progress, "Chrome was closed before the feed finished opening")
            return {"ok": False, **_browser_closed_failure_result()}

        state = _inspect_profile_runtime_state(profile_path)
        if _looks_like_profile_in_use_error(error) or state.profile_locked or state.browser_process_active:
            LOGGER.warning(
                "Open account failed because the Chrome profile was locked or in use for account %s: %s; error=%s",
                account_id,
                json.dumps(_profile_runtime_log_payload(state), sort_keys=True),
                error,
            )
            if created_handle and handle is not None:
                await _close_open_browser_safely(handle, account_id=account_id)
            return {"ok": False, **_build_profile_in_use_result(state)}
        LOGGER.exception(
                "Open account failed with unexpected browser error for account %s and profile %s",
                account_id,
                profile_path,
            )
        if created_handle and handle is not None:
            await _close_open_browser_safely(handle, account_id=account_id)
        await _report_progress(progress, f"unexpected browser error while opening the feed: {error}")
        return {"ok": False, **_local_browser_failure_result(error)}


async def _wait_for_browser_close(
    handle: OpenBrowserHandle,
    *,
    timeout_seconds: float = BROWSER_CLOSE_WAIT_TIMEOUT_SECONDS,
) -> BrowserCloseWaitResult:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if not await _is_open_browser_handle_usable(handle):
            return BrowserCloseWaitResult(
                closed_by_user=True,
                status_detail="browser window closed",
            )
        await asyncio.sleep(BROWSER_CLOSE_POLL_INTERVAL_SECONDS)
    return BrowserCloseWaitResult(
        closed_by_user=False,
        timed_out=True,
        status_detail="browser close wait timed out",
    )


async def _scan_username_from_profile_session(
    account: Dict[str, Any],
    *,
    release_timeout_seconds: float = PROFILE_RELEASE_WAIT_SECONDS,
) -> Dict[str, Any]:
    playwright: Optional[Playwright] = None
    context: Optional[BrowserContext] = None
    profile_path = _resolve_account_profile_path(account)
    account_id = account.get("id")

    try:
        profile_busy_state = await _ensure_profile_available_for_launch(
            profile_path,
            account_id=account_id,
            operation_label="username scan launch",
            release_timeout_seconds=release_timeout_seconds,
        )
        if profile_busy_state is not None:
            return {"ok": False, **_build_profile_in_use_result(profile_busy_state)}

        playwright = await async_playwright().start()
        chrome_path = resolve_google_chrome_path()
        try:
            context = await _launch_persistent_context(
                playwright,
                chrome_path=chrome_path,
                profile_path=profile_path,
                account=account,
                proxy_settings=_proxy_settings(account.get("proxy")),
            )
        except Exception as error:
            state_after_failure = _inspect_profile_runtime_state(profile_path)
            if _looks_like_profile_in_use_error(error) or (
                state_after_failure.profile_locked or state_after_failure.browser_process_active
            ):
                LOGGER.warning(
                    "Username scan launch failed because the Chrome profile is busy for account %s: %s; error=%s",
                    account_id,
                    json.dumps(_profile_runtime_log_payload(state_after_failure), sort_keys=True),
                    error,
                )
                return {"ok": False, **_build_profile_in_use_result(state_after_failure)}
            if _looks_like_proxy_launch_error(error):
                return {"ok": False, **_proxy_launch_failure_result_from_error(error)}
            raise

        page = await _get_active_page(context)
        existing_session_result = await _check_existing_authenticated_session(page, context, account)
        if existing_session_result is not None and existing_session_result.get("status") != "connected":
            return {
                "ok": False,
                "status": existing_session_result.get("status", "disconnected"),
                "status_detail": existing_session_result.get(
                    "status_detail",
                    "account is not connected",
                ),
            }

        await page.goto(PROFILE_EDIT_URL, wait_until="domcontentloaded", timeout=LOGIN_TIMEOUT_MS)
        await _dismiss_instagram_prompts(page)

        username_locator, _ = await _wait_for_visible_selector_match(
            page,
            PROFILE_EDIT_USERNAME_SELECTORS,
            LOGIN_FIELD_TIMEOUT_MS,
        )
        if username_locator is None:
            return await _attach_runtime_snapshot(
                {
                "ok": True,
                "status": "connected",
                "status_detail": "username input not found during scan",
                "new_username": "",
                },
                context,
                page,
                account,
            )

        new_username = ""
        try:
            new_username = _normalize_username_for_path(await username_locator.input_value())
        except Exception:
            try:
                new_username = _normalize_username_for_path(
                    await username_locator.get_attribute("value") or ""
                )
            except Exception:
                new_username = ""

        return await _attach_runtime_snapshot(
            {
                "ok": True,
                "status": "connected",
                "status_detail": "username scanned",
                "new_username": new_username,
            },
            context,
            page,
            account,
        )
    except PlaywrightTimeoutError:
        return {
            "ok": True,
            "status": "connected",
            "status_detail": "username scan timed out",
            "new_username": "",
        }
    except ChromeRuntimeError as error:
        state = _inspect_profile_runtime_state(profile_path)
        if state.profile_locked or state.browser_process_active:
            LOGGER.warning(
                "Username scan failed with Chrome runtime error while profile was busy for account %s: %s; error=%s",
                account_id,
                json.dumps(_profile_runtime_log_payload(state), sort_keys=True),
                error,
            )
            return {"ok": False, **_build_profile_in_use_result(state)}
        return {
            "ok": False,
            **_build_local_operation_failure_result("chrome_runtime_error", str(error)),
        }
    except Exception as error:
        if _is_target_closed_error(error):
            return {"ok": False, **_browser_closed_failure_result()}

        state = _inspect_profile_runtime_state(profile_path)
        if _looks_like_profile_in_use_error(error) or state.profile_locked or state.browser_process_active:
            LOGGER.warning(
                "Username scan failed because the Chrome profile was locked or in use for account %s: %s; error=%s",
                account_id,
                json.dumps(_profile_runtime_log_payload(state), sort_keys=True),
                error,
            )
            return {"ok": False, **_build_profile_in_use_result(state)}
        LOGGER.exception(
            "Username scan failed with unexpected browser error for account %s and profile %s",
            account_id,
            profile_path,
        )
        return {"ok": False, **_local_browser_failure_result(error)}
    finally:
        if context is not None and playwright is not None:
            try:
                await _close_context_and_playwright_safely(
                    context,
                    playwright,
                    account_id=account_id,
                )
            except Exception as error:
                LOGGER.warning(
                    "Username scan cleanup raised an error for account %s: %s",
                    account_id,
                    error,
                )
        elif playwright is not None:
            try:
                await playwright.stop()
            except Exception as error:
                LOGGER.warning(
                    "Playwright stop raised an error during username scan for account %s: %s",
                    account_id,
                    error,
                )


async def open_local_account_and_scan_username(
    account: Dict[str, Any], existing_handle: Optional[OpenBrowserHandle] = None
) -> Dict[str, Any]:
    account_id = account.get("id")
    profile_path = _resolve_account_profile_path(account)
    handle: Optional[OpenBrowserHandle] = None

    try:
        open_result = await open_local_account_feed(account, existing_handle)
        if not open_result.get("ok"):
            if existing_handle is not None:
                await _close_open_browser_safely(existing_handle, account_id=account_id)
            return open_result

        handle = open_result.get("handle")
        if handle is None:
            return {
                "ok": False,
                **_build_local_operation_failure_result(
                    "browser_handle_unavailable",
                    "browser handle unavailable after opening the account",
                ),
            }

        close_wait_result = await _wait_for_browser_close(handle)
        if close_wait_result.timed_out:
            return {
                "ok": False,
                **_build_local_operation_failure_result(
                    "browser_close_timeout",
                    "The local browser stayed open too long. Close it and retry the username scan.",
                ),
            }
    finally:
        if handle is not None:
            await _close_open_browser_safely(handle, account_id=account_id)

    released_state = await _wait_for_profile_release_with_timeout(
        profile_path,
        timeout_seconds=PROFILE_RELEASE_AFTER_BROWSER_CLOSE_WAIT_SECONDS,
        owned_browser_pids=handle.active_browser_pids if handle is not None else None,
    )
    if not _profile_state_is_available(released_state):
        return {"ok": False, **_build_profile_in_use_result(released_state)}

    scan_result = await _scan_username_from_profile_session(
        account,
        release_timeout_seconds=PROFILE_RELEASE_AFTER_BROWSER_CLOSE_WAIT_SECONDS,
    )
    if not scan_result.get("ok"):
        return scan_result

    return scan_result


async def close_open_browser(handle: OpenBrowserHandle) -> None:
    close_account_id = getattr(handle, "_close_account_id", None)
    context_error: Optional[Exception] = None
    stale_handle_detected = False
    try:
        await handle.context.close()
    except Exception as error:
        if _is_target_closed_error(error):
            stale_handle_detected = True
        else:
            context_error = error
            LOGGER.warning("Browser context close raised an error: %s", error)
    finally:
        try:
            await handle.playwright.stop()
        except Exception as error:
            if _is_target_closed_error(error):
                stale_handle_detected = True
            else:
                LOGGER.warning("Playwright stop raised an error: %s", error)
                if context_error is None:
                    raise
    if stale_handle_detected:
        LOGGER.info(
            "handle del browser ya estaba cerrado para cuenta %s, descartando handle stale",
            close_account_id,
        )
    if context_error is not None:
        raise context_error


def _build_exact_text_regex(value: str) -> re.Pattern[str]:
    return re.compile(rf"^{re.escape(value.strip())}$", re.IGNORECASE)


def _normalize_direct_username(value: str) -> str:
    return value.strip().replace("@", "").replace(" ", "").lower()


async def _type_text_humanly(page: Page, text: str) -> None:
    for character in text:
        await page.keyboard.type(character, delay=random.randint(50, 150))


def _build_search_result_selectors(username: str) -> list[str]:
    return [
        "[data-testid*='search'] a",
        "._acan",
        f"div[role='button']:has-text('{username}')",
        f"span:has-text('{username}')",
        f"a:has-text('{username}')",
    ]


def _text_contains_exact_username(text: str, username: str) -> bool:
    normalized_username = _normalize_direct_username(username)
    for raw_part in re.split(r"[\r\n\t]+", text or ""):
        candidate = _normalize_direct_username(raw_part)
        if candidate == normalized_username:
            return True
    return False


async def _wait_for_exact_search_result(
    page: Page,
    username: str,
    timeout_ms: int = 10_000,
) -> tuple[Optional[Any], Optional[str]]:
    deadline = time.monotonic() + (timeout_ms / 1000)
    candidate_selectors = [
        ("[data-testid*='search'] a", page.locator("[data-testid*='search'] a")),
        ("._acan", page.locator("._acan")),
        (f"div[role='button']:has-text('{username}')", page.locator(f"div[role='button']:has-text('{username}')")),
        (f"span:has-text('{username}')", page.locator(f"span:has-text('{username}')")),
        (f"a:has-text('{username}')", page.locator(f"a:has-text('{username}')")),
    ]
    more_accounts_heading = page.get_by_text(re.compile(r"^Más cuentas$|^Mas cuentas$", re.IGNORECASE)).first

    while time.monotonic() < deadline:
        prioritized_roots: list[tuple[str, Any]] = []
        try:
            if await more_accounts_heading.is_visible():
                more_accounts_root = more_accounts_heading.locator(
                    "xpath=ancestor::*[self::div or self::section][1]"
                ).first
                prioritized_roots.append(("Más cuentas", more_accounts_root))
        except Exception:
            pass

        prioritized_roots.append(("global", page.locator("body")))

        for root_label, root in prioritized_roots:
            for selector_label, _ in candidate_selectors:
                locator = root.locator(selector_label)
                try:
                    candidate_count = await locator.count()
                except Exception:
                    continue

                for index in range(min(candidate_count, 100)):
                    candidate = locator.nth(index)
                    try:
                        if not await candidate.is_visible():
                            continue
                        candidate_text = (await candidate.inner_text(timeout=250)).strip()
                    except Exception:
                        continue

                    if not _text_contains_exact_username(candidate_text, username):
                        continue

                    clickable_ancestor = candidate.locator(
                        "xpath=ancestor-or-self::*[self::a or self::button or @role='button'][1]"
                    ).first
                    try:
                        if await clickable_ancestor.is_visible():
                            return clickable_ancestor, f"{root_label} -> {selector_label}"
                    except Exception:
                        pass

                    return candidate, f"{root_label} -> {selector_label}"

        await page.wait_for_timeout(150)

    return None, None


async def _wait_for_exact_search_result_in_root(
    root: Any,
    username: str,
    timeout_ms: int = 10_000,
) -> tuple[Optional[Any], Optional[str]]:
    deadline = time.monotonic() + (timeout_ms / 1000)
    candidate_selectors = [
        ("[data-testid*='search'] a", root.locator("[data-testid*='search'] a")),
        ("._acan", root.locator("._acan")),
        (f"div[role='button']:has-text('{username}')", root.locator(f"div[role='button']:has-text('{username}')")),
        (f"span:has-text('{username}')", root.locator(f"span:has-text('{username}')")),
        (f"a:has-text('{username}')", root.locator(f"a:has-text('{username}')")),
    ]

    while time.monotonic() < deadline:
        for selector_label, locator in candidate_selectors:
            try:
                candidate_count = await locator.count()
            except Exception:
                continue

            for index in range(min(candidate_count, 100)):
                candidate = locator.nth(index)
                try:
                    if not await candidate.is_visible():
                        continue
                    candidate_text = await candidate.inner_text()
                except Exception:
                    continue

                if not _text_contains_exact_username(candidate_text, username):
                    try:
                        candidate_text = await candidate.text_content() or ""
                    except Exception:
                        candidate_text = ""
                    if not _text_contains_exact_username(candidate_text, username):
                        continue

                clickable_ancestor = candidate.locator(
                    "xpath=ancestor-or-self::*[self::a or self::button or @role='button'][1]"
                ).first
                try:
                    if await clickable_ancestor.is_visible():
                        return clickable_ancestor, selector_label
                except Exception:
                    pass

                return candidate, selector_label

        await asyncio.sleep(0.15)

    return None, None


async def _read_locator_value(locator: Any) -> str:
    try:
        return await locator.evaluate(
            """
            (element) => {
              if (!element) return '';
              if (element.isContentEditable) return element.innerText || '';
              if ('value' in element) return element.value || '';
              return element.textContent || '';
            }
            """
        )
    except Exception:
        return ""


async def _clear_locator_text(locator: Any) -> bool:
    try:
        await locator.evaluate(
            """
            (element) => {
              if (!element) return;
              if (element.isContentEditable) {
                element.textContent = '';
                element.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'deleteContentBackward' }));
                return;
              }
              if ('value' in element) {
                element.value = '';
                element.dispatchEvent(new Event('input', { bubbles: true }));
                element.dispatchEvent(new Event('change', { bubbles: true }));
              }
            }
            """
        )
        return True
    except Exception:
        try:
            await locator.click()
            await locator.press("Control+A")
            await locator.press("Backspace")
            return True
        except Exception:
            return False


async def _read_message_confirmation_signals(page: Page, message: str) -> Dict[str, bool]:
    composer = await _wait_for_visible_locator(page, POST_SEND_COMPOSER_SELECTORS, 250)
    composer_empty = False
    if composer is not None:
        composer_empty = not (await _read_locator_value(composer)).strip()

    message_visible = False
    try:
        await page.get_by_text(message, exact=True).last.wait_for(
            state="visible",
            timeout=250,
        )
        message_visible = True
    except Exception:
        message_visible = False

    return {
        "message_visible": message_visible,
        "composer_empty": composer_empty,
    }


def _normalize_message_text(value: str) -> str:
    return " ".join(str(value or "").split()).strip().lower()


async def _message_remains_in_composer_after_submit(
    page: Page,
    *,
    message: str,
    composer_selectors: list[str],
    settle_ms: int = 900,
) -> bool:
    normalized_message = _normalize_message_text(message)
    if not normalized_message:
        return False

    deadline = time.monotonic() + (max(settle_ms, 100) / 1000)
    saw_matching_value = False
    while time.monotonic() < deadline:
        composer = await _wait_for_visible_locator(page, composer_selectors, 200)
        if composer is None:
            return False
        current_value = _normalize_message_text(await _read_locator_value(composer))
        if not current_value:
            return False
        if current_value != normalized_message:
            return False
        saw_matching_value = True
        if time.monotonic() < deadline:
            await page.wait_for_timeout(150)
    return saw_matching_value


async def _verify_message_delivery_after_attempt(
    page: Page,
    *,
    message: str,
    settle_ms: int = 2_500,
    confirmation_timeout_ms: int = 2_500,
) -> Dict[str, Any]:
    if settle_ms > 0:
        try:
            await page.wait_for_timeout(settle_ms)
        except Exception:
            return {
                "confirmed": False,
                "detail": "message audit could not complete because the page stopped responding",
                "weak_signals": [],
                "evidence_source": "page_timeout",
            }

    if await _page_has_direct_thread_error(page):
        return {
            "confirmed": False,
            "detail": "instagram returned a direct-thread technical error during post-send audit",
            "weak_signals": [],
            "evidence_source": "direct_thread_error",
        }

    weak_signals: set[str] = set()
    for attempt_index in range(3):
        deadline = time.monotonic() + (max(confirmation_timeout_ms, 250) / 1000)
        while time.monotonic() < deadline:
            signals = await _read_message_confirmation_signals(page, message)
            if signals["message_visible"]:
                return {
                    "confirmed": True,
                    "detail": "message delivery was confirmed in the thread",
                    "weak_signals": sorted(weak_signals),
                    "evidence_source": "thread_message_visible",
                }
            if signals["composer_empty"]:
                weak_signals.add("composer_cleared")
            if await _page_has_direct_thread_error(page):
                return {
                    "confirmed": False,
                    "detail": "instagram returned a direct-thread technical error during post-send audit",
                    "weak_signals": sorted(weak_signals),
                    "evidence_source": "direct_thread_error",
                }
            await page.wait_for_timeout(150)

        if attempt_index < 2:
            try:
                await page.wait_for_timeout(1_200 if attempt_index == 0 else 2_000)
            except Exception:
                return {
                    "confirmed": False,
                    "detail": "message audit could not complete because the page stopped responding",
                    "weak_signals": sorted(weak_signals),
                    "evidence_source": "page_timeout",
                }

    detail = "message was submitted but the thread did not confirm it visually"
    evidence_source = "post_send_audit"
    if "composer_cleared" in weak_signals:
        detail = "message was submitted and the composer cleared; delivery confirmation is pending"
        evidence_source = "composer_cleared_after_submit"
    elif weak_signals:
        detail = (
            "message was submitted but only weak UI evidence was observed "
            f"({', '.join(sorted(weak_signals))})"
        )
    return {
        "confirmed": False,
        "detail": detail,
        "weak_signals": sorted(weak_signals),
        "evidence_source": evidence_source,
    }


def _build_dm_strategy_attempt_result(
    *,
    status: str,
    send_triggered: bool = False,
    status_detail: str = "",
    evidence_source: str = "",
) -> Dict[str, Any]:
    normalized_status = status.strip() or "pre_send_failed"
    return {
        "status": normalized_status,
        "success": normalized_status == "sent_confirmed",
        "send_triggered": bool(send_triggered),
        "status_detail": status_detail.strip(),
        "evidence_source": evidence_source.strip(),
    }


async def _page_has_direct_thread_error(page: Page) -> bool:
    body_text = await _read_body_text(page)
    return any(hint in body_text for hint in DIRECT_THREAD_ERROR_HINTS)


def _format_exception_summary(error: Exception) -> str:
    name = error.__class__.__name__.strip() or "Error"
    detail = " ".join(str(error).strip().split())
    if not detail:
        return name
    if len(detail) > 180:
        detail = detail[:177] + "..."
    return f"{name}: {detail}"


def _build_send_dm_result(
    ok: bool,
    *,
    outcome_type: str,
    status_detail: str = "",
    error_code: str = "",
    strategy: str = "",
    failure_class: str = "",
    evidence_source: str = "",
    current_url: str = "",
    consume_quota: bool = False,
) -> Dict[str, Any]:
    return {
        "ok": ok,
        "outcome_type": outcome_type,
        "status_detail": status_detail.strip(),
        "error_code": error_code.strip(),
        "strategy": strategy.strip(),
        "failure_class": failure_class.strip(),
        "evidence_source": evidence_source.strip(),
        "current_url": current_url.strip(),
        "consume_quota": bool(consume_quota),
    }


def _challenge_type_from_detail(detail: str) -> str:
    normalized = detail.strip().lower()
    if "network_reputation" in normalized or "network reputation" in normalized or "trafico inusual" in normalized or "tráfico inusual" in normalized:
        return "network_reputation_warning"
    if "captcha" in normalized or "recaptcha" in normalized:
        return "captcha"
    if "checkpoint" in normalized:
        return "checkpoint"
    if "disabled" in normalized or "suspended" in normalized:
        return "account_disabled"
    if "challenge" in normalized:
        return "challenge"
    return "challenge"


async def _classify_dm_failure_page_state(page: Page, *, strategy: str = "") -> Optional[Dict[str, Any]]:
    current_url = _normalized_page_url(page)
    network_url_detail = _classify_network_reputation_url(current_url)
    body_text = await _read_body_text(page)
    network_body_detail = _classify_network_reputation_body(body_text)

    if network_url_detail or network_body_detail:
        detail = network_url_detail or network_body_detail or "network reputation warning detected"
        return _build_send_dm_result(
            False,
            outcome_type="challenge",
            error_code="network_reputation_warning",
            status_detail=detail,
            strategy=strategy,
            failure_class="network_reputation",
            evidence_source="page_state",
            current_url=current_url,
        )

    blocked_detail = _classify_blocked_url(current_url)
    blocked_body_detail = _classify_blocked_body_detail(body_text)

    if blocked_detail or blocked_body_detail:
        detail = blocked_detail or blocked_body_detail or "challenge detected"
        challenge_type = _challenge_type_from_detail(detail)
        return _build_send_dm_result(
            False,
            outcome_type="challenge",
            error_code=challenge_type,
            status_detail=detail,
            strategy=strategy,
            failure_class="session_challenge",
            evidence_source="page_state",
            current_url=current_url,
        )

    if any(hint in body_text for hint in DIRECT_THREAD_ERROR_HINTS):
        return _build_send_dm_result(
            False,
            outcome_type="ambiguous_failure",
            error_code="dm_thread_technical_error",
            status_detail="instagram returned a direct-thread technical error",
            strategy=strategy,
            failure_class="ambiguous_failure",
            evidence_source="direct_thread_error",
            current_url=current_url,
        )

    return None


def _classify_send_dm_open_failure(open_result: Dict[str, Any]) -> Dict[str, Any]:
    status_detail = str(open_result.get("status_detail") or "").strip()
    error_code = str(open_result.get("error_code") or "").strip()
    current_url = str(open_result.get("current_url") or "").strip()
    if open_result.get("status") in {"challenge", "blocked"}:
        challenge_type = (
            error_code
            if error_code == "network_reputation_warning"
            else _challenge_type_from_detail(status_detail or error_code)
        )
        return _build_send_dm_result(
            False,
            outcome_type="challenge",
            error_code=challenge_type,
            status_detail=status_detail or "challenge detected while opening the account",
            failure_class="network_reputation" if challenge_type == "network_reputation_warning" else "session_challenge",
            evidence_source="open_account_result",
            current_url=current_url,
        )

    if should_preserve_login_status(open_result):
        return _build_send_dm_result(
            False,
            outcome_type="navigation_failure",
            error_code=error_code or "browser_open_failed",
            status_detail=status_detail or "failed to open the account browser",
            failure_class="navigation_failure",
            evidence_source="open_account_result",
            current_url=current_url,
        )

    if error_code == "browser_timeout":
        return _build_send_dm_result(
            False,
            outcome_type="navigation_failure",
            error_code="browser_timeout",
            status_detail=status_detail or "browser timeout while opening the account",
            failure_class="navigation_failure",
            evidence_source="open_account_result",
            current_url=current_url,
        )

    if open_result.get("status") == "disconnected":
        return _build_send_dm_result(
            False,
            outcome_type="disconnected",
            error_code=error_code or "account_disconnected",
            status_detail=status_detail or "account is not connected",
            failure_class="session_disconnected",
            evidence_source="open_account_result",
            current_url=current_url,
        )

    return _build_send_dm_result(
        False,
        outcome_type="navigation_failure",
        error_code=error_code or "browser_open_failed",
        status_detail=status_detail or "failed to open the account browser",
        failure_class="navigation_failure",
        evidence_source="open_account_result",
        current_url=current_url,
    )


async def probe_open_session_health(
    account: Dict[str, Any],
    handle: OpenBrowserHandle,
) -> Dict[str, Any]:
    page = handle.page
    account_username = str(
        account.get("instagram_username")
        or account.get("username")
        or account.get("normalized_username")
        or ""
    ).strip()
    checks: list[Dict[str, str]] = []

    async def _record_check(
        check_name: str,
        target_url: str,
        *,
        ready_timeout_ms: int = 0,
        require_profile_surface: bool = False,
    ) -> Optional[Dict[str, Any]]:
        await page.goto(target_url, wait_until="domcontentloaded", timeout=LOGIN_TIMEOUT_MS)
        await _dismiss_instagram_prompts(page)
        if require_profile_surface and account_username:
            try:
                await _wait_for_profile_surface_ready(
                    page,
                    account_username,
                    timeout_ms=ready_timeout_ms or 6_000,
                )
            except PlaywrightTimeoutError:
                pass
        elif ready_timeout_ms > 0:
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=ready_timeout_ms)
            except PlaywrightTimeoutError:
                pass

        page_state, detail = await _classify_page_state(page)
        current_url = _normalized_page_url(page)
        checks.append(
            {
                "check": check_name,
                "url": current_url,
                "page_state": page_state,
                "detail": detail,
            }
        )

        if page_state == "blocked":
            return {
                "ok": False,
                "session_status": "challenge",
                "status_detail": f"{check_name} probe detected a challenge: {detail}",
                "current_url": current_url,
                "evidence_source": f"health_probe:{check_name}",
                "failure_class": "session_challenge",
                "checks": checks,
            }

        if page_state in {"login_form", "login_navigation", "two_factor", "disconnected"}:
            return {
                "ok": False,
                "session_status": "disconnected",
                "status_detail": f"{check_name} probe lost the connected session: {detail}",
                "current_url": current_url,
                "evidence_source": f"health_probe:{check_name}",
                "failure_class": "session_disconnected",
                "checks": checks,
            }

        if require_profile_surface and account_username:
            normalized_username = _normalize_username_for_path(account_username)
            if normalized_username and f"/{normalized_username}/" in current_url:
                return None

        if page_state in {"feed", "inbox", "inbox_navigation", "post_login"}:
            return None

        return {
            "ok": False,
            "session_status": "unknown",
            "status_detail": f"{check_name} probe reached an intermediate page: {detail}",
            "current_url": current_url,
            "evidence_source": f"health_probe:{check_name}",
            "failure_class": "health_probe_inconclusive",
            "checks": checks,
        }

    failure = await _record_check("feed", FEED_URL, ready_timeout_ms=1_500)
    if failure is not None:
        return failure

    if account_username:
        failure = await _record_check(
            "profile",
            _profile_url_for_username(account_username),
            ready_timeout_ms=6_000,
            require_profile_surface=True,
        )
        if failure is not None:
            return failure

    failure = await _record_check("inbox", INBOX_URL, ready_timeout_ms=2_500)
    if failure is not None:
        return failure

    return {
        "ok": True,
        "session_status": "connected",
        "status_detail": "session health probe verified feed, profile, and inbox navigation",
        "current_url": _normalized_page_url(page),
        "evidence_source": "health_probe",
        "failure_class": "",
        "checks": checks,
    }


async def _send_message_with_visible_composer(
    page: Page,
    *,
    message: str,
    composer_selectors: list[str],
    composer_timeout_ms: int = 8_000,
    confirmation_timeout_ms: int = 5_000,
    on_send_committed: Optional[Callable[[], Awaitable[None]]] = None,
    accept_submit_as_confirmation: bool = False,
) -> Dict[str, Any]:
    composer, _ = await _wait_for_visible_selector_match(page, composer_selectors, composer_timeout_ms)
    if composer is None:
        return _build_dm_strategy_attempt_result(
            status="pre_send_failed",
            status_detail="message composer was not visible",
        )

    try:
        await composer.click()
    except Exception as error:
        return _build_dm_strategy_attempt_result(
            status="pre_send_failed",
            status_detail=f"failed to focus the message composer: {_format_exception_summary(error)}",
        )

    try:
        await _type_text_humanly(page, message)
    except Exception as error:
        return _build_dm_strategy_attempt_result(
            status="pre_send_failed",
            status_detail=f"failed to type the message: {_format_exception_summary(error)}",
        )

    try:
        await page.keyboard.press("Enter")
    except Exception as error:
        return _build_dm_strategy_attempt_result(
            status="pre_send_failed",
            status_detail=f"failed to submit the message: {_format_exception_summary(error)}",
            evidence_source="composer_submit",
        )

    if await _message_remains_in_composer_after_submit(
        page,
        message=message,
        composer_selectors=composer_selectors,
    ):
        await _clear_locator_text(composer)
        return _build_dm_strategy_attempt_result(
            status="pre_send_failed",
            status_detail="message remained in the composer after the submit attempt",
            evidence_source="composer_submit",
        )

    if on_send_committed is not None:
        await on_send_committed()

    if accept_submit_as_confirmation:
        return _build_dm_strategy_attempt_result(
            status="sent_confirmed",
            send_triggered=True,
            status_detail="story reply was submitted and the composer cleared",
            evidence_source="story_reply_composer_cleared",
        )

    delivery_audit = await _verify_message_delivery_after_attempt(
        page,
        message=message,
        settle_ms=2_500,
        confirmation_timeout_ms=confirmation_timeout_ms,
    )
    if delivery_audit.get("confirmed"):
        return _build_dm_strategy_attempt_result(
            status="sent_confirmed",
            send_triggered=True,
            status_detail=str(
                delivery_audit.get("detail") or "message delivery was confirmed in the thread"
            ),
            evidence_source=str(delivery_audit.get("evidence_source") or "thread_message_visible"),
        )

    return _build_dm_strategy_attempt_result(
        status="sent_unconfirmed",
        send_triggered=True,
        status_detail=str(
            delivery_audit.get("detail") or "message was submitted but Instagram did not confirm it visually"
        ),
        evidence_source=str(delivery_audit.get("evidence_source") or "post_send_audit"),
    )


async def _open_lead_profile(page: Page, lead_username: str) -> None:
    if _is_profile_page_for_username(_normalized_page_url(page), lead_username):
        await _dismiss_instagram_prompts(page)
        if await _wait_for_profile_surface_ready(page, lead_username, timeout_ms=2_000):
            return
    await page.goto(_profile_url_for_username(lead_username), wait_until="domcontentloaded", timeout=LOGIN_TIMEOUT_MS)
    await _dismiss_instagram_prompts(page)
    await page.wait_for_load_state("domcontentloaded")
    await _wait_for_profile_surface_ready(page, lead_username)


async def _wait_for_profile_surface_ready(
    page: Page,
    lead_username: str,
    timeout_ms: int = 10_000,
) -> bool:
    deadline = time.monotonic() + (max(timeout_ms, 50) / 1000)
    selectors = _build_profile_surface_ready_selectors(lead_username)

    while time.monotonic() < deadline:
        remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
        await _dismiss_instagram_prompts(page)
        ready_locator, _ = await _wait_for_visible_selector_match(
            page,
            selectors,
            min(500, remaining_ms),
        )
        if ready_locator is not None:
            return True
        if time.monotonic() < deadline:
            await page.wait_for_timeout(200)

    return False


def _resolve_instagram_href(href: str) -> str:
    trimmed = str(href or "").strip()
    if not trimmed:
        return ""
    if trimmed.startswith("http://") or trimmed.startswith("https://"):
        return trimmed
    if trimmed.startswith("/"):
        return f"https://{INSTAGRAM_HOST}{trimmed}"
    return f"https://{INSTAGRAM_HOST}/{trimmed.lstrip('/')}"


async def _extract_visible_story_link_hrefs(
    page: Page,
    *,
    lead_username: str = "",
    limit: int = 8,
) -> list[str]:
    normalized_username = _normalize_username_for_path(lead_username)
    try:
        hrefs = await page.locator("a[href]").evaluate_all(
            """
            (elements, options) => {
              const normalizedUsername = String(options.username || '').toLowerCase();
              const maxItems = Math.max(1, Number(options.limit || 8));
              const isVisible = (element) => {
                const style = window.getComputedStyle(element);
                const rect = element.getBoundingClientRect();
                return (
                  style &&
                  style.display !== 'none' &&
                  style.visibility !== 'hidden' &&
                  rect.width > 0 &&
                  rect.height > 0 &&
                  rect.bottom >= 0 &&
                  rect.right >= 0 &&
                  rect.top <= (window.innerHeight || document.documentElement.clientHeight) &&
                  rect.left <= (window.innerWidth || document.documentElement.clientWidth)
                );
              };
              const isProfileSurfaceLink = (element) => {
                if (!element.closest('main')) {
                  return false;
                }
                if (element.closest('[role="dialog"], nav, aside, footer')) {
                  return false;
                }
                return true;
              };
              const results = [];
              for (const element of elements) {
                const hrefValue = String(element.getAttribute('href') || '').trim();
                if (!hrefValue || !isVisible(element) || !isProfileSurfaceLink(element)) {
                  continue;
                }
                const href = hrefValue.toLowerCase();
                const ariaLabel = String(element.getAttribute('aria-label') || '').toLowerCase();
                const text = String(element.textContent || '').toLowerCase();
                const alt = Array.from(element.querySelectorAll('img[alt]'))
                  .map((image) => String(image.getAttribute('alt') || '').toLowerCase())
                  .join(' ');
                const haystack = `${href} ${ariaLabel} ${text} ${alt}`;
                if (!href.includes('/stories/')) {
                  continue;
                }
                if (
                  href.includes(`/stories/${normalizedUsername}/`) ||
                  href.includes(`/stories/${normalizedUsername}?`) ||
                  (normalizedUsername && haystack.includes(normalizedUsername))
                ) {
                  results.push(hrefValue);
                }
              }
              return Array.from(new Set(results)).slice(0, maxItems);
            }
            """,
            {
                "username": normalized_username,
                "limit": max(1, int(limit)),
            },
        )
    except Exception:
        return []

    normalized_hrefs: list[str] = []
    for href in hrefs:
        resolved = _resolve_instagram_href(str(href or ""))
        if resolved and _is_instagram_page(resolved):
            normalized_hrefs.append(resolved)
    return list(dict.fromkeys(normalized_hrefs))


async def _reveal_story_viewer_controls(page: Page) -> None:
    try:
        viewport = await page.evaluate(
            """
            () => ({
              width: window.innerWidth || document.documentElement.clientWidth || 1200,
              height: window.innerHeight || document.documentElement.clientHeight || 800,
            })
            """
        )
        width = max(1, int(viewport.get("width") or 1200))
        height = max(1, int(viewport.get("height") or 800))
        await page.mouse.move(width * 0.50, height * 0.82)
        await page.wait_for_timeout(200)
        await page.mouse.move(width * 0.92, height * 0.50)
        await page.wait_for_timeout(250)
    except Exception:
        pass


async def _click_story_link_href(page: Page, href: str, *, timeout_ms: int = 4_000) -> bool:
    resolved_href = _resolve_instagram_href(href)
    if not resolved_href:
        return False

    candidates = [resolved_href]
    parsed = urlparse(resolved_href)
    relative_href = (parsed.path or "/").rstrip("/")
    if parsed.query:
        relative_href = f"{relative_href}?{parsed.query}"
    if relative_href:
        candidates.append(relative_href)
        candidates.append(f"{relative_href}/")

    for candidate in dict.fromkeys(candidates):
        locator = page.locator(f"a[href='{candidate}']").first
        if await _click_locator(locator, timeout_ms=timeout_ms):
            return True
    return False


async def _wait_for_story_viewer_ready(page: Page, timeout_ms: int = 6_000) -> bool:
    deadline = time.monotonic() + (max(timeout_ms, 50) / 1000)
    while time.monotonic() < deadline:
        current_url = _normalized_page_url(page)
        if "/stories/" in current_url:
            return True
        remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
        locator, _ = await _wait_for_visible_selector_match(
            page,
            STORY_VIEWER_READY_SELECTORS,
            min(350, remaining_ms),
        )
        if locator is not None:
            return True
        if time.monotonic() < deadline:
            await page.wait_for_timeout(150)
    return False


async def _wait_for_story_viewer_username_match(
    page: Page,
    lead_username: str,
    timeout_ms: int = 6_000,
) -> bool:
    deadline = time.monotonic() + (max(timeout_ms, 50) / 1000)
    while time.monotonic() < deadline:
        if await _story_viewer_matches_username(page, lead_username):
            return True
        await _reveal_story_viewer_controls(page)
        if time.monotonic() < deadline:
            await page.wait_for_timeout(300)
    return False


async def _story_viewer_matches_username(page: Page, lead_username: str) -> bool:
    normalized_username = _normalize_username_for_path(lead_username)
    if not normalized_username:
        return False

    current_url = _normalized_page_url(page)
    if f"/stories/{normalized_username}/" in current_url:
        return True

    try:
        story_match = await page.locator("a[href]").evaluate_all(
            """
            (elements, username) => {
              const normalizedUsername = String(username || '').toLowerCase();
              const profilePath = `/${normalizedUsername}/`;
              const isVisible = (element) => {
                const style = window.getComputedStyle(element);
                const rect = element.getBoundingClientRect();
                return (
                  style &&
                  style.display !== 'none' &&
                  style.visibility !== 'hidden' &&
                  rect.width > 0 &&
                  rect.height > 0
                );
              };
              return elements.some((element) => {
                if (!isVisible(element)) {
                  return false;
                }
                const href = String(element.getAttribute('href') || '').toLowerCase();
                const label = String(element.getAttribute('aria-label') || '').toLowerCase();
                const text = String(element.textContent || '').toLowerCase();
                const alt = Array.from(element.querySelectorAll('img[alt]'))
                  .map((image) => String(image.getAttribute('alt') || '').toLowerCase())
                  .join(' ');
                return (
                  href.includes(`/stories/${normalizedUsername}/`) ||
                  href === profilePath ||
                  href.endsWith(profilePath) ||
                  label.includes(normalizedUsername) ||
                  text.includes(normalizedUsername) ||
                  alt.includes(normalizedUsername)
                );
              });
            }
            """,
            normalized_username,
        )
        return bool(story_match)
    except Exception:
        return False


async def _open_story_href_for_expected_lead(
    page: Page,
    story_href: str,
    lead_username: str,
    *,
    click_timeout_ms: int = 4_500,
    viewer_timeout_ms: int = 6_000,
) -> bool:
    resolved_href = _resolve_instagram_href(story_href)
    if not resolved_href:
        return False

    if await _click_story_link_href(page, resolved_href, timeout_ms=click_timeout_ms):
        await page.wait_for_timeout(random.randint(1_800, 3_000))
        if await _wait_for_story_viewer_ready(page, viewer_timeout_ms):
            if await _wait_for_story_viewer_username_match(page, lead_username, viewer_timeout_ms):
                return True

    try:
        await page.goto(resolved_href, wait_until="domcontentloaded", timeout=LOGIN_TIMEOUT_MS)
        await page.wait_for_timeout(random.randint(1_800, 3_000))
    except Exception:
        return False

    if not await _wait_for_story_viewer_ready(page, viewer_timeout_ms):
        return False
    return await _wait_for_story_viewer_username_match(page, lead_username, viewer_timeout_ms)


async def _lead_has_active_story(page: Page, lead_username: str) -> bool:
    story_hrefs = await _extract_visible_story_link_hrefs(page, lead_username=lead_username, limit=4)
    return bool(story_hrefs)


async def _resolve_dm_strategy_plan(page: Page, lead_username: str) -> DmStrategyPlan:
    try:
        await _open_lead_profile(page, lead_username)
        return build_dm_strategy_plan(
            has_active_story=await _lead_has_active_story(page, lead_username),
            has_story_highlights=False,
        )
    except Exception as error:
        LOGGER.warning(
            "dm strategy probe failed for lead %s; using full rotating fallback: %s",
            lead_username,
            _format_exception_summary(error),
        )
        return build_unknown_dm_strategy_plan()


async def _try_send_story_viewer_message(
    page: Page,
    *,
    message: str,
    on_send_committed: Optional[Callable[[], Awaitable[None]]] = None,
) -> Dict[str, Any]:
    await _reveal_story_viewer_controls(page)
    result = await _send_message_with_visible_composer(
        page,
        message=message,
        composer_selectors=[*STORY_VIEWER_COMPOSER_SELECTORS, *CHAT_COMPOSER_SELECTORS],
        composer_timeout_ms=3_000,
        on_send_committed=on_send_committed,
        accept_submit_as_confirmation=True,
    )

    if result.get("send_triggered"):
        try:
            await page.wait_for_timeout(
                random.randint(
                    STORY_REPLY_POST_SEND_SETTLE_MIN_MS,
                    STORY_REPLY_POST_SEND_SETTLE_MAX_MS,
                )
            )
        except Exception:
            pass

    return result


async def _try_send_dm_via_story_reply(
    page: Page,
    *,
    lead_username: str,
    message: str,
    on_send_committed: Optional[Callable[[], Awaitable[None]]] = None,
) -> Dict[str, Any]:
    await _open_lead_profile(page, lead_username)
    await page.wait_for_timeout(random.randint(1_500, 3_500))

    if not await _lead_has_active_story(page, lead_username):
        return _build_dm_strategy_attempt_result(
            status="pre_send_failed",
            status_detail="lead has no active story available",
        )
    story_hrefs = await _extract_visible_story_link_hrefs(page, lead_username=lead_username, limit=4)

    opened_story = False
    for story_href in story_hrefs:
        if await _open_story_href_for_expected_lead(page, story_href, lead_username):
            opened_story = True
            break
    if not opened_story:
        return _build_dm_strategy_attempt_result(
            status="pre_send_failed",
            status_detail=f"lead story could not be opened for the expected username; current_url={_normalized_page_url(page)}",
        )

    return await _try_send_story_viewer_message(
        page,
        message=message,
        on_send_committed=on_send_committed,
    )


async def _try_send_dm_via_profile_message_button(
    page: Page,
    *,
    lead_username: str,
    message: str,
    on_send_committed: Optional[Callable[[], Awaitable[None]]] = None,
) -> Dict[str, Any]:
    await _open_lead_profile(page, lead_username)
    message_button, message_button_selector = await _wait_for_visible_selector_match(
        page,
        PROFILE_MESSAGE_BUTTON_SELECTORS,
        8_000,
    )
    if message_button is None:
        options_button, options_button_selector = await _wait_for_visible_selector_match(
            page,
            PROFILE_OPTIONS_BUTTON_SELECTORS,
            6_000,
        )
        if options_button is None:
            return _build_dm_strategy_attempt_result(
                status="pre_send_failed",
                status_detail="profile message button was not available",
            )

        if not await _click_locator(options_button, timeout_ms=4_000):
            LOGGER.info(
                "profile_message found the options button but could not click it for lead %s using selector %s",
                lead_username,
                options_button_selector or "unknown",
            )
            return _build_dm_strategy_attempt_result(
                status="pre_send_failed",
                status_detail="profile options button could not be clicked",
            )
        await page.wait_for_timeout(1_500)

        message_button, message_button_selector = await _wait_for_visible_selector_match(
            page,
            PROFILE_OPTIONS_MESSAGE_SELECTORS,
            5_000,
        )
        if message_button is None:
            return _build_dm_strategy_attempt_result(
                status="pre_send_failed",
                status_detail="profile message action was not available inside the options menu",
            )

    if not await _click_locator(message_button, timeout_ms=5_000):
        LOGGER.info(
            "profile_message found the message button but could not click it for lead %s using selector %s",
            lead_username,
            message_button_selector or "unknown",
        )
        return _build_dm_strategy_attempt_result(
            status="pre_send_failed",
            status_detail="profile message button could not be clicked",
        )
    await page.wait_for_timeout(2_500)
    if await _page_has_direct_thread_error(page):
        return _build_dm_strategy_attempt_result(
            status="pre_send_failed",
            status_detail="instagram returned a direct-thread error before the composer opened",
        )

    result = await _send_message_with_visible_composer(
        page,
        message=message,
        composer_selectors=CHAT_COMPOSER_SELECTORS,
        on_send_committed=on_send_committed,
    )
    if (
        result.get("status") == "pre_send_failed"
        and result.get("status_detail") == "message composer was not visible"
    ):
        return _build_dm_strategy_attempt_result(
            status="pre_send_failed",
            status_detail=f"message composer was not visible after clicking profile message; current_url={_normalized_page_url(page)}",
        )
    return result


async def _mark_lead_contacted_locally(lead: Dict[str, Any]) -> bool:
    lead_id = lead.get("id")
    if lead_id in (None, ""):
        LOGGER.error("Cannot mark lead as contactado because lead.id is missing: %s", lead)
        return False

    try:
        await database.mark_lead_contacted(int(lead_id))
        return True
    except Exception:
        LOGGER.exception("Failed to mark lead %s as contactado in SQLite", lead_id)
        return False


def _campaign_dm_attempt_blocks_delivery(attempt: Optional[Dict[str, Any]]) -> bool:
    if attempt is None:
        return False
    return str(attempt.get("status") or "").strip() in {
        "attempt_started",
        "pending_confirmation",
        "sent_confirmed",
    }


def _build_existing_campaign_attempt_result(attempt: Dict[str, Any]) -> Dict[str, Any]:
    status = str(attempt.get("status") or "").strip()
    strategy = str(attempt.get("selected_strategy") or "").strip()
    if status == "sent_confirmed":
        return _build_send_dm_result(
            False,
            outcome_type="already_sent",
            error_code="campaign_attempt_already_confirmed",
            status_detail="this lead already has a confirmed DM attempt for the current campaign",
            strategy=strategy,
            failure_class="delivery_guard",
            evidence_source="local_attempt_guard",
        )

    return _build_send_dm_result(
        False,
        outcome_type="already_pending_confirmation",
        error_code="campaign_attempt_pending_confirmation",
        status_detail="this lead already has a DM attempt pending confirmation for the current campaign",
        strategy=strategy,
        failure_class="delivery_guard",
        evidence_source="local_attempt_guard",
    )


async def send_dm(
    account: Dict[str, Any],
    lead: Dict[str, Any],
    message: str,
    *,
    existing_handle: Optional[OpenBrowserHandle] = None,
    campaign_id: str = "",
) -> Dict[str, Any]:
    account_id = account.get("id")
    account_username = account.get("instagram_username") or account.get("username") or account_id
    lead_username = str(lead.get("username") or lead.get("normalized_username") or "").strip()
    lead_username_normalized = database.normalize_username(lead_username)
    lead_id = lead.get("id")
    normalized_campaign_id = str(
        campaign_id
        or lead.get("campaign_id")
        or account.get("workspace_owner_id")
        or account.get("owner_id")
        or "manual"
    ).strip()
    normalized_account_id = str(account_id or account_username or "").strip()
    created_handle = False
    handle = existing_handle

    if not lead_username:
        LOGGER.error("send_dm aborted for account %s because lead username is missing", account_username)
        return _build_send_dm_result(
            False,
            outcome_type="delivery_failure",
            error_code="invalid_lead_username",
            status_detail="lead username is missing",
        )

    if not message or not message.strip():
        LOGGER.error("send_dm aborted for account %s because message is empty", account_username)
        return _build_send_dm_result(
            False,
            outcome_type="delivery_failure",
            error_code="empty_message",
            status_detail="message is empty",
        )

    try:
        existing_attempt = await database.get_campaign_dm_attempt(
            normalized_campaign_id,
            normalized_account_id,
            lead_username_normalized,
            lead_id=lead_id,
        )
        if _campaign_dm_attempt_blocks_delivery(existing_attempt):
            LOGGER.warning(
                "send_dm blocked duplicate delivery for campaign %s account %s lead %s because local attempt status is %s",
                normalized_campaign_id,
                normalized_account_id,
                lead_username_normalized,
                existing_attempt.get("status"),
            )
            return _build_existing_campaign_attempt_result(existing_attempt or {})

        if handle is not None and not await _is_open_browser_handle_usable(handle):
            LOGGER.warning(
                "send_dm detected a stale browser handle for account %s before sending to %s; reopening",
                account_username,
                lead_username,
            )
            handle = None

        if handle is None:
            open_result = await open_local_account_feed(account)
            if not open_result.get("ok"):
                LOGGER.error(
                    "send_dm could not open the browser for account %s: %s",
                    account_username,
                    open_result.get("status_detail") or "unknown error",
                )
                return _classify_send_dm_open_failure(open_result)
            handle = open_result.get("handle")
            created_handle = True

        page = handle.page
        strategy_plan = await _resolve_dm_strategy_plan(page, lead_username)
        strategy_attempts = strategy_plan.ordered_strategies()
        if not strategy_attempts:
            strategy_attempts = _next_dm_contact_methods()
        LOGGER.info(
            "send_dm selected entry strategy %s for account %s and lead %s (active_story=%s, story_highlights=%s, probe_failed=%s); next=%s",
            strategy_attempts[0] if strategy_attempts else "unknown",
            account_username,
            lead_username,
            strategy_plan.has_active_story,
            strategy_plan.has_story_highlights,
            strategy_plan.probe_failed,
            ", ".join(strategy_attempts[1:]) if len(strategy_attempts) > 1 else "none",
        )

        last_failure_result = _build_send_dm_result(
            False,
            outcome_type="delivery_failure",
            error_code="dm_delivery_failed",
            status_detail="all DM delivery strategies were exhausted",
        )
        for strategy in strategy_attempts:
            strategy_result = _build_dm_strategy_attempt_result(status="pre_send_failed")
            attempt_started = False
            attempt_sent_at: Optional[str] = None

            async def _mark_attempt_started() -> None:
                nonlocal attempt_started, attempt_sent_at
                attempt_started = True
                if not attempt_sent_at:
                    attempt_sent_at = datetime.now(timezone.utc).isoformat()
                await database.upsert_campaign_dm_attempt(
                    campaign_id=normalized_campaign_id,
                    account_id=normalized_account_id,
                    lead_id=lead_id,
                    lead_username=lead_username_normalized,
                    selected_strategy=strategy,
                    status="attempt_started",
                    sent_at=attempt_sent_at,
                    confirmation_state="awaiting_confirmation",
                )

            try:
                if strategy == "story_reply":
                    strategy_result = await _try_send_dm_via_story_reply(
                        page,
                        lead_username=lead_username,
                        message=message,
                        on_send_committed=_mark_attempt_started,
                    )
                elif strategy == "profile_message":
                    strategy_result = await _try_send_dm_via_profile_message_button(
                        page,
                        lead_username=lead_username,
                        message=message,
                        on_send_committed=_mark_attempt_started,
                    )
                else:
                    LOGGER.warning(
                        "send_dm encountered an unknown strategy %s for account %s and lead %s",
                        strategy,
                        account_username,
                        lead_username,
                    )
                    last_failure_result = _build_send_dm_result(
                        False,
                        outcome_type="delivery_failure",
                        error_code="unknown_strategy",
                        status_detail=f"unknown DM delivery strategy: {strategy}",
                        strategy=strategy,
                        failure_class="delivery_failure",
                        evidence_source="strategy_selection",
                    )
                    strategy_result = _build_dm_strategy_attempt_result(
                        status="pre_send_failed",
                        status_detail=f"unknown DM delivery strategy: {strategy}",
                    )
            except PlaywrightTimeoutError as error:
                LOGGER.exception(
                    "send_dm strategy %s timed out for account %s and lead %s",
                    strategy,
                    account_username,
                    lead_username,
                )
                if attempt_started:
                    await database.upsert_campaign_dm_attempt(
                        campaign_id=normalized_campaign_id,
                        account_id=normalized_account_id,
                        lead_id=lead_id,
                        lead_username=lead_username_normalized,
                        selected_strategy=strategy,
                        status="pending_confirmation",
                        sent_at=attempt_sent_at or datetime.now(timezone.utc).isoformat(),
                        confirmation_state="unconfirmed",
                        failure_detail=(
                            f"message was submitted but strategy {strategy} timed out during post-send verification: "
                            f"{_format_exception_summary(error)}"
                        ),
                    )
                    return _build_send_dm_result(
                        False,
                        outcome_type="pending_confirmation",
                        error_code="pending_confirmation",
                        status_detail=(
                            f"message was submitted but strategy {strategy} timed out during post-send verification: "
                            f"{_format_exception_summary(error)}"
                        ),
                        strategy=strategy,
                        failure_class="pending_confirmation",
                        evidence_source="post_send_verification",
                        current_url=_normalized_page_url(page),
                        consume_quota=True,
                    )
                last_failure_result = _build_send_dm_result(
                    False,
                    outcome_type="navigation_failure",
                    error_code="strategy_timeout",
                    status_detail=(
                        f"DM strategy {strategy} timed out while interacting with Instagram: "
                        f"{_format_exception_summary(error)}"
                    ),
                    strategy=strategy,
                    failure_class="navigation_failure",
                    evidence_source="strategy_runtime",
                    current_url=_normalized_page_url(page),
                )
                strategy_result = _build_dm_strategy_attempt_result(
                    status="pre_send_failed",
                    status_detail=last_failure_result["status_detail"],
                )
            except Exception as error:
                LOGGER.exception(
                    "send_dm strategy %s failed unexpectedly for account %s and lead %s",
                    strategy,
                    account_username,
                    lead_username,
                )
                if attempt_started:
                    await database.upsert_campaign_dm_attempt(
                        campaign_id=normalized_campaign_id,
                        account_id=normalized_account_id,
                        lead_id=lead_id,
                        lead_username=lead_username_normalized,
                        selected_strategy=strategy,
                        status="pending_confirmation",
                        sent_at=attempt_sent_at or datetime.now(timezone.utc).isoformat(),
                        confirmation_state="unconfirmed",
                        failure_detail=(
                            f"message was submitted but strategy {strategy} raised an unexpected post-send error: "
                            f"{_format_exception_summary(error)}"
                        ),
                    )
                    return _build_send_dm_result(
                        False,
                        outcome_type="pending_confirmation",
                        error_code="pending_confirmation",
                        status_detail=(
                            f"message was submitted but strategy {strategy} raised an unexpected post-send error: "
                            f"{_format_exception_summary(error)}"
                        ),
                        strategy=strategy,
                        failure_class="pending_confirmation",
                        evidence_source="post_send_verification",
                        current_url=_normalized_page_url(page),
                        consume_quota=True,
                    )
                last_failure_result = _build_send_dm_result(
                    False,
                    outcome_type="navigation_failure",
                    error_code="strategy_exception",
                    status_detail=(
                        f"DM strategy {strategy} raised an unexpected browser error: "
                        f"{_format_exception_summary(error)}"
                    ),
                    strategy=strategy,
                    failure_class="navigation_failure",
                    evidence_source="strategy_runtime",
                    current_url=_normalized_page_url(page),
                )
                strategy_result = _build_dm_strategy_attempt_result(
                    status="pre_send_failed",
                    status_detail=last_failure_result["status_detail"],
                )

            strategy_status = str(strategy_result.get("status") or "").strip()
            strategy_detail = str(strategy_result.get("status_detail") or "").strip()
            strategy_evidence_source = str(strategy_result.get("evidence_source") or "").strip()
            delivery_committed = attempt_started or bool(strategy_result.get("send_triggered"))

            if strategy_status == "sent_confirmed":
                if not attempt_started:
                    attempt_sent_at = datetime.now(timezone.utc).isoformat()
                    await database.upsert_campaign_dm_attempt(
                        campaign_id=normalized_campaign_id,
                        account_id=normalized_account_id,
                        lead_id=lead_id,
                        lead_username=lead_username_normalized,
                        selected_strategy=strategy,
                        status="attempt_started",
                        sent_at=attempt_sent_at,
                        confirmation_state="awaiting_confirmation",
                    )
                await database.upsert_campaign_dm_attempt(
                    campaign_id=normalized_campaign_id,
                    account_id=normalized_account_id,
                    lead_id=lead_id,
                    lead_username=lead_username_normalized,
                    selected_strategy=strategy,
                    status="sent_confirmed",
                    sent_at=attempt_sent_at or datetime.now(timezone.utc).isoformat(),
                    confirmation_state="confirmed",
                )
                LOGGER.info(
                    "send_dm delivered message for account %s and lead %s using strategy %s",
                    account_username,
                    lead_username,
                    strategy,
                )
                lead_marked = await _mark_lead_contacted_locally(lead)
                if not lead_marked:
                    LOGGER.error(
                        "send_dm delivered the message but failed to mark lead %s as contactado",
                        lead.get("id"),
                    )
                    return _build_send_dm_result(
                        False,
                        outcome_type="delivery_failure",
                        error_code="lead_sync_failed",
                        status_detail="message was sent but the lead could not be marked as contactado",
                        strategy=strategy,
                        failure_class="lead_sync_failed",
                        evidence_source="lead_sync",
                        current_url=_normalized_page_url(page),
                        consume_quota=True,
                    )

                return _build_send_dm_result(
                    True,
                    outcome_type="success",
                    status_detail="message delivered",
                    strategy=strategy,
                    current_url=_normalized_page_url(page),
                        consume_quota=True,
                    )

            if delivery_committed:
                await database.upsert_campaign_dm_attempt(
                    campaign_id=normalized_campaign_id,
                    account_id=normalized_account_id,
                    lead_id=lead_id,
                    lead_username=lead_username_normalized,
                    selected_strategy=strategy,
                    status="pending_confirmation",
                    sent_at=attempt_sent_at or datetime.now(timezone.utc).isoformat(),
                    confirmation_state="unconfirmed",
                    failure_detail=strategy_detail or "message was submitted but Instagram did not confirm it visually",
                )
                LOGGER.warning(
                    "send_dm left lead %s pending confirmation for account %s after strategy %s",
                    lead_username,
                    account_username,
                    strategy,
                )
                return _build_send_dm_result(
                    False,
                    outcome_type="pending_confirmation",
                    error_code="pending_confirmation",
                    status_detail=strategy_detail or "message was submitted but Instagram did not confirm it visually",
                    strategy=strategy,
                    failure_class="pending_confirmation",
                    evidence_source=strategy_evidence_source or "post_send_verification",
                    current_url=_normalized_page_url(page),
                    consume_quota=True,
                )

            classified_page_failure = await _classify_dm_failure_page_state(page, strategy=strategy)
            if classified_page_failure is not None:
                if classified_page_failure.get("outcome_type") == "challenge":
                    LOGGER.warning(
                        "send_dm classified blocking page failure for account %s and lead %s after strategy %s: %s",
                        account_username,
                        lead_username,
                        strategy,
                        classified_page_failure.get("status_detail") or classified_page_failure.get("error_code"),
                    )
                    return classified_page_failure
                last_failure_result = classified_page_failure

            if strategy_detail:
                last_failure_result = _build_send_dm_result(
                    False,
                    outcome_type="delivery_failure",
                    error_code="strategy_pre_send_failed",
                    status_detail=strategy_detail,
                    strategy=strategy,
                    failure_class="delivery_failure",
                    evidence_source="strategy_pre_send",
                    current_url=_normalized_page_url(page),
                )

            LOGGER.warning(
                "send_dm strategy %s failed before sending for account %s and lead %s: %s",
                strategy,
                account_username,
                lead_username,
                strategy_detail or "unknown pre-send failure",
            )
            if not last_failure_result.get("strategy"):
                last_failure_result["strategy"] = strategy

        await database.upsert_campaign_dm_attempt(
            campaign_id=normalized_campaign_id,
            account_id=normalized_account_id,
            lead_id=lead_id,
            lead_username=lead_username_normalized,
            selected_strategy=str(last_failure_result.get("strategy") or "").strip(),
            status="failed_before_send",
            confirmation_state="not_sent",
            failure_detail=str(last_failure_result.get("status_detail") or "").strip(),
        )
        LOGGER.error(
            "send_dm exhausted all strategies for account %s and lead %s",
            account_username,
            lead_username,
        )
        return last_failure_result
    except PlaywrightTimeoutError as error:
        LOGGER.exception(
            "send_dm timed out for account %s while messaging lead %s",
            account_username,
            lead_username,
        )
        return _build_send_dm_result(
            False,
            outcome_type="navigation_failure",
            error_code="send_dm_timeout",
            status_detail=f"send_dm timed out: {_format_exception_summary(error)}",
            failure_class="navigation_failure",
            evidence_source="send_dm_runtime",
            current_url=_normalized_page_url(page) if "page" in locals() else "",
        )
    except Exception as error:
        LOGGER.exception(
            "send_dm failed for account %s while messaging lead %s",
            account_username,
            lead_username,
        )
        return _build_send_dm_result(
            False,
            outcome_type="navigation_failure",
            error_code="send_dm_exception",
            status_detail=f"send_dm raised an unexpected browser error: {_format_exception_summary(error)}",
            failure_class="navigation_failure",
            evidence_source="send_dm_runtime",
            current_url=_normalized_page_url(page) if "page" in locals() else "",
        )
    finally:
        if created_handle and handle is not None:
            try:
                await close_open_browser(handle)
            except Exception:
                LOGGER.exception(
                    "send_dm cleanup failed for account %s after messaging lead %s",
                    account_username,
                    lead_username,
                )


async def open_session_and_send_dm(
    account: Dict[str, str], recipient_username: str, message: str | None = None
) -> bool:
    result = await send_dm(
        account,
        {"username": recipient_username},
        message or "",
    )
    return bool(result.get("ok"))
