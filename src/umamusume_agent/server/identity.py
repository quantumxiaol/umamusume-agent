"""Anonymous browser ownership. Only the derived UUID is public or persisted."""
import hashlib
import re
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, HTTPException

from .http_utils import require_valid_user_uuid


def check_owner(owner: str, claimed: str | None) -> str:
    if claimed is not None and require_valid_user_uuid(claimed) != owner:
        raise HTTPException(status_code=404, detail="资源不存在")
    return owner


def owner_from_token(token: str | None) -> str | None:
    if not token or not re.fullmatch(r"[0-9a-f]{64}", token):
        return None
    # UUIDv8 with 122 bits from the SHA-256 digest of the 32-byte credential.
    digest = bytearray(hashlib.sha256(bytes.fromhex(token)).digest()[:16])
    digest[6] = (digest[6] & 0x0f) | 0x80
    digest[8] = (digest[8] & 0x3f) | 0x80
    return str(UUID(bytes=bytes(digest)))


async def current_owner(
    x_user_token: Annotated[str | None, Header()] = None,
    user_uuid: str | None = None,
) -> str:
    owner = owner_from_token(x_user_token)
    if owner is None:
        raise HTTPException(status_code=401, detail="Missing or invalid browser credential.")
    return check_owner(owner, user_uuid)


Owner = Annotated[str, Depends(current_owner)]
