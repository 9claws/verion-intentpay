from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator


class DomainError(Exception):
    def __init__(self, code: str, status: int = 409):
        super().__init__(code)
        self.code = code
        self.status = status


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


Identifier = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-z0-9_-]+$")]
Money = Annotated[int, Field(gt=0, le=10_000_000_000)]
Stock = Annotated[int, Field(ge=0, le=100_000)]


class Need(Input):
    role: Identifier
    quantity: int = Field(ge=1, le=20)
    min_capacity: int = Field(default=1, ge=1, le=64)


class Criteria(Input):
    budget_minor: Money
    needs: list[Need] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def distinct_roles(self):
        if len({need.role for need in self.needs}) != len(self.needs):
            raise ValueError("Roles must be unique")
        return self


class CatalogSearch(Input):
    query: str = Field(default="", max_length=100)
    max_price: int | None = Field(default=None, gt=0, le=100_000_000)


class Availability(Input):
    sku: Identifier
    quantity: int = Field(default=1, ge=1, le=20)


class ProductInput(Input):
    name: str = Field(min_length=1, max_length=120)
    role: Identifier
    family: Identifier
    capacity: int = Field(default=1, ge=1, le=64)
    unit_price_minor: Money
    stock: Stock


def require_explicit_true(value):
    if value is not True:
        raise ValueError("Explicit confirmation must be true")
    return value


ExplicitTrue = Annotated[Literal[True], BeforeValidator(require_explicit_true)]


class SaveIntent(Input):
    criteria: Criteria
    consent: ExplicitTrue


class ConfirmOffer(Input):
    offer_version: int = Field(ge=1)
    confirmed: ExplicitTrue


class ChatMessage(Input):
    role: Literal["assistant", "user"]
    content: str = Field(min_length=1, max_length=2000)


class Chat(Input):
    message: str = Field(min_length=1, max_length=2000)
    allow_save: bool = False
    history: list[ChatMessage] = Field(default_factory=list, max_length=6)
