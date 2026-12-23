"""Shared Pydantic base model configuration for jlceda."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class JlcBaseModel(BaseModel):
    """Strict base model forbidding extra fields and validating mutations."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)
