"""RFC 6238 TOTP (HMAC-SHA1, 30 s, 6 digits) with the standard library."""
import base64

from services.auth.app import totp

KEY = b"12345678901234567890"   # the RFC 6238 appendix B key


def test_codes_match_the_rfc_6238_vectors():
    # appendix B lists 8 digits; the 6-digit code is the last six
    assert totp.code(KEY, 59 // 30) == "287082"
    assert totp.code(KEY, 1111111109 // 30) == "081804"
    assert totp.code(KEY, 1111111111 // 30) == "050471"
    assert totp.code(KEY, 1234567890 // 30) == "005924"
    assert totp.code(KEY, 2000000000 // 30) == "279037"


def test_verify_returns_the_step_the_code_belongs_to():
    assert totp.verify(KEY, "287082", now=59) == 1
    assert totp.verify(KEY, "081804", now=1111111109) == 1111111109 // 30


def test_one_step_of_clock_drift_each_way_is_accepted_but_not_two():
    step = 1111111109 // 30
    code = totp.code(KEY, step)
    assert totp.verify(KEY, code, now=(step + 1) * 30 + 3) == step
    assert totp.verify(KEY, code, now=(step - 1) * 30 + 3) == step
    assert totp.verify(KEY, code, now=(step + 2) * 30 + 3) is None


def test_a_step_that_was_used_is_refused_again_but_a_later_one_is_fine():
    step = 1111111109 // 30
    code = totp.code(KEY, step)
    assert totp.verify(KEY, code, now=step * 30, last_step=step) is None
    assert totp.verify(KEY, code, now=step * 30, last_step=step - 1) == step


def test_wrong_and_malformed_codes_are_refused():
    assert totp.verify(KEY, "000000", now=59) is None
    for bad in ("", "12345", "1234567", "abcdef", " 287082x", None):
        assert totp.verify(KEY, bad, now=59) is None


def test_spaces_around_a_code_are_ignored():
    assert totp.verify(KEY, " 287 082 ", now=59) == 1


def test_the_uri_has_the_base32_secret_issuer_and_account():
    uri = totp.uri(KEY, "sandy", issuer="CloudX")
    assert uri.startswith("otpauth://totp/CloudX:sandy?")
    assert "secret=" + base64.b32encode(KEY).decode().rstrip("=") in uri
    assert "issuer=CloudX" in uri and "digits=6" in uri and "period=30" in uri


def test_an_account_with_special_characters_is_quoted():
    assert "a%40b%20c" in totp.uri(KEY, "a@b c", issuer="CloudX")


def test_recovery_codes_are_ten_distinct_and_hash_to_their_stored_form():
    codes = totp.new_recovery_codes()
    assert len(codes) == 10 and len(set(codes)) == 10
    assert all(len(c) == 9 and c[4] == "-" for c in codes)
    assert totp.hash_recovery(codes[0]) == totp.hash_recovery(" " + codes[0].upper() + " ")
    assert totp.hash_recovery(codes[0]) != totp.hash_recovery(codes[1])
