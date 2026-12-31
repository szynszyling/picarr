# SPDX-License-Identifier: GPL-2.0-or-later
"""Match indexed Japanese text by script or dictionary reading."""

import re
from functools import lru_cache
from threading import local

_JAPANESE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff]")
_VOWELS = re.compile(r"ou|oo|uu")
_READERS = local()


def _short_romaji(text):
    return _VOWELS.sub(lambda match: match[0][0], "".join(text.split()))


@lru_cache(maxsize=16_384)
def _readings(text):
    if not hasattr(_READERS, "converter"):
        # Imported on first use so host tools such as the backup need no extras.
        from pykakasi import kakasi

        _READERS.converter = kakasi()
    parts = _READERS.converter.convert(text)
    hiragana = "".join(part["hira"] for part in parts).casefold()
    hepburn = "".join(part["hepburn"] for part in parts).casefold()
    kunrei = "".join(part["kunrei"] for part in parts).casefold()
    return hiragana, hepburn, kunrei


def stored_readings(text):
    """Serialise the readings of indexed text so searches need not derive them."""
    if not _JAPANESE.search(text):
        return ""
    return "\x1f".join(_readings.__wrapped__(text))


def matches(text, query, stored=None):
    """Text and query are already Unicode-normalized and case-folded."""
    if query in text:
        return True
    japanese_text = _JAPANESE.search(text)
    japanese_query = _JAPANESE.search(query)
    if not (japanese_text or japanese_query):
        return False

    if not japanese_text:
        text_hira, *text_romaji = text, text
    else:
        text_hira, *text_romaji = stored.split("\x1f") if stored else _readings(text)
    query_hira, *query_romaji = _readings(query) if japanese_query else (query, query)
    if query_hira and query_hira in text_hira:
        return True
    for needle in query_romaji:
        compact = _short_romaji(needle)
        if compact and any(
            needle in reading or compact in _short_romaji(reading)
            for reading in text_romaji
        ):
            return True
    return False
