"""Remove card numbers and passwords from a customer's text before it is saved."""

__all__ = ["maskSecrets"]

import re

REMOVED = "[removed]"

_CARD = re.compile(r"(?<![\w-])\d(?:[ -]?\d){12,18}(?![\w-])")
# user:password@host in a connection address; the password runs to the last @ before a slash or space
_ADDRESS = re.compile(r"(\b[a-z][a-z0-9+.-]*://[^\s:/@]*:)[^\s/]+(@)", re.IGNORECASE)
_NAMED = re.compile(
    r"""(?<![a-z])(pass(?:word|code|phrase|wd)?|pwd|otp|pin|cvv|cvc|secret|api[ _-]?key|token)(["']?)"""
    r"""([ \t]*(?:[:=]|is[ \t]*[:=]|is(?=[ \t]))[ \t]*)(\[removed\]|"[^"\n]*"|'[^'\n]*'|\S+)""",
    re.IGNORECASE,
)


def _isCard(digits: str) -> bool:
    """The checksum every card number passes; most order and phone numbers do not."""
    total = 0
    for index, digit in enumerate(reversed(digits)):
        value = int(digit) * (2 if index % 2 else 1)
        total += value - 9 if value > 9 else value
    return total % 10 == 0


def _maskCard(match: re.Match) -> str:
    return REMOVED if _isCard(re.sub(r"\D", "", match.group())) else match.group()


def _maskNamed(match: re.Match) -> str:
    name, quote, separator, value = match.groups()
    # "my password is not working" is a sentence; "my password is Hunter2" is a password
    if not re.search(r"[:=]", separator) and not re.search(r"[\d!@#$%^&*_+=]", value.rstrip(".,;:!?)")):
        return match.group()
    return f"{name}{quote}{separator}{REMOVED}"


def maskSecrets(text: str) -> str:
    text = _ADDRESS.sub(rf"\g<1>{REMOVED}\g<2>", text)
    text = _NAMED.sub(_maskNamed, text)
    return _CARD.sub(_maskCard, text)
