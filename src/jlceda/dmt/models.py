"""Document Management Tool (DMT) domain models."""

from __future__ import annotations

from typing import Any

from pydantic import Field, field_validator

from jlceda.core.errors import ValidationError
from jlceda.core.models import JlcBaseModel
from jlceda.core.units import Unit
from jlceda.core.validation import require_non_empty_str, require_uuid


class DMT_Folder(JlcBaseModel):
    """Project explorer folder node."""

    uuid: str = Field(default_factory=require_uuid)
    name: str
    parent_uuid: str | None = None

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return require_non_empty_str(value, "name")


class DMT_SchematicPage(JlcBaseModel):
    """Single sheet page inside a DMT_Schematic."""

    uuid: str = Field(default_factory=require_uuid)
    name: str
    sheet_number: int
    document_data: dict[str, Any] = Field(default_factory=dict)

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return require_non_empty_str(value, "name")

    @field_validator("sheet_number", mode="before")
    @classmethod
    def _validate_sheet_number(cls, value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValidationError(
                f"sheet_number must be an integer >= 1, got {value!r}"
            )
        return value


class DMT_Schematic(JlcBaseModel):
    """Logical multi-sheet schematic container."""

    uuid: str = Field(default_factory=require_uuid)
    name: str
    folder_uuid: str | None = None
    pages: list[DMT_SchematicPage] = Field(default_factory=list)

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return require_non_empty_str(value, "name")


class DMT_Board(JlcBaseModel):
    """PCB board document entry in a project."""

    uuid: str = Field(default_factory=require_uuid)
    name: str
    schematic_uuid: str | None = None
    folder_uuid: str | None = None
    document_data: dict[str, Any] = Field(default_factory=dict)

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return require_non_empty_str(value, "name")


class DMT_ProjectInfo(JlcBaseModel):
    """Top-level EasyEDA Pro (.epro) project manifest and document tree."""

    uuid: str = Field(default_factory=require_uuid)
    name: str
    description: str = ""
    unit: Unit = Unit.MM
    version: str = "1.0"
    folders: list[DMT_Folder] = Field(default_factory=list)
    schematics: list[DMT_Schematic] = Field(default_factory=list)
    boards: list[DMT_Board] = Field(default_factory=list)
    libraries: dict[str, Any] = Field(default_factory=dict)
    native_metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return require_non_empty_str(value, "name")
