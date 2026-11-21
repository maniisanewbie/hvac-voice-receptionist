from app.core.phone import normalize_e164
from app.telephony.sip import (
    SipHeader,
    called_number,
    caller_number,
    header_values,
    sip_call_id,
    uri_phone_number,
)


def H(name: str, value: str) -> SipHeader:
    return SipHeader(name=name, value=value)


def test_uri_phone_number_name_addr() -> None:
    value = '"Dana" <sip:+15555550123@telnyx.com;transport=tls>;tag=abc'
    assert uri_phone_number(value) == "+15555550123"


def test_uri_phone_number_bare_digits() -> None:
    assert uri_phone_number("sip:15555550123@sip.example.com") == "+15555550123"


def test_uri_phone_number_tel_with_params() -> None:
    assert uri_phone_number("tel:+15555550123;phone-context=example.com") == "+15555550123"


def test_uri_phone_number_proj_id_is_none() -> None:
    assert uri_phone_number("sip:proj_abc123@sip.api.openai.com") is None


def test_uri_phone_number_anonymous_is_none() -> None:
    assert uri_phone_number("sip:anonymous@anonymous.invalid") is None


def test_uri_phone_number_too_short() -> None:
    assert uri_phone_number("sip:+123@host") is None


def test_caller_number_prefers_pai() -> None:
    headers = [
        H("From", '"Spoof" <sip:+19999999999@x.com>'),
        H("P-Asserted-Identity", "<sip:+15555550123@x.com>"),
    ]
    assert caller_number(headers) == "+15555550123"


def test_caller_number_falls_back_to_from() -> None:
    headers = [H("From", "<sip:+15555550123@x.com>;tag=z")]
    assert caller_number(headers) == "+15555550123"


def test_compact_forms() -> None:
    headers = [
        H("f", "<sip:+15555550123@x.com>"),
        H("t", "<sip:+15555550456@x.com>"),
        H("i", "call-123"),
    ]
    assert caller_number(headers) == "+15555550123"
    assert called_number(headers) == "+15555550456"
    assert sip_call_id(headers) == "call-123"


def test_header_names_case_insensitive() -> None:
    headers = [H("FROM", "<sip:+15555550123@x.com>")]
    assert header_values(headers, "from") == ["<sip:+15555550123@x.com>"]
    assert caller_number(headers) == "+15555550123"


def test_to_proj_falls_back_to_p_called_party_id() -> None:
    headers = [
        H("To", "<sip:proj_abc@sip.api.openai.com>"),
        H("P-Called-Party-ID", "<tel:+15555550456>"),
    ]
    assert called_number(headers) == "+15555550456"


def test_normalize_e164_strict_vs_lenient() -> None:
    assert normalize_e164("+1 (555) 555-0101") == "+15555550101"
    assert normalize_e164("15555550101") is None
    assert normalize_e164("15555550101", allow_missing_plus=True) == "+15555550101"
    assert normalize_e164("abc") is None
    assert normalize_e164("+0123456789") is None

