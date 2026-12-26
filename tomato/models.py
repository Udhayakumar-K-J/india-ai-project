from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

Role = Literal["customer", "restaurant", "rider", "admin"]
Status = Literal["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]
Money = Annotated[int, Field(strict=True, gt=0, le=1_000_000_000)]
Count = Annotated[int, Field(strict=True, ge=0, le=1000)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)


class Point(Input):
    lat: float = Field(ge=-90, le=90, strict=True)
    lng: float = Field(ge=-180, le=180, strict=True, validation_alias=AliasChoices("lng", "lon"))


class ActorsIn(Input):
    riders: Count = 0
    restaurants: Count = 0
    customers: Count = 0
    near: Point
    rider_capacity: int = Field(default=2, ge=1, le=10, strict=True)


class Credentials(BaseModel):
    id: UUID
    token: str


class RiderCredentials(Credentials):
    capacity: int


class ActorsOut(BaseModel):
    riders: list[RiderCredentials]
    restaurants: list[Credentials]
    customers: list[Credentials]


class Item(Input):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    item_id: str | None = Field(default=None, min_length=1, max_length=120)
    quantity: int = Field(
        ge=1, le=100, strict=True, validation_alias=AliasChoices("quantity", "qty")
    )
    unit_price: Money | None = Field(
        default=None, validation_alias=AliasChoices("unit_price", "price")
    )

    @model_validator(mode="after")
    def named(self) -> Self:
        if not self.name and not self.item_id:
            raise ValueError("Provide name or item_id")
        return self


class OrderIn(Input):
    restaurant_id: UUID
    customer_id: UUID | None = None
    dropoff: Point = Field(
        validation_alias=AliasChoices(
            "dropoff", "delivery_location", "delivery_address", "dropoff_location"
        )
    )
    items: list[Item] = Field(default_factory=list, max_length=100)
    total: Money | None = Field(
        default=None,
        validation_alias=AliasChoices("total", "amount"),
        description="Integer minor units. Omit if all items have unit_price.",
    )

    @model_validator(mode="after")
    def calculate(self) -> Self:
        prices = [i.unit_price is not None for i in self.items]
        if any(prices) and not all(prices):
            raise ValueError("Provide prices on all items or none")
        if prices and all(prices):
            value = sum(i.quantity * i.unit_price for i in self.items)
            if value > 1_000_000_000 or self.total not in (None, value):
                raise ValueError("Invalid total or total does not match items")
            self.total = value
        if self.total is None:
            raise ValueError("Provide total or priced items")
        return self


class Transition(Input):
    status: Status


class PaymentData(Input):
    order_id: UUID
    amount: Money


class Webhook(Input):
    id: str = Field(min_length=1, max_length=180)
    type: Literal["payment.succeeded"]
    data: PaymentData


class PaymentReceipt(BaseModel):
    received: bool
    order_id: UUID


class Location(Point):
    seen_at: datetime
    online: bool


class OrderOut(BaseModel):
    id: UUID
    status: Status
    total: int
    paid: bool
    customer_id: UUID
    restaurant_id: UUID
    pickup: Point
    dropoff: Point
    items: list[Item]
    rider_id: UUID | None
    rider_location: Location | None
    eta_seconds: int | None
    created_at: datetime
    updated_at: datetime


class Offer(BaseModel):
    offer_id: UUID
    order_id: UUID
    expires_at: datetime
    distance_m: int


class Offers(BaseModel):
    offers: list[Offer]


class Question(Input):
    order_id: UUID | None = None
    question: str = Field(
        min_length=1, max_length=600, validation_alias=AliasChoices("question", "message", "query")
    )


class Answer(BaseModel):
    order_id: UUID
    status: Status
    answer: str
    eta_seconds: int | None
    delay_reason: str
    tool_calls: list[str]
