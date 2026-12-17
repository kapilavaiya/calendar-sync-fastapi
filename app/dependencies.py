from collections.abc import AsyncIterator
from hashlib import sha256
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.google import Google
from app.models import Account


async def session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.sessions() as db:
        try:
            yield db
        except Exception:
            await db.rollback()
            raise


async def google_client(request: Request) -> Google:
    if request.app.state.google is None:
        raise HTTPException(
            503,
            "Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env and restart the API.",
        )
    return request.app.state.google


DB = Annotated[AsyncSession, Depends(session)]
GoogleClient = Annotated[Google, Depends(google_client)]
Bearer = Annotated[HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))]


async def authenticate(request: Request, db: DB, bearer: Bearer) -> Account:
    if bearer:
        query = select(Account).where(
            Account.api_token_hash == sha256(bearer.credentials.encode()).digest(),
            Account.api_token_expires_at > func.now(),
        )
        # Serialize mutations with the poller. Reads can use the last committed snapshot.
        if request.method != "GET":
            query = query.with_for_update()
        account = await db.scalar(query)
        if account is not None:
            return account
    raise HTTPException(401, "Sign in at /auth/google", headers={"WWW-Authenticate": "Bearer"})


CurrentAccount = Annotated[Account, Depends(authenticate)]
