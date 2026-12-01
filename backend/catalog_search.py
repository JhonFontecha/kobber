"""Approximate the database search for the development fixture store."""
import re
import unicodedata


def _normalize(text):
    normalized = unicodedata.normalize("NFKD", str(text if text is not None else "").strip().casefold())
    return "".join(c for c in normalized if not unicodedata.combining(c))


def _words(text):
    return re.findall(r"[^\W_]+", _normalize(text))


def _identifier_score(value, query):
    value = _normalize(value)
    if query and value == query:
        return 3
    if len(query) >= 2:
        if value.startswith(query):
            return 2
        if query in value:
            return 1
    return 0


def _trigrams(word):
    padded = f"  {word} "
    return {padded[i:i + 3] for i in range(len(padded) - 2)}


def _similarity(a, b):
    a, b = _trigrams(a), _trigrams(b)
    return len(a & b) / len(a | b)


def _text_score(item, query):
    tokens = _words(query)
    terms = set(tokens)
    primary = _words(item["nombre"])
    for variant in item["variantes"]:
        primary.extend(_words(variant["clave"]))
    secondary = [word for key in ("marca", "categoria", "categoria_ml") for word in _words(item[key])]
    weights = {word: weight for words, weight in ((secondary, 2), (primary, 4)) for word in words}
    if terms and terms <= weights.keys():
        short = set(_words(item["descripcion"]))
        for variant in item["variantes"]:
            short.update(_words(variant["descripcion_corta"]))
        return sum(weights[word] for word in terms) + len(terms & short), 0
    if len(tokens) == 1:
        term = tokens[0]
        if len(term) >= 4:
            return 0, max((_similarity(term, word) for word in primary), default=0)
    return 0, 0


def search_score(item, query):
    needle = _normalize(query)
    matches = (
        (max(_identifier_score(v.get("codigo"), needle), _identifier_score(v.get("clave"), needle)), v["id"])
        for v in item["variantes"]
    )
    identifier, variant_id = min(matches, key=lambda match: (-match[0], str(match[1])), default=(0, None))
    fts, typo = _text_score(item, query)
    return (identifier, fts, typo), variant_id if identifier else None
