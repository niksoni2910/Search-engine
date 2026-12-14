"""Is a page in English? A cheap check with no extra packages: compare how
often common English words appear against common words of other European
languages, and how much of the text is in a non-Latin script."""
from __future__ import annotations

import re

_EN = set("""the and of to in is for on that with as by from at are was be has have it this an will its
after over into about new more says said than their which who also not but been were how what why
could would should may can our your they he she we his her up out""".split())
# German, French, Spanish, Italian, Portuguese, Dutch, Indonesian/Malay function words that are
# not also English words.
_OTHER = set("""der das und nach dem mit ist nicht auf für zu ein eine noch heute wieder bei von im sich auch
wie oder aus wird sind werden einen einem diese über les et une est pour dans du pas sur au qui avec
sont ces aux leur los las y por con para una que del las como más pero sus fue sobre entre também
não uma pelo pela nos são della nel per che gli sono alla delle degli het een niet ook voor zijn
worden naar
yang dan dengan untuk dari pada akan tidak dalam adalah atau juga sudah karena oleh sebagai lebih harga
naik turun menjadi tahun ini itu bisa masih kini selisih menguat melemah""".split())   # last two lines: Indonesian/Malay
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)
_UMLAUT = re.compile(r"[äöüßÄÖÜ]")
_DEVANAGARI = re.compile(r"[ऀ-ॿ]")


def problem(title: str, text: str = "", allow_devanagari: bool = False) -> str | None:
    """Reason string when the headline/page is not in English, else None."""
    sample = f"{title} {text[:8000]}"
    letters = [ch for ch in sample if ch.isalpha()]
    if letters:
        non_latin = sum(1 for ch in letters if ord(ch) > 0x24F)
        if non_latin / len(letters) > 0.3:
            devanagari = len(_DEVANAGARI.findall(sample))
            if allow_devanagari and devanagari / len(letters) > 0.3:
                return None
            return "not in English (non-Latin script)"
    words = [w.lower() for w in _WORD.findall(sample)]
    en = sum(1 for w in words if w in _EN)
    other = sum(1 for w in words if w in _OTHER)
    if other >= 2 and other > 2 * en:
        return "not in English"
    # Very short headlines: a German-looking one with no English word at all.
    if len(words) <= 6 and en == 0 and _UMLAUT.search(title) and not text.strip():
        return "not in English"
    return None
