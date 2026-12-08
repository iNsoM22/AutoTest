"""Professional HTML, PDF, and Markdown bug & reproduction report generator."""

from __future__ import annotations

import html
from datetime import UTC, datetime
from pathlib import Path

from src.export.recording_bundle import DiagnosticItem, ProcessedRecordingBundle
from src.processing.models import OutcomeType, ProcessedActionType, ProcessedEvent
from src.utils import target_label


def _collect_report_diagnostics(bundle: ProcessedRecordingBundle) -> list[DiagnosticItem]:
    """Return bundle diagnostics, falling back to correlated error outcomes on steps."""
    if bundle.diagnostics:
        return list(bundle.diagnostics)

    items: list[DiagnosticItem] = []
    for ev in bundle.processed_events:
        for outcome in ev.outcomes:
            details = outcome.details
            if outcome.outcome_type == OutcomeType.PAGE_ERROR:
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
                loc_url = str(details.get("location_url", "") or "")
                line_no = details.get("line_number")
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
                status_int = int(status) if isinstance(status, int) else None
                if bool(details.get("failed")) or (status_int is not None and status_int >= 400):
                    items.append(
                        DiagnosticItem(
                            category="network_error",
                            summary=outcome.summary,
                            message=str(details.get("failure", "") or outcome.summary),
                            url=str(details.get("url", "") or ""),
                            status=status_int,
                            step_order_index=ev.order_index,
                            timestamp=outcome.timestamp,
                        )
                    )
    return items


def _selector_hint(ev: ProcessedEvent) -> str:
    """Return a concise developer-friendly locator hint for `ev.target` if available."""
    target = ev.target
    if not target:
        return ""
    test_id = str(target.get("test_id", "") or "").strip()
    if test_id:
        attr = str(target.get("test_id_attr", "") or "data-testid").strip()
        return f'[{attr}="{test_id}"]'
    el_id = str(target.get("id", "") or "").strip()
    if el_id:
        return f"#{el_id}"
    name = str(target.get("name", "") or "").strip()
    if name:
        return f'[name="{name}"]'
    css_path = str(target.get("css_path", "") or "").strip()
    if css_path:
        return css_path if len(css_path) <= 60 else f"...{css_path[-57:]}"
    return ""


def _step_target_display(ev: ProcessedEvent) -> str:
    url_str = str(ev.payload.get("url", "") or "")
    label = target_label(ev.target, default="") or url_str or "-"
    hint = _selector_hint(ev)
    if hint and hint != label:
        return f"{label} ({hint})"
    return label


def _step_value_display(ev: ProcessedEvent) -> str:
    if ev.action_type == ProcessedActionType.SCROLL:
        sx = ev.payload.get("scroll_x")
        sy = ev.payload.get("scroll_y")
        dx = ev.payload.get("delta_x")
        dy = ev.payload.get("delta_y")
        parts: list[str] = []
        if sx is not None or sy is not None:
            parts.append(f"pos=({sx or 0}, {sy or 0})")
        if dx not in (None, 0) or dy not in (None, 0):
            parts.append(f"delta=({dx or 0}, {dy or 0})")
        return " ".join(parts) if parts else "-"
    if ev.action_type == ProcessedActionType.CHECK and "checked" in ev.payload:
        return "checked" if ev.payload.get("checked") else "unchecked"
    if ev.action_type == ProcessedActionType.SELECT:
        selected_text = str(ev.payload.get("selected_text", "") or "").strip()
        raw_val = ev.payload.get("value")
        if selected_text and raw_val not in (None, "") and selected_text != str(raw_val):
            return f"{selected_text} ({raw_val})"
        if selected_text:
            return selected_text
    raw_val = ev.payload.get("value")
    if raw_val is None:
        raw_val = ev.payload.get("key")
    return str(raw_val) if raw_val not in (None, "") else "-"


