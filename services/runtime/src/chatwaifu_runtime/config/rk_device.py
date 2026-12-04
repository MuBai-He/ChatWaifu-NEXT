"""Operator-provisioned RK device on the private control network."""

from ipaddress import IPv4Address
from pathlib import Path
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator


class RkDeviceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    address: IPv4Address
    port: int = Field(default=18794, ge=1, le=65535)
    token: SecretStr = Field(min_length=32)

    @field_validator("address")
    @classmethod
    def private_address(cls, address: IPv4Address) -> IPv4Address:
        if not address.is_private or address.is_unspecified:
            raise ValueError("RK controls need a private IPv4 device address")
        return address

    @classmethod
    def load(cls, path: Path) -> Self | None:
        return cls.model_validate_json(path.read_bytes()) if path.is_file() else None

    @property
    def base_url(self) -> str:
        return f"http://{self.address}:{self.port}/control/v1"

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token.get_secret_value()}"}
