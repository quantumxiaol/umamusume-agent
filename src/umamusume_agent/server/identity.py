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


async def current_owner(
    x_user_token: Annotated[str | None, Header()] = None,
    user_uuid: str | None = None,
) -> str:
    if not x_user_token or not re.fullmatch(r"[0-9a-f]{64}", x_user_token):
        raise HTTPException(status_code=401, detail="Missing or invalid browser credential.")
    # UUIDv8 with 122 bits from the SHA-256 digest of the 32-byte credential.
    digest = bytearray(hashlib.sha256(bytes.fromhex(x_user_token)).digest()[:16])
    digest[6] = (digest[6] & 0x0f) | 0x80
    digest[8] = (digest[8] & 0x3f) | 0x80
    return check_owner(str(UUID(bytes=bytes(digest))), user_uuid)


Owner = Annotated[str, Depends(current_owner)]
