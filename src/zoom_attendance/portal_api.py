import hmac
import logging
import re
from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from csv import Error as CsvError
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from functools import cache
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic, time
from traceback import extract_tb
from uuid import uuid4
from urllib.parse import quote, unquote

import requests
from dotenv import dotenv_values
from flask import Flask, g, jsonify, redirect, render_template, request, send_file, session, url_for
from werkzeug.exceptions import HTTPException

from .almah_catalog import AlmahCatalogRepository, AlmahCompany
from .almah_import import DATABASE_PATH
from .attendance import build_attendance, review_entries, review_groups, session_interval
from .attendance_pdf import write_pdf
from .auth import TokenProvider, ZoomError
from .company_resolver import Company, company_key, name_in_topic, resolve_company
from .config import load_company_aliases, load_company_config, load_settings
from .firebird_catalog import CatalogUnavailable, FirebirdCatalogRepository
from .meeting_index import IndexChanged, MeetingIndex
from .meetings import LOCAL_ZONE, fetch_attendance, list_meetings, parse_timestamp
from .owner_catalog import OwnerCatalog, load_owner_catalog, normalize_name
from .report import write_zoom_api_csv
from .report_snapshot import capture, restore
from .zoom_client import ZoomClient, ZoomRateLimitError
from .zoom_csv_import import MAX_CSV_BYTES, parse_zoom_participant_csv

logger = logging.getLogger(__name__)
REFRESH_INTERVAL = 300
REPORT_TTL = 1800
MAX_JOBS = 32
DEFAULT_SIGNATURES = [{"role": role, "name": ""} for role in ("Presidente", "Secretário", "Síndico")]


class InvalidInput(ValueError):
    pass


def parse_list_query(query):
    filters = {key: query.get(key, "").strip() for key in ("topic", "meeting_id", "company_code", "start", "end", "email", "company_name", "registration", "company_status")}
    registration = filters["registration"]
    if registration:
        digits = re.sub(r"[. /-]", "", registration)
        if not re.fullmatch(r"[0-9]{14}", digits):
            raise InvalidInput("Informe o CNPJ com 14 dígitos.")
        filters["registration"] = digits
    if len(filters["company_name"]) > 150 or filters["company_status"] not in ("", "automatic", "manual", "original", "unmatched"):
        raise InvalidInput("Confira os filtros do condomínio.")
    email = filters["email"]
    if len(email) > 254 or (email and not re.fullmatch(r"[^\s@]+@[^\s@]+", email)):
        raise InvalidInput("Confira o e-mail informado.")
    try:
        page = int(query.get("page", 1))
        size = int(query.get("page_size", 20))
        order = query.get("order", "desc")
        if page < 1 or size not in (10, 20, 50, 100) or order not in ("asc", "desc"):
            raise ValueError
    except ValueError:
        raise InvalidInput("Confira os parâmetros de paginação.") from None
    if len(filters["topic"]) > 200 or any(
        filters[key] and not re.fullmatch(pattern, filters[key])
        for key, pattern in (("meeting_id", r"[0-9]{1,20}"), ("company_code", r"[0-9]{1,3}"))
    ):
        raise InvalidInput("Confira o nome, o ID e o código informados.")
    try:
        for key in ("start", "end"):
            if filters[key] and date.fromisoformat(filters[key]).isoformat() != filters[key]:
                raise ValueError
    except ValueError:
        raise InvalidInput("Confira as datas informadas.") from None
    if filters["start"] and filters["end"] and filters["start"] > filters["end"]:
        raise InvalidInput("A data inicial deve ser anterior ou igual à final.")
    return filters, page, size, order == "asc"


def parse_review(entries):
    if not isinstance(entries, list) or not entries:
        raise InvalidInput("A lista revisada está incompleta.")
    reviewed = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise InvalidInput("Participante inválido.")
        name, unit = entry.get("name"), entry.get("unit")
        if not isinstance(name, str) or not isinstance(unit, str):
            raise InvalidInput("Confira o nome e a unidade dos participantes.")
        name, unit = " ".join(name.split()), " ".join(unit.split())
        if not name or len(name) > 150 or len(unit) > 24:
            raise InvalidInput("Preencha os nomes e confira o tamanho dos campos.")
        reviewed.append((name, unit))
    return reviewed


@contextmanager
def zoom_clients(settings):
    with requests.Session() as session:
        providers = {}
        clients = {}
        for target in settings.targets:
            if target.credentials not in providers:
                providers[target.credentials] = TokenProvider(session, target.credentials)
            clients[target.alias] = ZoomClient(session, providers[target.credentials], target)
        yield clients


def index_scope(settings, aliases, days):
    targets = [(t.alias, t.credentials.account_id, t.target_account_id, t.hosts, sorted(t.host_ids.items()))
               for t in settings.targets]
    return sha256(repr((targets, "zoom-local-catalog", sorted(aliases.items()), days)).encode()).hexdigest()


def history_start(today, days):
    # O Zoom rejeita a meia-noite do dia exato que completa seis meses.
    year, month = divmod(today.year * 12 + today.month - 7, 12)
    month += 1
    zoom_start = date(year, month, min(today.day, monthrange(year, month)[1]))
    return max(zoom_start + timedelta(days=1), today - timedelta(days=days - 1))


