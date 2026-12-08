"""Unit tests for verification code delivery and URL detection."""

from app.nlp.url_extraction import extract_url_from_query
from app.services.email_service import EmailService


def _email_service(user: str, password: str) -> EmailService:
    service = EmailService()
    service.smtp_user = user
    service.smtp_password = password
    return service


def test_verification_code_returned_only_without_smtp():
    no_smtp = _email_service("", "")
    assert not no_smtp.enabled
    assert no_smtp.delivery("123456") == {"email_sent": False, "code": "123456"}

    with_smtp = _email_service("me@example.com", "app-password")
    assert with_smtp.enabled
    assert with_smtp.delivery("123456") == {"email_sent": True, "code": None}


def test_half_configured_smtp_counts_as_disabled():
    assert not _email_service("me@example.com", "").enabled
    assert not _email_service("", "app-password").enabled


def test_url_extraction_detects_urls():
    cases = [
        ("Go to www.Example.com and login", "https://www.example.com"),
        ("Visit https://api.example.com/v1/users", "https://api.example.com/v1/users"),
        ("call api.shop.io/orders, please", "https://api.shop.io/orders"),
    ]
    for query, expected in cases:
        _, normalized = extract_url_from_query(query)
        assert normalized == expected


def test_url_extraction_ignores_emails_and_decimals():
    for query in (
        "authenticate with email dana@shop.io and password Passw0rd",
        "cancel order 8820.5 now",
        "log me in",
        "",
    ):
        assert extract_url_from_query(query) == (None, None)
