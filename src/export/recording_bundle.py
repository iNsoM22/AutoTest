"""Export and import portable processed recording bundles (JSON)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from src.processing.models import OutcomeType, ProcessedEvent
from src.processing.repository import ProcessedEventRepository
from src.projects.models import RecordingSession, SessionStatus
from src.projects.repository import ProjectRepository, SessionRepository
from src.recording.models import EventType
from src.recording.redaction import redact_string, redact_url
from src.scenarios.models import Scenario
from src.scenarios.repository import ScenarioRepository
from src.storage.events import RawEventRepository


class RecordingBundleError(Exception):
    """Raised when exporting or importing a processed recording bundle fails."""


class DiagnosticItem(BaseModel):
    """Structured error, traceback, console log, or failed network diagnostic for bug reports."""

    category: str  # "page_error" | "console_error" | "network_error"
    summary: str
    message: str = ""
    stack: str = ""
    url: str = ""
    location: str = ""
    status: int | None = None
    step_order_index: int | None = None
    timestamp: datetime | None = None


class ProcessedRecordingBundle(BaseModel):
    """Portable JSON representation of a processed recording session."""

    schema_version: int = 1
    exported_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    session_name: str
    start_url: str = ""
    viewport_width: int = Field(default=1280, ge=320)
    viewport_height: int = Field(default=800, ge=240)
    metadata: dict[str, Any] = Field(default_factory=dict)
    processed_events: list[ProcessedEvent] = Field(default_factory=list)
    scenarios: list[Scenario] = Field(default_factory=list)
    diagnostics: list[DiagnosticItem] = Field(default_factory=list)


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(value) if value not in (None, "") else default
    except (ValueError, TypeError):
        return default


class RecordingBundleService:
    """Exports processed sessions to JSON bundles and imports them into any project."""

    def __init__(
        self,
        project_repo: ProjectRepository,
        session_repo: SessionRepository,
        processed_event_repo: ProcessedEventRepository,
        scenario_repo: ScenarioRepository,
        event_repo: RawEventRepository | None = None,
    ) -> None:
        self._project_repo = project_repo
        self._session_repo = session_repo
        self._processed_repo = processed_event_repo
        self._scenario_repo = scenario_repo
        self._event_repo = event_repo

    def _collect_diagnostics(
        self,
        session_id: str,
        processed_events: list[ProcessedEvent],
    ) -> list[DiagnosticItem]:
        """Collect deduplicated page errors/tracebacks, console errors, and network failures."""
        items: list[DiagnosticItem] = []
        seen_raw_ids: set[str] = set()

        for ev in processed_events:
            for outcome in ev.outcomes:
                details = outcome.details
                raw_ids = set(outcome.raw_event_ids)
                if outcome.outcome_type == OutcomeType.PAGE_ERROR:
                    seen_raw_ids.update(raw_ids)
                    name = str(details.get("name", "") or "Error")
                    msg = str(details.get("message", "") or outcome.summary)
                    stack = str(details.get("stack", "") or "")
                    items.append(
                        DiagnosticItem(
                            category="page_error",
                            summary=outcome.summary or f"{name}: {msg}",
                            message=f"{name}: {msg}" if name and not msg.startswith(name) else msg,
                            stack=stack,
                            step_order_index=ev.order_index,
                            timestamp=outcome.timestamp,
                        )
                    )
                elif outcome.outcome_type == OutcomeType.CONSOLE_ERROR:
                    seen_raw_ids.update(raw_ids)
                    loc_url = str(details.get("location_url", "") or "")
                    line_no = _safe_int(details.get("line_number"), 0)
                    loc = f"{loc_url}:{line_no}" if loc_url and line_no else loc_url
                    items.append(
                        DiagnosticItem(
                            category="console_error",
                            summary=outcome.summary,
                            message=str(details.get("text", "") or outcome.summary),
                            location=loc,
                            step_order_index=ev.order_index,
                            timestamp=outcome.timestamp,
                        )
                    )
                elif outcome.outcome_type == OutcomeType.NETWORK:
                    status = details.get("status")
                    status_int = _safe_int(status, 0) if status is not None else None
                    is_failed = bool(details.get("failed")) or (
                        status_int is not None and status_int >= 400
                    )
                    if is_failed:
                        seen_raw_ids.update(raw_ids)
                        items.append(
                            DiagnosticItem(
                                category="network_error",
                                summary=outcome.summary,
                                message=str(details.get("failure", "") or outcome.summary),
                                url=str(details.get("url", "") or ""),
                                status=status_int if status_int else None,
                                step_order_index=ev.order_index,
                                timestamp=outcome.timestamp,
                            )
                        )

        if self._event_repo is not None:
            for raw in self._event_repo.list_by_session(session_id):
                if raw.id in seen_raw_ids:
                    continue
                payload = raw.payload
                if raw.event_type == EventType.PAGE_ERROR:
                    name = str(payload.get("name", "") or "Error")
                    msg = redact_string(str(payload.get("message", "") or ""))
                    stack = redact_string(str(payload.get("stack", "") or ""))
                    items.append(
                        DiagnosticItem(
                            category="page_error",
                            summary=f"Page error: {msg[:120]}",
                            message=f"{name}: {msg}" if name and not msg.startswith(name) else msg,
                            stack=stack,
                            timestamp=raw.timestamp,
                        )
                    )
                elif raw.event_type == EventType.CONSOLE:
                    level = str(payload.get("level", "") or "").lower()
                    if level == "error":
                        text = redact_string(str(payload.get("text", "") or ""))
                        loc_url = redact_url(str(payload.get("location_url", "") or ""))
                        line_no = _safe_int(payload.get("line_number"), 0)
                        loc = f"{loc_url}:{line_no}" if loc_url and line_no else loc_url
                        items.append(
                            DiagnosticItem(
                                category="console_error",
                                summary=f"Console error: {text[:120]}",
                                message=text,
                                location=loc,
                                timestamp=raw.timestamp,
                            )
                        )
                elif raw.event_type == EventType.REQUEST_FAILED:
                    failure = str(payload.get("failure", "") or "failed")
                    if "err_aborted" in failure.lower():
                        continue
                    method = str(payload.get("method", "GET") or "GET")
                    url = redact_url(str(payload.get("url", "") or ""))
                    items.append(
                        DiagnosticItem(
                            category="network_error",
                            summary=f"{method} FAILED {url} ({failure})",
                            message=failure,
                            url=url,
                            timestamp=raw.timestamp,
                        )
                    )
                elif raw.event_type == EventType.RESPONSE:
                    status_int = _safe_int(payload.get("status"), 0)
                    if status_int >= 400:
                        method = str(payload.get("method", "GET") or "GET")
                        url = redact_url(str(payload.get("url", "") or ""))
                        items.append(
                            DiagnosticItem(
                                category="network_error",
                                summary=f"{method} {status_int} {url}",
                                message=str(payload.get("status_text", "") or f"HTTP {status_int}"),
                                url=url,
                                status=status_int,
                                timestamp=raw.timestamp,
                            )
                        )

        return items

    def export_session(self, session_id: str) -> ProcessedRecordingBundle:
        """Build a portable `ProcessedRecordingBundle` from a processed session."""
        session = self._session_repo.get(session_id)
        if session is None:
            raise RecordingBundleError(f"Recording session not found: {session_id}")
        processed = self._processed_repo.list_by_session(session_id)
        if not processed:
            raise RecordingBundleError(
                "Session has no processed events yet. Process the session before exporting."
            )
        scenarios = self._scenario_repo.list_by_session(session_id)
        viewport_w = _safe_int(session.metadata.get("viewport_width"), 1280)
        viewport_h = _safe_int(session.metadata.get("viewport_height"), 800)
        diagnostics = self._collect_diagnostics(session_id, processed)
        return ProcessedRecordingBundle(
            session_name=session.name,
            start_url=redact_url(session.start_url),
            viewport_width=max(320, viewport_w),
            viewport_height=max(240, viewport_h),
            metadata=dict(session.metadata),
            processed_events=processed,
            scenarios=scenarios,
            diagnostics=diagnostics,
        )

    def export_to_file(self, session_id: str, output_path: Path) -> ProcessedRecordingBundle:
        """Export a processed recording session to a JSON file."""
        bundle = self.export_session(session_id)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(bundle.model_dump_json(indent=2), encoding="utf-8")
        return bundle

    def import_bundle(
        self,
        project_id: str,
        bundle: ProcessedRecordingBundle,
        *,
        session_name: str | None = None,
    ) -> RecordingSession:
        """Import a `ProcessedRecordingBundle` into `project_id` as a new completed session."""
        project = self._project_repo.get(project_id)
        if project is None:
            raise RecordingBundleError(f"Project not found: {project_id}")
        if bundle.schema_version != 1:
            raise RecordingBundleError(
                f"Unsupported recording bundle schema_version: {bundle.schema_version}"
            )
        if not bundle.processed_events:
            raise RecordingBundleError("Imported bundle contains no processed events.")

        now = datetime.now(UTC)
        explicit_name = (session_name or "").strip()
        resolved_name = explicit_name or bundle.session_name.strip() or "Imported Recording"
        resolved_url = bundle.start_url.strip() or project.base_url
        merged_meta = dict(bundle.metadata)
        merged_meta.update(
            {
                "imported": True,
                "imported_at": now.isoformat(),
                "viewport_width": bundle.viewport_width,
                "viewport_height": bundle.viewport_height,
            }
        )
        new_session = RecordingSession(
            id=uuid.uuid4().hex,
            project_id=project_id,
            name=resolved_name,
            start_url=resolved_url,
            status=SessionStatus.STOPPED,
            started_at=now,
            ended_at=now,
            created_at=now,
            updated_at=now,
            metadata=merged_meta,
        )

        event_id_map: dict[str, str] = {}
        remapped_events: list[ProcessedEvent] = []
        for idx, ev in enumerate(bundle.processed_events, start=1):
            new_id = uuid.uuid4().hex
            event_id_map[ev.id] = new_id
            remapped_events.append(
                ev.model_copy(
                    update={
                        "id": new_id,
                        "project_id": project_id,
                        "session_id": new_session.id,
                        "page_id": None,
                        "order_index": idx,
                    }
                )
            )

        remapped_scenarios: list[Scenario] = []
        for idx, sc in enumerate(bundle.scenarios, start=1):
            mapped_ev_ids = [
                event_id_map[old_id] for old_id in sc.processed_event_ids if old_id in event_id_map
            ]
            remapped_scenarios.append(
                sc.model_copy(
                    update={
                        "id": uuid.uuid4().hex,
                        "project_id": project_id,
                        "session_id": new_session.id,
                        "order_index": idx,
                        "processed_event_ids": mapped_ev_ids,
                        "created_at": now,
                        "updated_at": now,
                    }
                )
            )

        with self._scenario_repo.database.transaction():
            created_session = self._session_repo.create(new_session)
            self._processed_repo.replace_for_session(created_session.id, remapped_events)
            self._scenario_repo.replace_for_session(created_session.id, remapped_scenarios)

        return created_session

    def import_from_file(
        self,
        project_id: str,
        input_path: Path,
        *,
        session_name: str | None = None,
    ) -> RecordingSession:
        """Read and validate a JSON bundle from disk and import it into `project_id`."""
        try:
            raw_text = input_path.read_text(encoding="utf-8")
            payload = json.loads(raw_text)
            bundle = ProcessedRecordingBundle.model_validate(payload)
        except Exception as exc:
            raise RecordingBundleError(f"Invalid processed recording bundle: {exc}") from exc
        return self.import_bundle(project_id, bundle, session_name=session_name)