def sync_history(index, scope, settings, aliases, today, days, local_headers, load_companies):
    companies = load_companies(settings.owners_dsn)

    @cache
    def resolve_code(topic):
        if companies is None:
            return company_hint(topic, aliases)[0] or None
        company = match_systemar_company(topic, companies, aliases)
        return company.code if company else None

    if companies is not None:
        index.refresh_company_codes(scope, resolve_code)
        index.update_companies(scope, companies)
    if not settings.owners_dsn:
        index.update_companies(scope, [Company(code, header["name"]) for code, header in local_headers.items()])
    earliest = history_start(today, days)
    end = today
    coverage = index.coverage(scope)
    with zoom_clients(settings) as clients:
        while end >= earliest:
            start = date.fromordinal(end.toordinal() - end.toordinal() % 28)
            covered = coverage.get(start.isoformat(), "")
            fresh_window = end >= today - timedelta(days=2)
            if fresh_window or covered < end.isoformat():
                query_start = max(start, earliest)
                if covered:
                    gap_start = date.fromisoformat(covered) - timedelta(days=2)
                    query_start = max(query_start, min(gap_start, today - timedelta(days=2)))
                indexed = [(meeting, resolve_code(meeting.topic)) for meeting in list_meetings(clients, query_start, end)]
                index.save(scope, end, indexed, start=start, update_company=companies is not None or not settings.owners_dsn)
            end = start - timedelta(days=1)
    index.prune(scope, earliest)



def company_hint(topic, aliases):
    topic_key = company_key(topic)
    matches = [(name, code) for name, code in aliases.items() if name_in_topic(company_key(name), topic_key)]
    marked_codes = explicit_company_codes(topic)
    if marked_codes:
        known_codes = set(aliases.values())
        if len(marked_codes) != 1 or not marked_codes <= known_codes:
            return "", ""
        code = next(iter(marked_codes))
        if any(matched_code != code for _, matched_code in matches):
            return "", ""
        names = [name for name, alias_code in aliases.items() if alias_code == code]
        return code, max(names, key=len)
    if matches and len({code for _, code in matches}) == 1:
        name, code = max(matches, key=lambda pair: len(company_key(pair[0])))
        return code, name
    if matches:
        return "", ""
    match = re.search(r"\b(?:condomínio|condominio|residencial|edifício|edificio)\s+[^|;–—]+", topic, re.IGNORECASE)
    return "", match.group().strip()[:150] if match else ""


def explicit_company_codes(topic):
    return set(re.findall(
        r"\bc[oó]d(?:igo)?\.?\s+(?:do\s+)?condom[ií]nio\s*[:#=-]\s*([0-9]+)(?!\w)",
        topic, re.IGNORECASE,
    ))


def match_systemar_company(topic, companies, aliases):
    codes = explicit_company_codes(topic)
    if len(codes) > 1:
        return None
    code = next(iter(codes), None)
    if code and any(alias_code != code for name, alias_code in aliases.items()
                    if name_in_topic(company_key(name), company_key(topic))):
        return None
    try:
        return resolve_company(topic, companies, aliases, code=code)
    except ValueError:
        return None


def report_header_key(settings, meeting, company_code):
    target = next(target for target in settings.targets if target.alias == meeting.account_alias)
    identity = (target.credentials.account_id, target.target_account_id,
                ("company", company_code) if company_code else ("series", meeting.meeting_id, company_key(meeting.topic)))
    return sha256(repr(identity).encode()).hexdigest()


