from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from .config import RESERVED_PREFIXES, SCHEMA_VERSION

ParameterType = Literal["string", "number", "boolean"]
ExtractMode = Literal["model", "span", "text"]
_PREFIX_PATTERN = re.compile(r"[a-z0-9_-]+")


class ParameterSpec(BaseModel):
    type: ParameterType = "string"
    description: str = ""
    required: bool = False
    enum: list[str] | None = None
    extract: ExtractMode = "model"

    @field_validator("enum")
    @classmethod
    def _validate_enum(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if not value:
            raise ValueError("enum must not be empty")
        if len(value) != len({item.casefold() for item in value}):
            raise ValueError("enum values must be unique")
        return value

    @model_validator(mode="after")
    def _validate_text(self) -> ParameterSpec:
        if self.extract == "text" and (self.type != "string" or self.enum is not None):
            raise ValueError("a text parameter must be a plain string")
        return self

    @property
    def decision_extractable(self) -> bool:
        return self.enum is not None or self.extract == "span"


class CommandSpec(BaseModel):
    name: str
    description: str = ""
    examples: list[str] = Field(default_factory=list)
    usage: str | None = None
    confirm: bool = False
    parameters: dict[str, ParameterSpec] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("command name must not be empty")
        return value

    @model_validator(mode="after")
    def _validate_parameters(self) -> CommandSpec:
        if sum(spec.extract == "text" for spec in self.parameters.values()) > 1:
            raise ValueError("a command can have only one text parameter")
        return self

    @property
    def text_parameter(self) -> str | None:
        for name, spec in self.parameters.items():
            if spec.extract == "text":
                return name
        return None

    @property
    def model_parameters(self) -> dict[str, ParameterSpec]:
        return {n: spec for n, spec in self.parameters.items() if spec.extract != "text"}

    @property
    def decision_routable(self) -> bool:
        return all(spec.decision_extractable for spec in self.model_parameters.values())


class Capability(BaseModel):
    schema_version: int = SCHEMA_VERSION
    service_id: str
    prefix: str
    display_name: str | None = None
    help: str | None = None
    commands: list[CommandSpec] = Field(default_factory=list)
    answers: bool = False

    @field_validator("service_id")
    @classmethod
    def _validate_service_id(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("service_id must not be empty")
        return value

    @field_validator("prefix")
    @classmethod
    def _validate_prefix(cls, value: str) -> str:
        if not _PREFIX_PATTERN.fullmatch(value):
            raise ValueError("prefix must match [a-z0-9_-]+")
        if value in RESERVED_PREFIXES:
            raise ValueError(f"prefix '{value}' is reserved")
        return value

    @model_validator(mode="after")
    def _validate_contents(self) -> Capability:
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError(f"unsupported schema_version {self.schema_version}")
        names = [command.name for command in self.commands]
        if len(names) != len(set(names)):
            raise ValueError("command names must be unique")
        for command in self.commands:
            if "confidence" in command.parameters:
                raise ValueError("parameter name 'confidence' is reserved")
        return self

    def slash_command(self, command: CommandSpec) -> str:
        return f"/{self.prefix}_{command.name}".replace("-", "_").casefold()

    def example(self, command: CommandSpec) -> str:
        usage = command.usage or command.name
        name, _, arguments = usage.partition(" ")
        if name.casefold() != command.name.casefold():
            return f"/{self.prefix} {usage}"
        return f"{self.slash_command(command)} {arguments}".rstrip()

    def command_by_name(self, name: str) -> CommandSpec | None:
        wanted = name.casefold()
        for command in self.commands:
            if command.name.casefold() == wanted:
                return command
        return None


class AnswerPayload(BaseModel):
    message_id: str
    value: str | None = None
    text: str | None = None


class CommandMessage(BaseModel):
    request_id: str
    command: str
    parameters: dict[str, Any] = Field(default_factory=dict)
    answer: AnswerPayload | None = None


class Button(BaseModel):
    label: str = Field(min_length=1, max_length=64)
    value: str = Field(max_length=200)


class OutgoingMessage(BaseModel):
    service_id: str
    text: str
    request_id: str | None = None
    status: Literal["ok", "error"] | None = None
    level: Literal["info", "warning", "critical"] = "info"
    message_id: str | None = None
    expires_at: float | None = None
    buttons: list[Button] = Field(default_factory=list, max_length=12)
    expects_text: bool = False

    @model_validator(mode="after")
    def _validate_status(self) -> OutgoingMessage:
        if self.buttons and self.message_id is None:
            raise ValueError("message_id is required for buttons")
        if self.expects_text and self.message_id is None:
            raise ValueError("message_id is required when expecting text")
        if self.request_id is not None and self.status is None:
            raise ValueError("status is required when request_id is present")
        if self.request_id is None and self.status is not None:
            raise ValueError("status is only valid when request_id is present")
        return self
