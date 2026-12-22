import logging
import re
from contextlib import closing
from datetime import date

from .company_resolver import Company
from .owner_catalog import Owner, OwnerCatalog

logger = logging.getLogger(__name__)

COMPANIES_SQL = """
SELECT TRIM(E.EMP_CODIGO), TRIM(E.EMP_RAZSOC), E.EMP_CEGECE,
    E.EMP_LOGRAD, E.EMP_ENDERE, E.EMP_ENDNUM, E.EMP_COMPLE,
    E.EMP_BAIRRO, E.EMP_CIDADE, E.EMP_ESTADO, E.EMP_CODCEP
FROM MAR_EMP E
WHERE EXISTS (SELECT 1 FROM SGC_EDF D WHERE D.EMP_CODIGO = E.EMP_CODIGO)
ORDER BY E.EMP_RAZSOC, E.EMP_CODIGO
"""

OWNERS_FROM = """
FROM SGC_UNI U
LEFT JOIN SGC_PRP P ON P.EMP_CODIGO = U.EMP_CODIGO AND P.UNI_CODIGO = U.UNI_CODIGO
    AND P.PRP_DDMMAA = (
        SELECT MAX(H.PRP_DDMMAA)
        FROM SGC_PRP H
        WHERE H.EMP_CODIGO = U.EMP_CODIGO AND H.UNI_CODIGO = U.UNI_CODIGO
            AND H.PRP_DDMMAA <= CAST(? AS DATE)
    )
"""

OWNERS_SQL = """
SELECT TRIM(U.UNI_CODIGO), TRIM(P.PRP_NOMPRO), TRIM(P.PRP_E_MAIL)
""" + OWNERS_FROM + """
WHERE U.EMP_CODIGO = ?
ORDER BY U.UNI_CODIGO
"""

OWNER_SEARCH_SQL = """
SELECT DISTINCT TRIM(U.EMP_CODIGO), TRIM(E.EMP_RAZSOC),
    TRIM(U.UNI_CODIGO), TRIM(P.PRP_NOMPRO)
""" + OWNERS_FROM + """
JOIN MAR_EMP E ON E.EMP_CODIGO = U.EMP_CODIGO
WHERE EXISTS (SELECT 1 FROM SGC_EDF D WHERE D.EMP_CODIGO = U.EMP_CODIGO)
  AND U.EMP_CODIGO = ?
  AND TRIM(P.PRP_NOMPRO) NOT IN ('', 'ATUALIZANDO')
  AND (P.PRP_NOMPRO CONTAINING ? OR U.UNI_CODIGO CONTAINING ?)
ORDER BY 4, 2, 3, 1
ROWS 10
"""


def company_from_row(row) -> Company:
    code, name, *fields = row
    registration, street_type, street, number, complement, district, city, state, postal_code = (
        str(field).strip() if field is not None else "" for field in fields
    )
    if len(registration) == 14 and registration.isascii() and registration.isdigit():
        registration = f"{registration[:2]}.{registration[2:5]}.{registration[5:8]}/{registration[8:12]}-{registration[12:]}"
    if len(postal_code) == 8 and postal_code.isascii() and postal_code.isdigit():
        postal_code = f"{postal_code[:5]}-{postal_code[5:]}"
    address = ", ".join(filter(None, (" ".join(filter(None, (street_type, street))), number, complement)))
    locality = " - ".join(filter(None, (district, "/".join(filter(None, (city, state))), postal_code)))
    report_locality = " - ".join(filter(None, (district, "/".join(filter(None, (city, state))))))
    report_address = " - ".join(filter(None, (address, report_locality)))
    cep = postal_code if re.fullmatch(r"[0-9]{5}-[0-9]{3}", postal_code) else ""
    return Company(code, name, tuple(filter(None, (registration, address, locality))), report_address, cep, city, state, registration)


class CatalogUnavailable(ValueError):
    pass


class FirebirdCatalogRepository:
    def __init__(self, dsn: str):
        if not dsn or any(char in dsn for char in "{};\r\n\0"):
            raise CatalogUnavailable("Configure um nome de DSN válido em OWNERS_ODBC_DSN.")
        self.dsn = dsn

    def _query(self, sql: str, *params):
        try:
            import pyodbc
        except ImportError:
            raise CatalogUnavailable("Instale a dependência pyodbc para consultar o Firebird.") from None

        try:
            # O gerenciador ODBC do Windows consulta o nome do DSN sem chaves.
            with closing(pyodbc.connect(f"DSN={self.dsn}", timeout=10, readonly=True)) as connection:
                connection.timeout = 15
                with closing(connection.cursor()) as cursor:
                    return cursor.execute(sql, *params).fetchall()
        except pyodbc.Error as error:
            state = str(error.args[0]) if error.args else ""
            if len(state) == 5 and state.isascii() and state.isalnum():
                logger.debug("Falha ODBC, SQLSTATE %s", state)
            raise CatalogUnavailable("Falha ao consultar o Firebird. Confira o DSN, o driver e as permissões.") from None

    def list_condominiums(self) -> list[Company]:
        return [company_from_row(row) for row in self._query(COMPANIES_SQL) if row[0] and row[1]]

    def search_owners(self, query: str, company_code: str, as_of: date) -> list[dict]:
        return [
            {"source": "systemar", "condominium_id": code, "condominium": condominium,
             "unit": unit, "name": name.lstrip("*").strip()}
            for code, condominium, unit, name in self._query(OWNER_SEARCH_SQL, as_of, company_code, query, query)
        ]

    def load_owners(self, company_code: str, as_of: date) -> OwnerCatalog:
        rows = self._query(OWNERS_SQL, as_of, company_code)
        owners, emails = [], []
        units = {unit for unit, _, _ in rows if unit}
        for unit, name, email in rows:
            display_name = (name or "").lstrip("*").strip()
            if not unit or not display_name or display_name.casefold() == "atualizando":
                continue
            owner = Owner(unit, display_name)
            owners.append(owner)
            if email:
                emails.append((email, owner))
        if not units:
            raise ValueError("O Firebird não retornou unidades para o condomínio.")
        logger.info("Firebird: %d unidades, %d com proprietário na data consultada", len(rows), len(owners))
        return OwnerCatalog(owners, emails=emails, units=units)
