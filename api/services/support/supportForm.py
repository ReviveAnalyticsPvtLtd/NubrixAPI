"""Check a contact form and shape it for the support tables."""

__all__ = ["InvalidForm", "SupportForm", "UNREADABLE", "parseForm"]

import json
import re
from datetime import date
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ValidationError, field_validator, model_validator

from api.services.support.catalog import AREAS, BILLING, CHARTS, IMPORTS, OTHER, PROJECT_TOPICS, SOURCES, TOPICS
from api.services.support.masking import maskSecrets

_ONE_LINE = {"name": 80, "request": 150, "importSourceOther": 100, "chartQuestion": 500, "paymentId": 60, "appVersion": 50}
_LABELS = {"name": "Your name", "request": "Your request", "importSourceOther": "The file type or source",
           "chartQuestion": "Your question", "paymentId": "The payment ID", "appVersion": "The app version"}

UNREADABLE = "The form could not be read. Please try again."


class InvalidForm(Exception):
    """The form cannot be accepted; the text is shown to the user."""


def _storable(text: str) -> str:
    """Without the characters PostgreSQL cannot store: NUL and half of a surrogate pair."""
    return text.replace("\x00", "").encode("utf-8", "ignore").decode("utf-8").strip()


class SupportForm(BaseModel):
    submissionId: UUID
    kind: Literal["help", "feature_request"]
    name: str | None = None
    description: str | None = None
    topic: str | None = None
    issue: str | None = None
    blocking: bool | None = None
    projectId: str | None = None
    importSource: str | None = None
    importSourceOther: str | None = None
    chartQuestion: str | None = None
    paymentDate: date | None = None
    paymentId: str | None = None
    area: str | None = None
    request: str | None = None
    page: str | None = None
    appVersion: str | None = None

    @field_validator("*", mode="before")
    @classmethod
    def _blankIsMissing(cls, value):
        return _storable(value) or None if isinstance(value, str) else value

    @field_validator(*_ONE_LINE)
    @classmethod
    def _oneLine(cls, value, info):
        if value is None:
            return None
        value = " ".join(value.split())
        if len(value) > _ONE_LINE[info.field_name]:
            raise ValueError(f"{_LABELS[info.field_name]} can be at most {_ONE_LINE[info.field_name]} characters.")
        return maskSecrets(value)

    @field_validator("page")
    @classmethod
    def _pathOnly(cls, value):
        # an address can carry a sign-in token after the ? or #
        return urlsplit(value).path[:200] or None if value else None

    @model_validator(mode="after")
    def _belongsTogether(self):
        if not self.name:
            raise ValueError("Enter your name.")
        if len(self.description or "") < 20:
            raise ValueError("Add a little more detail (at least 20 characters).")
        if len(self.description) > 2000:
            raise ValueError("The description can be at most 2,000 characters.")
        self.description = maskSecrets(self.description)
        if self.kind == "feature_request":
            if self.area not in AREAS:
                raise ValueError("Choose which part of Nubrix this is about.")
            if not self.request:
                raise ValueError("Enter what you'd like.")
            return self
        if self.topic not in TOPICS:
            raise ValueError("Choose a topic from the list.")
        if self.topic == OTHER:
            self.issue = OTHER
        elif self.issue != OTHER and self.issue not in TOPICS[self.topic]:
            raise ValueError("Choose the closest issue.")
        if self.blocking is None:
            raise ValueError("Tell us whether this is stopping your work.")
        if self.topic == IMPORTS:
            if self.importSource not in SOURCES:
                raise ValueError("Choose where the data is from.")
            if self.importSource == "Other" and not self.importSourceOther:
                raise ValueError("Enter the file type or source.")
        return self

    @property
    def project(self) -> str | None:
        """The project the form names; the form offers it for the product topics only."""
        return self.projectId if self.kind == "help" and self.topic in PROJECT_TOPICS else None

    @property
    def subject(self) -> str:
        return self.request if self.kind == "feature_request" else f"{self.topic}: {self.issue}"

    def answers(self) -> dict:
        """The answers of the chosen topic. Fields left over from a topic the user switched away from are dropped."""
        extras = {
            IMPORTS: {"importSource": self.importSource,
                      "importSourceOther": self.importSourceOther if self.importSource == "Other" else None},
            CHARTS: {"chartQuestion": self.chartQuestion},
            BILLING: {"paymentDate": self.paymentDate and self.paymentDate.isoformat(), "paymentId": self.paymentId},
        }
        chosen = {"request": self.request} if self.kind == "feature_request" else extras.get(self.topic, {})
        given = {**chosen, "page": self.page, "appVersion": self.appVersion}
        return {name: value for name, value in given.items() if value is not None}


def parseForm(raw: str) -> SupportForm:
    """Read the form's JSON, or raise InvalidForm with the first problem in words the user can act on."""
    try:
        return SupportForm.model_validate(json.loads(raw))
    except ValidationError as e:
        first = e.errors(include_url=False, include_input=False)[0]
        if first["type"] == "value_error":
            raise InvalidForm(str(first["ctx"]["error"])) from None
        field = re.sub(r"\W", "", str(first["loc"][0])) if first["loc"] else ""
        raise InvalidForm(f"Please check the form and try again ({field})." if field
                          else UNREADABLE) from None
    except (ValueError, RecursionError):
        raise InvalidForm(UNREADABLE) from None
