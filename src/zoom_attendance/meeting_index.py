import json
import sqlite3
from time import time
from contextlib import closing, contextmanager
from dataclasses import astuple
from datetime import date
from pathlib import Path
from uuid import uuid4

from .meetings import LOCAL_ZONE, MeetingOccurrence, parse_timestamp
from .owner_catalog import normalize_name


class IndexChanged(ValueError):
    pass


class MeetingIndex:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS meetings (
                    scope TEXT, account_alias TEXT, meeting_id TEXT, uuid TEXT, topic TEXT,
                    start_time TEXT, host TEXT, company_code TEXT, local_day TEXT,
                    timestamp REAL, search_topic TEXT,
                    PRIMARY KEY (scope, account_alias, uuid)
                );
                CREATE INDEX IF NOT EXISTS meetings_order
                    ON meetings (scope, timestamp DESC, account_alias, uuid);
                CREATE TABLE IF NOT EXISTS windows (
                    scope TEXT, start_day TEXT, end_day TEXT,
                    PRIMARY KEY (scope, start_day)
                );
                CREATE TABLE IF NOT EXISTS revisions (scope TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE IF NOT EXISTS occurrence_reports (
                    scope TEXT, account_alias TEXT, uuid TEXT, company_source TEXT, company_id TEXT,
                    company_name TEXT, company_registration TEXT, company_status TEXT,
                    snapshot TEXT, captured_at REAL,
                    PRIMARY KEY (scope, account_alias, uuid)
                );
                CREATE TABLE IF NOT EXISTS indexed_companies (
                    scope TEXT, code TEXT, name TEXT, registration TEXT,
                    PRIMARY KEY (scope, code)
                );
                CREATE TABLE IF NOT EXISTS emitted_reviews (
                    emission_id INTEGER PRIMARY KEY, review TEXT, created_at REAL
                );
                CREATE TABLE IF NOT EXISTS report_signatures (
                    scope TEXT, company_source TEXT, company_id TEXT, signatures TEXT,
                    PRIMARY KEY (scope, company_source, company_id)
                );
                CREATE TABLE IF NOT EXISTS report_emissions (
                    id INTEGER PRIMARY KEY, scope TEXT, account_alias TEXT, uuid TEXT,
                    meeting_id TEXT, topic TEXT, company_source TEXT, company_id TEXT, company_name TEXT,
                    company_status TEXT, actor TEXT, format TEXT, success INTEGER, issued_at REAL
                );
                CREATE INDEX IF NOT EXISTS emissions_occurrence ON report_emissions(scope, account_alias, uuid, id);
                CREATE INDEX IF NOT EXISTS emissions_company ON report_emissions(scope, company_source, company_id, id);
                CREATE TABLE IF NOT EXISTS report_headers (
                    key TEXT PRIMARY KEY, name TEXT NOT NULL, address TEXT NOT NULL, cep TEXT NOT NULL
                );
            """)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def report_header(self, key):
        with self.connect() as db:
            row = db.execute("SELECT name, address, cep FROM report_headers WHERE key = ?", (key,)).fetchone()
            return dict(row) if row else None

    def save_report_header(self, key, header):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO report_headers VALUES (?, ?, ?, ?)",
                       (key, header["name"], header["address"], header["cep"]))

    def report_state(self, key):
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM occurrence_reports WHERE (scope, account_alias, uuid) = (?, ?, ?)", key
            ).fetchone()
            return dict(row) if row else {}

    def store_snapshot(self, key, snapshot, company=None):
        with self.connect() as db:
            db.execute("""
                INSERT INTO occurrence_reports(scope, account_alias, uuid, snapshot, captured_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (scope, account_alias, uuid)
                DO UPDATE SET snapshot = excluded.snapshot, captured_at = excluded.captured_at
            """, (*key, json.dumps(snapshot, ensure_ascii=False), time()))
            if company is not None:
                db.execute("""
                    UPDATE occurrence_reports SET company_source = ?, company_id = ?, company_name = ?,
                        company_registration = ?, company_status = ?
                    WHERE (scope, account_alias, uuid) = (?, ?, ?)
                """, (*company, *key))
                self.bump_revision(db, key[0])

    def expire_snapshots(self, cutoff):
        with self.connect() as db:
            db.execute("UPDATE occurrence_reports SET snapshot = NULL, captured_at = NULL WHERE captured_at < ?", (cutoff,))
            db.execute("DELETE FROM emitted_reviews WHERE created_at < ?", (cutoff,))

    def update_companies(self, scope, companies):
        rows = [(scope, company.code, company.name, "".join(filter(str.isdigit, company.registration))) for company in companies]
        with self.connect() as db:
            current = [tuple(row) for row in db.execute(
                "SELECT scope, code, name, registration FROM indexed_companies WHERE scope = ?", (scope,)
            )]
            if sorted(rows) != sorted(current):
                db.execute("DELETE FROM indexed_companies WHERE scope = ?", (scope,))
                db.executemany("INSERT INTO indexed_companies VALUES (?, ?, ?, ?)", rows)
                self.bump_revision(db, scope)

    def signatures(self, scope, source, identifier):
        with self.connect() as db:
            row = db.execute("SELECT signatures FROM report_signatures WHERE (scope, company_source, company_id) = (?, ?, ?)",
                             (scope, source, identifier)).fetchone()
            return json.loads(row[0]) if row else None

    def record_emission(self, key, meeting, identity, actor, file_format, success, signatures=None, review=None):
        with self.connect() as db:
            event = db.execute("""
                INSERT INTO report_emissions (scope, account_alias, uuid, meeting_id, topic,
                    company_source, company_id, company_name, company_status, actor, format, success, issued_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (*key, meeting.meeting_id, meeting.topic, *identity, actor, file_format, success, time()))
            if review is not None:
                db.execute("INSERT INTO emitted_reviews VALUES (?, ?, ?)",
                           (event.lastrowid, json.dumps(review, ensure_ascii=False), time()))
            if signatures is not None and identity[0] and identity[1]:
                db.execute("INSERT OR REPLACE INTO report_signatures VALUES (?, ?, ?, ?)",
                           (key[0], *identity[:2], json.dumps(signatures, ensure_ascii=False)))
            self.bump_revision(db, key[0])

    def history(self, key, source="", identifier=""):
        with self.connect() as db:
            events = "SELECT topic, meeting_id, company_name, company_status, actor, format, success, issued_at FROM report_emissions"
            occurrence = db.execute(events + " WHERE (scope, account_alias, uuid) = (?, ?, ?) ORDER BY id DESC LIMIT 50", key)
            company = db.execute(events + " WHERE (scope, company_source, company_id) = (?, ?, ?) ORDER BY id DESC LIMIT 50",
                                 (key[0], source, identifier)) if source and identifier else ()
            return {"meeting": [dict(row) for row in occurrence], "company": [dict(row) for row in company]}

    def coverage(self, scope):
        with self.connect() as db:
            return dict(map(tuple, db.execute(
                "SELECT start_day, end_day FROM windows WHERE scope = ?", (scope,)
            )))

    def save(self, scope, end, meetings, *, start=None, update_company=True):
        rows = []
        for meeting, code in meetings:
            timestamp = parse_timestamp(meeting.start_time)
            rows.append((scope, *astuple(meeting), code,
                         timestamp.astimezone(LOCAL_ZONE).date().isoformat(),
                         timestamp.timestamp(), normalize_name(meeting.topic)))
        with self.connect() as db:
            company_code = "excluded.company_code" if update_company else "meetings.company_code"
            db.executemany(f"""
                INSERT INTO meetings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (scope, account_alias, uuid) DO UPDATE SET
                    topic = excluded.topic, host = excluded.host, meeting_id = excluded.meeting_id,
                    start_time = excluded.start_time, timestamp = excluded.timestamp,
                    local_day = excluded.local_day, search_topic = excluded.search_topic,
                    company_code = {company_code}
                WHERE (meetings.topic, meetings.host, meetings.meeting_id, meetings.start_time, meetings.company_code)
                    IS NOT (excluded.topic, excluded.host, excluded.meeting_id, excluded.start_time, {company_code})
            """, rows)
            if db.total_changes:
                self.bump_revision(db, scope)
            if start is not None:
                db.execute("INSERT OR REPLACE INTO windows VALUES (?, ?, ?)", (scope, start.isoformat(), end.isoformat()))

    def refresh_company_codes(self, scope, resolve_code):
        with self.connect() as db:
            topics = db.execute("SELECT DISTINCT topic FROM meetings WHERE scope = ?", (scope,)).fetchall()
            updates = [(resolve_code(row["topic"]), scope, row["topic"]) for row in topics]
            db.executemany(
                "UPDATE meetings SET company_code = ? WHERE scope = ? AND topic = ? AND company_code IS NOT ?",
                ((*update, update[0]) for update in updates),
            )
            if db.total_changes:
                self.bump_revision(db, scope)

    @staticmethod
    def bump_revision(db, scope):
        db.execute("INSERT OR REPLACE INTO revisions VALUES (?, ?)", (scope, uuid4().hex))

    def prune(self, scope, earliest: date):
        with self.connect() as db:
            deleted = db.execute("""DELETE FROM meetings WHERE scope = ? AND local_day < ?
                AND NOT EXISTS (SELECT 1 FROM occurrence_reports r
                    WHERE (r.scope, r.account_alias, r.uuid) = (meetings.scope, meetings.account_alias, meetings.uuid)
                    AND r.snapshot IS NOT NULL)""", (scope, earliest.isoformat()))
            if deleted.rowcount:
                self.bump_revision(db, scope)
            db.execute("DELETE FROM windows WHERE scope = ? AND end_day < ?", (scope, earliest.isoformat()))

    def page(self, scope, filters, page, size, revision=None, *, ascending=False):
        join = """FROM meetings m LEFT JOIN occurrence_reports r
                  ON (m.scope, m.account_alias, m.uuid) = (r.scope, r.account_alias, r.uuid)
                  LEFT JOIN indexed_companies c ON (m.scope, m.company_code) = (c.scope, c.code)"""
        status = "COALESCE(r.company_status, CASE WHEN m.company_code IS NULL THEN 'unmatched' ELSE 'automatic' END)"
        clauses, parameters = ["m.scope = ?"], [scope]
        for key, condition in (
            ("topic", "instr(search_topic, ?) > 0"), ("meeting_id", "meeting_id = ?"),
            ("company_code", "CASE WHEN r.company_status IS NULL THEN m.company_code WHEN r.company_source = 'systemar' THEN r.company_id END = ?"), ("start", "local_day >= ?"), ("end", "local_day <= ?"),
        ):
            if filters.get(key):
                clauses.append(condition)
                parameters.append(normalize_name(filters[key]) if key == "topic" else filters[key])
        if filters.get("company_status"):
            clauses.append(status + " = ?")
            parameters.append(filters["company_status"])
        if filters.get("company_name") or filters.get("registration"):
            if filters.get("company_name"):
                clauses.append("instr(normalized(COALESCE(r.company_name, c.name)), ?) > 0")
                parameters.append(normalize_name(filters["company_name"]))
            if filters.get("registration"):
                clauses.append("COALESCE(r.company_registration, c.registration) = ?")
                parameters.append(filters["registration"])
        facet_where = " AND ".join(clauses)
        facet_parameters = tuple(parameters)
        if filters.get("email"):
            clauses.append("lower(trim(host)) = ?")
            parameters.append(filters["email"].lower())
        where = " AND ".join(clauses)
        direction = "ASC" if ascending else "DESC"
        with self.connect() as db:
            db.create_function("normalized", 1, lambda value: normalize_name(value or ""))
            db.execute("BEGIN")
            current = db.execute("SELECT value FROM revisions WHERE scope = ?", (scope,)).fetchone()
            version = current["value"] if current else "empty"
            if revision and revision != version:
                raise IndexChanged
            emails = db.execute(f"""
                SELECT DISTINCT lower(trim(host)) AS email {join}
                WHERE {facet_where} AND instr(trim(host), '@') > 1
                ORDER BY email
            """, facet_parameters)
            email_options = [row["email"] for row in emails]
            total = db.execute(f"SELECT COUNT(*) {join} WHERE {where}", parameters).fetchone()[0]
            pages = (total + size - 1) // size
            page = min(page, max(1, pages))
            rows = db.execute(f"""
                SELECT m.account_alias, m.uuid, meeting_id, topic, start_time, host, company_code,
                    COALESCE(r.company_name, c.name) AS company_name, {status} AS company_status,
                    (SELECT actor FROM report_emissions e
                     WHERE (e.scope, e.account_alias, e.uuid) = (m.scope, m.account_alias, m.uuid) AND e.success = 1 AND e.format IN ('pdf', 'csv')
                     ORDER BY id DESC LIMIT 1) AS issued_by,
                    (SELECT issued_at FROM report_emissions e
                     WHERE (e.scope, e.account_alias, e.uuid) = (m.scope, m.account_alias, m.uuid) AND e.success = 1 AND e.format IN ('pdf', 'csv')
                     ORDER BY id DESC LIMIT 1) AS issued_at
                {join} WHERE {where}
                ORDER BY timestamp {direction}, m.account_alias, m.uuid LIMIT ? OFFSET ?
            """, (*parameters, size, (page - 1) * size))
            return {
                "meetings": [dict(row) for row in rows], "page": page, "page_size": size,
                "total": total, "pages": pages, "emails": email_options, "count": min(size, max(0, total - (page - 1) * size)),
                "has_previous": page > 1, "has_next": page < pages, "revision": version,
            }

    def get(self, scope, alias, uuid):
        with self.connect() as db:
            row = db.execute("""
                SELECT account_alias, meeting_id, uuid, topic, start_time, host
                FROM meetings WHERE scope = ? AND account_alias = ? AND uuid = ?
            """, (scope, alias, uuid)).fetchone()
            return MeetingOccurrence(**dict(row)) if row else None
