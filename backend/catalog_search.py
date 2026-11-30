"""Approximate the database search for the development fixture store."""
import re
import unicodedata


def _words(text):
    normalized = unicodedata.normalize("NFKD", (text or "").casefold())
    return re.findall(r"[^\W_]+", "".join(c for c in normalized if not unicodedata.combining(c)))


def _trigrams(word):
    padded = f"  {word} "
    return {padded[i:i + 3] for i in range(len(padded) - 2)}


def _similarity(a, b):
    a, b = _trigrams(a), _trigrams(b)
    return len(a & b) / len(a | b)


def search_score(item, query):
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
