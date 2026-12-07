from datetime import datetime
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_OPTIONAL_TEXT_FIELDS = ("contact_name", "email", "phone", "address", "notes")


class _SupplierValidators(BaseModel):
    """Shared normalization rules for supplier input schemas."""

    @field_validator("name", mode="before", check_fields=False)
    @classmethod
    def strip_name(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("name", check_fields=False)
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        if value is None or len(value) < 1:
            raise ValueError("name must contain at least one character")
        return value

    @field_validator(*_OPTIONAL_TEXT_FIELDS, mode="before", check_fields=False)
    @classmethod
    def normalize_optional_text(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip() or None
        return value


class SupplierBase(_SupplierValidators):
    name: str = Field(min_length=1, max_length=200)
    contact_name: str | None = Field(default=None, max_length=200)
    email: str | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=50)
    address: str | None = Field(default=None, max_length=500)
    notes: str | None = Field(default=None, max_length=1000)
    lead_time_days: int = Field(default=7, ge=0, le=365)


class SupplierCreate(SupplierBase):
    """Payload for creating a supplier."""


class SupplierUpdate(_SupplierValidators):
    """Payload for partially updating a supplier; omitted fields stay unchanged."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    contact_name: str | None = Field(default=None, max_length=200)
    email: str | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=50)
    address: str | None = Field(default=None, max_length=500)
    notes: str | None = Field(default=None, max_length=1000)
    lead_time_days: int | None = Field(default=None, ge=0, le=365)

    @model_validator(mode="after")
    def reject_explicit_null_lead_time(self) -> Self:
        """An omitted field stays unchanged, but an explicit null is invalid."""
        if "lead_time_days" in self.model_fields_set and self.lead_time_days is None:
            raise ValueError("lead_time_days cannot be null")
        return self


class SupplierRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    contact_name: str | None
    email: str | None
    phone: str | None
    address: str | None
    notes: str | None
    lead_time_days: int
    product_count: int = 0
    created_at: datetime
    updated_at: datetime


class SupplierBrief(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
