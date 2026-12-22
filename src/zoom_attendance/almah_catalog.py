import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .company_resolver import Company
from .firebird_catalog import CatalogUnavailable
from .owner_catalog import Owner, OwnerCatalog, normalize_name

COMPANY_SELECT = """
    SELECT c.id, COALESCE(NULLIF(c.name, ''), NULLIF(c.header_name, ''), c.section_title) AS name,
           a.street, a.number_complement, a.district, a.city, a.state, a.cep, c.registration
    FROM condominiums c JOIN addresses a ON a.condominium_id = c.id
"""


@dataclass(frozen=True)
class AlmahCompany(Company):
    @property
    def catalog_id(self) -> str:
        return self.code.removeprefix("almah:")


def to_company(row) -> AlmahCompany:
    identifier, name, street, number, district, city, state, cep, registration = row
    street_line = ", ".join(filter(None, (street, number)))
    address = " - ".join(filter(None, (street_line, district, "/".join(filter(None, (city, state))))))
    postal_code = f"{cep[:5]}-{cep[5:]}" if cep else ""
    return AlmahCompany(f"almah:{identifier}", name, address=address, cep=postal_code, city=city, state=state, registration=registration or "")


class AlmahCatalogRepository:
    def __init__(self, database_path: Path):
        self.database_path = database_path

    def _query(self, sql: str, params: tuple):
        try:
            uri = self.database_path.resolve().as_uri()
            # Quatro barras preservam o servidor do caminho UNC na URI do SQLite.
            if not uri.startswith("file:///"):
                uri = "file:////" + uri.removeprefix("file://")
            with closing(sqlite3.connect(uri + "?mode=ro", uri=True, timeout=2)) as db:
                return db.execute(sql, params).fetchall()
        except (sqlite3.Error, OSError):
            raise CatalogUnavailable("O catálogo Almah está indisponível.") from None

    def search_condominiums(self, query: str, limit: int = 12) -> list[AlmahCompany]:
        key = normalize_name(query)
        if len(key) < 2:
            return []
        rows = self._query(COMPANY_SELECT + """
            WHERE instr(c.search_key, ?) OR instr(a.search_key, ?)
                OR EXISTS (
                    SELECT 1 FROM units u
                    LEFT JOIN unit_owners o ON o.unit_id = u.id
                    LEFT JOIN clients p ON p.id = o.client_id
                    WHERE u.condominium_id = c.id
                      AND (instr(u.search_key, ?) OR instr(p.search_key, ?))
                )
            ORDER BY CASE WHEN instr(c.search_key, ?) THEN 0
                          WHEN instr(a.search_key, ?) THEN 1 ELSE 2 END,
                     c.search_key, c.id
            LIMIT ?
        """, (key, key, key, key, key, key, max(1, min(limit, 12))))
        return [to_company(row) for row in rows]

    def by_registration(self, digits: str):
        return [to_company(row) for row in self._query(COMPANY_SELECT + """
            WHERE replace(replace(replace(replace(c.registration, '.', ''), '/', ''), '-', ''), ' ', '') = ?
        """, (digits,))]

    def get_condominium(self, condominium_id: int) -> AlmahCompany | None:
        rows = self._query(COMPANY_SELECT + " WHERE c.id = ?", (condominium_id,))
        return to_company(rows[0]) if rows else None

    def list_condominiums(self) -> list[AlmahCompany]:
        return [to_company(row) for row in self._query(COMPANY_SELECT, ())]

    def search_owners(self, query: str, condominium_id: int) -> list[dict]:
        key = normalize_name(query)
        rows = self._query("""
            SELECT c.id, COALESCE(NULLIF(c.name, ''), NULLIF(c.header_name, ''), c.section_title),
                   u.block, u.label, p.id, p.name
            FROM clients p
            JOIN unit_owners o ON o.client_id = p.id
            JOIN units u ON u.id = o.unit_id
            JOIN condominiums c ON c.id = u.condominium_id
            WHERE u.condominium_id = ? AND p.name <> '' AND (instr(p.search_key, ?) OR instr(u.search_key, ?))
            ORDER BY p.search_key, c.search_key, u.search_key, p.id
            LIMIT 10
        """, (condominium_id, key, key))
        return [
            {"source": "almah", "condominium_id": str(code), "condominium": condominium,
             "unit": f"{block} - {unit}" if block and unit else unit, "name": name,
             "owner_id": str(owner_id)}
            for code, condominium, block, unit, owner_id, name in rows
        ]

    def load_owners(self, condominium_id: int) -> OwnerCatalog:
        rows = self._query("""
            SELECT u.block, u.label, p.name FROM units u
            LEFT JOIN unit_owners o ON o.unit_id = u.id
            LEFT JOIN clients p ON p.id = o.client_id
            WHERE u.condominium_id = ?
            ORDER BY o.source_line
        """, (condominium_id,))
        units = []
        owners = []
        for block, label, name in rows:
            unit = f"{block} - {label}" if block and label else label
            if unit:
                units.append(unit)
            if name:
                owners.append(Owner(unit, name))
        return OwnerCatalog(owners, units=units, allow_unverified_labels=not units)
