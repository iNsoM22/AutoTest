"""Tests for robust recording (scrolls, hovers, dblclick, right-click, drag) & reproduction."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from src.app import AppContext, create_app_context
from src.browser import BrowserCallbacks, BrowserLaunchConfig, BrowserManager, PageInfo
from src.browser.reproducer import ProcessedRecordingReproducer
from src.config import AppSettings
from src.definitions import TestDefinitionBuilder
from src.generator import PytestPlaywrightGenerator
from src.processing import (
    ProcessedActionType,
    ProcessedEvent,
    ProcessingConfig,
    ProcessingEngine,
)
from src.projects import ProjectCreate
from src.recording import EventSource, EventType, RawEvent, RecordingEngine
from src.scenarios import ScenarioDetector

_RICH_INTERACTION_HTML = """<!doctype html>
<html>
  <head>
    <title>Rich Interactions Fixture</title>
    <style>
      body { margin: 0; font-family: sans-serif; height: 2600px; }
      #scroll-box {
        width: 300px;
        height: 150px;
        overflow-y: auto;
        border: 1px solid #888;
        margin: 12px;
      }
      #scroll-box-inner { height: 900px; padding: 8px; }
      #wheel-canvas {
        width: 240px;
        height: 100px;
        border: 1px solid #333;
        margin: 12px;
        background: #f5f5f5;
      }
      #hover-menu {
        display: inline-block;
        padding: 8px 14px;
        background: #eee;
        cursor: pointer;
      }
      #hover-submenu { display: none; }
      #hover-menu:hover + #hover-submenu, #hover-submenu:hover { display: inline-block; }
      #drag-source {
        width: 100px; height: 40px; background: #4a90e2; color: white;
        display: inline-flex; align-items: center; justify-content: center;
        cursor: grab; margin: 12px;
      }
      #drop-zone {
        width: 140px; height: 60px; border: 2px dashed #666;
        display: inline-flex; align-items: center; justify-content: center;
        margin: 12px;
      }
      #slider-track {
        width: 200px; height: 24px; background: #ddd; position: relative; margin: 12px;
      }
      #slider-thumb {
        width: 24px; height: 24px; background: #e67e22; position: absolute; left: 0; top: 0;
        cursor: ew-resize;
      }
    </style>
  </head>
  <body>
    <div id="scroll-box" data-testid="scroll-box">
      <div id="scroll-box-inner">Scrollable container content</div>
    </div>

    <div id="wheel-canvas" data-testid="wheel-canvas">Wheel target</div>

    <div>
      <button id="hover-menu" data-testid="hover-menu"><span>Actions</span></button>
      <button id="hover-submenu" data-testid="hover-submenu">Sub Item</button>
    </div>

    <button id="dbl-btn" data-testid="dbl-btn">Double Click Me</button>
    <button id="ctx-btn" data-testid="ctx-btn">Right Click Me</button>

    <div id="drag-source" data-testid="drag-source" draggable="true">Drag Card</div>
    <div id="drop-zone" data-testid="drop-zone">Drop Here</div>

    <div id="slider-track">
      <div id="slider-thumb" data-testid="slider-thumb" role="slider" aria-label="Volume"></div>
    </div>

    <div id="log" data-testid="event-log"></div>

    <script>
      window.__state = {
        dblCount: 0,
        ctxCount: 0,
        dropped: false,
        sliderDx: 0,
        wheelTotal: 0,
        subClicked: false,
      };
      const log = (msg) => {
        document.getElementById("log").textContent = msg;
      };
      document.getElementById("dbl-btn").addEventListener("dblclick", () => {
        window.__state.dblCount += 1;
        log("dbl:" + window.__state.dblCount);
      });
      document.getElementById("ctx-btn").addEventListener("contextmenu", (e) => {
        e.preventDefault();
        window.__state.ctxCount += 1;
        log("ctx:" + window.__state.ctxCount);
      });
      document.getElementById("hover-submenu").addEventListener("click", () => {
        window.__state.subClicked = true;
        log("sub-clicked");
      });
      document.getElementById("wheel-canvas").addEventListener("wheel", (e) => {
        e.preventDefault();
        window.__state.wheelTotal += Math.round(e.deltaY);
        log("wheel:" + window.__state.wheelTotal);
      }, { passive: false });

      const src = document.getElementById("drag-source");
      const dst = document.getElementById("drop-zone");
      src.addEventListener("dragstart", (e) => {
        e.dataTransfer.setData("text/plain", "card");
      });
      dst.addEventListener("dragover", (e) => e.preventDefault());
      dst.addEventListener("drop", (e) => {
        e.preventDefault();
        window.__state.dropped = true;
        dst.textContent = "Dropped!";
        log("dropped");
      });

      const thumb = document.getElementById("slider-thumb");
      let sliderStart = null;
      thumb.addEventListener("mousedown", (e) => {
        sliderStart = e.clientX;
      });
      window.addEventListener("mouseup", (e) => {
        if (sliderStart !== null) {
          const dx = Math.round(e.clientX - sliderStart);
          sliderStart = null;
          window.__state.sliderDx = dx;
          thumb.style.left = Math.max(0, Math.min(176, dx)) + "px";
          log("slider:" + dx);
        }
      });
    </script>
  </body>
