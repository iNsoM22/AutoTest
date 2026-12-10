"""Regression tests for Manual Testing Support, Bug Reproduction, and Bug Report Generation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from src.browser.manager import BrowserManager
from src.browser.models import BrowserCallbacks, BrowserLaunchConfig
from src.browser.reproducer import ProcessedRecordingReproducer
from src.export.pdf_report import (
    export_recording_markdown,
    render_recording_report_html,
    render_recording_report_markdown,
)
from src.export.recording_bundle import (
    ProcessedRecordingBundle,
    RecordingBundleError,
    RecordingBundleService,
)
from src.processing.engine import ProcessingEngine
from src.processing.models import ProcessedActionType, ProcessedEvent
from src.processing.repository import ProcessedEventRepository
from src.projects.models import ProjectCreate
from src.projects.repository import ProjectRepository, SessionRepository
from src.projects.service import ProjectService, SessionService
from src.recording.engine import RecordingEngine
from src.recording.models import EventSource, EventType, RawEvent
from src.recording.redaction import REDACTED_VALUE, redact_string, redact_url
from src.scenarios.detector import ScenarioDetector
from src.scenarios.repository import ScenarioRepository
from src.scenarios.service import ScenarioService
from src.storage.artifacts import ArtifactManager
from src.storage.database import Database
from src.storage.events import RawEventRepository
from src.storage.migrations import run_migrations


def _make_services(
    tmp_path: Path,
) -> tuple[
    Database,
    ProjectService,
    SessionService,
    RawEventRepository,
    ProcessedEventRepository,
    ScenarioRepository,
    ScenarioService,
    RecordingBundleService,
]:
    db = Database(tmp_path / "autotest.db")
    run_migrations(db)
    artifacts = ArtifactManager(tmp_path / "artifacts")
    proj_repo = ProjectRepository(db)
    sess_repo = SessionRepository(db)
    event_repo = RawEventRepository(db)
    proc_repo = ProcessedEventRepository(db)
    scen_repo = ScenarioRepository(db)
    proj_svc = ProjectService(proj_repo, artifacts)
    sess_svc = SessionService(sess_repo, proj_repo, artifacts)
    scen_svc = ScenarioService(sess_repo, event_repo, proc_repo, scen_repo)
    bundle_svc = RecordingBundleService(
        proj_repo,
        sess_repo,
        proc_repo,
        scen_repo,
        event_repo=event_repo,
    )
    return db, proj_svc, sess_svc, event_repo, proc_repo, scen_repo, scen_svc, bundle_svc


def test_bundle_import_clears_stale_page_id_and_redacts_start_url(tmp_path: Path) -> None:
    """C1 & M4: Importing a bundle after deleting the source session must not fail on page_id FK."""
    db, proj_svc, sess_svc, event_repo, proc_repo, _scen_repo, _scen_svc, bundle_svc = (
        _make_services(tmp_path)
    )
    try:
        proj = proj_svc.create_project(ProjectCreate(name="BugDemo", base_url="https://app.test"))
        sess = sess_svc.create_session(
            proj.id,
            name="Bug Flow",
            start_url="https://user:supersecret@app.test/checkout?token=abc123",
        )
        sess = sess_svc.start_session(sess.id)
        page = sess_svc.register_page(
            sess.id,
            page_id="pg-origin",
            tab_index=0,
            url="https://app.test/checkout",
            title="Checkout",
        )
        sess = sess_svc.stop_session(sess.id)

        now = datetime.now(UTC)
        ev = ProcessedEvent(
            project_id=proj.id,
            session_id=sess.id,
            page_id=page.id,
            order_index=1,
            action_type=ProcessedActionType.CLICK,
            summary="Click Pay",
            target={"tag": "button", "text": "Pay"},
            payload={},
            started_at=now,
            ended_at=now,
        )
        proc_repo.replace_for_session(sess.id, [ev])
        event_repo.insert_batch(
            [
                RawEvent(
                    sequence_no=1,
                    project_id=proj.id,
                    session_id=sess.id,
                    page_id=page.id,
                    event_type=EventType.PAGE_ERROR,
                    source=EventSource.PLAYWRIGHT,
                    timestamp=now,
                    payload={
                        "name": "TypeError",
                        "message": "Cannot read properties of undefined (reading 'total')",
                        "stack": (
                            "TypeError: Cannot read properties\n    at pay (checkout.js:42:11)"
                        ),
                    },
                )
            ]
        )

        bundle = bundle_svc.export_session(sess.id)
        assert "supersecret" not in bundle.start_url
        assert "abc123" not in bundle.start_url
        assert len(bundle.diagnostics) == 1
        assert bundle.diagnostics[0].category == "page_error"
        assert "checkout.js:42:11" in bundle.diagnostics[0].stack

        # Delete source session (cascades browser_pages), then import bundle cleanly.
        sess_svc.delete_session(sess.id)
        imported = bundle_svc.import_bundle(proj.id, bundle, session_name="   ")
        assert imported.name == "Bug Flow"
        imported_events = proc_repo.list_by_session(imported.id)
        assert len(imported_events) == 1
        assert imported_events[0].page_id is None

        # Unsupported schema_version is rejected.
        bad_bundle = bundle.model_copy(update={"schema_version": 99})
        with pytest.raises(RecordingBundleError, match="Unsupported recording bundle"):
            bundle_svc.import_bundle(proj.id, bad_bundle)
    finally:
        db.close_all()


def test_bug_report_html_and_markdown_include_tracebacks_and_real_targets(tmp_path: Path) -> None:
    """H22 & Bug Report: Targetless steps show URL/'-' and tracebacks/diagnostics render cleanly."""
    now = datetime.now(UTC)
    nav_ev = ProcessedEvent(
        id="ev1",
        project_id="p1",
        session_id="s1",
        order_index=1,
        action_type=ProcessedActionType.NAVIGATE,
        summary="Navigate to /checkout",
        target={},
        payload={"url": "https://app.test/checkout"},
        started_at=now,
        ended_at=now,
    )
    bundle = ProcessedRecordingBundle(
        session_name="Checkout Crash",
        start_url="https://app.test/checkout",
        processed_events=[nav_ev],
        scenarios=[],
        diagnostics=[
            {
                "category": "page_error",
                "summary": "Page error: Boom",
                "message": "TypeError: Boom",
                "stack": "TypeError: Boom\n    at submitOrder (app.js:88:5)",
                "step_order_index": 1,
            },
            {
                "category": "network_error",
                "summary": "POST 500 /api/orders",
                "message": "Internal Server Error",
                "url": "https://app.test/api/orders",
                "status": 500,
                "step_order_index": 1,
            },
        ],
    )

    html_report = render_recording_report_html(bundle)
    assert "<span class='muted'>element</span>" not in html_report
    assert "https://app.test/checkout" in html_report
    assert "Observed Errors, Tracebacks &amp; Network Diagnostics" in html_report
    assert "submitOrder (app.js:88:5)" in html_report
    assert "POST 500" in html_report or "https://app.test/api/orders" in html_report

    md_path = tmp_path / "bug_report.md"
    export_recording_markdown(bundle, md_path)
    md_text = md_path.read_text(encoding="utf-8")
    assert md_text == render_recording_report_markdown(bundle)
    assert "## Observed Errors, Tracebacks & Network Diagnostics" in md_text
    assert "submitOrder (app.js:88:5)" in md_text
    assert "## Reproduction Steps" in md_text
    assert "`https://app.test/checkout`" in md_text


def test_redaction_fixes_gkey_dash_js_url_and_spa_hash_route() -> None:
    """H6, H7, M15: Redact Google API keys ending in '-', js URLs, and preserve SPA hash."""
    gkey = "AIza" + ("A" * 34) + "-"
    assert redact_string(gkey) == REDACTED_VALUE

    js_url = (
        'javascript:fetch("https://api.test?token=sec",'
        ' {headers:{Authorization:"Bearer tok123456"}})'
    )
    redacted_js = redact_url(js_url)
    assert "tok123456" not in redacted_js
    assert REDACTED_VALUE in redacted_js

    spa_url = "https://app.test/#/items/filter=active"
    assert redact_url(spa_url) == spa_url


def test_processing_debounce_correlation_back_forward_and_spa_scenarios() -> None:
    """H10, H12, H13: Debounced INPUT correlates, back_forward preserved, hash SPA splits."""
    t0 = datetime.now(UTC)
    raw = [
        RawEvent(
            sequence_no=1,
            project_id="p",
            session_id="s",
            page_id="pg1",
            event_type=EventType.REQUEST,
            source=EventSource.PLAYWRIGHT,
            timestamp=t0 + timedelta(milliseconds=10),
            correlation_id="c1",
            payload={
                "url": "https://app.test/api/search?q=bug",
                "method": "GET",
                "resource_type": "fetch",
            },
        ),
        RawEvent(
            sequence_no=2,
            project_id="p",
            session_id="s",
            page_id="pg1",
            event_type=EventType.RESPONSE,
            source=EventSource.PLAYWRIGHT,
            timestamp=t0 + timedelta(milliseconds=80),
            correlation_id="c1",
            payload={
                "url": "https://app.test/api/search?q=bug",
                "method": "GET",
                "status": 500,
                "resource_type": "fetch",
            },
        ),
        RawEvent(
            sequence_no=3,
            project_id="p",
            session_id="s",
            page_id="pg1",
            event_type=EventType.INPUT,
            source=EventSource.PAGE_OBSERVER,
            timestamp=t0 + timedelta(milliseconds=250),
            target={"tag": "input", "id": "search"},
            payload={"value": "bug", "is_trusted": True, "debounce_ms": 250},
        ),
        RawEvent(
            sequence_no=4,
            project_id="p",
            session_id="s",
            page_id="pg1",
            event_type=EventType.NAVIGATION,
            source=EventSource.PAGE_OBSERVER,
            timestamp=t0 + timedelta(milliseconds=900),
            payload={"url": "https://app.test/#/home", "navigation_type": "back_forward"},
        ),
    ]
    result = ProcessingEngine().process("s", raw)
    assert len(result.processed_events) == 2
    assert result.processed_events[0].action_type == ProcessedActionType.FILL
    assert len(result.processed_events[0].outcomes) == 1
    assert result.processed_events[0].outcomes[0].details["status"] == 500
    assert result.processed_events[1].action_type == ProcessedActionType.NAVIGATE
    assert result.processed_events[1].payload["navigation_type"] == "back_forward"

    # Hash-routed SPA navigation splits into separate scenarios.
    ev_login = ProcessedEvent(
        id="e1",
        project_id="p",
        session_id="s",
        page_id="pg1",
        order_index=1,
        action_type=ProcessedActionType.NAVIGATE,
        summary="Open login",
        target={},
        payload={"url": "https://app.test/#/login"},
        started_at=t0,
        ended_at=t0,
    )
    ev_click = ProcessedEvent(
        id="e2",
        project_id="p",
        session_id="s",
        page_id="pg1",
        order_index=2,
        action_type=ProcessedActionType.CLICK,
        summary="Click Login",
        target={"tag": "button", "text": "Login"},
        payload={},
        started_at=t0 + timedelta(seconds=1),
        ended_at=t0 + timedelta(seconds=1),
    )
    ev_dash = ProcessedEvent(
        id="e3",
        project_id="p",
        session_id="s",
        page_id="pg1",
        order_index=3,
        action_type=ProcessedActionType.NAVIGATE,
        summary="Open dashboard",
        target={},
        payload={"url": "https://app.test/#/dashboard"},
        started_at=t0 + timedelta(seconds=2),
        ended_at=t0 + timedelta(seconds=2),
    )
    scenarios = ScenarioDetector().detect("p", "s", [ev_login, ev_click, ev_dash])
    assert len(scenarios) == 2


@pytest.mark.browser
def test_live_bug_recording_reproduction_and_report_pipeline(tmp_path: Path) -> None:
    """End-to-end: record buggy page (JS traceback + console error), reproduce, export report."""
    html_file = tmp_path / "buggy_app.html"
    html_file.write_text(
        """<!DOCTYPE html>
