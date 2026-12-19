"""KIS access tokens and the separate approval key its websocket wants.

A KIS access token lives about a day and the venue refuses to mint a new one
more than once a minute, so a process that asks on every start is one restart
away from being locked out of its own account.

The websocket does not take that token at all: it takes an ``approval_key``
issued by a different endpoint, which is why both live here rather than one
being derived from the other.

Where a token is *kept* between processes is a deployment's business, not this
connector's. ``ohlryn.live`` never learns where a deployment keeps its secrets,
so the cache is a path the caller hands in and nothing is written to disk
unless one is. The alternative — the connector picking a shared temp file —
leaves a bearer token for a live brokerage account readable by every process on
the host, under a name derived from the app key.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ohlryn.live.credentials import Secret
from ohlryn.live.errors import KisAuthError
from ohlryn.live.exchange._trace import exchange_response
from ohlryn.live.trace import TraceStage, traced

logger = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")

#: How long before stated expiry a token is treated as spent. KIS states the
#: expiry in KST wall time and will not reissue within a minute of the last
#: request, so a run that waits for the real boundary has no room to recover.
_RENEWAL_MARGIN = timedelta(hours=1)


class KisAuth:
    """Holds a KIS access token and the websocket's separate approval key."""

    def __init__(
        self,
        app_key: Secret,
        app_secret: Secret,
        *,
        base_url: str,
        token_cache_path: Path | None = None,
    ) -> None:
        self._app_key = app_key
        self._app_secret = app_secret
        self._base_url = base_url
        self._token_cache_path = token_cache_path
        self._access_token: str | None = None
        self._expires_at: datetime | None = None
        self._approval_key: str | None = None
        self._token_lock = asyncio.Lock()
        self._approval_lock = asyncio.Lock()

    def invalidate_access_token(self) -> None:
        """Forget the current token so the next request mints a fresh one."""

        self._access_token = None
        self._expires_at = None

    async def access_token(self, session: Any) -> str:
        """Memory, then the caller's cache file, then the venue."""

        async with self._token_lock:
            if self._access_token is not None and not self._is_expired(self._expires_at):
                return self._access_token

            cached = self._load_cached_token()
            if cached is not None:
                self._access_token, self._expires_at = cached
                return self._access_token

            payload = {
                "grant_type": "client_credentials",
                "appkey": self._app_key.reveal(),
                "appsecret": self._app_secret.reveal(),
            }
            data = await self._post("/oauth2/tokenP", payload, session)
            token = data.get("access_token")
            expiry = data.get("access_token_token_expired")
            if not isinstance(token, str) or not isinstance(expiry, str):
                raise KisAuthError("kis token response carried no access token")
            expires_at = datetime.strptime(expiry, "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)

            self._access_token = token
            self._expires_at = expires_at
            self._store_token(token, expires_at)
            logger.info("kis access token acquired, stated expiry %s", expires_at.isoformat())
            return token

    async def approval_key(self, session: Any, *, rejected_key: str | None = None) -> str:
        """The websocket's own credential, which the REST token cannot stand in for.

        Kept until rejected: there is no stated expiry to renew against.
        A late rejection of a replaced key must not invalidate its replacement.
        """

        async with self._approval_lock:
            if rejected_key is not None and self._approval_key == rejected_key:
                self._approval_key = None
            if self._approval_key is not None:
                return self._approval_key
            payload = {
                "grant_type": "client_credentials",
                "appkey": self._app_key.reveal(),
                # Not a typo for ``appsecret``: this endpoint spells it
                # ``secretkey`` and refuses a request using the other spelling.
                "secretkey": self._app_secret.reveal(),
            }
            data = await self._post("/oauth2/Approval", payload, session)
            key = data.get("approval_key")
            if not isinstance(key, str) or not key:
                raise KisAuthError("kis approval response carried no approval key")
            self._approval_key = key
            return key

    def has_valid_token(self) -> bool:
        """Whether a request can be signed without minting anything first."""

        return self._access_token is not None and not self._is_expired(self._expires_at)

    def credentials_for(self, sent: Mapping[str, str]) -> tuple[str, ...]:
        """Every credential that can be in text about one request, for taking out.

        The app key and secret, the token held now, and the token ``sent`` --
        the :meth:`headers` that request carried -- was signed with. The last
        is read from the request rather than from here because a token can be
        reminted by another request while one is still waiting for its answer,
        and the waiting one was signed with the token before it.
        """

        token = sent.get("authorization", "").removeprefix("Bearer ")
        held = (self._app_key.reveal(), self._app_secret.reveal(), self._access_token, token)
        return tuple(value for value in held if value)

    def headers(self, tr_id: str) -> dict[str, str]:
        """Authenticated headers for one transaction id.

        Synchronous, and deliberately: minting is a venue request that has to
        be counted against the per-second budget like any other, so the caller
        that owns the budget does it rather than having it happen inside a
        header build.
        """

        token = self._access_token
        if token is None:
            raise KisAuthError("kis has no access token; mint one before signing a request")
        return {
            "content-type": "application/json; charset=utf-8",
            "authorization": f"Bearer {token}",
            "appkey": self._app_key.reveal(),
            "appsecret": self._app_secret.reveal(),
            "tr_id": tr_id,
        }

    @traced(TraceStage.EXCHANGE_OPERATION)
    async def _post(self, path: str, payload: dict[str, str], session: Any) -> dict[str, Any]:
        async with exchange_response(
            session.post(f"{self._base_url}{path}", json=payload), venue="kis"
        ) as (response, body):
            if response.status != 200:
                raise KisAuthError(f"kis {path} refused with status {response.status}")
            return dict(json.loads(body))

    @staticmethod
    def _is_expired(expires_at: datetime | None) -> bool:
        if expires_at is None:
            return True
        return datetime.now(UTC) >= expires_at - _RENEWAL_MARGIN

    def _load_cached_token(self) -> tuple[str, datetime] | None:
        if self._token_cache_path is None:
            return None
        try:
            raw = json.loads(self._token_cache_path.read_text())
            token = raw["access_token"]
            expires_at = datetime.fromisoformat(raw["expires_at"])
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError):
            logger.warning("kis token cache is unreadable; requesting a new token")
            return None
        if not isinstance(token, str) or expires_at.tzinfo is None or self._is_expired(expires_at):
            return None
        logger.info("kis access token restored from the configured cache")
        return token, expires_at

    def _store_token(self, token: str, expires_at: datetime) -> None:
        if self._token_cache_path is None:
            return
        payload = json.dumps({"access_token": token, "expires_at": expires_at.isoformat()})
        try:
            self._token_cache_path.parent.mkdir(parents=True, exist_ok=True)
            # Created before it is written, and readable only by this user:
            # a bearer token for a brokerage account must not exist, even for
            # an instant, at the default umask.
            descriptor = os.open(
                self._token_cache_path,
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                stat.S_IRUSR | stat.S_IWUSR,
            )
            with os.fdopen(descriptor, "w") as handle:
                handle.write(payload)
        except OSError:
            logger.warning("kis token cache could not be written; continuing in memory")


__all__ = ["KisAuth", "KisAuthError"]