</html>
"""


class _RichHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = _RICH_INTERACTION_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


@pytest.fixture
def rich_server_url() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RichHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}/"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def app_context(tmp_settings: AppSettings) -> Iterator[AppContext]:
    ctx = create_app_context(tmp_settings)
    try:
        yield ctx
    finally:
        ctx.close()


def _raw(
    seq: int,
    event_type: EventType,
    *,
    offset_ms: int = 0,
    page_id: str = "page-1",
    target: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
) -> RawEvent:
    base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    return RawEvent(
        id=f"ev-{seq}",
        project_id="proj-1",
        session_id="sess-1",
        page_id=page_id,
        event_type=event_type,
        source=EventSource.PAGE_OBSERVER,
        timestamp=base + timedelta(milliseconds=offset_ms),
        sequence_no=seq,
        target=target or {},
        payload=payload or {},
    )


def test_processing_coalesces_scrolls_collapses_dblclick_and_keeps_hover_before_click() -> None:
    btn = {"tag": "button", "test_id": "edit-btn", "text": "Edit"}
    menu = {"tag": "button", "test_id": "menu-btn", "text": "Menu"}
    sub = {"tag": "button", "test_id": "sub-btn", "text": "Sub"}
    sidebar = {"tag": "div", "test_id": "sidebar", "css_path": "#sidebar"}

    events = [
        # Two consecutive window scrolls within merge window -> coalesced into one SCROLL
        _raw(
            1,
            EventType.SCROLL,
            offset_ms=100,
            target={"tag": "window"},
            payload={
                "scroll_x": 0,
                "scroll_y": 250,
                "delta_x": 0,
                "delta_y": 250,
                "target_kind": "window",
                "scroll_kind": "scroll",
                "is_trusted": True,
            },
        ),
        _raw(
            2,
            EventType.SCROLL,
            offset_ms=500,
            target={"tag": "window"},
            payload={
                "scroll_x": 0,
                "scroll_y": 620,
                "delta_x": 0,
                "delta_y": 370,
                "target_kind": "window",
                "scroll_kind": "scroll",
                "is_trusted": True,
            },
        ),
        # Separate scrollable container -> kept as distinct SCROLL
        _raw(
            3,
            EventType.SCROLL,
            offset_ms=700,
            target=sidebar,
            payload={
                "scroll_x": 0,
                "scroll_y": 180,
                "delta_x": 0,
                "delta_y": 180,
                "target_kind": "element",
                "scroll_kind": "scroll",
                "is_trusted": True,
            },
        ),
        # Hover on menu followed by click on a different element (CSS :hover menu) -> kept!
        _raw(4, EventType.HOVER, offset_ms=1000, target=menu, payload={"is_trusted": True}),
        _raw(5, EventType.CLICK, offset_ms=1350, target=sub, payload={"is_trusted": True}),
        # Two clicks + dblclick on same target -> collapsed into single DBLCLICK
        _raw(6, EventType.CLICK, offset_ms=2000, target=btn, payload={"is_trusted": True}),
        _raw(7, EventType.CLICK, offset_ms=2150, target=btn, payload={"is_trusted": True}),
        _raw(8, EventType.DBLCLICK, offset_ms=2180, target=btn, payload={"is_trusted": True}),
        # Right-click
        _raw(
            9,
            EventType.RIGHT_CLICK,
            offset_ms=2600,
            target=btn,
            payload={"button": 2, "is_trusted": True},
        ),
        # Drag + stray click right after drag -> stray click suppressed
        _raw(
            10,
            EventType.DRAG,
            offset_ms=3000,
            target={"tag": "div", "test_id": "card-1"},
            payload={
                "drag_kind": "pointer",
                "drop_target": {"tag": "div", "test_id": "col-done"},
                "start_x": 100,
                "start_y": 100,
                "end_x": 350,
                "end_y": 100,
                "delta_x": 250,
                "delta_y": 0,
                "is_trusted": True,
            },
        ),
        _raw(
            11,
            EventType.CLICK,
            offset_ms=3050,
            target={"tag": "div", "test_id": "col-done"},
            payload={"is_trusted": True},
        ),
    ]

    result = ProcessingEngine(ProcessingConfig()).process("sess-1", events)
    actions = result.processed_events
    assert [a.action_type for a in actions] == [
        ProcessedActionType.SCROLL,
        ProcessedActionType.SCROLL,
        ProcessedActionType.HOVER,
        ProcessedActionType.CLICK,
        ProcessedActionType.DBLCLICK,
        ProcessedActionType.RIGHT_CLICK,
        ProcessedActionType.DRAG,
    ]
    assert actions[0].payload["scroll_y"] == 620
    assert actions[0].payload["delta_y"] == 620
    assert actions[0].raw_event_ids == ["ev-1", "ev-2"]
    assert actions[1].target["test_id"] == "sidebar"
    assert actions[4].raw_event_ids == ["ev-6", "ev-7", "ev-8"]
    assert actions[6].raw_event_ids == ["ev-10", "ev-11"]

    # Verify definitions & code generation render every new action cleanly
    scenarios = ScenarioDetector().detect("proj-1", "sess-1", actions)
    defs = TestDefinitionBuilder().build(
        project_id="proj-1",
        session_id="sess-1",
        scenarios=scenarios,
        timeline=actions,
        include_journey=False,
    )
    code = PytestPlaywrightGenerator().render_test_module(defs)
    assert "window.scrollTo(0, 620)" in code
    assert "get_by_test_id('sidebar').evaluate" in code
    assert "get_by_test_id('menu-btn').hover()" in code
    assert "get_by_test_id('edit-btn').dblclick()" in code
    assert "get_by_test_id('edit-btn').click(button='right')" in code
    assert "page.mouse.move(100, 100)" in code
    assert "page.mouse.move(350, 100, steps=10)" in code


@pytest.mark.browser
def test_live_recording_and_reproduction_of_scrolls_hovers_clicks_and_drags(
    app_context: AppContext,
    rich_server_url: str,
) -> None:
    """Record real browser scrolls, wheel, hover, dblclick, right-click & drags, then reproduce."""
    project = app_context.project_service.create_project(
        ProjectCreate(name="Rich App", base_url=rich_server_url)
    )
    session = app_context.session_service.create_session(project.id, start_url=rich_server_url)
    app_context.session_service.start_session(session.id)

    manager_ref: list[BrowserManager] = []
    engine = RecordingEngine(
        app_context.event_repository,
        project_id=project.id,
        session_id=session.id,
        page_id_resolver=lambda p: manager_ref[0].get_page_id(p) if manager_ref else None,
        batch_size=10,
    )

    def on_page_opened(info: PageInfo) -> None:
        app_context.session_service.register_page(
            session.id,
            page_id=info.page_id,
            tab_index=info.tab_index,
            url=info.url,
            title=info.title,
        )
        engine.on_page_opened(info)

    def on_page_navigated(info: PageInfo) -> None:
        app_context.session_service.update_page(info.page_id, url=info.url, title=info.title)
        engine.on_page_navigated(info)

    def on_page_closed(info: PageInfo) -> None:
        app_context.session_service.close_page(info.page_id)
        engine.on_page_closed(info)

    manager = BrowserManager(
        callbacks=BrowserCallbacks(
            on_context_created=engine.attach_context,
            on_page_opened=on_page_opened,
            on_page_attached=engine.attach_page,
            on_page_navigated=on_page_navigated,
            on_page_closed=on_page_closed,
        )
    )
    manager_ref.append(manager)

    try:
        manager.launch(BrowserLaunchConfig(headless=True, start_url=rich_server_url))
        page = manager._first_open_page()
        assert page is not None

        # 1. Scroll inner container
        page.locator("#scroll-box").evaluate("el => el.scrollTo(0, 260)")
        page.wait_for_timeout(320)

        # 2. Wheel on custom non-scrolling canvas
        box = page.locator("#wheel-canvas").bounding_box()
        assert box is not None
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.mouse.wheel(0, 180)
        page.wait_for_timeout(340)

        # 3. Hover over button containing inner <span>, then click CSS-revealed submenu
        page.locator("#hover-menu span").hover()
        page.wait_for_timeout(320)
        page.locator("#hover-submenu").click()

        # 4. Double-click and right-click
        page.locator("#dbl-btn").dblclick()
        page.locator("#ctx-btn").click(button="right")

        # 5. HTML5 drag-and-drop
        page.locator("#drag-source").drag_to(page.locator("#drop-zone"))

        # 6. Pointer drag on slider thumb
        thumb_box = page.locator("#slider-thumb").bounding_box()
        assert thumb_box is not None
        sx = thumb_box["x"] + thumb_box["width"] / 2
        sy = thumb_box["y"] + thumb_box["height"] / 2
        page.mouse.move(sx, sy)
        page.mouse.down()
        page.mouse.move(sx + 90, sy, steps=8)
        page.mouse.up()

        # 7. Window scroll
        page.evaluate("window.scrollTo(0, 500)")
        page.wait_for_timeout(320)
    finally:
        manager.close()
        engine.flush()

    raw_events = app_context.event_repository.list_by_session(session.id)
    raw_types = {e.event_type for e in raw_events}
    assert EventType.SCROLL in raw_types
    assert EventType.HOVER in raw_types
    assert EventType.DBLCLICK in raw_types
    assert EventType.RIGHT_CLICK in raw_types
    assert EventType.DRAG in raw_types

    # Process the recorded session
    result, _scenarios = app_context.scenario_service.process_session(session.id)
    action_types = [e.action_type for e in result.processed_events]
    assert ProcessedActionType.SCROLL in action_types
    assert ProcessedActionType.HOVER in action_types
    assert ProcessedActionType.DBLCLICK in action_types
    assert ProcessedActionType.RIGHT_CLICK in action_types
    assert ProcessedActionType.DRAG in action_types

    # Reproduce the entire processed session in a fresh Chromium instance!
    reproducer = ProcessedRecordingReproducer()
    summary = reproducer.reproduce(
        session.id,
        result.processed_events,
        start_url=rich_server_url,
        headless=True,
        slow_mo_ms=0,
        hold_open_ms=0,
    )
    assert summary.failed_steps == 0, [
        (s.action_type, s.description, s.error_message)
        for s in summary.steps
        if s.status == "failed"
    ]
    assert summary.passed_steps >= 10
    assert summary.passed_steps + summary.skipped_steps == summary.total_steps


@pytest.mark.browser
def test_reproducer_handles_iframe_and_modifier_keys(tmp_path: Path) -> None:
    """Reproducer targets elements inside iframes and replays modifier keyboard shortcuts."""
    child_html = tmp_path / "child.html"
    child_html.write_text(
        """<!doctype html><html><body>
          <input data-testid="frame-input" type="text" value="old" />
          <button data-testid="frame-btn" onclick="document.body.dataset.clicked='yes'">Go</button>
        </body></html>""",
        encoding="utf-8",
    )
    parent_html = tmp_path / "parent.html"
    parent_html.write_text(
        f"""<!doctype html><html><body>
          <iframe name="inner-frame" src="{child_html.as_uri()}" width="400" height="200"></iframe>
        </body></html>""",
        encoding="utf-8",
    )
    now = datetime.now(UTC)
    events = [
        ProcessedEvent(
            project_id="p1",
            session_id="s1",
            page_id="pg1",
            order_index=1,
            action_type=ProcessedActionType.NAVIGATE,
            summary="Open parent",
            payload={"url": parent_html.as_uri()},
            started_at=now,
            ended_at=now,
        ),
        ProcessedEvent(
            project_id="p1",
            session_id="s1",
            page_id="pg1",
            order_index=2,
            action_type=ProcessedActionType.FILL,
            summary="Fill inside iframe",
            target={"tag": "input", "test_id": "frame-input", "test_id_attr": "data-testid"},
            payload={
                "value": "inside-frame",
                "is_main_frame": False,
                "frame_name": "inner-frame",
                "frame_url": child_html.as_uri(),
            },
            started_at=now,
            ended_at=now,
        ),
        ProcessedEvent(
            project_id="p1",
            session_id="s1",
            page_id="pg1",
            order_index=3,
            action_type=ProcessedActionType.PRESS_KEY,
            summary="Select all with Ctrl+a",
            target={"tag": "input", "test_id": "frame-input", "test_id_attr": "data-testid"},
            payload={
                "key": "a",
                "ctrl": True,
                "is_main_frame": False,
                "frame_name": "inner-frame",
                "frame_url": child_html.as_uri(),
            },
            started_at=now,
            ended_at=now,
        ),
        ProcessedEvent(
            project_id="p1",
            session_id="s1",
            page_id="pg1",
            order_index=4,
            action_type=ProcessedActionType.CLICK,
            summary="Click inside iframe",
            target={"tag": "button", "test_id": "frame-btn", "test_id_attr": "data-testid"},
            payload={
                "is_main_frame": False,
                "frame_name": "inner-frame",
                "frame_url": child_html.as_uri(),
            },
            started_at=now,
            ended_at=now,
        ),
    ]

    summary = ProcessedRecordingReproducer().reproduce(
        "s1",
        events,
        headless=True,
        slow_mo_ms=0,
        hold_open_ms=0,
    )
    assert summary.failed_steps == 0
    assert summary.passed_steps == 4
