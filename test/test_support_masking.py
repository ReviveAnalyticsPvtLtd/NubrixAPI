"""Card numbers and passwords never reach the support tables; ordinary text stays as written."""
import pytest

from api.services.support.masking import maskSecrets


@pytest.mark.parametrize("text,expected", [
    ("Card 4111 1111 1111 1111 was charged", "Card [removed] was charged"),
    ("4111-1111-1111-1111", "[removed]"),
    ("amex 378282246310005.", "amex [removed]."),
    ("password: hunter2", "password: [removed]"),
    ("Password = 'two words here' ok", "Password = [removed] ok"),
    ("my password is Hunter2!", "my password is [removed]"),
    ("password is: abc", "password is: [removed]"),
    ("DB_PASSWORD=abc", "DB_PASSWORD=[removed]"),
    ('{"password": "abc", "port": 5432}', '{"password": [removed], "port": 5432}'),
    ("otp: 123456", "otp: [removed]"),
    ("api key: sk-abc", "api key: [removed]"),
    ("postgres://user:secret@db.example.test:5432/sales", "postgres://user:[removed]@db.example.test:5432/sales"),
    ("mysql://user:p@ss@db.example.test/sales", "mysql://user:[removed]@db.example.test/sales"),
    ("mongodb+srv://u:s3cret@cluster.example.test", "mongodb+srv://u:[removed]@cluster.example.test"),
])
def test_secrets_are_removed(text, expected):
    assert maskSecrets(text) == expected
    assert maskSecrets(maskSecrets(text)) == expected


@pytest.mark.parametrize("text", [
    "My password is not working.",
    "my password is wrong!",
    "The token is invalid",
    "Payment pay_4111111111111111 failed",
    "Order 1234567890123456 is missing",
    "Call me on +91 98765 43210",
    "The compass: it points north",
    "Password:\nI never got the email",
    "See https://example.test:8080/path?mail=a@example.test",
    "Totals are 1,250.00 and 3,400.50 for 2026-12-01",
    "",
])
def test_ordinary_text_stays(text):
    assert maskSecrets(text) == text
