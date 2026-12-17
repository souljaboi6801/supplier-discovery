"""Supabase JWT check. Every endpoint except /health needs `Authorization: Bearer <jwt>`."""

from __future__ import annotations

import asyncio

from fastapi import Header, HTTPException, status

from supplier_agent.db import get_service_client


async def current_user_id(authorization: str = Header(default="")) -> str:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing bearer token")
    try:
        # Asks Supabase Auth to validate the token: works for legacy and new signing keys.
        resp = await asyncio.to_thread(get_service_client().auth.get_user, token)
    except Exception:  # noqa: BLE001
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid or expired token") from None
    if resp is None or resp.user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid or expired token")
    return resp.user.id
