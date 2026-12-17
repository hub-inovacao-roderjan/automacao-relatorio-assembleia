import re
from dataclasses import dataclass
from typing import Mapping, Sequence

from .owner_catalog import normalize_name


@dataclass(frozen=True)
class Company:
    code: str
    name: str
    details: tuple[str, ...] = ()
    address: str = ""
    cep: str = ""
    city: str = ""
    state: str = ""
    registration: str = ""


def company_key(name: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", normalize_name(name)))


def name_in_topic(name: str, topic_key: str) -> bool:
    return bool(name) and f" {name} " in f" {topic_key} "


def resolve_company(
    topic: str,
    companies: Sequence[Company],
    aliases: Mapping[str, str] | None = None,
    *,
    code: str | None = None,
) -> Company:
    by_code = {company.code: company for company in companies}
    if code is not None:
        if code not in by_code:
            raise ValueError("Código de condomínio não encontrado no Firebird.")
        return by_code[code]

    topic_key = company_key(topic)
    alias_codes = {
        company_code for name, company_code in (aliases or {}).items()
        if name_in_topic(company_key(name), topic_key)
    }
    if alias_codes - by_code.keys():
        raise ValueError("Um alias do assunto aponta para um código de condomínio inexistente.")

    candidates = []
    for company in companies:
        if alias_codes:
            matched = company.code in alias_codes
        else:
            name = company_key(company.name)
            short_name = re.sub(r"^(?:(?:cond|condominio|edif|edificio|residencial) )+", "", name)
            short_name = re.sub(r" (?:residence|residencial)$", "", short_name)
            matched = name_in_topic(name, topic_key) or (
                len(short_name) >= 4 and name_in_topic(short_name, topic_key)
            )
        if matched:
            candidates.append(company)
    if len(candidates) == 1:
        return candidates[0]
    if candidates:
        options = "; ".join(f"{company.code} — {company.name}" for company in candidates)
        raise ValueError(f"Mais de um condomínio encontrado. Informe --condominio CÓDIGO. Opções: {options}")
    raise ValueError("Condomínio não identificado pelo assunto. Informe --condominio CÓDIGO.")