def parse_cep(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{5}-?[0-9]{3}", value.strip()):
        raise InvalidInput("Informe um CEP com oito dígitos.")
    return value.strip().replace("-", "")


def load_address_catalog(root):
    records = load_company_config(root).get("condominiums", {})
    if not isinstance(records, dict):
        raise InvalidInput("Confira o cadastro local de condomínios.")
    catalog = {}
    for code, record in records.items():
        if not re.fullmatch(r"[0-9]{1,3}", code) or not isinstance(record, dict):
            raise InvalidInput("Confira o código do condomínio no cadastro local.")
        header = parse_header(record)
        if not header["name"]:
            raise InvalidInput("Informe o nome do condomínio no cadastro local.")
        catalog[code] = header
    return catalog


def parse_header(payload):
    if not isinstance(payload, dict):
        raise InvalidInput("Confira os dados do condomínio.")
    header = {}
    for key, limit in (("name", 150), ("address", 250), ("cep", 9)):
        value = payload.get(key, "")
        if not isinstance(value, str) or len(value) > limit:
            raise InvalidInput("Confira os dados do condomínio.")
        header[key] = " ".join(value.split())
    if header["cep"]:
        cep = parse_cep(header["cep"])
        header["cep"] = f"{cep[:5]}-{cep[5:]}"
    return header


def default_meeting_header(report):
    start = parse_timestamp(report.meeting.start_time)
    try:
        end = parse_timestamp(report.summary.get("end_time"), default_timezone=timezone.utc)
    except (TypeError, ValueError):
        end = None
    minutes = report.summary.get("duration")
    if end is None and type(minutes) is int and minutes > 0:
        try:
            end = start + timedelta(minutes=minutes)
        except OverflowError:
            pass
    valid_end = end is not None and end > start
    return {
        "meeting_id": report.meeting.meeting_id, "host_email": report.meeting.host,
        "start_time": start.astimezone(LOCAL_ZONE).isoformat(timespec="seconds"),
        "end_time": end.astimezone(LOCAL_ZONE).isoformat(timespec="seconds") if valid_end else "",
        "duration_seconds": int((end - start).total_seconds()) if valid_end else None,
    }


def parse_meeting_header(payload: object) -> dict[str, str | int]:
    if not isinstance(payload, dict):
        raise InvalidInput("Confira os dados da reunião.")
    meeting_id, email, start_value, end_value = (
        payload.get(key) for key in ("meeting_id", "host_email", "start_time", "end_time")
    )
    if not isinstance(meeting_id, str) or not re.fullmatch(r"[0-9]{1,20}", meeting_id):
        raise InvalidInput("Informe um ID de reunião válido.")
    if not isinstance(email, str) or len(email) > 254 or not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+", email):
        raise InvalidInput("Informe um e-mail válido para o anfitrião.")
    try:
        start, end = (parse_timestamp(value).astimezone(timezone.utc) for value in (start_value, end_value))
        if end <= start:
            raise ValueError
        return {"meeting_id": meeting_id, "host_email": email,
                "start_time": start.astimezone(LOCAL_ZONE).isoformat(timespec="seconds"),
                "end_time": end.astimezone(LOCAL_ZONE).isoformat(timespec="seconds"),
                "duration_seconds": int((end - start).total_seconds())}
    except (TypeError, ValueError, OverflowError):
        raise InvalidInput("Informe o início e um fim posterior ao início da reunião.") from None


def load_company_owners(settings, meeting, company):
    meeting_date = parse_timestamp(meeting.start_time).astimezone(LOCAL_ZONE).date()
    try:
        return FirebirdCatalogRepository(settings.owners_dsn).load_owners(company.code, meeting_date), ""
    except ValueError:
        logger.warning("Cadastro de unidades do Systemar indisponível para o relatório.")
        return OwnerCatalog((), allow_unverified_labels=True), "owners_unavailable"


def company_header(company):
    return {"name": company.name, "address": company.address, "cep": company.cep}


def prepare_report(settings, meeting, aliases, load_companies):
    company = None
    catalog = None
    catalog_status = ""
    if settings.owners_dsn:
        companies = load_companies(settings.owners_dsn)
        if companies is None:
            catalog_status = "unavailable"
        else:
            company = match_systemar_company(meeting.topic, companies, aliases)
            if company is None:
                catalog_status = "unmatched"
            else:
                catalog, catalog_status = load_company_owners(settings, meeting, company)

    if catalog is None:
        catalog = (load_owner_catalog(settings.catalog_path) if not settings.owners_dsn and settings.catalog_path.is_file()
                   else OwnerCatalog((), allow_unverified_labels=True))
    with zoom_clients(settings) as clients:
        summary, participants = fetch_attendance(clients[meeting.account_alias], meeting)
    report = build_attendance(meeting, participants, catalog, summary)
    if company:
        report.company_code, report.company_name = company.code, company.name
    else:
        report.company_code, report.company_name = company_hint(meeting.topic, aliases)
        if catalog_status == "unmatched":
            report.company_code = ""
    return report_result(report, company, catalog_status, catalog)


def apply_company_selection(settings, source, company, almah):
    if isinstance(company, AlmahCompany):
        catalog, status = almah.load_owners(int(company.catalog_id)), ""
    elif company:
        catalog, status = load_company_owners(settings, source.meeting, company)
    else:
        catalog, status = OwnerCatalog((), allow_unverified_labels=True), ""
    report = build_attendance(source.meeting, [row.raw for row in source.rows], catalog, source.summary,
                              source=source.source)
    if company:
        report.company_code, report.company_name = company.code, company.name
    return report_result(report, company, status, catalog)


def report_result(report, company, catalog_status, catalog):
    return report, review_entries(report, catalog), company, catalog_status, catalog


def detailed_csv(report):
    with TemporaryDirectory(prefix="assembly-report-") as directory:
        csv_path = Path(directory) / "participantes.csv"
        write_zoom_api_csv(report, csv_path)
        return csv_path.read_bytes()


def parse_signatures(values):
    if not isinstance(values, list) or len(values) > 3:
        raise InvalidInput("Informe até três assinaturas.")
    signatures = []
    for value in values:
        if not isinstance(value, dict) or any(
            not isinstance(value.get(key), str) or len(value[key]) > 100 for key in ("role", "name")
        ) or not value["role"].strip():
            raise InvalidInput("Confira o cargo e o nome das assinaturas.")
        signatures.append({key: value[key].strip() for key in ("role", "name")})
    return signatures


def parse_manual_session(value):
    message = "Informe entrada e saída válidas para a sessão manual."
    if (not isinstance(value, dict) or not {"join_time", "leave_time"} <= value.keys()
            or value.keys() - {"join_time", "leave_time", "name"}):
        raise InvalidInput(message)
    name = value.get("name", "")
    if not isinstance(name, str) or len(name) > 150:
        raise InvalidInput("Informe até 150 caracteres no nome da sessão.")
    try:
        start, end = (parse_timestamp(value[field]) for field in ("join_time", "leave_time"))
        duration = int((end - start).total_seconds())
        if duration < 1:
            raise ValueError
        return {"join_time": start.isoformat(), "leave_time": end.isoformat(),
                "duration": duration, "status": "manual", "name": " ".join(name.split())}
    except (ValueError, TypeError, OverflowError):
        raise InvalidInput(message) from None


def session_start_order(row):
    try:
        return parse_timestamp(row.get("join_time")).timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        return float("inf")


def parse_sessions(report, entries):
    reviewed = parse_review(entries)
    groups = review_groups(report)
    eligible = {session["id"] for group in groups for session in group["sessions"]}
    group_ids = {group["id"] for group in groups}
    used_groups = set()
    used = set()
    sessions = []
    for entry, (name, unit) in zip(entries, reviewed):
        ids = entry.get("session_ids")
        if not isinstance(ids, list) or any(type(identifier) is not int or identifier not in eligible or identifier in used
                                            for identifier in ids) or len(set(ids)) != len(ids):
            raise InvalidInput("Confira as sessões selecionadas.")
        used.update(ids)
        rows = [report.rows[identifier].raw for identifier in ids]
        manual = entry.get("manual_sessions", [])
        if not isinstance(manual, list) or len(manual) > 100:
            raise InvalidInput("Informe até 100 sessões manuais por participante.")
        if manual:
            group_id = entry.get("group_id")
            is_manual = entry.get("manual") is True
            is_reorganized = entry.get("reorganized") is True
            if (type(group_id) is not int or group_id in used_groups
                    or (is_reorganized and group_id >= 0)
                    or (not is_reorganized and is_manual and (group_id >= 0 or ids))
                    or (not is_reorganized and not is_manual and group_id not in group_ids)):
                raise InvalidInput("Confira o participante da sessão manual.")
            used_groups.add(group_id)
            intervals = {session_interval(row) for row in rows}
            for value in manual:
                row = parse_manual_session(value)
                interval = session_interval(row)
                if interval in intervals:
                    raise InvalidInput("Esta sessão já está incluída para o participante.")
                intervals.add(interval)
                rows.append(row)
        rows.sort(key=session_start_order)
        sessions.append((name, unit, rows))
    return sessions


def create_app(root: Path, internal_token: str, *, standalone: bool = False) -> Flask:
    if not internal_token:
        raise InvalidInput("Configure o token interno do PortalHub.")
    app = Flask(__name__, static_url_path="/ui/assets")
    if standalone:
        app.config.update(
            SECRET_KEY=internal_token,
            SESSION_COOKIE_NAME="assembly_local_session",
            SESSION_COOKIE_SAMESITE="Strict",
            TRUSTED_HOSTS=["127.0.0.1"],
        )
    app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
    token_bytes = internal_token.encode()
    index = MeetingIndex(root / "data/local/assembly-meetings.sqlite3")
    almah = AlmahCatalogRepository(root / DATABASE_PATH)
    history_worker = ThreadPoolExecutor(max_workers=1)
    report_workers = ThreadPoolExecutor(max_workers=2)
    lock = Lock()
    history_sync = None
    jobs = {}

    catalog_lock = Lock()
    catalog_cache = {}

    def load_companies(dsn):
        if not dsn:
            return None
        with catalog_lock:
            cached_dsn = catalog_cache.get("dsn")
            if dsn == cached_dsn and monotonic() < catalog_cache["expires"]:
                return catalog_cache["companies"]
            try:
                companies = FirebirdCatalogRepository(dsn).list_condominiums()
            except CatalogUnavailable:
                logger.warning("Cadastro de condomínios do Systemar indisponível.")
                companies = None
            catalog_cache.update(dsn=dsn, companies=companies, expires=monotonic() + (
                REFRESH_INTERVAL if companies is not None else 30
            ))
            return companies

    @app.errorhandler(CatalogUnavailable)
    def catalog_unavailable(error):
        return jsonify(message=str(error)), 503

    def is_portal_request():
        supplied = request.headers.get("X-Assembly-Internal-Token", "").encode()
        return hmac.compare_digest(supplied, token_bytes)

    @app.before_request
    def require_portal():
        if request.endpoint == "health":
            return None
        if standalone and request.host.split(":")[0] != "127.0.0.1":
            return jsonify(message="Use o endereço local da aplicação."), 403
        if standalone and request.endpoint == "local_session":
            return None
        if is_portal_request():
            return None
        if standalone and session.get("local_access"):
            if request.method != "POST" or request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return None
        return jsonify(message="Acesso restrito ao Portal Hub ou a uma sessão local."), 403

    @app.after_request
    def prevent_caching(response):
        response.headers["Cache-Control"] = "no-store"
        if is_portal_request():
            for key, value in getattr(g, "assembly_audit", {}).items():
                response.headers["X-Assembly-" + key] = quote(value, safe="")
        return response

    @app.errorhandler(HTTPException)
    def http_error(error):
        return jsonify(message="Requisição inválida ou indisponível."), error.code

    @app.errorhandler(Exception)
    def operation_error(error):
        if isinstance(error, InvalidInput):
            return jsonify(message=str(error)), 400
        if isinstance(error, IndexChanged):
            return jsonify(message="A lista foi atualizada. Voltamos à primeira página."), 409
        if isinstance(error, ZoomRateLimitError):
            return jsonify(message="O limite de consultas ao Zoom foi atingido. Tente novamente em instantes."), 429
        if isinstance(error, ZoomError):
            logger.warning("Consulta ao Zoom falhou na operação %s: %s", request.endpoint, error)
            return jsonify(message="Não foi possível consultar o Zoom. Tente novamente."), 502
        frames = " > ".join(f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
                            for frame in extract_tb(error.__traceback__)[-5:])
        logger.error("Falha em %s (%s): %s", request.endpoint, type(error).__name__, frames)
        return jsonify(message="Não foi possível processar a solicitação de assembleias."), 500

    def configuration():
        values = dotenv_values(root / ".env", interpolate=False)
        if values.get("ASSEMBLY_REPORTS_ENABLED") != "true":
            return None
        settings = load_settings(root, environment={})
        aliases = load_company_aliases(root)
        catalog = load_address_catalog(root)
        for code, header in catalog.items():
            if header["name"] in aliases and aliases[header["name"]] != code:
                raise InvalidInput("O nome do condomínio aponta para códigos diferentes.")
            aliases[header["name"]] = code
        days = int(values.get("ASSEMBLY_REPORTS_HISTORY_DAYS") or 365)
        if not 1 <= days <= 365:
            raise ValueError
        return settings, aliases, days, index_scope(settings, aliases, days), catalog

    @app.before_request
    def require_configuration():
        if request.endpoint in (None, "health", "ui", "static", "local_session"):
            return None
        try:
            g.assembly_config = configuration()
        except (OSError, ValueError):
            logger.warning("Configuração de assembleias inválida.")
            return jsonify(message="O serviço de assembleias precisa ser configurado."), 503
        if not g.assembly_config:
            return jsonify(message="A consulta ao Zoom está desabilitada no app de Assembleias."), 503
        return None

    @app.get("/ui/")
    def ui():
        api_base = "../api" if standalone and session.get("local_access") else ".."
        return render_template("assembly_reports.html", api_base=api_base)

    if standalone:
        @app.get("/local-session")
        def local_session():
            supplied_token = request.args.get("token", "")
            if not hmac.compare_digest(supplied_token.encode(), token_bytes):
                return jsonify(message="Abra a URL exibida no terminal para iniciar a sessão."), 403
            session.clear()
            session["local_access"] = True
            response = redirect(url_for("ui"))
            response.headers["Referrer-Policy"] = "no-referrer"
            return response

    @app.get("/health")
    def health():
        return jsonify(service="assembly_reports_backend")

    def snapshot_retention():
        value = dotenv_values(root / ".env", interpolate=False).get("ASSEMBLY_REPORTS_SNAPSHOT_DAYS")
        if value is None:
            return 180
        if not re.fullmatch(r"[0-9]{1,4}", value) or not 1 <= int(value) <= 3650:
            raise InvalidInput("Confira o prazo de retenção dos relatórios.")
        return int(value)

    def load_occurrence(key, settings, meeting, aliases, refresh):
        state = index.report_state(key)
        if state.get("snapshot") and not refresh:
            return report_result(*restore(meeting, state["snapshot"]))
        report, entries, company, status, catalog = prepare_report(settings, meeting, aliases, load_companies)
        if state.get("company_status") == "manual":
            company = find_company_for(settings, state["company_source"], state["company_id"])
            if not company:
                raise InvalidInput("O condomínio selecionado não está mais disponível.")
            report, entries, company, status, catalog = apply_company_selection(settings, report, company, almah)
        elif state.get("company_status") == "original":
            report, entries, company, status, catalog = apply_company_selection(settings, report, None, almah)
            report.company_name = meeting.topic
        if status in ("unavailable", "owners_unavailable") and state.get("snapshot"):
            raise CatalogUnavailable("O cadastro está indisponível. Os dados anteriores foram mantidos.")
        index.store_snapshot(key, capture(report, company, status, catalog))
        if refresh:
            with lock:
                for identifier, (old_key, old_future, _) in list(jobs.items()):
                    if old_key[:3] == key and old_future.done():
                        del jobs[identifier]
        return report, entries, company, status, catalog

    @app.get("/api/meetings")
    def meetings():
        nonlocal history_sync
        index.expire_snapshots(time() - snapshot_retention() * 86400)

        filters, page, size, ascending = parse_list_query(request.args)
        settings, aliases, days, scope, local_headers = g.assembly_config
        today = datetime.now(LOCAL_ZONE).date()
        now = monotonic()
        with lock:
            if not history_sync or (history_sync[2].done() and (
                history_sync[0] != scope or now - history_sync[1] >= REFRESH_INTERVAL
            )):
                history_sync = (scope, now, history_worker.submit(sync_history, index, scope, settings, aliases, today, days, local_headers, load_companies))
            active_scope, _, future = history_sync
        if active_scope != scope or not future.done():
            coverage = index.coverage(scope)
            if active_scope != scope or not history_is_covered(coverage, today, days):
                latest_window = date.fromordinal(today.toordinal() - today.toordinal() % 28)
                recent_end = coverage.get(latest_window.isoformat(), "")
                if page == 1 and not ascending and not any(filters.values()) and recent_end == today.isoformat():
                    result = index.page(scope, filters, page, size)
                    return jsonify(state="loading", meetings=result["meetings"]), 202
                return jsonify(state="loading"), 202
        elif future.exception() is not None and not index.coverage(scope):
            raise future.exception()
        return jsonify(index.page(scope, filters, page, size, request.args.get("revision"), ascending=ascending))

    def find_job(job_id):
        with lock:
            job = jobs.get(job_id)
            if job and job[0][0] == g.assembly_config[3] and (
                not job[1].done() or monotonic() < job[2]
            ):
                return job[1]
        return None

    @app.post("/api/preview")
    def preview():
        payload = request.get_json()
        if not isinstance(payload, dict):
            raise InvalidInput("Selecione uma ocorrência válida.")
        alias, uuid = (payload.get(key) for key in ("account_alias", "uuid"))
        settings, aliases, _, scope, _ = g.assembly_config
        if (not isinstance(alias, str) or not any(target.alias == alias for target in settings.targets)
            or not isinstance(uuid, str) or not 0 < len(uuid) <= 256):
            raise InvalidInput("Selecione uma ocorrência válida.")
        meeting = index.get(scope, alias, uuid)
        if not meeting:
            return jsonify(message="Ocorrência não encontrada. Atualize a listagem."), 404
        key = (scope, alias, uuid)
        index.expire_snapshots(time() - snapshot_retention() * 86400)
        refresh = payload.get("refresh") is True
        return enqueue_report((*key, "refresh" if refresh else "read"), load_occurrence,
                              key, settings, meeting, aliases, refresh, replace_completed=refresh)

    def enqueue_report(key, operation, *args, replace_completed=False):
        with lock:
            now = monotonic()
            for job_id, (pending_key, future, expires) in list(jobs.items()):
                if future.done() and (now >= expires or (pending_key == key and (replace_completed or future.exception() is not None))):
                    del jobs[job_id]
                elif pending_key == key:
                    return jsonify(job_id=job_id), 202
            if any(pending_key[:3] == key[:3] and not future.done() for pending_key, future, _ in jobs.values()):
                return jsonify(message="Aguarde a atualização em andamento para esta reunião."), 409
            if len(jobs) >= MAX_JOBS:
                return jsonify(message="Há muitas extrações em andamento. Tente novamente em instantes."), 503
            job_id = str(uuid4())
            future = report_workers.submit(operation, *args)
            jobs[job_id] = (key, future, now + REPORT_TTL)
        return jsonify(job_id=job_id), 202

    def find_company_for(settings, source, identifier):
        if source == "almah":
            if not isinstance(identifier, str) or not re.fullmatch(r"[0-9]{1,19}", identifier) or int(identifier) >= 2**60:
                raise InvalidInput("Informe um identificador válido do cadastro Almah.")
            return almah.get_condominium(int(identifier))
        if source != "systemar" or not isinstance(identifier, str) or not re.fullmatch(r"[0-9]{1,3}", identifier):
            raise InvalidInput("Informe um cadastro e código de condomínio válidos.")
        companies = load_companies(settings.owners_dsn)
        if companies is None:
            raise CatalogUnavailable("O cadastro do Systemar está indisponível.")
        return next((company for company in companies if company.code == identifier), None)

    def find_company(source, identifier):
        return find_company_for(g.assembly_config[0], source, identifier)

    def company_reference(company):
        if isinstance(company, AlmahCompany):
            return {"source": "almah", "id": company.catalog_id}
        return {"source": "systemar", "id": company.code}

    @app.get("/api/condominiums")
    def condominium_suggestions():
        code = request.args.get("code")
        identifier = request.args.get("id", code)
        source = request.args.get("source", "systemar")
        if identifier is not None or "source" in request.args:
            company = find_company(source, identifier)
            if company is None:
                return jsonify(message="O condomínio não foi encontrado no cadastro."), 404
            return jsonify(company_header(company))

        query = request.args.get("q", "").strip()
        if len(query) > 150:
            raise InvalidInput("Informe até 150 caracteres na busca.")
        if len(normalize_name(query)) < 2:
            return jsonify(companies=[])
        normalized = company_key(query)
        name_query = re.sub(r"^(?:(?:cond|condominio|edif|edificio|residencial) )+", "", normalized)
        digits = re.sub(r"[. /-]", "", query)
        registration_query = digits if re.fullmatch(r"[0-9]{14}", digits) else ""
        systemar = load_companies(g.assembly_config[0].owners_dsn)
        matches = []
        for company in systemar or ():
            matches_name = bool(normalized) and (name_query or normalized) in company_key(company.name)
            matches_code = normalized.isdecimal() and company.code.startswith(normalized)
            if matches_name or matches_code or (registration_query and registration_query == registration_digits(company)):
                matches.append(company)
                if len(matches) == 12:
                    break
        try:
            local_matches = almah.by_registration(registration_query) if registration_query else almah.search_condominiums(query)
        except CatalogUnavailable:
            if systemar is None:
                raise CatalogUnavailable("Os cadastros de condomínios estão indisponíveis.") from None
            local_matches = []

        results = sorted(matches + local_matches, key=lambda company: (
            company_key(company.name) != normalized, not company_key(company.name).startswith(name_query or normalized),
            (name_query or normalized) not in company_key(company.name), company_key(company.name),
        ))[:12]
        return jsonify(companies=[
            {**company_reference(company), "code": "" if isinstance(company, AlmahCompany) else company.code,
             "name": company.name, "city": company.city, "state": company.state,
             "registration": company.registration if registration_digits(company) else ""}
            for company in results
        ])

    def registration_digits(company):
        digits = re.sub(r"[. /-]", "", company.registration)
        return digits if re.fullmatch(r"[0-9]{14}", digits) else ""

    def matching_company(company, candidates):
        registration = registration_digits(company)
        if registration:
            matches = [candidate for candidate in candidates if registration_digits(candidate) == registration]
        else:
            name = company_key(company.name)
            matches = [candidate for candidate in candidates if name and company_key(candidate.name) == name]
        return matches[0] if len(matches) == 1 else None

    @app.post("/api/preview/<job_id>/participants-csv")
    def import_participants(job_id):
        future = find_job(job_id)
        if not future or not future.done():
            return jsonify(message="A extração expirou. Carregue a reunião novamente."), 409
        if request.mimetype != "multipart/form-data":
            raise InvalidInput("Envie um arquivo CSV.")
        request.max_content_length = MAX_CSV_BYTES + 64 * 1024
        uploads = request.files.getlist("file")
        if len(uploads) != 1 or len(request.files) != 1 or not uploads[0].filename:
            raise InvalidInput("Selecione um único arquivo CSV.")
        content = uploads[0].stream.read(MAX_CSV_BYTES + 1)
        if len(content) > MAX_CSV_BYTES:
            raise InvalidInput("O arquivo CSV deve ter no máximo 10 MiB.")
        source, _, company, catalog_status, catalog = future.result()
        key, identity = occurrence_identity(source, company)
        try:
            participants = parse_zoom_participant_csv(content, source.meeting)
        except (ValueError, CsvError) as error:
            if isinstance(error, (UnicodeError, CsvError)) or getattr(error, "doc", None) is not None:
                raise InvalidInput("Confira se o CSV está em UTF-8 e se as colunas são válidas.") from error
            raise InvalidInput(str(error)) from error
        if not any(row.get("status") == "in_meeting" or
                   (not row.get("status") and row.get("join_time")) for row in participants):
            raise InvalidInput("O CSV não contém registros de presença na reunião.")

        def build_imported_report():
            report = build_attendance(source.meeting, participants, catalog, source.summary, source="csv_import")
            report.company_code, report.company_name = source.company_code, source.company_name
            report.company_status = identity[3]
            return report_result(report, company, catalog_status, catalog)

        return enqueue_report((*key, "csv_import", job_id, sha256(content).hexdigest()), build_imported_report)

    @app.get("/api/preview/<job_id>/comparison")
    def entry_comparison(job_id):
        name = request.args.get("name", "").strip()
        unit = request.args.get("unit", "").strip()
        if len(name) > 150 or len(unit) > 24:
            raise InvalidInput("Confira o tamanho do nome e da unidade.")
        future = find_job(job_id)
        if not future or not future.done():
            return jsonify(message="A extração expirou. Carregue a reunião novamente."), 409
        _, _, company, catalog_status, catalog = future.result()
        state = comparison_catalog_state(company, catalog_status, catalog)
        comparison = {"status": state, "candidates": []} if state else catalog.compare_name(name, unit=unit)
        return jsonify(comparison=comparison)

    def comparison_catalog_state(company, catalog_status, catalog):
        if catalog_status in ("unavailable", "owners_unavailable"):
            return "unavailable"
        if not company and not catalog.owners:
            return "not_selected"
        return ""

    @app.get("/api/preview/<job_id>/suggestions")
    def entry_suggestions(job_id):
        field = request.args.get("field", "")
        query = " ".join(request.args.get("q", "").split())
        if field not in {"name", "unit", "catalog"}:
            raise InvalidInput("Informe um campo válido para sugestões.")
        if len(query) > 150:
            raise InvalidInput("Informe até 150 caracteres na busca.")
        if len(query) < 2:
            return jsonify(suggestions=[])
        future = find_job(job_id)
        if not future or not future.done():
            return jsonify(message="A lista de presença expirou. Carregue a reunião novamente."), 409
        report, _, company, _, catalog = future.result()
        if field == "catalog":
            if not company:
                return jsonify(suggestions=[], catalog_status="not_selected")
            settings = g.assembly_config[0]
            meeting_date = parse_timestamp(report.meeting.start_time).astimezone(LOCAL_ZONE).date()
            candidates, unavailable = [], []
            selected_almah = isinstance(company, AlmahCompany)

            def search_systemar():
                if selected_almah:
                    companies = load_companies(settings.owners_dsn)
                    if companies is None:
                        raise CatalogUnavailable("Cadastro Systemar indisponível.")
                    match = matching_company(company, companies)
                else:
                    match = company
                return FirebirdCatalogRepository(settings.owners_dsn).search_owners(query, match.code, meeting_date) if match else []

            def search_almah():
                if selected_almah:
                    match = company
                else:
                    registration = registration_digits(company)
                    companies = almah.by_registration(registration) if registration else almah.list_condominiums()
                    match = matching_company(company, companies)
                return almah.search_owners(query, int(match.catalog_id)) if match else []

            for source, search_owners in (
                ("systemar", search_systemar),
                ("almah", search_almah),
            ):
                try:
                    candidates.extend(search_owners())
                except CatalogUnavailable:
                    unavailable.append(source)
            return jsonify(suggestions=candidates, unavailable=unavailable)
        return jsonify(suggestions=catalog.suggestions(field, query))

    @app.post("/api/preview/<job_id>/condominium")
    def select_condominium(job_id):
        payload = request.get_json()
        if not isinstance(payload, dict):
            raise InvalidInput("Informe o código do condomínio.")
        original = payload.get("use_original") is True
        legacy = "source" not in payload and "id" not in payload
        identifier = payload.get("company_code") if legacy else payload.get("id")
        source_name = "systemar" if legacy else payload.get("source")
        future = find_job(job_id)
        if not future or not future.done():
            return jsonify(message="A lista de presença expirou. Carregue a reunião novamente."), 409
        report = future.result()[0]
        settings, _, _, scope, _ = g.assembly_config
        key = (scope, report.meeting.account_alias, report.meeting.uuid)
        company = None if original else find_company(source_name, identifier)
        if company is None and not original:
            return jsonify(message="O condomínio não foi encontrado no cadastro."), 404
        reference = company_reference(company) if company else {"source": "", "id": ""}
        return enqueue_report((*key, "select", reference["source"], reference["id"]), select_for_occurrence,
                              key, settings, report, company, reference, current_actor(), replace_completed=True)

    def select_for_occurrence(key, settings, report, company, reference, actor):
        revised = apply_company_selection(settings, report, company, almah)
        selected, _, _, status, catalog = revised
        if status == "owners_unavailable":
            raise CatalogUnavailable("O cadastro de unidades está indisponível. Tente novamente.")
        if not company:
            selected.company_name = selected.meeting.topic
        if report.source == "csv_import":
            selected.company_status = "manual" if company else "original"
            return revised
        index.store_snapshot(key, capture(selected, company, status, catalog),
                             (reference["source"], reference["id"], selected.company_name,
                              registration_digits(company) if company else "", "manual" if company else "original"))
        if not company:
            index.record_emission(key, report.meeting, ("", "", selected.company_name, "original"),
                                  actor, "selection", True)
        with lock:
            for identifier, (old_key, old_future, _) in list(jobs.items()):
                if old_key[:3] == key and old_future.done():
                    del jobs[identifier]
        return revised

    @app.get("/api/preview/<job_id>")
    def preview_status(job_id):
        future = find_job(job_id)
        if not future:
            return jsonify(message="A extração expirou. Selecione a reunião novamente."), 404
        if not future.done():
            return jsonify(state="processing"), 202
        report, entries, company, catalog_status, catalog = future.result()
        key, identity = occurrence_identity(report, company)
        signatures = index.signatures(key[0], *identity[:2])
        header, origin = resolve_report_header(report, company)
        return jsonify(header=header, meeting_header=default_meeting_header(report),
                       address_origin=origin, catalog_status=catalog_status,
                       participant_source=report.source, participant_records=len(report.rows),
                       company_code="" if isinstance(company, AlmahCompany) else report.company_code,
                       company_ref=company_reference(company) if company else None,
                       company_header=company_header(company) if company else None,
                       entries=entries, groups=review_groups(
                           report, None if comparison_catalog_state(company, catalog_status, catalog) else catalog),
                       comparison_catalog_state=comparison_catalog_state(company, catalog_status, catalog),
                       company_status=identity[3],
                       signatures=DEFAULT_SIGNATURES if signatures is None else signatures,
                       history=index.history(key, *identity[:2]))

    def occurrence_identity(report, company):
        key = (g.assembly_config[3], report.meeting.account_alias, report.meeting.uuid)
        state = index.report_state(key)
        company_status = report.company_status or state.get("company_status")
        if company_status == "original":
            return key, ("", "", report.meeting.topic, "original")
        if company:
            ref = company_reference(company)
            return key, (ref["source"], ref["id"], company.name, company_status or "automatic")
        if report.company_code and report.company_code in g.assembly_config[4]:
            return key, ("systemar", report.company_code, g.assembly_config[4][report.company_code]["name"], "automatic")
        return key, ("", "", report.meeting.topic, "unmatched")

    def resolve_report_header(report, company):
        _, identity = occurrence_identity(report, company)
        if identity[3] == "original":
            saved = index.report_header(original_header_key(report)) or {"cep": "", "address": ""}
            return {**saved, "name": report.meeting.topic}, "original"
        settings = g.assembly_config[0]
        key = report_header_key(settings, report.meeting, report.company_code)
        saved = index.report_header(key)
        if saved is None and report.company_code:
            saved = index.report_header(report_header_key(settings, report.meeting, ""))
        if saved:
            return saved, "saved"
        if company:
            return company_header(company), company_reference(company)["source"]
        local = g.assembly_config[4].get(report.company_code)
        if local:
            return local, "catalog"
        return {"name": report.company_name, "address": "", "cep": ""}, ""

    def original_header_key(report):
        return sha256(repr(("original", *occurrence_identity(report, None)[0])).encode()).hexdigest()

    def current_actor():
        if is_portal_request():
            return unquote(request.headers.get("X-Assembly-Actor", ""))[:150] or "Usuário do Portal Hub"
        return "Sessão local"

    @app.post("/api/export/<any(pdf,csv):file_format>")
    def export(file_format):
        payload = request.get_json()
        if not isinstance(payload, dict) or not isinstance(payload.get("job_id"), str):
            raise InvalidInput("Selecione uma extração válida.")
        future = find_job(payload["job_id"])
        if not future or not future.done():
            return jsonify(message="A lista de presença expirou. Carregue a reunião novamente."), 409
        report, _, company, _, _ = future.result()
        key, identity = occurrence_identity(report, company)
        actor = current_actor()
        g.assembly_audit = {
            "Meeting": report.meeting.meeting_id, "Occurrence": key[2], "Account": key[1],
            "Company": identity[1], "Company-Source": identity[0], "Company-Status": identity[3],
        }
        success = False
        signatures = None
        issued_review = None
        try:
            if identity[3] == "unmatched" and file_format != "csv":
                raise InvalidInput("Selecione um condomínio ou confirme o nome original da reunião.")
            if file_format == "csv":
                csv = detailed_csv(report)
                response = send_file(BytesIO(csv), mimetype="text/csv", as_attachment=True,
                                     download_name=f"participantes-{report.meeting.meeting_id}.csv")
            else:
                reviewed = parse_sessions(report, payload.get("entries"))
                signatures = parse_signatures(payload.get("signatures", DEFAULT_SIGNATURES))
                header_payload = payload.get("header")
                if identity[3] == "original" and isinstance(header_payload, dict):
                    header_payload = {**header_payload, "name": ""}
                header = parse_header(header_payload) if "header" in payload else resolve_report_header(report, company)[0]
                header["name"] = identity[2] if identity[3] == "original" else header["name"] or identity[2]
                details = tuple(filter(None, (header["address"], f'CEP {header["cep"]}' if header["cep"] else "")))
                document = BytesIO()
                meeting_header = (parse_meeting_header(payload["meeting_header"]) if "meeting_header" in payload
                                  else default_meeting_header(report))
                write_pdf(replace(report, company_name=header["name"], company_details=details), document,
                          reviewed_sessions=reviewed, signatures=signatures, meeting_header=meeting_header)
                if file_format == "pdf" and payload.get("remember_header") is True and header["name"] and header["address"]:
                    settings = g.assembly_config[0]
                    header_key = (original_header_key(report) if identity[3] == "original" else
                                  report_header_key(settings, report.meeting, report.company_code))
                    index.save_report_header(header_key, header)
                document.seek(0)
                issued_review = {
                    "header": header, "meeting_header": meeting_header, "signatures": signatures,
                    "entries": [{"name": name, "unit": unit, "sessions": [
                        {field: row.get(field) for field in ("join_time", "leave_time", "duration", "status")}
                        for row in sessions]} for name, unit, sessions in reviewed],
                }
                response = send_file(document, mimetype="application/pdf", as_attachment=True,
                                     download_name=f"lista-de-presenca-{report.meeting.meeting_id}.pdf")
            success = True
            return response
        finally:
            index.record_emission(key, report.meeting, identity, actor, file_format, success,
                                  signatures if success and file_format == "pdf" else None,
                                  issued_review if success else None)

    return app


def history_is_covered(coverage, today, days):
    end = today - timedelta(days=1)
    earliest = history_start(today, days)
    while end >= earliest:
        start = date.fromordinal(end.toordinal() - end.toordinal() % 28)
        if coverage.get(start.isoformat(), "") < end.isoformat():
            return False
        end = start - timedelta(days=1)
    return bool(coverage)
