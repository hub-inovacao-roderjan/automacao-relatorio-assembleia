import re
from datetime import datetime
from pathlib import Path
from typing import BinaryIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import BaseDocTemplate, Frame, Image, KeepTogether, LongTable, PageTemplate, Paragraph, Spacer, Table, TableStyle

from .attendance import AttendanceReport, presence_entries, session_duration_seconds
from .meetings import LOCAL_ZONE, parse_timestamp
from .owner_catalog import normalize_name

ASSETS = Path(__file__).with_name("assets")
PAGE_SIZE = (596, 842)
LEFT_MARGIN = 43
TABLE_WIDTH = 510
REGULAR = "AttendanceRobotoMono"
BOLD = "AttendanceRobotoMonoBold"


class AttendanceCanvas(Canvas):
    def __init__(self, *args, issued_at, **kwargs):
        super().__init__(*args, **kwargs)
        self.issued_at = issued_at
        self.page_states = []

    def showPage(self):
        # Reserva o rodapé até que o total de páginas seja conhecido.
        self.page_states.append(self.__dict__.copy())
        self._startPage()

    def save(self):
        page_count = len(self.page_states)
        for state in self.page_states:
            self.__dict__.update(state)
            self.setFont(REGULAR, 8)
            self.drawString(LEFT_MARGIN, 9, f"Emitido em {self.issued_at:%d/%m/%Y %H:%M}")
            self.drawRightString(LEFT_MARGIN + TABLE_WIDTH, 9, f"{self.getPageNumber()} de {page_count}")
            super().showPage()
        super().save()


def paragraph(value: str, *, bold=False, size=9, alignment=0):
    clean_text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", value)
    style = ParagraphStyle(
        "attendance", fontName=BOLD if bold else REGULAR,
        fontSize=size * (5 / 6), leading=size + 1.5, alignment=alignment,
    )
    return Paragraph(escape(clean_text), style)


def build_header(report: AttendanceReport, meeting_header=None):
    company_name = report.company_name or "Não informado"
    company_block = [paragraph(company_name, bold=True, size=10.8, alignment=TA_RIGHT)]
    company_block.extend(paragraph(detail, alignment=TA_RIGHT) for detail in report.company_details)
    if meeting_header is not None:
        start = session_timestamp(read_session_timestamp(meeting_header["start_time"]))
        end = session_timestamp(read_session_timestamp(meeting_header["end_time"]))
        duration = session_duration(meeting_header["duration_seconds"])
        meeting_lines = [
            meeting_header["host_email"],
            f"ID da reunião: {meeting_header['meeting_id']}",
            f"Início: {start or 'Não informado'} · Fim: {end or 'Não informado'}",
            f"Duração da reunião: {duration or 'Não informada'}",
        ]
        company_block.append(Spacer(1, 4))
        company_block.extend(paragraph(line, alignment=TA_RIGHT) for line in meeting_lines if line)
    logo = Image(str(ASSETS / "roderjan-condominios.png"), width=97, height=97 * 299 / 800)
    branding = Table([[logo, company_block]], colWidths=[110, TABLE_WIDTH - 110], minRowHeights=[44])
    branding.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (0, 0), 3),
        ("RIGHTPADDING", (-1, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LINEBELOW", (0, 0), (-1, -1), 0.5, colors.black),
    ]))
    identification = Table([
        [paragraph(f"Condomínio: {company_name}", size=9.6, alignment=TA_CENTER)],
        [paragraph(f"Assunto: {report.meeting.topic}", size=9.6, alignment=TA_CENTER)],
    ], colWidths=[TABLE_WIDTH])
    identification.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.5, colors.black),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, 0), 8),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 1),
        ("TOPPADDING", (0, 1), (-1, 1), 3),
        ("BOTTOMPADDING", (0, 1), (-1, 1), 8),
    ]))
    return [
        branding,
        Spacer(1, 6),
        paragraph("LISTA DE PRESENÇA", bold=True, size=15.6, alignment=TA_CENTER),
        Spacer(1, 7),
        identification,
        Spacer(1, 5),
    ]


def unit_sort_key(entry: tuple[str, str]) -> tuple[int, str | int]:
    unit = entry[1].strip()
    if not unit:
        return 2, ""
    if re.fullmatch(r"[0-9]+", unit):
        return 1, int(unit)
    return 0, normalize_name(unit)


