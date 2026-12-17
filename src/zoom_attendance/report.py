import csv
import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from .attendance import AttendanceReport
from .attendance_pdf import write_pdf
from .meetings import LOCAL_ZONE, local_timestamp, parse_timestamp


@dataclass(frozen=True)
class ReportPaths:
    csv: Path
    pdf: Path


def spreadsheet_text(value):
    if isinstance(value, str) and (value.lstrip()[:1] in ("=", "+", "-", "@") or value.startswith(("\t", "\r", "\n"))):
        return "'" + value
    return value


def write_csv(report: AttendanceReport, path: Path, *, include_waiting_room: bool = True):
    meeting = report.meeting
    status_counts = Counter(row.raw.get("status") for row in report.rows)
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream, delimiter=";")
        writer.writerow((
            "ID da reunião", "UUID", "Assunto", "Anfitrião", "Início da reunião", "Fim da reunião",
            "Duração da reunião (minutos)", "Participantes segundo o Zoom", "Registros retornados pela API",
            "Registros in_meeting", "Registros em sala de espera", "Nome no Zoom", "E-mail no Zoom",
            "ID de usuário na reunião", "ID permanente do participante", "ID de inscrição",
            "Nome oficial", "Unidade",
            "Entrada", "Saída", "Duração (segundos)", "Situação", "Observação",
            "Código do condomínio", "Condomínio",
        ))
        for row in report.rows:
            if not include_waiting_room and row.raw.get("status") == "in_waiting_room":
                continue
            writer.writerow(map(spreadsheet_text, (
                meeting.meeting_id, meeting.uuid, meeting.topic, meeting.host, local_timestamp(meeting.start_time),
                local_timestamp(report.summary.get("end_time")),
                report.summary.get("duration"), report.summary.get("participants_count"), len(report.rows),
                status_counts["in_meeting"], status_counts["in_waiting_room"],
                row.name, row.raw.get("user_email"), row.raw.get("user_id"),
                row.raw.get("participant_user_id"), row.raw.get("registrant_id"),
                row.owner.official_name if row.owner else "", row.owner.unit if row.owner else "",
                local_timestamp(row.raw.get("join_time")), local_timestamp(row.raw.get("leave_time")),
                row.raw.get("duration"), row.raw.get("status"), row.reason,
                report.company_code, report.company_name,
            )))


def write_zoom_api_csv(report: AttendanceReport, path: Path):
    participants = [row.raw for row in report.rows]
    fieldnames = list(dict.fromkeys(key for participant in participants for key in participant))
    raw_json_field = "_zoom_raw_api_json"
    while raw_json_field in fieldnames:
        raw_json_field = f"_{raw_json_field}"

    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=[*fieldnames, raw_json_field], delimiter=";")
        writer.writeheader()
        for participant in participants:
            row = {}
            for field in fieldnames:
                value = participant.get(field)
                if isinstance(value, (dict, list, bool, int, float)):
                    value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                row[field] = spreadsheet_text(value)
            row[raw_json_field] = json.dumps(participant, ensure_ascii=False, separators=(",", ":"))
            writer.writerow(row)


def write_reports(report: AttendanceReport, output_dir: Path) -> ReportPaths:
    meeting = report.meeting
    key = hashlib.sha256(f"{meeting.account_alias}:{meeting.uuid}".encode()).hexdigest()[:10]
    date = parse_timestamp(meeting.start_time).astimezone(LOCAL_ZONE).strftime("%Y%m%d-%H%M%S")
    output_dir.mkdir(parents=True, exist_ok=True)
    destination = output_dir / f"presenca-{meeting.meeting_id}-{date}-{key}-{uuid4().hex[:8]}"
    with TemporaryDirectory(prefix=".presenca-", dir=output_dir) as staging:
        directory = Path(staging) / "report"
        directory.mkdir()
        write_csv(report, directory / "participantes.csv")
        write_pdf(report, directory / "lista-de-presenca.pdf")
        directory.rename(destination)
    return ReportPaths(destination / "participantes.csv", destination / "lista-de-presenca.pdf")
