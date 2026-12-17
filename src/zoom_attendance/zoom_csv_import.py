import csv
import json
import re
from io import StringIO


MAX_CSV_BYTES = 10 * 1024 * 1024
MAX_CSV_ROWS = 20_000
FORMATTED_NAME = re.compile(
    r"^(.+?)\s*[-–—]\s*(?:(?:apartamento|apto|apt|unidade|unid|ap)\.?\s*)?"
    r"([0-9]{1,10}[a-z]?)\s*(?:\(([^()]+)\))?\s*$", re.IGNORECASE,
)


def parse_zoom_display_name(value):
    match = FORMATTED_NAME.fullmatch(value.strip())
    if not match:
        return value, ""
    return match[1].strip(), match[2]


def parse_zoom_participant_csv(content, meeting):
    source = content.decode("utf-8-sig")
    for delimiter in (";", ","):
        reader = csv.DictReader(StringIO(source, newline=""), delimiter=delimiter, strict=True)
        headers = reader.fieldnames or []
        if {"name", "user_name", "_zoom_raw_api_json", "_zoom_raw_participant_json"}.intersection(headers):
            break
    else:
        raise ValueError("Use um CSV de participantes com a coluna name.")
    if len(headers) != len(set(headers)) or "" in headers:
        raise ValueError("O CSV contém cabeçalhos inválidos ou repetidos.")
    participants = []
    for row in reader:
        if len(participants) >= MAX_CSV_ROWS:
            raise ValueError("O CSV deve conter até 20.000 registros.")
        if None in row or None in row.values():
            raise ValueError(f"Confira as colunas na linha {reader.line_num} do CSV.")
        for field, expected in (("meeting_id", meeting.meeting_id), ("meeting_uuid", meeting.uuid)):
            if any(row.get(key) and row[key].strip() != expected for key in (field, "_" + field)):
                raise ValueError("O CSV pertence a outra reunião.")
        raw_field = next((key for key in ("_zoom_raw_api_json", "_zoom_raw_participant_json") if key in row), None)
        participant = json.loads(row[raw_field]) if raw_field else row
        if not isinstance(participant, dict) or not any(
            isinstance(participant.get(key), str) for key in ("name", "user_name")
        ):
            raise ValueError(f"Confira o participante na linha {reader.line_num} do CSV.")
        if any(participant.get(key) is not None and not isinstance(participant[key], str)
               for key in ("name", "user_name", "join_time", "leave_time", "status")):
            raise ValueError(f"Confira os campos na linha {reader.line_num} do CSV.")
        participants.append(participant)
    if not participants:
        raise ValueError("O CSV não contém registros de participantes.")
    return participants
