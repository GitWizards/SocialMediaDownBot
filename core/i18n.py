"""
Traduzioni: un file JSON per lingua in /locales (caricati una volta sola con orjson).

Per aggiungere una lingua basta copiare locales/en.json in locales/<codice>.json e tradurlo:
viene rilevata automaticamente da bot e sito.
"""
from __future__ import annotations

from functools import lru_cache

import orjson

from .config import DEFAULT_LANG, LOCALES_DIR

# Ordine dei pulsanti nel selettore lingua
_ORDER = ["it", "en", "es", "pt", "fr", "de", "nl", "pl", "ar"]


@lru_cache(maxsize=1)
def _catalog() -> dict[str, dict]:
    data = {p.stem: orjson.loads(p.read_bytes()) for p in sorted(LOCALES_DIR.glob("*.json"))}
    if DEFAULT_LANG not in data and "en" not in data:
        raise RuntimeError("Nessun file di lingua trovato in locales/")
    return data


def languages() -> list[tuple[str, str, str]]:
    """[(codice, nome, bandiera)] nell'ordine di visualizzazione."""
    cat = _catalog()
    codes = [c for c in _ORDER if c in cat] + sorted(c for c in cat if c not in _ORDER)
    return [(c, cat[c]["_meta"]["name"], cat[c]["_meta"]["flag"]) for c in codes]


def supported(code: str | None) -> bool:
    return bool(code) and code in _catalog()


def normalize(code: str | None) -> str:
    """'pt-br' → 'pt', 'en_US' → 'en', sconosciuta → default."""
    if not code:
        return DEFAULT_LANG
    base = code.lower().replace("_", "-").split("-")[0]
    return base if base in _catalog() else DEFAULT_LANG


def direction(lang: str) -> str:
    return _catalog().get(normalize(lang), {}).get("_meta", {}).get("dir", "ltr")


def lang_name(lang: str) -> str:
    meta = _catalog()[normalize(lang)]["_meta"]
    return f"{meta['flag']} {meta['name']}"


def t(lang: str, key: str, **kwargs) -> str:
    """
    t("it", "bot.welcome", platforms=...) — fallback automatico su inglese
    e poi sulla chiave stessa, così una traduzione mancante non rompe nulla.
    """
    cat = _catalog()
    section, _, name = key.partition(".")
    for code in (normalize(lang), DEFAULT_LANG, "en"):
        value = cat.get(code, {}).get(section, {}).get(name)
        if value is not None:
            if isinstance(value, str) and kwargs:
                try:
                    return value.format(**kwargs)
                except (KeyError, IndexError):
                    return value
            return value
    return key


def section(lang: str, name: str) -> dict:
    """Intera sezione (es. 'web') con fallback chiave per chiave sull'inglese."""
    cat = _catalog()
    base = dict(cat.get("en", {}).get(name, {}))
    base.update(cat.get(DEFAULT_LANG, {}).get(name, {}))
    base.update(cat.get(normalize(lang), {}).get(name, {}))
    return base


# ─── Scelta automatica della lingua (browser → posizione → inglese) ─────────

COUNTRY_LANG: dict[str, str] = {
    **dict.fromkeys(["IT", "SM", "VA"], "it"),
    **dict.fromkeys(["ES", "MX", "AR", "CO", "CL", "PE", "VE", "EC", "GT", "CU", "BO", "DO", "HN", "PY", "SV",
                     "NI", "CR", "PA", "UY", "PR", "GQ"], "es"),
    **dict.fromkeys(["PT", "BR", "AO", "MZ", "CV", "GW", "ST", "TL"], "pt"),
    **dict.fromkeys(["FR", "MC", "LU", "SN", "CI", "CM", "ML", "BF", "NE", "TG", "BJ", "GA", "CG", "CD", "MG",
                     "HT", "GN", "RE", "GP", "MQ", "PF", "NC"], "fr"),
    **dict.fromkeys(["DE", "AT", "LI", "CH"], "de"),
    **dict.fromkeys(["NL", "BE", "SR", "AW", "CW"], "nl"),
    "PL": "pl",
    **dict.fromkeys(["SA", "AE", "EG", "MA", "DZ", "TN", "IQ", "JO", "KW", "QA", "BH", "OM", "LB", "SY", "YE",
                     "LY", "SD", "PS", "MR"], "ar"),
}


def browser_lang(accepted: list[str]) -> str | None:
    """Prima lingua supportata tra quelle del browser, in ordine di preferenza ('pt-BR' → 'pt')."""
    for code in accepted:
        base = (code or "").lower().replace("_", "-").split("-")[0]
        if base and base != "*" and supported(base):
            return base
    return None


def pick_lang(accepted: list[str], country: str | None = None, fallback: str = "en") -> str:
    """Browser prima di tutto (è la lingua che la persona legge); se nessuna è supportata, il paese."""
    return browser_lang(accepted) or COUNTRY_LANG.get((country or "").upper()) or fallback
