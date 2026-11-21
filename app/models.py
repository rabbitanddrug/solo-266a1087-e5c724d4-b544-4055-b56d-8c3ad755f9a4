"""Request schemas.

Only strict, explicitly non-negative integers are accepted for household
counts: JSON ``3.5``, ``true`` or ``"3"`` are all rejected rather than being
silently coerced.
"""

from __future__ import annotations

import re
from typing import Annotated

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StringConstraints,
    field_validator,
    model_validator,
)

MAX_DIMENSION = 8
QUARTER_PATTERN = re.compile(r"^\d{4}Q[1-4]$")

Count = Annotated[StrictInt, Field(ge=0)]

# Enterprise numbers are stable for the whole calendar year.  They are kept as
# strings (leading zeroes matter) but an integer from a JSON client is accepted
# and normalised.
EnterpriseNumber = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)
]
LabelName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)
]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CellRef(StrictModel):
    """A cell, accepted either as ``[row, col]`` or ``{"row": r, "col": c}``.

    The object form is what the suppression-advice endpoint returns, so its
    output can be fed straight back into the mask endpoint.
    """

    row: StrictInt = Field(ge=0, le=MAX_DIMENSION - 1)
    col: StrictInt = Field(ge=0, le=MAX_DIMENSION - 1)

    @model_validator(mode="before")
    @classmethod
    def _accept_pair(cls, value):
        if isinstance(value, (list, tuple)):
            if len(value) != 2:
                raise ValueError("a cell pair must have exactly two entries")
            return {"row": value[0], "col": value[1]}
        return value


class NamedTotal(StrictModel):
    name: str = Field(min_length=1, max_length=64)
    total: Count


class TotalsRegistration(StrictModel):
    districts: list[NamedTotal] = Field(min_length=1, max_length=MAX_DIMENSION)
    industries: list[NamedTotal] = Field(min_length=1, max_length=MAX_DIMENSION)

    @field_validator("districts", "industries")
    @classmethod
    def names_unique(cls, items: list[NamedTotal]) -> list[NamedTotal]:
        names = [item.name.strip() for item in items]
        if len(set(names)) != len(names):
            raise ValueError("names must be unique within their axis")
        for item in items:
            item.name = item.name.strip()
        return items


class DetailSubmission(StrictModel):
    values: list[list[Count]]
    must_public: list[CellRef] = Field(default_factory=list, max_length=64)
    expected_version: StrictInt | None = Field(default=None, ge=1)


class MaskSubmission(StrictModel):
    cells: list[CellRef] = Field(default_factory=list, max_length=64)
    detail_version: StrictInt | None = Field(default=None, ge=1)


class SuggestionRequest(StrictModel):
    detail_version: StrictInt | None = Field(default=None, ge=1)
    cells: list[CellRef] | None = Field(default=None, max_length=64)


class PublishRequest(StrictModel):
    detail_version: StrictInt | None = Field(default=None, ge=1)
    mask_version: StrictInt | None = Field(default=None, ge=1)


class RosterEntry(StrictModel):
    """One enterprise in a quarterly roster.

    ``enterprise_no`` is the number that is stable for the whole calendar
    year.  Strings are kept verbatim (apart from outer whitespace) because
    leading zeroes are significant; a bare JSON integer is accepted and
    converted.  ``district`` and ``industry`` must name one of the labels
    registered for the quarter.

    Unknown extra keys are ignored: a roster row is a plain spreadsheet-like
    record and extra columns must not make an otherwise valid batch fail.
    """

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    enterprise_no: EnterpriseNumber = Field(
        validation_alias=AliasChoices(
            "enterprise_no", "enterprise_number", "enterprise_id",
            "enterprise_code", "enterprise", "no", "id", "code",
            "企业号", "企业编号", "企业代码",
        ),
    )
    district: LabelName = Field(
        validation_alias=AliasChoices("district", "district_name", "county",
                                      "area", "region", "区县", "地区"),
    )
    industry: LabelName = Field(
        validation_alias=AliasChoices("industry", "industry_name", "sector",
                                      "trade", "行业"),
    )

    @field_validator("enterprise_no", mode="before")
    @classmethod
    def _normalise_number(cls, value):
        if isinstance(value, bool):
            raise ValueError("an enterprise number cannot be a boolean")
        if isinstance(value, int):
            return str(value)
        return value

    @field_validator("district", "industry", mode="before")
    @classmethod
    def _normalise_name(cls, value):
        if isinstance(value, dict):
            if "name" in value:
                return value["name"]
            raise ValueError("a district/industry must be a name or an object "
                             "with a 'name' field")
        return value


class RosterSubmission(StrictModel):
    """A complete roster batch for one detail version of a quarter.

    ``detail_version`` names the detail version the batch was reconciled
    against ("注明明细版号").  The service compares it with the state at save
    time; a batch for any other version is rejected and the previous roster
    stays untouched.

    A bare JSON list of entries is *not* accepted: the detail version is part
    of the submission contract.
    """

    detail_version: StrictInt = Field(
        ge=1,
        validation_alias=AliasChoices("detail_version", "version",
                                      "detail_version_no"),
    )
    entries: list[RosterEntry] = Field(
        min_length=0, max_length=100_000,
        validation_alias=AliasChoices("entries", "rows", "enterprises",
                                      "items", "roster"),
    )


class ReviewRequest(StrictModel):
    enterprise_nos: list[EnterpriseNumber] = Field(
        default_factory=list, max_length=100_000,
        validation_alias=AliasChoices("enterprise_nos", "enterprise_no",
                                      "enterprises", "enterprise_numbers"),
    )
    district: LabelName | None = None
    industry: LabelName | None = None
    classification: str | None = Field(default=None, max_length=16)

    @model_validator(mode="before")
    @classmethod
    def _accept_single_or_string(cls, value):
        if isinstance(value, (str, int)):
            return {"enterprise_nos": [value]}
        if isinstance(value, (list, tuple)):
            return {"enterprise_nos": list(value)}
        if isinstance(value, dict):
            value = dict(value)
            for key in ("enterprise_nos", "enterprise_no", "enterprises",
                        "enterprise_numbers"):
                if isinstance(value.get(key), (str, int)):
                    value[key] = [value[key]]
        return value

    @field_validator("enterprise_nos", mode="before")
    @classmethod
    def _normalise_numbers(cls, value):
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            value = [value]
        if isinstance(value, (list, tuple)):
            return [str(item).strip() if isinstance(item, int) else item
                    for item in value]
        return value


class TokenRequest(StrictModel):
    label: str = Field(min_length=1, max_length=64)
