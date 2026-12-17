import json
from dataclasses import asdict

from .almah_catalog import AlmahCompany
from .attendance import build_attendance
from .company_resolver import Company
from .owner_catalog import Owner, OwnerCatalog


def capture(report, company, status, catalog):
    return {
        "participants": [
            {field: row.raw[field] for field in (
                "name", "user_name", "user_email", "user_id", "participant_user_id", "registrant_id",
                "join_time", "leave_time", "duration", "status",
            ) if field in row.raw}
            for row in report.rows
        ],
        "summary": {field: report.summary[field] for field in ("end_time", "duration", "participants_count")
                    if field in report.summary},
        "company": asdict(company) if company else None,
        "status": status,
        "company_code": report.company_code,
        "company_name": report.company_name,
        "owners": [asdict(owner) for owner in catalog.owners],
        "aliases": [(key, asdict(owner)) for key, owners in catalog.by_name.items() for owner in owners],
        "emails": [(key, asdict(owner)) for key, owners in catalog.by_email.items() for owner in owners],
        "units": sorted({unit for units in catalog.unit_codes.values() for unit in units}),
        "allow_unverified": catalog.allow_unverified_labels,
    }


def restore(meeting, snapshot):
    saved = json.loads(snapshot)
    company_data = saved["company"]
    company = None
    if company_data:
        company_type = AlmahCompany if company_data["code"].startswith("almah:") else Company
        company = company_type(**company_data)
    catalog = OwnerCatalog(
        [Owner(**owner) for owner in saved["owners"]],
        [(key, Owner(**owner)) for key, owner in saved["aliases"]],
        [(key, Owner(**owner)) for key, owner in saved["emails"]],
        units=saved["units"], allow_unverified_labels=saved["allow_unverified"],
    )
    report = build_attendance(meeting, saved["participants"], catalog, saved["summary"])
    report.company_code, report.company_name = saved["company_code"], saved["company_name"]
    return report, company, saved["status"], catalog
