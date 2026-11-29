"""Comprehensive tests for data redaction across recording, processing, codegen, and replay."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from src.browser import BrowserCallbacks, BrowserLaunchConfig, BrowserManager
from src.browser.reproducer import ProcessedRecordingReproducer
from src.definitions import TestDefinitionBuilder
from src.generator import PytestPlaywrightGenerator
from src.processing import ProcessingEngine
from src.processing.models import (
    CorrelatedOutcome,
    OutcomeType,
    ProcessedActionType,
)
from src.projects import ProjectCreate, ProjectRepository, ProjectService, SessionRepository
from src.projects.service import SessionService
from src.recording import (
    REDACTED_VALUE,
    EventSource,
    EventType,
    RawEvent,
    RecordingEngine,
    is_sensitive_key,
    redact_string,
    redact_target_and_payload,
    redact_url,
)
from src.scenarios import ScenarioDetector
from src.storage import ArtifactManager, Database, RawEventRepository


def test_is_sensitive_key_handles_camel_case_and_avoids_false_positives() -> None:
    sensitive_names = [
        "password",
        "passcode",
        "passphrase",
        "userPwd",
        "loginPwd",
        "cardCvv",
        "cardCvc",
        "securityCode",
        "userPin",
        "pinCode",
        "PINCode",
        "smsOtp",
        "otpCode",
        "OTPCode",
        "userSsn",
        "SSNNumber",
        "userAuth",
        "accessKey",
        "apiKey",
        "mfaCode",
        "totpSecret",
        "bankAccount",
        "routingNumber",
        "iban",
        "x-api-key",
        "Authorization",
    ]
    for name in sensitive_names:
        assert is_sensitive_key(name), f"Expected {name!r} to be sensitive"

    benign_names = [
        "",
        "username",
        "email",
        "first_name",
        "shopping",
        "shipping_address",
        "opinion",
        "author",
        "button",
        "cotton",
        "spinning",
        "assign_to",
        "pinned_items",
        "plan_name",
    ]
    for name in benign_names:
        assert not is_sensitive_key(name), f"Expected {name!r} NOT to be sensitive"


def test_redact_string_masks_secrets_without_corrupting_normal_ui_text() -> None:
    # Normal UI text must not be corrupted
    assert redact_string("Basic Plan") == "Basic Plan"
    assert redact_string("Basic Settings") == "Basic Settings"
    assert redact_string("Basic Authentication") == "Basic Authentication"
    assert redact_string("Bearer of good news") == "Bearer of good news"

    # Real auth headers and credentials are masked
    assert (
        redact_string("Authorization: Bearer abc.def.ghi")
        == f"Authorization: Bearer {REDACTED_VALUE}"
    )
    assert (
        redact_string("Authorization: Basic dXNlcjpwYXNz")
        == f"Authorization: Basic {REDACTED_VALUE}"
    )
    assert redact_string("Basic dXNlcjpwYXNz==") == f"Basic {REDACTED_VALUE}"
    assert redact_string("Basic dXNlcjpwYXNz") == f"Basic {REDACTED_VALUE}"

    # Extended API key formats and PEM blocks
    assert redact_string("stripe=sk_live_1234567890abcdef12") == f"stripe={REDACTED_VALUE}"
    assert redact_string("gh=github_pat_1234567890abcdefghij1234") == f"gh={REDACTED_VALUE}"
    assert redact_string("slack=xoxb-1234567890-abcdef") == f"slack={REDACTED_VALUE}"
    assert redact_string("aws=ASIAIOSFODNN7EXAMPLE") == f"aws={REDACTED_VALUE}"
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA...\n-----END RSA PRIVATE KEY-----"
    assert redact_string(f"key:\n{pem}") == f"key:\n{REDACTED_VALUE}"

    # Embedded URLs in console logs / errors (preserving trailing punctuation)
    log_line = "Failed at https://admin:pw123@api.example.com/v1?token=secret99&page=2."
    redacted_log = redact_string(log_line)
    assert "pw123" not in redacted_log
    assert "secret99" not in redacted_log
    assert "page=2" in redacted_log
    assert redacted_log.endswith(".")


def test_redact_url_covers_userinfo_path_query_nested_url_fragment_and_idempotency() -> None:
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signatureToken12345"
    url = (
        f"https://alice:hunter2@app.example.com/reset/{jwt}"
        "?token=tok_abc&next=https://other.example.com/cb?api_key=nested_secret#access_token=frag_tok&view=1"
    )
    redacted = redact_url(url)
    for leaked in ("alice", "hunter2", jwt, "tok_abc", "nested_secret", "frag_tok"):
        assert leaked not in redacted
    assert "view=1" in redacted
    # Idempotency
    assert redact_url(redacted) == redacted

    # Relative URL & scheme preservation
    assert "sec123" not in redact_url("/api/verify?token=sec123&ok=1")
    assert redact_url("ABOUT:BLANK") == "ABOUT:BLANK"
    assert redact_url("javascript:void(0)") == "javascript:void(0)"


def test_redact_target_and_payload_covers_frame_url_test_id_otp_and_inline_secrets() -> None:
    # frame_url and nested *_url fields are redacted
    _, payload = redact_target_and_payload(
        {"tag": "button", "id": "submit"},
        {
            "url": "https://app.example.com/?token=u1",
            "frame_url": "https://app.example.com/iframe?token=f2#access_token=f3",
            "redirect_url": "https://app.example.com/next?api_key=r4",
        },
    )
    for leaked in ("u1", "f2", "f3", "r4"):
        assert leaked not in json.dumps(payload)

    # autocomplete="one-time-code" and test_id trigger redaction
    _, otp_payload = redact_target_and_payload(
        {"tag": "input", "input_type": "text", "autocomplete": "one-time-code"},
        {"value": "482910"},
    )
    assert otp_payload["value"] == REDACTED_VALUE
    assert otp_payload["redacted"] is True

    _, testid_payload = redact_target_and_payload(
        {"tag": "input", "input_type": "text", "test_id": "user-password-input"},
        {"value": "TopSecret!"},
    )
    assert testid_payload["value"] == REDACTED_VALUE
    assert testid_payload["redacted"] is True

    # Inline secret typed into non-sensitive field flags redacted=True
    _, inline_payload = redact_target_and_payload(
        {"tag": "input", "input_type": "text", "name": "notes"},
        {"value": "My key is sk-1234567890abcdef1234", "redacted": False},
    )
    assert "sk-1234567890abcdef1234" not in inline_payload["value"]
    assert inline_payload["redacted"] is True


def test_processing_builder_and_codegen_handle_redacted_select_keydown_and_dom() -> None:
    now = datetime.now(UTC)
    raw = [
        RawEvent(
            project_id="p1",
            session_id="s1",
            page_id="pg1",
            event_type=EventType.KEYDOWN,
            source=EventSource.PAGE_OBSERVER,
            sequence_no=1,
            target={"tag": "input", "input_type": "password", "id": "pw"},
            payload={"key": REDACTED_VALUE, "ctrl": True, "redacted": True, "is_trusted": True},
            timestamp=now,
        ),
        RawEvent(
            project_id="p1",
            session_id="s1",
            page_id="pg1",
            event_type=EventType.CHANGE,
            source=EventSource.PAGE_OBSERVER,
            sequence_no=2,
            target={"tag": "select", "id": "securityPin", "name": "securityPin"},
            payload={
                "value": REDACTED_VALUE,
                "selected_text": REDACTED_VALUE,
                "redacted": True,
                "is_trusted": True,
            },
            timestamp=now,
        ),
    ]
    res = ProcessingEngine().process("s1", raw)
    # Redacted KEYDOWN is dropped; redacted SELECT is retained
    assert len(res.processed_events) == 1
    sel_ev = res.processed_events[0]
    assert sel_ev.action_type == ProcessedActionType.SELECT

    # Attach a DOM mutation with redacted text and a URL outcome with redacted path
    sel_ev.outcomes.append(
        CorrelatedOutcome(
            outcome_type=OutcomeType.DOM_CHANGE,
            summary="DOM updated",
            details={"notable": [{"tag": "div", "id": "secret-box", "text": REDACTED_VALUE}]},
            raw_event_ids=["r_dom"],
            timestamp=now,
        )
    )
    sel_ev.outcomes.append(
        CorrelatedOutcome(
            outcome_type=OutcomeType.NAVIGATION,
            summary="Navigated",
            details={"url": f"https://app.example.com/reset/{REDACTED_VALUE}"},
            raw_event_ids=["r_nav"],
            timestamp=now,
        )
    )

    scenarios = ScenarioDetector().detect("p1", "s1", [sel_ev])
    defs = TestDefinitionBuilder().build(
        project_id="p1",
        session_id="s1",
        scenarios=scenarios,
        timeline=[sel_ev],
        base_url="https://app.example.com",
        include_journey=False,
    )
    assert len(defs) == 1
    defn = defs[0]
    assert defn.actions[0].is_redacted is True
    assert defn.actions[0].value == ""
    # Must NOT generate TEXT_VISIBLE or URL_CONTAINS assertions for "[REDACTED]"
    assert all(REDACTED_VALUE not in a.expected for a in defn.assertions)

    suite = PytestPlaywrightGenerator().generate_suite(defs)
    scenarios_file = next(f for f in suite.test_files if f.filename == "test_scenarios.py")
    assert "import os" in scenarios_file.content
    assert ".select_option(os.environ.get('TEST_SECRET_STEP_1', ''))" in scenarios_file.content


def test_session_service_redacts_browser_page_urls(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    db.initialize()
    artifacts = ArtifactManager(tmp_path / "artifacts")
    project_repo = ProjectRepository(db)
    session_repo = SessionRepository(db)
    project_service = ProjectService(project_repo, artifacts)
    session_service = SessionService(session_repo, project_repo, artifacts)

    project = project_service.create_project(
        ProjectCreate(name="Redaction Proj", base_url="https://example.com")
    )
    session = session_service.create_session(project.id, name="S1")

    page = session_service.register_page(
        session.id,
        page_id="pg1",
        tab_index=0,
        url="https://user:pass123@example.com/login?token=init_secret#access_token=frag_secret",
        title="Login",
    )
    assert "pass123" not in page.initial_url
    assert "init_secret" not in page.initial_url
    assert "frag_secret" not in page.initial_url

    updated = session_service.update_page(
        "pg1",
        url="https://example.com/callback?api_key=nav_secret_456&tab=home",
    )
    assert updated is not None
    assert "nav_secret_456" not in updated.last_url
    assert "tab=home" in updated.last_url


def test_live_recording_and_reproduction_redacts_all_sensitive_surfaces(tmp_path: Path) -> None:
    html = """<!doctype html>
