"""Periodic CloudTrail-based access-key-ID → caller-name map.

When a developer uses ``CLAUDE_CODE_USE_BEDROCK=1`` without setting
``x-headroom-caller``, the proxy can still attribute the request by looking up
the access-key-ID from the inbound SigV4 ``Authorization`` header in this map.

CloudTrail writes an ``AssumeRole`` event every time a developer's SSO session
is exchanged for a role session.  That event records both the temporary
``AccessKeyId`` that will be used for subsequent API calls *and* the principal
that did the assuming (``userIdentity.principalId`` or
``userIdentity.userName``).  This module builds the map from those events and
refreshes it in the background every ``refresh_interval_seconds``.

The map is intentionally best-effort:
- A brand-new session (< refresh interval old) will miss the map → falls back
  to ``"unattributed"``.  The alarm threshold is set to tolerate this lag.
- The map is per-process, in-memory.  A restart clears it; the next refresh
  (within ``refresh_interval_seconds``) repopulates it.
- The map only contains the access-key-IDs of *assumed-role* sessions recorded
  in CloudTrail.  Long-lived IAM user keys with no AssumeRole event won't
  appear; those callers can use ``x-headroom-caller`` explicitly.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    pass

logger = logging.getLogger("headroom.proxy")

# CloudTrail LookupEvents looks back at most this many seconds.
_LOOKBACK_SECONDS = 2 * 60 * 60  # 2 hours

# SigV4 Authorization header pattern — we need the access-key-ID only.
# Authorization: AWS4-HMAC-SHA256 Credential=AKID.../...
_AKID_RE = re.compile(r"Credential=([A-Z0-9]+)/")


def extract_akid(authorization_header: str | None) -> str | None:
    """Return the access-key-ID from a SigV4 Authorization header, or None."""
    if not authorization_header:
        return None
    m = _AKID_RE.search(authorization_header)
    return m.group(1) if m else None


class CloudTrailCallerMap:
    """Background task that keeps a live access-key-ID → caller-name map."""

    def __init__(
        self,
        region: str,
        refresh_interval_seconds: int = 300,
        profile: str | None = None,
    ) -> None:
        self._region = region
        self._refresh_interval = refresh_interval_seconds
        self._profile = profile
        self._map: dict[str, str] = {}
        self._task: asyncio.Task | None = None  # type: ignore[type-arg]

    def start(self) -> None:
        """Start the background refresh loop (idempotent)."""
        if self._task is not None and not self._task.done():
            return
        try:
            loop = asyncio.get_running_loop()
            self._task = loop.create_task(self._refresh_loop(), name="cloudtrail-caller-map")
        except RuntimeError:
            pass  # no running loop yet — will be started lazily on first lookup

    def resolve(self, authorization_header: str | None) -> str | None:
        """Return the caller name for the given Authorization header, or None."""
        akid = extract_akid(authorization_header)
        if not akid:
            return None
        return self._map.get(akid)

    async def _refresh_loop(self) -> None:
        # Run once immediately, then on the interval.
        while True:
            try:
                await self._refresh()
            except Exception as exc:
                logger.warning("CloudTrail caller map refresh failed: %s", exc)
            await asyncio.sleep(self._refresh_interval)

    async def _refresh(self) -> None:
        import boto3
        import datetime

        loop = asyncio.get_running_loop()
        new_map = await loop.run_in_executor(None, self._fetch_map)
        self._map = new_map
        logger.debug("CloudTrail caller map refreshed: %d entries", len(new_map))

    def _fetch_map(self) -> dict[str, str]:
        """Synchronous CloudTrail scan — runs in a thread-pool executor."""
        import boto3
        import datetime

        session = boto3.Session(profile_name=self._profile, region_name=self._region)
        ct = session.client("cloudtrail", region_name=self._region)

        end = datetime.datetime.now(datetime.timezone.utc)
        start = end - datetime.timedelta(seconds=_LOOKBACK_SECONDS)

        new_map: dict[str, str] = {}
        paginator = ct.get_paginator("lookup_events")
        pages = paginator.paginate(
            LookupAttributes=[{"AttributeKey": "EventName", "AttributeValue": "AssumeRole"}],
            StartTime=start,
            EndTime=end,
        )
        for page in pages:
            for event in page.get("Events", []):
                try:
                    self._process_event(event, new_map)
                except Exception:
                    continue
        return new_map

    @staticmethod
    def _process_event(event: dict, acc: dict[str, str]) -> None:
        import json

        raw = event.get("CloudTrailEvent")
        if not raw:
            return
        ct_event = json.loads(raw)

        # The access-key-ID of the *resulting* session lives in
        # responseElements.credentials.accessKeyId.
        resp = ct_event.get("responseElements") or {}
        creds = resp.get("credentials") or {}
        akid = creds.get("accessKeyId")
        if not akid:
            return

        # Caller name — prefer userName (IAM user / SSO username), fall back
        # to the last segment of principalId (role/username or account/username).
        uid = ct_event.get("userIdentity") or {}
        name = uid.get("userName")
        if not name:
            pid = uid.get("principalId", "")
            # principalId format for assumed-role sessions: AROAID:session-name
            # For IAM users: AIDAID (no colon).  Take the part after the colon.
            name = pid.split(":")[-1] if ":" in pid else pid
        if not name:
            return

        # Sanitize to RoleSessionName character set (same as BedrockSigner)
        name = re.sub(r"[^\w+=,.@-]", "-", name)[:64]
        if len(name) < 2:
            return

        acc[akid] = name
