from __future__ import annotations

import asyncio
import random
import time
from typing import Any, Awaitable, Callable, Dict, Optional


FEED_URL = "https://www.instagram.com/"
REELS_URL = "https://www.instagram.com/reels/"
IDLE_REELS_PREFERENCE = 0.85
IDLE_NAVIGATION_TIMEOUT_MS = 45_000
REEL_WATCH_MIN_SECONDS = 15.0
REEL_WATCH_MAX_SECONDS = 60.0
REEL_WATCH_POLL_MIN_SECONDS = 2.0
REEL_WATCH_POLL_MAX_SECONDS = 5.0
FEED_SCROLL_PAUSE_MIN_SECONDS = 3.0
FEED_SCROLL_PAUSE_MAX_SECONDS = 8.0

DismissPromptsCallback = Callable[[Any], Awaitable[None]]
ProgressCallback = Callable[[str], Awaitable[None]]


def _normalized_page_url(page: Any) -> str:
    try:
        return str(page.url or "").strip()
    except Exception:
        return ""


async def _report_progress(progress: Optional[ProgressCallback], detail: str) -> None:
    if progress is None:
        return
    await progress(detail)


async def _dismiss_prompts(page: Any, dismiss_prompts: Optional[DismissPromptsCallback]) -> None:
    if dismiss_prompts is None:
        return
    try:
        await dismiss_prompts(page)
    except Exception:
        return


def _choose_idle_surface() -> tuple[str, str]:
    if random.random() < IDLE_REELS_PREFERENCE:
        return ("reels", REELS_URL)
    return ("feed", FEED_URL)


def _build_idle_surface_attempts() -> list[tuple[str, str]]:
    primary_surface = _choose_idle_surface()
    attempts = [primary_surface]
    alternate_surface = ("feed", FEED_URL) if primary_surface[0] == "reels" else ("reels", REELS_URL)
    attempts.append(alternate_surface)
    return attempts


async def _sleep_with_prompt_checks(
    page: Any,
    seconds: float,
    *,
    dismiss_prompts: Optional[DismissPromptsCallback] = None,
    min_chunk_seconds: float = REEL_WATCH_POLL_MIN_SECONDS,
    max_chunk_seconds: float = REEL_WATCH_POLL_MAX_SECONDS,
) -> None:
    remaining = max(0.0, float(seconds))
    while remaining > 0:
        await _dismiss_prompts(page, dismiss_prompts)
        chunk_seconds = min(remaining, random.uniform(min_chunk_seconds, max_chunk_seconds))
        if chunk_seconds <= 0:
            break
        await asyncio.sleep(chunk_seconds)
        remaining -= chunk_seconds


async def _advance_reel(page: Any) -> None:
    try:
        if random.random() < 0.8:
            await page.mouse.wheel(0, random.randint(1100, 2200))
        else:
            await page.keyboard.press("PageDown")
    except Exception:
        return


async def _consume_reels_delay(
    page: Any,
    deadline: float,
    *,
    dismiss_prompts: Optional[DismissPromptsCallback] = None,
    progress: Optional[ProgressCallback] = None,
) -> None:
    await _report_progress(progress, "delay activo navegando reels")

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return

        watch_seconds = min(remaining, random.uniform(REEL_WATCH_MIN_SECONDS, REEL_WATCH_MAX_SECONDS))
        await _sleep_with_prompt_checks(
            page,
            watch_seconds,
            dismiss_prompts=dismiss_prompts,
            min_chunk_seconds=REEL_WATCH_POLL_MIN_SECONDS,
            max_chunk_seconds=REEL_WATCH_POLL_MAX_SECONDS,
        )

        remaining = deadline - time.monotonic()
        if remaining <= 1.0:
            return

        await _advance_reel(page)
        await _dismiss_prompts(page, dismiss_prompts)


async def _consume_feed_delay(
    page: Any,
    deadline: float,
    *,
    dismiss_prompts: Optional[DismissPromptsCallback] = None,
    progress: Optional[ProgressCallback] = None,
) -> None:
    await _report_progress(progress, "delay activo navegando feed")

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return

        await _dismiss_prompts(page, dismiss_prompts)
        try:
            if random.random() < 0.75:
                await page.mouse.wheel(0, random.randint(900, 1800))
            else:
                await page.keyboard.press("PageDown")
        except Exception:
            pass

        pause_seconds = min(
            remaining,
            random.uniform(FEED_SCROLL_PAUSE_MIN_SECONDS, FEED_SCROLL_PAUSE_MAX_SECONDS),
        )
        await _sleep_with_prompt_checks(
            page,
            pause_seconds,
            dismiss_prompts=dismiss_prompts,
            min_chunk_seconds=1.5,
            max_chunk_seconds=3.0,
        )


async def browse_during_delay(
    page: Any,
    delay_seconds: float,
    *,
    dismiss_prompts: Optional[DismissPromptsCallback] = None,
    progress: Optional[ProgressCallback] = None,
) -> Dict[str, Any]:
    try:
        total_delay = max(0.0, float(delay_seconds))
    except (TypeError, ValueError):
        total_delay = 0.0

    if total_delay <= 0:
        return {
            "ok": True,
            "surface": "",
            "elapsed_seconds": 0.0,
            "status_detail": "delay skipped",
        }

    deadline = time.monotonic() + total_delay
    selected_surface = ""
    attempted_surfaces: list[str] = []
    navigation_errors: list[str] = []

    for surface_name, surface_url in _build_idle_surface_attempts():
        attempted_surfaces.append(surface_name)
        try:
            current_url = _normalized_page_url(page)
            if not current_url.startswith(surface_url):
                await page.goto(surface_url, wait_until="domcontentloaded", timeout=IDLE_NAVIGATION_TIMEOUT_MS)
            await page.bring_to_front()
            await _dismiss_prompts(page, dismiss_prompts)
        except Exception as error:
            navigation_errors.append(f"{surface_name}: {error}")
            continue

        selected_surface = surface_name
        break

    if not selected_surface:
        await asyncio.sleep(total_delay)
        attempted_label = " -> ".join(attempted_surfaces) or "none"
        error_detail = "; ".join(navigation_errors) or "unknown navigation error"
        return {
            "ok": False,
            "surface": "",
            "elapsed_seconds": total_delay,
            "status_detail": (
                f"idle browsing unavailable after trying {attempted_label}: {error_detail}"
            ),
        }

    if selected_surface == "reels":
        await _consume_reels_delay(
            page,
            deadline,
            dismiss_prompts=dismiss_prompts,
            progress=progress,
        )
    else:
        await _consume_feed_delay(
            page,
            deadline,
            dismiss_prompts=dismiss_prompts,
            progress=progress,
        )

    return {
        "ok": True,
        "surface": selected_surface,
        "elapsed_seconds": total_delay,
        "status_detail": f"delay consumed while browsing {selected_surface}",
    }
