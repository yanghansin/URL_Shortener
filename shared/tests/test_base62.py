import pytest
from shared.base62 import encode, decode


def test_zero():
    assert encode(0) == "0"
    assert decode("0") == 0


def test_round_trip():
    for n in [1, 61, 62, 63, 3843, 3844, 56_800_235_583, 1_000_000_007]:
        assert decode(encode(n)) == n, f"round-trip failed for {n}"


def test_known_values():
    # 62 is the first two-digit base62 number: "10"
    assert encode(62) == "10"
    assert decode("10") == 62


def test_encode_negative_raises():
    with pytest.raises(ValueError):
        encode(-1)


def test_decode_empty_raises():
    with pytest.raises(ValueError):
        decode("")


def test_decode_invalid_char_raises():
    with pytest.raises(ValueError):
        decode("abc!")