def _relative_time_label(ev: ProcessedEvent, session_start: datetime | None) -> str:
    if session_start is None:
        return ""
    delta_s = max(0.0, (ev.started_at - session_start).total_seconds())
    return f"+{delta_s:.1f}s"


def _diag_headline(diag: DiagnosticItem) -> str:
    if diag.category == "network_error":
        return diag.summary or diag.message or "Network Error"
    return diag.message or diag.summary or "Diagnostic"


def render_recording_report_html(bundle: ProcessedRecordingBundle) -> str:
    """Render a clean, Qt-PDF-compatible HTML bug & reproduction report."""
    title = html.escape(bundle.session_name or "Bug & Reproduction Report")
    start_url = html.escape(bundle.start_url or "(none)")
    exported_utc = (
        bundle.exported_at.astimezone(UTC)
        if bundle.exported_at.tzinfo is not None
        else bundle.exported_at.replace(tzinfo=UTC)
    )
    exported_str = html.escape(exported_utc.strftime("%Y-%m-%d %H:%M:%S UTC"))
    events_by_id = {ev.id: ev for ev in bundle.processed_events}
    session_start = bundle.processed_events[0].started_at if bundle.processed_events else None
    diagnostics = _collect_report_diagnostics(bundle)

    scenario_summary_rows: list[str] = []
    scenario_sections: list[str] = []
    assigned_ids: set[str] = set()

    if bundle.scenarios:
        for sc in bundle.scenarios:
            status_label = "Included" if sc.included else "Excluded"
            sc_events = [events_by_id[eid] for eid in sc.processed_event_ids if eid in events_by_id]
            assigned_ids.update(ev.id for ev in sc_events)
            scenario_summary_rows.append(
                "<tr>"
                f"<td>{sc.order_index}</td>"
                f"<td><strong>{html.escape(sc.name)}</strong></td>"
                f"<td>{len(sc_events)}</td>"
                f"<td>{status_label}</td>"
                "</tr>"
            )
            scenario_sections.append(
                _render_scenario_section(
                    f"Scenario {sc.order_index}: {sc.name}",
                    sc.description,
                    sc_events,
                    session_start=session_start,
                )
            )
        unassigned = [ev for ev in bundle.processed_events if ev.id not in assigned_ids]
        if unassigned:
            scenario_sections.append(
                _render_scenario_section(
                    "Unassigned Steps",
                    "Recorded steps not assigned to a specific scenario.",
                    unassigned,
                    session_start=session_start,
                )
            )
    else:
        scenario_sections.append(
            _render_scenario_section(
                "Reproduction Steps",
                "All processed user interactions in chronological order.",
                bundle.processed_events,
                session_start=session_start,
            )
        )

    diagnostics_section = _render_diagnostics_section(diagnostics)

    summary_table = ""
    if scenario_summary_rows:
        summary_table = (
            "<h2>Detected Scenarios</h2>"
            '<table width="100%" cellspacing="0" cellpadding="6">'
            "<thead><tr>"
            '<th width="8%">#</th>'
            '<th width="62%">Scenario</th>'
            '<th width="15%">Steps</th>'
            '<th width="15%">Status</th>'
            "</tr></thead>"
            "<tbody>" + "".join(scenario_summary_rows) + "</tbody></table>"
        )

    diag_badge = (
        f'<span style="color:#991b1b; font-weight:600;">{len(diagnostics)}</span>'
        if diagnostics
        else "0"
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>{title}</title>
<style>
body {{
    font-family: "Segoe UI", Arial, Helvetica, sans-serif;
    color: #1f2937;
    font-size: 9.5pt;
    line-height: 1.45;
    margin: 0;
}}
h1 {{
    margin: 0 0 8px 0;
    font-size: 17pt;
    color: #111827;
}}
h2 {{
    margin: 18px 0 8px 0;
    font-size: 12.5pt;
    color: #1d4ed8;
}}
h3 {{
    margin: 14px 0 4px 0;
    font-size: 10.5pt;
    color: #111827;
}}
.desc {{
    color: #4b5563;
    margin: 0 0 8px 0;
    font-size: 9pt;
}}
table {{
    border-collapse: collapse;
    margin-bottom: 12px;
    font-size: 8.8pt;
}}
th, td {{
    border: 1px solid #d1d5db;
    padding: 6px 8px;
    text-align: left;
    vertical-align: top;
}}
th {{
    background-color: #f3f4f6;
    font-weight: 600;
    color: #111827;
}}
.meta-table td {{
    border: 1px solid #e5e7eb;
    background-color: #f9fafb;
    padding: 5px 8px;
    font-size: 8.8pt;
}}
.badge {{
    padding: 1px 5px;
    background-color: #dbeafe;
    color: #1e40af;
    font-weight: 600;
    font-size: 7.8pt;
    text-transform: uppercase;
}}
.badge-error {{
    background-color: #fee2e2;
    color: #991b1b;
}}
.badge-warn {{
    background-color: #fef3c7;
    color: #92400e;
}}
.muted {{
    color: #6b7280;
    font-size: 8.2pt;
}}
</style>
</head>
<body>
<h1>{title}</h1>
<table class="meta-table" width="100%" cellspacing="0" cellpadding="5">
    <tr>
        <td width="18%"><strong>Start URL</strong></td>
        <td width="82%" colspan="3">{start_url}</td>
    </tr>
    <tr>
        <td width="18%"><strong>Viewport</strong></td>
        <td width="26%">{bundle.viewport_width}x{bundle.viewport_height}</td>
        <td width="22%"><strong>Exported (UTC)</strong></td>
        <td width="34%">{exported_str}</td>
    </tr>
    <tr>
        <td width="18%"><strong>Recorded Steps</strong></td>
        <td width="26%">{len(bundle.processed_events)}</td>
        <td width="22%"><strong>Scenarios / Errors</strong></td>
        <td width="34%">{len(bundle.scenarios)} scenario(s) &nbsp;|&nbsp; {diag_badge} error(s)</td>
    </tr>
</table>
{diagnostics_section}
{summary_table}
<h2>Reproduction Steps</h2>
{"".join(scenario_sections)}
</body>
</html>
"""


def _render_diagnostics_section(diagnostics: list[DiagnosticItem]) -> str:
    if not diagnostics:
        return ""
    cards: list[str] = []
    label_map = {
        "page_error": ("PAGE ERROR", "badge badge-error", "#fef2f2", "#fecaca"),
        "console_error": ("CONSOLE ERROR", "badge badge-error", "#fef2f2", "#fecaca"),
        "network_error": ("NETWORK ERROR", "badge badge-warn", "#fffbeb", "#fde68a"),
    }
    for diag in diagnostics:
        badge_text, badge_cls, bg_color, border_color = label_map.get(
            diag.category, ("DIAGNOSTIC", "badge badge-error", "#fef2f2", "#fecaca")
        )
        step_ref = (
            f" &nbsp;<span class='muted'>(Step #{diag.step_order_index})</span>"
            if diag.step_order_index is not None
            else ""
        )
        detail_parts: list[str] = []
        if diag.location:
            detail_parts.append(f"<strong>Location:</strong> {html.escape(diag.location)}")
        if diag.url:
            detail_parts.append(f"<strong>URL:</strong> {html.escape(diag.url)}")
        if diag.status is not None:
            detail_parts.append(f"<strong>HTTP:</strong> {diag.status}")
        if diag.category == "network_error" and diag.message and diag.message != diag.summary:
            detail_parts.append(f"<strong>Detail:</strong> {html.escape(diag.message)}")
        meta_joined = " &nbsp;|&nbsp; ".join(detail_parts)
        meta_line = (
            f"<div class='muted' style='margin-top:4px;'>{meta_joined}</div>"
            if detail_parts
            else ""
        )
        stack_row = ""
        if diag.stack.strip():
            stack_escaped = html.escape(diag.stack.strip())
            stack_row = (
                "<tr>"
                '<td style="background-color:#111827; color:#f9fafb; '
                f"border:1px solid {border_color}; padding:8px; "
                'font-family:Consolas, Courier New, monospace; font-size:7.8pt;">'
                f'<pre style="margin:0; white-space:pre-wrap;">{stack_escaped}</pre>'
                "</td>"
                "</tr>"
            )
        headline = html.escape(_diag_headline(diag))
        cards.append(
            '<table width="100%" cellspacing="0" cellpadding="6" style="margin-bottom:8px;">'
            "<tr>"
            f'<td style="background-color:{bg_color}; border:1px solid {border_color}; '
            'padding:7px 9px;">'
            f"<span class='{badge_cls}'>{badge_text}</span>{step_ref} "
            f"<strong>{headline}</strong>"
            f"{meta_line}"
            "</td>"
            "</tr>"
            f"{stack_row}"
            "</table>"
        )
    return "<h2>Observed Errors, Tracebacks &amp; Network Diagnostics</h2>" + "".join(cards)


def _render_scenario_section(
    heading: str,
    description: str,
    events: list[ProcessedEvent],
    *,
    session_start: datetime | None = None,
) -> str:
    rows: list[str] = []
    for ev in events:
        target = html.escape(_step_target_display(ev))
        value = html.escape(_step_value_display(ev))
        rel_ts = _relative_time_label(ev, session_start)
        step_num = (
            f"{ev.order_index}<br/><span class='muted'>{html.escape(rel_ts)}</span>"
            if rel_ts
            else str(ev.order_index)
        )
        outcomes = "; ".join(o.summary for o in ev.outcomes if o.summary)
        outcomes_html = html.escape(outcomes) if outcomes else '<span class="muted">None</span>'
        rows.append(
            "<tr>"
            f"<td>{step_num}</td>"
            f'<td><span class="badge">{html.escape(ev.action_type.value)}</span></td>'
            f"<td>{html.escape(ev.summary)}<br/><span class='muted'>{target}</span></td>"
            f"<td>{value}</td>"
            f"<td>{outcomes_html}</td>"
            "</tr>"
        )
    desc_html = f'<p class="desc">{html.escape(description)}</p>' if description else ""
    return (
        f"<h3>{html.escape(heading)}</h3>"
        f"{desc_html}"
        '<table width="100%" cellspacing="0" cellpadding="6">'
        "<thead><tr>"
        '<th width="10%">#</th>'
        '<th width="13%">Action</th>'
        '<th width="32%">Step &amp; Target</th>'
        '<th width="18%">Value</th>'
        '<th width="27%">Observed Outcomes</th>'
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table>"
    )


def render_recording_report_markdown(bundle: ProcessedRecordingBundle) -> str:
    """Render a structured Markdown Bug & Reproduction Report ready for issue trackers."""
    exported_utc = (
        bundle.exported_at.astimezone(UTC)
        if bundle.exported_at.tzinfo is not None
        else bundle.exported_at.replace(tzinfo=UTC)
    )
    diagnostics = _collect_report_diagnostics(bundle)
    events_by_id = {ev.id: ev for ev in bundle.processed_events}
    session_start = bundle.processed_events[0].started_at if bundle.processed_events else None

    lines: list[str] = [
        f"# Bug & Reproduction Report: {bundle.session_name or 'Recorded Session'}",
        "",
        "## Environment",
        f"- **Start URL:** {bundle.start_url or '(none)'}",
        f"- **Viewport:** {bundle.viewport_width}x{bundle.viewport_height}",
        f"- **Recorded Steps:** {len(bundle.processed_events)}",
        f"- **Scenarios:** {len(bundle.scenarios)}",
        f"- **Errors / Diagnostics Captured:** {len(diagnostics)}",
        f"- **Exported:** {exported_utc.strftime('%Y-%m-%d %H:%M:%S UTC')}",
        "",
    ]

    if diagnostics:
        lines.append("## Observed Errors, Tracebacks & Network Diagnostics")
        lines.append("")
        for idx, diag in enumerate(diagnostics, start=1):
            step_note = f" (Step #{diag.step_order_index})" if diag.step_order_index else ""
            lines.append(f"### {idx}. [{diag.category.upper()}]{step_note} {_diag_headline(diag)}")
            if diag.location:
                lines.append(f"- **Location:** `{diag.location}`")
            if diag.url:
                lines.append(f"- **URL:** `{diag.url}`")
            if diag.status is not None:
                lines.append(f"- **HTTP Status:** `{diag.status}`")
            if diag.category == "network_error" and diag.message and diag.message != diag.summary:
                lines.append(f"- **Detail:** {diag.message}")
            if diag.stack.strip():
                lines.extend(["", "```text", diag.stack.strip(), "```"])
            lines.append("")

    lines.append("## Reproduction Steps")
    lines.append("")

    def _append_step_lines(events: list[ProcessedEvent]) -> None:
        for ev in events:
            target = _step_target_display(ev)
            value = _step_value_display(ev)
            rel_ts = _relative_time_label(ev, session_start)
            ts_part = f" `{rel_ts}`" if rel_ts else ""
            val_part = f" | Value: `{value}`" if value != "-" else ""
            lines.append(
                f"{ev.order_index}. **[{ev.action_type.value.upper()}]**{ts_part} {ev.summary} "
                f"(`{target}`){val_part}"
            )
            outcomes = [o.summary for o in ev.outcomes if o.summary]
            if outcomes:
                lines.append(f"   - *Observed:* {'; '.join(outcomes)}")

    if bundle.scenarios:
        assigned_ids: set[str] = set()
        for sc in bundle.scenarios:
            sc_events = [events_by_id[eid] for eid in sc.processed_event_ids if eid in events_by_id]
            assigned_ids.update(ev.id for ev in sc_events)
            lines.append(f"### Scenario {sc.order_index}: {sc.name}")
            if sc.description:
                lines.append(f"_{sc.description}_")
            lines.append("")
            _append_step_lines(sc_events)
            lines.append("")
        unassigned = [ev for ev in bundle.processed_events if ev.id not in assigned_ids]
        if unassigned:
            lines.append("### Unassigned Steps")
            lines.append("")
            _append_step_lines(unassigned)
            lines.append("")
    else:
        _append_step_lines(bundle.processed_events)
        lines.append("")

    return "\n".join(lines)


def export_recording_markdown(bundle: ProcessedRecordingBundle, output_path: Path) -> Path:
    """Write a Markdown Bug & Reproduction Report for `bundle` to `output_path`."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(render_recording_report_markdown(bundle), encoding="utf-8")
    return output_path


def export_recording_pdf(bundle: ProcessedRecordingBundle, output_path: Path) -> Path:
    """Render `bundle` to a styled A4 PDF file using PySide6's `QPrinter`."""
    from PySide6.QtCore import QMarginsF
    from PySide6.QtGui import QPageLayout, QPageSize, QTextDocument
    from PySide6.QtPrintSupport import QPrinter

    if output_path.exists() and output_path.is_dir():
        raise OSError(f"Output path is a directory: {output_path}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        # Verify the target file is writable/not locked before printing.
        with output_path.open("ab"):
            pass
        output_path.unlink()

    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    printer.setOutputFileName(str(output_path))
    printer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
    printer.setPageMargins(
        QMarginsF(14.0, 14.0, 14.0, 14.0),
        QPageLayout.Unit.Millimeter,
    )

    doc = QTextDocument()
    doc.setHtml(render_recording_report_html(bundle))
    doc.print_(printer)

    if not output_path.exists() or output_path.stat().st_size == 0:
        raise OSError(f"Failed to write PDF report to {output_path}")
    return output_path
