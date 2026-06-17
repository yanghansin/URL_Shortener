"""
Base62 encoding/decoding for short code generation.

Alphabet ordering (0-9 A-Z a-z) is stable — changing it would invalidate
all existing short codes in the database.
"""

_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_BASE = len(_ALPHABET)  # 62
_CHAR_TO_VALUE = {ch: i for i, ch in enumerate(_ALPHABET)}


def encode(n: int) -> str:
    """Encode a non-negative integer to a base62 string."""
    if n < 0:
        raise ValueError(f"base62.encode requires a non-negative integer, got {n}")
    if n == 0:
        return _ALPHABET[0]
    digits: list[str] = []
    while n:
        n, remainder = divmod(n, _BASE)
        digits.append(_ALPHABET[remainder])
    return "".join(reversed(digits))


def decode(s: str) -> int:
    """Decode a base62 string back to an integer."""
    if not s:
        raise ValueError("base62.decode requires a non-empty string")
    value = 0
    for ch in s:
        if ch not in _CHAR_TO_VALUE:
            raise ValueError(f"base62.decode: invalid character {ch!r}")
        value = value * _BASE + _CHAR_TO_VALUE[ch]
    return value
