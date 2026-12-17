import csv
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

AMBIGUOUS_OWNER = "Unidade ou nome ambíguo"
DEVICE_PREFIX = re.compile(r"^(?:iphone|samsung)(?=$|[\s:–—-])[\s:–—-]*")
UNIT_LABEL = re.compile(
    r"\b(?:apto|apt|apartamento|unidade|unid|ap)(?:\b|(?=[0-9]))[\s.:–—#-]*([a-z]*[0-9][a-z0-9]*)\b",
    re.IGNORECASE | re.ASCII,
)
UNIT_TOKEN = re.compile(r"(?<!\S)([0-9]+)(?=$|\s)")
ATTACHED_UNIT_SUFFIX = re.compile(r"(?<=[^\W\d_])[-–—]\s*([0-9]+)$")
BLOCK_UNIT = re.compile(r".+\s+-\s+([0-9]+)$")


def normalize_name(name: str) -> str:
    decomposed = unicodedata.normalize("NFKD", name.casefold())
    return " ".join("".join(char for char in decomposed if not unicodedata.combining(char)).split())


@dataclass(frozen=True)
class Owner:
    unit: str
    official_name: str


def unit_key(code: str) -> str:
    if code.isascii() and code.isdigit():
        return code.lstrip("0") or "0"
    return normalize_name(code)


class OwnerCatalog:
    def __init__(self, owners, aliases=(), emails=(), *, units=(), allow_unverified_labels=False):
        self.allow_unverified_labels = allow_unverified_labels
        self.by_name = defaultdict(set)
        self.by_first_name = defaultdict(set)
        self.by_email = defaultdict(set)
        self.unit_codes = defaultdict(set)
        self.owners = set(owners)
        for unit in set(units) | {owner.unit for owner in self.owners}:
            self.unit_codes[unit_key(unit)].add(unit)
            if match := BLOCK_UNIT.fullmatch(unit):
                self.unit_codes[unit_key(match[1])].add(unit)
        for owner in self.owners:
            key = normalize_name(owner.official_name)
            self.by_name[key].add(owner)
            if key:
                self.by_first_name[key.split()[0]].add(owner)
        for alias, owner in aliases:
            self.by_name[normalize_name(alias)].add(owner)
        for email, owner in emails:
            if key := email.strip().casefold():
                self.by_email[key].add(owner)

    def suggestions(self, field: str, query: str, limit: int = 10) -> list[str]:
        normalized_query = normalize_name(query)
        if len(normalized_query) < 2 or field not in {"name", "unit"}:
            return []

        values = (
            (owner.official_name for owner in self.owners)
            if field == "name"
            else (unit for units in self.unit_codes.values() for unit in units)
        )
        matches = {value for value in values if normalized_query in normalize_name(value)}
        return sorted(matches, key=str.casefold)[:max(1, min(limit, 20))]

    def compare_name(self, name: str, *, unit: str = "", limit: int = 5) -> dict:
        key = normalize_name(name)
        if not key:
            return {"status": "empty", "candidates": []}
        owners = [owner for owner in self.owners if not unit or unit_key(owner.unit) == unit_key(unit)]
        exact = [owner for owner in owners if normalize_name(owner.official_name) == key]
        candidates = exact or [owner for owner in owners if len(key) >= 2 and key in normalize_name(owner.official_name)]
        candidates.sort(key=lambda owner: (normalize_name(owner.official_name), owner.unit, owner.official_name))
        if exact:
            status = "exact" if len(exact) == 1 else "multiple"
        else:
            status = "suggested" if candidates else "none"
            candidates = candidates[:limit]
        return {"status": status, "candidates": [
            {"name": owner.official_name, "unit": owner.unit, "match": "exact" if exact else "suggested"}
            for owner in candidates
        ]}

    def match(self, name: str, email: str = "", *, unit: str = "") -> tuple[Owner | None, str]:
        key = normalize_name(name)
        prefix = DEVICE_PREFIX.match(key)
        matches = self.by_name.get(key, set())
        if prefix:
            suffix = key[prefix.end():]
            matches = self.by_name.get(suffix, set()) if suffix else set()
            if suffix and " " not in suffix:
                matches = matches | self.by_first_name.get(suffix, set())
        email_matches = self.by_email.get(email.strip().casefold(), set())
        if matches and email_matches:
            matches = matches & email_matches
            if not matches:
                return None, AMBIGUOUS_OWNER
        elif email_matches:
            matches = email_matches
        if unit and matches:
            matches = {owner for owner in matches if owner.unit == unit}
            if not matches:
                return None, AMBIGUOUS_OWNER
        if len(matches) == 1:
            return next(iter(matches)), ""
        if matches:
            return None, AMBIGUOUS_OWNER
        if prefix and not suffix:
            return None, "Nome de dispositivo sem identificação"
        return None, "Sem correspondência no cadastro"

    def unit_hint(self, name: str) -> tuple[str, str, bool]:
        candidates = list(UNIT_LABEL.finditer(name))
        labeled = bool(candidates)
        if not candidates:
            if normalize_name(name) in self.by_name:
                return "", name, False
            candidates = list(UNIT_TOKEN.finditer(name))
            if match := ATTACHED_UNIT_SUFFIX.search(name):
                if not candidates or candidates[-1].span(1) != match.span(1):
                    candidates.append(match)
        if not candidates:
            return "", name, False
        codes = {unit for hit in candidates for unit in self.unit_codes.get(unit_key(hit[1]), ())}
        if labeled and self.allow_unverified_labels:
            codes.update(hit[1] for hit in candidates if not self.unit_codes.get(unit_key(hit[1])))
        if len(codes) > 1:
            return "", name, True
        if not codes:
            return "", name, False

        unit = codes.pop()
        cleaned = name
        for hit in reversed(candidates):
            if unit in self.unit_codes.get(unit_key(hit[1]), ()) or (labeled and unit == hit[1]):
                cleaned = cleaned[:hit.start()] + " " + cleaned[hit.end():]
        return unit, " ".join(cleaned.strip(" \t:–—-.,").split()), False


def load_owner_catalog(path: Path) -> OwnerCatalog:
    if not path.is_file():
        raise ValueError("Cadastro não encontrado. Informe --cadastro com um CSV de unidades e proprietários.")
    owners, aliases = [], []
    with path.open(encoding="utf-8-sig", newline="") as stream:
        first_line = stream.readline()
        stream.seek(0)
        rows = csv.DictReader(stream, delimiter=";" if ";" in first_line else ",")
        if not {"unit", "official_name"}.issubset(rows.fieldnames or []):
            raise ValueError("O cadastro deve ter colunas unit e official_name.")
        for row in rows:
            unit, name = row.get("unit"), row.get("official_name")
            if not unit or not unit.strip() or not name or not normalize_name(name):
                raise ValueError(f"Unidade ou nome oficial ausente na linha {rows.line_num} do cadastro.")
            owner = Owner(unit.strip(), name)
            owners.append(owner)
            aliases.extend((alias, owner) for alias in (row.get("aliases") or "").split("|") if alias.strip())
    if not owners:
        raise ValueError("O cadastro de proprietários está vazio.")
    return OwnerCatalog(owners, aliases)