<html>
<head><title>Buggy Demo</title></head>
<body>
  <button id="crash-btn">Trigger Bug</button>
  <div id="status">Ready</div>
  <script>
    function triggerCheckoutCrash() {
      console.error("Order submission failed for cart #42");
      throw new TypeError("Cannot read properties of null (reading 'price')");
    }
    document.getElementById("crash-btn").addEventListener("click", () => {
      document.getElementById("status").textContent = "Processing...";
      setTimeout(triggerCheckoutCrash, 10);
    });
  </script>
</body>
</html>
""",
        encoding="utf-8",
    )
    start_url = html_file.as_uri()

    db, proj_svc, sess_svc, event_repo, _proc_repo, _scen_repo, scen_svc, bundle_svc = (
        _make_services(tmp_path)
    )
    try:
        proj = proj_svc.create_project(ProjectCreate(name="BugApp", base_url=start_url))
        sess = sess_svc.create_session(proj.id, name="Crash Repro", start_url=start_url)
        sess = sess_svc.start_session(sess.id)

        manager_ref: list[BrowserManager] = []
        rec_engine = RecordingEngine(
            project_id=proj.id,
            session_id=sess.id,
            event_repository=event_repo,
            page_id_resolver=lambda p: manager_ref[0].get_page_id(p) if manager_ref else None,
        )

        def _on_opened(info: object) -> None:
            from src.browser.models import PageInfo

            assert isinstance(info, PageInfo)
            sess_svc.register_page(
                sess.id,
                page_id=info.page_id,
                tab_index=info.tab_index,
                url=info.url,
                title=info.title,
            )
            rec_engine.on_page_opened(info)

        attached_pages: dict[str, object] = {}

        def _on_attached(page_id: str, page_obj: object) -> None:
            attached_pages[page_id] = page_obj
            rec_engine.attach_page(page_id, page_obj)  # type: ignore[arg-type]

        manager = BrowserManager(
            callbacks=BrowserCallbacks(
                on_page_opened=_on_opened,
                on_page_navigated=rec_engine.on_page_navigated,
                on_page_closed=rec_engine.on_page_closed,
                on_page_attached=_on_attached,
                on_context_created=rec_engine.attach_context,
            )
        )
        manager_ref.append(manager)
        try:
            page_info = manager.launch(BrowserLaunchConfig(headless=True, start_url=start_url))
            page = attached_pages[page_info.page_id]
            assert page is not None
            page.locator("#crash-btn").click()  # type: ignore[attr-defined]
            page.wait_for_timeout(350)  # type: ignore[attr-defined]
            manager.poll_events(100)
        finally:
            manager.close()
            rec_engine.flush()
            sess_svc.stop_session(sess.id)

        # Verify raw page_error captured full stack traceback
        raw_events = event_repo.list_by_session(sess.id)
        page_errors = [e for e in raw_events if e.event_type == EventType.PAGE_ERROR]
        console_errors = [
            e
            for e in raw_events
            if e.event_type == EventType.CONSOLE and e.payload.get("level") == "error"
        ]
        assert page_errors, "Expected uncaught JS page_error to be recorded"
        assert "price" in str(page_errors[0].payload.get("message", ""))
        assert "triggerCheckoutCrash" in str(page_errors[0].payload.get("stack", ""))
        assert console_errors, "Expected console.error to be recorded"

        # Process & export bug report bundle
        proc_res, _scenarios = scen_svc.process_session(sess.id)
        assert proc_res.processed_events

        bundle = bundle_svc.export_session(sess.id)
        categories = {d.category for d in bundle.diagnostics}
        assert "page_error" in categories
        assert "console_error" in categories
        assert any("triggerCheckoutCrash" in d.stack for d in bundle.diagnostics)

        md_report = render_recording_report_markdown(bundle)
        assert "triggerCheckoutCrash" in md_report
        assert "Order submission failed for cart #42" in md_report

        # Live reproduction also captures the reproduced page error & console error
        repro = ProcessedRecordingReproducer()
        summary = repro.reproduce(
            sess.id,
            proc_res.processed_events,
            start_url=start_url,
            headless=True,
            slow_mo_ms=0,
            hold_open_ms=250,
        )
        assert summary.failed_steps == 0
        assert any("price" in err for err in summary.page_errors)
        assert any("Order submission failed for cart #42" in err for err in summary.console_errors)
    finally:
        db.close_all()
