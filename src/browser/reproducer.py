"""Live Chromium reproducer for replaying processed recording steps."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from typing import Any, Literal
from urllib.parse import urlsplit

from playwright.sync_api import (
    ConsoleMessage,
    Frame,
    Locator,
    Page,
    Request,
    Response,
    sync_playwright,
)
from playwright.sync_api import Error as PlaywrightError
from pydantic import BaseModel, Field

from src.definitions.models import SelectorCandidate, SelectorStrategy
from src.definitions.selectors import build_selector_candidates
from src.generator.pytest_generator import _normalize_playwright_key
from src.processing.models import ProcessedActionType, ProcessedEvent
from src.recording.redaction import REDACTED_VALUE, redact_string, redact_url

logger = logging.getLogger(__name__)

_MODIFIER_KEY_MAP = {
    "ctrl": "Control",
    "alt": "Alt",
    "shift": "Shift",
    "meta": "Meta",
}
_REDACTED_MARKERS = frozenset({REDACTED_VALUE, "<REDACTED>"})
_MOUSE_BUTTONS: dict[int, Literal["left", "middle", "right"]] = {
    0: "left",
    1: "middle",
    2: "right",
}


class ReproductionStepResult(BaseModel):
    """Outcome of replaying a single processed recording step."""

    order_index: int
    action_type: str
    description: str
    status: str  # "passed" | "failed" | "skipped"
    error_message: str = ""
    duration_ms: int = 0
    console_errors: list[str] = Field(default_factory=list)
    page_errors: list[str] = Field(default_factory=list)
    network_errors: list[str] = Field(default_factory=list)


class ReproductionSummary(BaseModel):
    """Aggregate summary of a processed recording reproduction run."""

    session_id: str
    total_steps: int = 0
    passed_steps: int = 0
    failed_steps: int = 0
    skipped_steps: int = 0
    cancelled: bool = False
    steps: list[ReproductionStepResult] = Field(default_factory=list)
    console_errors: list[str] = Field(default_factory=list)
    page_errors: list[str] = Field(default_factory=list)
    network_errors: list[str] = Field(default_factory=list)


StepCallback = Callable[[ReproductionStepResult], None]


class ProcessedRecordingReproducer:
    """Replays `ProcessedEvent` steps directly in a dedicated Chromium browser."""

    def reproduce(
        self,
        session_id: str,
        events: Sequence[ProcessedEvent],
        *,
        start_url: str = "",
        viewport_width: int = 1280,
        viewport_height: int = 800,
        headless: bool = False,
        slow_mo_ms: int = 250,
        step_timeout_ms: int = 10_000,
        hold_open_ms: int = 1500,
        cancel_event: threading.Event | None = None,
        on_step: StepCallback | None = None,
    ) -> ReproductionSummary:
        """Launch Chromium and replay every processed step in sequence."""
        summary = ReproductionSummary(session_id=session_id, total_steps=len(events))
        if not events:
            return summary

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=headless, slow_mo=slow_mo_ms)
            try:
                context = browser.new_context(
                    viewport={"width": viewport_width, "height": viewport_height}
                )
                context.set_default_timeout(step_timeout_ms)
                initial_page = context.new_page()
                page_stack: list[Page] = [initial_page]
                pages_by_id: dict[str, Page] = {}
                unclaimed_popups: list[Page] = []
                managed_pages: set[int] = {id(initial_page)}
                creating_tab = [False]
                observed_pages: set[int] = set()
                step_console_errors: list[str] = []
                step_page_errors: list[str] = []
                step_network_errors: list[str] = []

                def _attach_diagnostics(target_page: Page) -> None:
                    pid = id(target_page)
                    if pid in observed_pages:
                        return
                    observed_pages.add(pid)

                    def _on_console(msg: ConsoleMessage) -> None:
                        with suppress(PlaywrightError):
                            if msg.type == "error":
                                text = redact_string(msg.text)
                                step_console_errors.append(text)
                                summary.console_errors.append(text)

                    def _on_pageerror(err: Exception) -> None:
                        err_name = str(getattr(err, "name", "") or type(err).__name__)
                        err_msg = str(getattr(err, "message", "") or str(err))
                        err_stack = str(getattr(err, "stack", "") or "")
                        entry = f"{err_name}: {err_msg}"
                        if err_stack:
                            entry = f"{entry}\n{err_stack}"
                        clean = redact_string(entry)
                        step_page_errors.append(clean)
                        summary.page_errors.append(clean)

                    def _on_response(resp: Response) -> None:
                        with suppress(PlaywrightError):
                            if resp.status >= 400:
                                entry = (
                                    f"{resp.request.method} {resp.status} {redact_url(resp.url)}"
                                )
                                step_network_errors.append(entry)
                                summary.network_errors.append(entry)

                    def _on_requestfailed(req: Request) -> None:
                        with suppress(PlaywrightError):
                            failure = req.failure or "failed"
                            entry = f"FAILED {req.method} {redact_url(req.url)} ({failure})"
                            step_network_errors.append(entry)
                            summary.network_errors.append(entry)

                    target_page.on("console", _on_console)
                    target_page.on("pageerror", _on_pageerror)
                    target_page.on("response", _on_response)
                    target_page.on("requestfailed", _on_requestfailed)

                _attach_diagnostics(initial_page)

                def _on_context_page(new_page: Page) -> None:
                    _attach_diagnostics(new_page)
                    if not creating_tab[0] and id(new_page) not in managed_pages:
                        unclaimed_popups.append(new_page)

                context.on("page", _on_context_page)

                current_page = initial_page
                first_page_id = events[0].page_id
                if first_page_id:
                    pages_by_id[first_page_id] = initial_page

                first_is_nav = events[0].action_type == ProcessedActionType.NAVIGATE
                initial_url = start_url.strip()
                if initial_url and initial_url != "about:blank" and not first_is_nav:
                    current_page.goto(initial_url, wait_until="domcontentloaded")

                for ev in events:
                    if cancel_event is not None and cancel_event.is_set():
                        summary.cancelled = True
                        break

                    # Switch active tab if this event belongs to a previously tracked page_id.
                    if (
                        ev.page_id
                        and ev.action_type != ProcessedActionType.OPEN_TAB
                        and ev.page_id in pages_by_id
                    ):
                        target_page = pages_by_id[ev.page_id]
                        if not target_page.is_closed() and target_page is not current_page:
                            current_page = target_page
                            with suppress(PlaywrightError):
                                current_page.bring_to_front()

                    t0 = time.monotonic()
                    step_console_errors.clear()
                    step_page_errors.clear()
                    step_network_errors.clear()
                    step_res: ReproductionStepResult
                    try:
                        status, note, current_page = self._replay_step(
                            current_page,
                            page_stack,
                            pages_by_id,
                            unclaimed_popups,
                            managed_pages,
                            creating_tab,
                            ev,
                            step_timeout_ms,
                            cancel_event=cancel_event,
                        )
                        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
                        step_res = ReproductionStepResult(
                            order_index=ev.order_index,
                            action_type=ev.action_type.value,
                            description=ev.summary,
                            status=status,
                            error_message=note,
                            duration_ms=dur_ms,
                            console_errors=list(step_console_errors),
                            page_errors=list(step_page_errors),
                            network_errors=list(step_network_errors),
                        )
                    except Exception as exc:
                        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
                        step_res = ReproductionStepResult(
                            order_index=ev.order_index,
                            action_type=ev.action_type.value,
                            description=ev.summary,
                            status="failed",
                            error_message=str(exc),
                            duration_ms=dur_ms,
                            console_errors=list(step_console_errors),
                            page_errors=list(step_page_errors),
                            network_errors=list(step_network_errors),
                        )

                    summary.steps.append(step_res)
                    if step_res.status == "passed":
                        summary.passed_steps += 1
                    elif step_res.status == "skipped":
                        summary.skipped_steps += 1
                    else:
                        summary.failed_steps += 1

                    if on_step is not None:
                        on_step(step_res)

                if hold_open_ms > 0 and (cancel_event is None or not cancel_event.is_set()):
                    with suppress(PlaywrightError):
                        current_page.wait_for_timeout(hold_open_ms)
                with suppress(PlaywrightError):
                    context.close()
            finally:
                with suppress(PlaywrightError):
                    browser.close()

        return summary

    def _replay_step(
        self,
        page: Page,
        page_stack: list[Page],
        pages_by_id: dict[str, Page],
        unclaimed_popups: list[Page],
        managed_pages: set[int],
        creating_tab: list[bool],
        event: ProcessedEvent,
        timeout_ms: int,
        *,
        cancel_event: threading.Event | None = None,
    ) -> tuple[str, str, Page]:
        action = event.action_type
        payload = event.payload

        if action == ProcessedActionType.NAVIGATE:
            nav_type = str(payload.get("navigation_type", "") or "").lower()
            target_url = str(payload.get("url", "") or "").strip()
            if nav_type == "reload":
                page.reload(wait_until="domcontentloaded")
            elif nav_type == "back_forward":
                if target_url:
                    page.goto(target_url, wait_until="domcontentloaded")
                else:
                    page.go_back(wait_until="domcontentloaded")
            elif target_url:
                page.goto(target_url, wait_until="domcontentloaded")
            else:
                return "skipped", "No target URL recorded.", page
            if event.page_id:
                pages_by_id[event.page_id] = page
            return "passed", "", page

        if action == ProcessedActionType.OPEN_TAB:
            # Reuse a popup tab already opened by a preceding target="_blank" click if available.
            new_page: Page | None = None
            while unclaimed_popups:
                candidate = unclaimed_popups.pop(0)
                if not candidate.is_closed():
                    new_page = candidate
                    break
            opened_via_popup = new_page is not None
            if new_page is None:
                creating_tab[0] = True
                try:
                    new_page = page.context.new_page()
                finally:
                    creating_tab[0] = False
            managed_pages.add(id(new_page))
            page_stack.append(new_page)
            if event.page_id:
                pages_by_id[event.page_id] = new_page
            target_url = str(payload.get("url", "") or "").strip()
            if opened_via_popup:
                with suppress(PlaywrightError):
                    new_page.wait_for_load_state("domcontentloaded", timeout=min(timeout_ms, 5000))
            elif target_url and target_url != "about:blank" and new_page.url != target_url:
                new_page.goto(target_url, wait_until="domcontentloaded")
            with suppress(PlaywrightError):
                new_page.bring_to_front()
            return "passed", "", new_page

        if action == ProcessedActionType.CLOSE_TAB:
            if len(page_stack) <= 1:
                return "skipped", "Cannot close the last open tab.", page
            closing: Page | None = None
            if event.page_id and event.page_id in pages_by_id:
                closing = pages_by_id.pop(event.page_id)
                if closing in page_stack:
                    page_stack.remove(closing)
            else:
                closing = page_stack.pop()
                for pid, tracked in list(pages_by_id.items()):
                    if tracked is closing:
                        pages_by_id.pop(pid, None)
            if closing is not None:
                with suppress(PlaywrightError):
                    closing.close()
                next_page = page_stack[-1]
                with suppress(PlaywrightError):
                    next_page.bring_to_front()
                return "passed", "", next_page
            return "skipped", "Cannot close the last open tab.", page

        scope = self._resolve_scope(page, payload, timeout_ms=timeout_ms, cancel_event=cancel_event)

        if action == ProcessedActionType.SCROLL:
            return self._replay_scroll(page, scope, event, timeout_ms)

        if action == ProcessedActionType.PRESS_KEY:
            raw_key = str(payload.get("key", "") or "")
            raw_val = str(payload.get("value", "") or "")
            if (
                raw_key in _REDACTED_MARKERS
                or REDACTED_VALUE in raw_key
                or raw_val in _REDACTED_MARKERS
                or REDACTED_VALUE in raw_val
            ):
                return "skipped", "Skipped redacted keystroke.", page
            key = self._build_key_combo(payload)
            if not key:
                return "skipped", "No key recorded.", page
            target_tag = str(event.target.get("tag", "") or "").lower()
            if event.target and target_tag not in ("", "window", "document", "body", "html"):
                loc = self._resolve_locator(scope, event.target, timeout_ms)
                if loc is not None:
                    loc.press(key)
                    return "passed", "", page
            page.keyboard.press(key)
            return "passed", "", page

        if action == ProcessedActionType.DRAG:
            return self._replay_drag(page, scope, event, timeout_ms)

        if action == ProcessedActionType.SUBMIT:
            return self._replay_submit(page, scope, event, timeout_ms)

        locator = self._resolve_locator(scope, event.target, timeout_ms)

        if action == ProcessedActionType.CLICK:
            raw_btn = payload.get("button", 0)
            btn: Literal["left", "middle", "right"] = _MOUSE_BUTTONS.get(
                int(raw_btn) if isinstance(raw_btn, (int, float)) else 0,
                "left",
            )
            if locator is not None:
                with suppress(PlaywrightError):
                    locator.scroll_into_view_if_needed()
                locator.click(button=btn)
                return "passed", "", page
            if "x" in payload and "y" in payload:
                ox, oy = self._frame_offset(scope)
                page.mouse.click(float(payload["x"]) + ox, float(payload["y"]) + oy, button=btn)
                return "passed", "", page
            return "skipped", "No resolvable selector for click target.", page

        if action == ProcessedActionType.DBLCLICK:
            if locator is not None:
                with suppress(PlaywrightError):
                    locator.scroll_into_view_if_needed()
                locator.dblclick()
                return "passed", "", page
            if "x" in payload and "y" in payload:
                ox, oy = self._frame_offset(scope)
                page.mouse.dblclick(float(payload["x"]) + ox, float(payload["y"]) + oy)
                return "passed", "", page
            return "skipped", "No resolvable selector for double-click target.", page

        if action == ProcessedActionType.RIGHT_CLICK:
            if locator is not None:
                with suppress(PlaywrightError):
                    locator.scroll_into_view_if_needed()
                locator.click(button="right")
                return "passed", "", page
            if "x" in payload and "y" in payload:
                ox, oy = self._frame_offset(scope)
                page.mouse.click(float(payload["x"]) + ox, float(payload["y"]) + oy, button="right")
                return "passed", "", page
            return "skipped", "No resolvable selector for right-click target.", page

        if locator is None:
            return "skipped", "No resolvable selector for target element.", page

        if action == ProcessedActionType.FILL:
            value = str(payload.get("value", "") or "")
            if (
                value in _REDACTED_MARKERS
                or REDACTED_VALUE in value
                or bool(payload.get("redacted"))
            ):
                return "skipped", "Skipped redacted sensitive value.", page
            with suppress(PlaywrightError):
                locator.scroll_into_view_if_needed()
            locator.fill(value)
            return "passed", "", page

        if action == ProcessedActionType.SELECT:
            value = str(payload.get("value", "") or "")
            selected_text = str(payload.get("selected_text", "") or "").strip()
            if (
                value in _REDACTED_MARKERS
                or REDACTED_VALUE in value
                or selected_text in _REDACTED_MARKERS
                or REDACTED_VALUE in selected_text
                or bool(payload.get("redacted"))
            ):
                return "skipped", "Skipped redacted select value.", page
            with suppress(PlaywrightError):
                locator.scroll_into_view_if_needed()
            if value:
                locator.select_option(value)
            elif selected_text:
                locator.select_option(label=selected_text)
            else:
                return "skipped", "No select option recorded.", page
            return "passed", "", page

        if action == ProcessedActionType.CHECK:
            should_check = payload.get("checked", True)
            with suppress(PlaywrightError):
                locator.scroll_into_view_if_needed()
            if should_check is False:
                locator.uncheck()
            else:
                locator.check()
            return "passed", "", page

        if action == ProcessedActionType.HOVER:
            with suppress(PlaywrightError):
                locator.scroll_into_view_if_needed()
            locator.hover()
            return "passed", "", page

        return "skipped", f"Unsupported action type: {action.value}", page

    def _replay_scroll(
        self,
        page: Page,
        scope: Page | Frame,
        event: ProcessedEvent,
        timeout_ms: int,
    ) -> tuple[str, str, Page]:
        payload = event.payload
        scroll_kind = str(payload.get("scroll_kind", "scroll") or "scroll")
        tag = str(event.target.get("tag", "window") or "window").lower()
        is_window = tag == "window" or payload.get("target_kind") == "window"

        if scroll_kind == "wheel":
            dx = float(payload.get("delta_x", 0) or 0)
            dy = float(payload.get("delta_y", 0) or 0)
            moved = False
            if not is_window and event.target:
                loc = self._resolve_locator(scope, event.target, timeout_ms)
                if loc is not None:
                    with suppress(PlaywrightError):
                        box = loc.bounding_box()
                        if box is not None:
                            page.mouse.move(
                                box["x"] + box["width"] / 2.0,
                                box["y"] + box["height"] / 2.0,
                            )
                            moved = True
            if not moved and "x" in payload and "y" in payload:
                with suppress(ValueError, TypeError):
                    ox, oy = self._frame_offset(scope)
                    page.mouse.move(float(payload["x"]) + ox, float(payload["y"]) + oy)
            page.mouse.wheel(dx, dy)
            return "passed", "", page

        x, y = 0, 0
        with suppress(ValueError, TypeError):
            x = int(payload.get("scroll_x", 0) or 0)
            y = int(payload.get("scroll_y", 0) or 0)

        if not is_window and event.target:
            loc = self._resolve_locator(scope, event.target, timeout_ms)
            if loc is not None:
                with suppress(PlaywrightError):
                    loc.scroll_into_view_if_needed()
                loc.evaluate(
                    """(el, [x, y]) => {
                        if (typeof el.scrollTo === 'function') {
                            el.scrollTo({ left: x, top: y, behavior: 'instant' });
                        } else {
                            el.scrollLeft = x;
                            el.scrollTop = y;
                        }
                    }""",
                    [x, y],
                )
                return "passed", "", page

        scope.evaluate(
            "([x, y]) => window.scrollTo({ left: x, top: y, behavior: 'instant' })",
            [x, y],
        )
        return "passed", "", page

    def _replay_drag(
        self,
        page: Page,
        scope: Page | Frame,
        event: ProcessedEvent,
        timeout_ms: int,
    ) -> tuple[str, str, Page]:
        payload = event.payload
        drag_kind = str(payload.get("drag_kind", "html5") or "html5")
        source_loc = self._resolve_locator(scope, event.target, timeout_ms)
        drop_target = payload.get("drop_target")
        drop_loc = (
            self._resolve_locator(scope, drop_target, timeout_ms)
            if isinstance(drop_target, dict) and drop_target
            else None
        )

        if drag_kind == "html5" and source_loc is not None and drop_loc is not None:
            source_loc.drag_to(drop_loc)
            return "passed", "", page

        # Pointer-based drag: prefer live element bounding boxes, else recorded coords.
        start_pt: tuple[float, float] | None = None
        end_pt: tuple[float, float] | None = None

        if source_loc is not None:
            with suppress(PlaywrightError):
                source_loc.scroll_into_view_if_needed()
                box = source_loc.bounding_box()
                if box is not None:
                    start_pt = (box["x"] + box["width"] / 2.0, box["y"] + box["height"] / 2.0)

        if drop_loc is not None and drop_target != event.target:
            with suppress(PlaywrightError):
                box = drop_loc.bounding_box()
                if box is not None:
                    end_pt = (box["x"] + box["width"] / 2.0, box["y"] + box["height"] / 2.0)

        if (
            start_pt is not None
            and end_pt is None
            and "delta_x" in payload
            and "delta_y" in payload
        ):
            with suppress(ValueError, TypeError):
                end_pt = (
                    start_pt[0] + float(payload["delta_x"]),
                    start_pt[1] + float(payload["delta_y"]),
                )

        if start_pt is None and "start_x" in payload and "start_y" in payload:
            with suppress(ValueError, TypeError):
                ox, oy = self._frame_offset(scope)
                start_pt = (float(payload["start_x"]) + ox, float(payload["start_y"]) + oy)

        if end_pt is None and "end_x" in payload and "end_y" in payload:
            with suppress(ValueError, TypeError):
                ox, oy = self._frame_offset(scope)
                end_pt = (float(payload["end_x"]) + ox, float(payload["end_y"]) + oy)

        if start_pt is not None and end_pt is not None:
            page.mouse.move(start_pt[0], start_pt[1])
            page.mouse.down()
            try:
                page.mouse.move(end_pt[0], end_pt[1], steps=12)
            finally:
                with suppress(PlaywrightError):
                    page.mouse.up()
            return "passed", "", page

        if source_loc is not None and drop_loc is not None:
            source_loc.drag_to(drop_loc)
            return "passed", "", page

        return "skipped", "No resolvable drag source/target or coordinates.", page

    def _replay_submit(
        self,
        page: Page,
        scope: Page | Frame,
        event: ProcessedEvent,
        timeout_ms: int,
    ) -> tuple[str, str, Page]:
        payload = event.payload
        trigger_key = str(payload.get("trigger_key", "") or "").strip()
        if trigger_key:
            page.keyboard.press(_normalize_playwright_key(trigger_key))
            return "passed", "", page

        trigger_target = payload.get("trigger_target")
        if isinstance(trigger_target, dict) and trigger_target:
            trigger_loc = self._resolve_locator(scope, trigger_target, timeout_ms)
            if trigger_loc is not None:
                with suppress(PlaywrightError):
                    trigger_loc.scroll_into_view_if_needed()
                trigger_loc.click()
                return "passed", "", page

        locator = self._resolve_locator(scope, event.target, timeout_ms)
        if locator is None:
            return "skipped", "No resolvable selector for submit target.", page

        tag = str(event.target.get("tag", "") or "").lower()
        if tag == "form":
            locator.evaluate("form => form.requestSubmit()")
        else:
            locator.click()
        return "passed", "", page

    @staticmethod
    def _frame_offset(scope: Page | Frame) -> tuple[float, float]:
        if isinstance(scope, Frame) and scope.parent_frame is not None:
            with suppress(PlaywrightError):
                box = scope.frame_element().bounding_box()
                if box is not None:
                    return (float(box["x"]), float(box["y"]))
        return (0.0, 0.0)

    @staticmethod
    def _build_key_combo(payload: dict[str, Any]) -> str:
        raw_val = payload.get("key")
        if raw_val in (None, ""):
            raw_val = payload.get("value")
        raw_str = str(raw_val or "")
        raw_key = "Space" if raw_str == " " else raw_str.strip()
        if not raw_key:
            return ""
        mods = [
            _MODIFIER_KEY_MAP[m]
            for m in ("ctrl", "alt", "shift", "meta")
            if payload.get(m) and _MODIFIER_KEY_MAP[m].lower() != raw_key.lower()
        ]
        combo = "+".join([*mods, raw_key]) if mods else raw_key
        return _normalize_playwright_key(combo)

    @staticmethod
    def _resolve_scope(
        page: Page,
        payload: dict[str, Any],
        *,
        timeout_ms: int = 3000,
        cancel_event: threading.Event | None = None,
    ) -> Page | Frame:
        if payload.get("is_main_frame") is not False:
            return page
        frame_name = str(payload.get("frame_name", "") or "").strip()
        frame_url = str(payload.get("frame_url", "") or payload.get("url", "") or "").strip()
        target_path = ""
        if frame_url:
            with suppress(ValueError):
                target_path = urlsplit(frame_url).path

        wait_sec = min(3.0, max(0.2, timeout_ms / 1000.0))
        deadline = time.monotonic() + wait_sec
        while True:
            if cancel_event is not None and cancel_event.is_set():
                break
            subframes = [f for f in page.frames if f != page.main_frame]
            if frame_name:
                for frame in subframes:
                    if frame.name == frame_name:
                        return frame
            if frame_url:
                for frame in subframes:
                    if frame.url == frame_url:
                        return frame
                if target_path:
                    for frame in subframes:
                        with suppress(ValueError):
                            if urlsplit(frame.url).path == target_path:
                                return frame
            if time.monotonic() >= deadline:
                break
            with suppress(PlaywrightError):
                page.wait_for_timeout(100)
        return page

    @staticmethod
    def _resolve_locator(
        scope: Page | Frame,
        target: dict[str, Any],
        timeout_ms: int,
    ) -> Locator | None:
        _ = timeout_ms
        primary, fallbacks = build_selector_candidates(target)
        candidates: list[SelectorCandidate] = []
        if primary is not None:
            candidates.append(primary)
        candidates.extend(fallbacks)
        if not candidates:
            return None

        # Pass 1: Prefer the highest-stability candidate that resolves to a visible element.
        present_fallback: Locator | None = None
        for candidate in candidates:
            loc = _locator_from_candidate(scope, candidate)
            if loc is None:
                continue
            try:
                first = loc.first
                if first.is_visible():
                    return first
                if present_fallback is None and loc.count() > 0:
                    present_fallback = first
            except PlaywrightError:
                continue

        if present_fallback is not None:
            return present_fallback

        # Pass 3: Fall back to primary candidate so Playwright auto-waiting handles dynamic UI.
        primary_loc = _locator_from_candidate(scope, candidates[0])
        return primary_loc.first if primary_loc is not None else None


def _locator_from_candidate(
    scope: Page | Frame,
    candidate: SelectorCandidate,
) -> Locator | None:
    if candidate.strategy == SelectorStrategy.TEST_ID:
        return scope.get_by_test_id(candidate.value)
    if candidate.strategy == SelectorStrategy.ROLE:
        if candidate.name:
            return scope.get_by_role(candidate.role, name=candidate.name)  # type: ignore[arg-type]
        return scope.get_by_role(candidate.role)  # type: ignore[arg-type]
    if candidate.strategy == SelectorStrategy.LABEL:
        return scope.get_by_label(candidate.value)
    if candidate.strategy == SelectorStrategy.PLACEHOLDER:
        return scope.get_by_placeholder(candidate.value)
    if candidate.strategy == SelectorStrategy.TEXT:
        return scope.get_by_text(candidate.value)
    if candidate.strategy == SelectorStrategy.CSS:
        return scope.locator(candidate.value)
    return None
