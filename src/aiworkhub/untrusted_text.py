"""Sanitise and fence retrieved text before it reaches a model prompt.

KB rows, AI Memory rows, session state and Source Graph excerpts are often
pasted from hosted-project reports, so they are *data* that may carry prompt
injection.  This stdlib-only module is the single owner of three defences:

* :func:`strip_invisible` removes characters a reader cannot see but a model
  still tokenises: Unicode category ``Cc`` (except ``\\n``, ``\\t``, ``\\r``),
  every ``Cf`` (bidi overrides U+202A-202E / U+2066-2069, zero-width
  U+200B-200F / U+2060 / U+FEFF, tag characters U+E0000-E007F), lone
  surrogates (``Cs``) and variation selectors (category ``Mn``, so removed by
  explicit range).  Safe for code: it never rewrites a visible character.
* :func:`sanitize_prose` additionally applies NFKC (full-width lookalikes fold
  to ASCII) and folds Cyrillic/Greek homoglyphs to ASCII only inside a word
  that also contains an ASCII Latin letter -- so real Russian, Greek or
  Georgian prose is left untouched.
* :func:`fence` wraps text between BEGIN/END lines that carry a per-call
  random nonce the payload cannot reproduce (it never sees the nonce first).

:func:`sanitize_value` walks parsed JSON leaves.  Sanitise parsed values, never
serialised JSON text: NFKC on JSON text can turn a full-width quote (U+FF02)
into a structural ``"``.
"""

from __future__ import annotations

import re
import secrets
import unicodedata
from typing import Any

BEGIN_MARKER = "BEGIN_UNTRUSTED_PROJECT_EVIDENCE"
END_MARKER = "END_UNTRUSTED_PROJECT_EVIDENCE"
NONCE_BYTES = 16
MAX_NONCE_ATTEMPTS = 8

_KEPT_CONTROLS = frozenset("\n\t\r")
_STRIPPED_CATEGORIES = frozenset({"Cc", "Cf", "Cs"})
# Variation selectors are category Mn, so the category test alone misses them.
_VARIATION_SELECTOR_RANGES = ((0xFE00, 0xFE0F), (0xE0100, 0xE01EF))

# Cyrillic/Greek letters that render like ASCII Latin letters.  Applied only to
# a word that also contains an ASCII Latin letter (a mixed-script word is the
# homoglyph-spoofing signature; single-script prose is never rewritten).
_LOOKALIKE_TO_ASCII = str.maketrans({
    # Cyrillic lower case
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c",
    "у": "y", "х": "x", "і": "i", "ј": "j", "ѕ": "s",
    "ԁ": "d", "ԛ": "q", "ԝ": "w", "һ": "h", "ӏ": "l",
    # Cyrillic upper case
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M",
    "Н": "H", "О": "O", "Р": "P", "С": "C", "Т": "T",
    "Х": "X", "У": "Y", "І": "I", "Ј": "J", "Ѕ": "S",
    # Greek lower case
    "ο": "o", "ν": "v", "ρ": "p", "ι": "i", "κ": "k",
    "υ": "u", "α": "a",
    # Greek upper case
    "Α": "A", "Β": "B", "Ε": "E", "Ζ": "Z", "Η": "H",
    "Ι": "I", "Κ": "K", "Μ": "M", "Ν": "N", "Ο": "O",
    "Ρ": "P", "Τ": "T", "Υ": "Y", "Χ": "X",
})
_WORD = re.compile(r"\w+")
_ASCII_LATIN = re.compile(r"[A-Za-z]")


class UntrustedTextError(ValueError):
    """A named refusal from the fence (never a silent fallback)."""


def _is_invisible(char: str) -> bool:
    if char in _KEPT_CONTROLS:
        return False
    if unicodedata.category(char) in _STRIPPED_CATEGORIES:
        return True
    code = ord(char)
    return any(low <= code <= high for low, high in _VARIATION_SELECTOR_RANGES)


def strip_invisible(text: str) -> str:
    """Remove control/format/bidi/zero-width/tag characters and variation selectors."""

    return "".join(char for char in text if not _is_invisible(char))


def _fold_mixed_word(match: re.Match[str]) -> str:
    word = match.group(0)
    if word.isascii() or not _ASCII_LATIN.search(word):
        return word
    return word.translate(_LOOKALIKE_TO_ASCII)


def sanitize_prose(text: str) -> str:
    """strip_invisible + NFKC + mixed-script lookalike folding (prose only)."""

    normalized = unicodedata.normalize("NFKC", strip_invisible(text))
    # NFKC never emits a format character today; strip again so that stays
    # true whatever a future Unicode table decides.
    return _WORD.sub(_fold_mixed_word, strip_invisible(normalized))


def sanitize_value(value: Any, *, prose: bool) -> Any:
    """Return ``value`` with every string leaf sanitised.

    ``prose=True`` applies :func:`sanitize_prose` to string leaves; otherwise
    only :func:`strip_invisible` (code excerpts keep every visible byte).
    Dict keys get :func:`strip_invisible` only: NFKC could make two distinct
    keys collide.  Non-string scalars pass through unchanged.
    """

    if isinstance(value, str):
        return sanitize_prose(value) if prose else strip_invisible(value)
    if isinstance(value, dict):
        return {
            (strip_invisible(key) if isinstance(key, str) else key): sanitize_value(item, prose=prose)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [sanitize_value(item, prose=prose) for item in value]
    return value


def fence(text: str) -> tuple[str, str]:
    """Wrap ``text`` between BEGIN/END lines carrying a fresh per-call nonce.

    The nonce is drawn after the text exists, so the text cannot contain it;
    a (practically impossible) collision draws again, and after
    ``MAX_NONCE_ATTEMPTS`` collisions the fence refuses by name.
    """

    for _attempt in range(MAX_NONCE_ATTEMPTS):
        nonce = secrets.token_hex(NONCE_BYTES)
        if nonce not in text:
            fenced = (
                f"{BEGIN_MARKER} nonce={nonce}\n"
                f"{text}\n"
                f"{END_MARKER} nonce={nonce}"
            )
            return fenced, nonce
    raise UntrustedTextError(f"fence_nonce_collision:{MAX_NONCE_ATTEMPTS}")
