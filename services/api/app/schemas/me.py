import uuid
from typing import Literal

from pydantic import BaseModel


class MeOut(BaseModel):
    """The authenticated caller's identity and verified database role."""

    id: uuid.UUID
    role: Literal["customer", "admin"]