<html>
  <head><meta charset="utf-8"><title>Redaction Live Test</title></head>
  <body>
    <input id="pw-toggle" type="password" />
    <button id="show-pw" type="button" onclick="document.getElementById('pw-toggle').type='text'">
      Show
    </button>
    <input id="cardCvv" name="cardCvv" type="text" />
    <input data-testid="otp-code" autocomplete="one-time-code" type="text" />
    <select id="securityPin" name="securityPin">
      <option value="">Choose</option>
      <option value="9988">PIN 9988</option>
    </select>
    <div id="secret-token" contenteditable="true"></div>
    <button id="log-err" type="button"
      onclick="console.error('Auth failed at https://admin:pw123@api.example.com/v1?api_key=console_secret_777')">
      Log
    </button>
    <input id="normal" name="normal" type="text" />
  </body>
</html>
"""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    db = Database(tmp_path / "live_redact.db")
    db.initialize()
    artifacts = ArtifactManager(tmp_path / "artifacts")
    project_repo = ProjectRepository(db)
    session_repo = SessionRepository(db)
    event_repo = RawEventRepository(db)
    project_service = ProjectService(project_repo, artifacts)
    session_service = SessionService(session_repo, project_repo, artifacts)

    project = project_service.create_project(
        ProjectCreate(name="Live Redact", base_url=f"http://127.0.0.1:{port}")
    )
    session = session_service.create_session(project.id, name="Live Session")
    session_service.start_session(session.id)

    manager_holder: list[BrowserManager] = []
    engine = RecordingEngine(
        event_repo,
        project_id=project.id,
        session_id=session.id,
        page_id_resolver=lambda p: manager_holder[0].get_page_id(p) if manager_holder else None,
        batch_size=5,
    )
    callbacks = BrowserCallbacks(
        on_context_created=engine.attach_context,
        on_page_opened=lambda info: (
            session_service.register_page(
                session.id,
                page_id=info.page_id,
                tab_index=info.tab_index,
                url=info.url,
                title=info.title,
            ),
            engine.on_page_opened(info),
        ),
        on_page_attached=engine.attach_page,
        on_page_navigated=lambda info: (
            session_service.update_page(info.page_id, url=info.url, title=info.title),
            engine.on_page_navigated(info),
        ),
        on_page_closed=lambda info: (
            session_service.close_page(info.page_id),
            engine.on_page_closed(info),
        ),
    )
    manager = BrowserManager(callbacks=callbacks)
    manager_holder.append(manager)

    start_url = f"http://127.0.0.1:{port}/?token=url_secret_999#access_token=frag_secret_888"
    try:
        manager.launch(BrowserLaunchConfig(start_url=start_url, headless=True))
        page = next(iter(manager._pages.values()))
        # Type into password, toggle to text, then type more
        page.fill("#pw-toggle", "FirstPwSecret!")
        page.click("#show-pw")
        page.fill("#pw-toggle", "RevealedPwSecret!")
        # CamelCase CVV, OTP, sensitive select, contenteditable secret, console URL error
        page.fill("#cardCvv", "739")
        page.get_by_test_id("otp-code").fill("654321")
        page.select_option("#securityPin", "9988")
        page.locator("#secret-token").click()
        page.locator("#secret-token").evaluate("el => { el.textContent = 'DomSecretTokenXYZ'; }")
        page.click("#log-err")
        page.fill("#normal", "visible-safe-text")
        page.wait_for_timeout(450)
    finally:
        manager.close()
        engine.flush()
        server.shutdown()
        server.server_close()

    raw_events = event_repo.list_by_session(session.id)
    pages = session_service.list_pages(session.id)
    # Inspect event targets, payloads, and persisted page URLs (excluding random UUIDs/timestamps)
    serialized_events = json.dumps([{"target": e.target, "payload": e.payload} for e in raw_events])
    serialized_pages = json.dumps(
        [{"initial_url": p.initial_url, "last_url": p.last_url, "title": p.title} for p in pages]
    )
    all_persisted = serialized_events + "\n" + serialized_pages

    for secret in (
        "FirstPwSecret!",
        "RevealedPwSecret!",
        "739",
        "654321",
        "9988",
        "DomSecretTokenXYZ",
        "url_secret_999",
        "frag_secret_888",
        "pw123",
        "console_secret_777",
    ):
        assert secret not in all_persisted, f"Secret {secret!r} leaked into persisted storage!"

    assert "visible-safe-text" in serialized_events

    # Process and reproduce: redacted steps should be cleanly skipped, normal step should pass
    processed = ProcessingEngine().process(session.id, raw_events).processed_events
    assert processed
    reproducer = ProcessedRecordingReproducer()
    # Re-open a brief server for reproduction
    server2 = HTTPServer(("127.0.0.1", 0), Handler)
    port2 = server2.server_address[1]
    thread2 = threading.Thread(target=server2.serve_forever, daemon=True)
    thread2.start()
    try:
        # Rewrite start URLs to the fresh port for replay
        replay_events = [
            ev.model_copy(
                update={
                    "payload": {
                        **ev.payload,
                        **(
                            {"url": f"http://127.0.0.1:{port2}/"}
                            if ev.action_type
                            in (ProcessedActionType.NAVIGATE, ProcessedActionType.OPEN_TAB)
                            else {}
                        ),
                    }
                }
            )
            for ev in processed
            if ev.action_type != ProcessedActionType.CLOSE_TAB
        ]
        summary = reproducer.reproduce(
            session_id=session.id,
            start_url=f"http://127.0.0.1:{port2}/",
            events=replay_events,
            headless=True,
        )
    finally:
        server2.shutdown()
        server2.server_close()

    assert summary.failed_steps == 0, [
        (s.order_index, s.action_type, s.error_message)
        for s in summary.steps
        if s.status == "failed"
    ]
    assert summary.skipped_steps >= 4
    assert summary.passed_steps >= 2