def build_presence_table(entries: list[tuple[str, str]]):
    rows = [[
        paragraph("CONDÔMINO", bold=True),
        paragraph("UNIDADE", bold=True, alignment=TA_CENTER),
        paragraph("ASSINATURA", bold=True),
    ]]
    rows.extend(
        [paragraph(name), paragraph(unit, alignment=TA_CENTER), ""]
        for name, unit in sorted(entries, key=unit_sort_key)
    )
    rows.append([paragraph(f"{len(entries)} registro(s) encontrado(s)", size=8), "", ""])
    table = LongTable(
        rows, colWidths=[169, 116, 225], repeatRows=1, hAlign="LEFT",
        minRowHeights=[16] + [24] * len(entries) + [12],
    )
    table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (1, 0), (1, -2), 8),
        ("RIGHTPADDING", (1, 0), (1, -2), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#d7d7d7")),
        ("LINEABOVE", (0, 0), (-1, 0), 0.5, colors.black),
        ("LINEBELOW", (0, 0), (-1, -2), 0.5, colors.black),
        ("SPAN", (0, -1), (-1, -1)),
        ("LEFTPADDING", (0, -1), (-1, -1), 0),
        ("NOSPLIT", (0, -2), (-1, -1)),
    ]))
    return table


def session_duration(value):
    if type(value) is not int or value < 0:
        return ""
    hours, remainder = divmod(value, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}"


def read_session_timestamp(value):
    try:
        return parse_timestamp(value).astimezone(LOCAL_ZONE)
    except (TypeError, ValueError, OverflowError):
        return None


def session_timestamp(value):
    return value.strftime("%d/%m/%Y %H:%M:%S") if value is not None else ""


def participant_time_span(sessions):
    starts = (read_session_timestamp(session.get("join_time")) for session in sessions)
    ends = (read_session_timestamp(session.get("leave_time")) for session in sessions)
    first_entry = min((start for start in starts if start is not None), default=None)
    last_exit = max((end for end in ends if end is not None), default=None)
    if first_entry is not None and last_exit is not None and last_exit >= first_entry:
        duration = int((last_exit - first_entry).total_seconds())
    else:
        duration = session_duration_seconds(sessions[0]) if len(sessions) == 1 else None
    return first_entry, last_exit, duration


def build_session_table(groups):
    rows = [[paragraph(label, bold=True) for label in ("PARTICIPANTE", "UNIDADE", "ENTRADA", "SAÍDA", "DURAÇÃO")]]
    groups = sorted(groups, key=unit_sort_key)
    style = [
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#d7d7d7")),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]
    for name, unit, sessions in groups:
        first_entry, last_exit, duration = participant_time_span(sessions)
        rows.append([
            paragraph(name, bold=True), paragraph(unit, bold=True),
            paragraph(session_timestamp(first_entry)), paragraph(session_timestamp(last_exit)),
            paragraph(session_duration(duration)),
        ])
    style.append(("LINEABOVE", (0, 1), (-1, -1), 0.4, colors.black))
    table = LongTable(rows, colWidths=[166, 58, 111, 111, 64], repeatRows=1)
    table.setStyle(TableStyle(style))
    return table


def build_signatures(signatures):
    width = TABLE_WIDTH / len(signatures)
    cells = [[paragraph("_" * 23, alignment=TA_CENTER)]
             + ([paragraph(signature["name"], alignment=TA_CENTER)] if signature["name"] else [])
             + [paragraph(signature["role"], bold=True, alignment=TA_CENTER)] for signature in signatures]
    return KeepTogether([Spacer(1, 18), Table([cells], colWidths=[width] * len(cells))])


def write_pdf(
    report: AttendanceReport,
    path: Path | BinaryIO,
    *,
    reviewed_entries: list[tuple[str, str]] | None = None,
    reviewed_sessions: list | None = None,
    signatures: list | None = None,
    meeting_header: dict | None = None,
):
    for font_name, filename in ((REGULAR, "RobotoMono-Regular.ttf"), (BOLD, "RobotoMono-Bold.ttf")):
        if font_name not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(font_name, str(ASSETS / filename)))

    target = str(path) if isinstance(path, Path) else path
    entries = presence_entries(report) if reviewed_entries is None else reviewed_entries
    document = BaseDocTemplate(target, pagesize=PAGE_SIZE, title="Lista de presença")
    frame = Frame(LEFT_MARGIN, 24, TABLE_WIDTH, PAGE_SIZE[1] - 24 - 10,
                  leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
    document.addPageTemplates(PageTemplate(id="attendance", frames=[frame]))
    table = build_presence_table(entries) if reviewed_sessions is None else build_session_table(reviewed_sessions)
    blocks = [*build_header(report, meeting_header), table]
    if signatures:
        blocks.append(build_signatures(signatures))
    document.build(
        blocks,
        canvasmaker=lambda *args, **kwargs: AttendanceCanvas(
            *args, issued_at=datetime.now(LOCAL_ZONE), **kwargs,
        ),
    )
