"""Sessions signed by the store app. The store and person always come from here, never the AI."""

from dataclasses import dataclass
from typing import Literal

import jwt
from fastapi import HTTPException

Role = Literal["customer", "owner", "manager", "support"]
STAFF_ROLES = {"owner", "manager", "support"}
APPROVER_ROLES = {"owner", "manager"}


@dataclass(frozen=True)
class Session:
    store_id: str
    store_name: str
    person_id: str
    name: str
    role: Role

    @property
    def is_staff(self) -> bool:
        return self.role in STAFF_ROLES

    @property
    def can_approve(self) -> bool:
        return self.role in APPROVER_ROLES


def read_session(token: str, secret: str) -> Session:
    try:
        claims = jwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            audience="support-agent",
            issuer="store-app",
            options={"require": ["exp", "sub", "aud", "iss"]},
        )
        values = {key: claims[key] for key in ("store_id", "store_name", "name", "role")}
    except (jwt.InvalidTokenError, KeyError) as error:
        raise HTTPException(401, "Please sign in again") from error
    if not all(isinstance(v, str) and v for v in (claims["sub"], *values.values())) or values[
        "role"
    ] not in {"customer", *STAFF_ROLES}:
        raise HTTPException(401, "Please sign in again")
    return Session(person_id=claims["sub"], **values)
