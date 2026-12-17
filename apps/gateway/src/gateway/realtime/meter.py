"""One live session's money: a reservation up front, top-ups, one row, one settle.

ADR 0146. A session is metered like a batch transcription (seconds of audio,
``model_prices.per_minute``) with three differences that come from its length:

* **Admission reserves a first slice** (60 s of audio at the model's price)
  through the same ``check_and_reserve`` every route uses, with that slice as
  the P50 minimum: a cost cap that cannot hold it refuses the upgrade, before
  the socket is accepted (``routers/realtime.py`` does that, via
  ``_metered.begin``).
* **Top-ups ahead of consumption**: when under 15 s of reservation remain, the
  next 60 s is reserved, up to the session cap. A refused top-up ends the
  session gracefully. Overshoot is at most one slice.
* **Billed on audio received, measured** from the PCM bytes, never on what an
  upstream says (a Pystino upstream's *cost* is believed, its seconds are not
  needed). One ``usage_records`` row per session; one settle in a ``finally``.

The top-ups are separate reservations: the first one is settled to the actual
usage and the others are released, so the counters end at exactly the actual
usage and the row's ``reserved`` (the crash-recovery sweep's input) is the
first slice.
"""

from __future__ import annotations

import logging
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway import audio
from gateway.accounting import TokenCounts
from gateway.config import Settings
from gateway.deps import Principal
from gateway.fx import FXService
from gateway.models import UsageStatus
from gateway.quota.engine import (
    QuotaAmounts,
    QuotaEngine,
    QuotaExceeded,
    QuotaTarget,
    QuotaUnavailable,
    Reservation,
)
from gateway.realtime.upstream import Usage
from gateway.routers import _metered

logger = logging.getLogger(__name__)

#: Audio reserved at admission and by each top-up.
RESERVE_SLICE_SECONDS = 60
#: A top-up is taken when less than this much reserved audio remains.
TOP_UP_BELOW_SECONDS = 15


class SessionMeter:
    def __init__(
        self,
        metered: _metered.Metered,
        *,
        resolved: _metered.ResolvedModel,
        principal: Principal,
        settings: Settings,
        quota: QuotaEngine,
        fx: FXService,
        session_factory: async_sessionmaker[AsyncSession],
        max_session_seconds: float,
    ) -> None:
        self._metered = metered
        self._resolved = resolved
        self._principal = principal
        self._settings = settings
        self._quota = quota
        self._fx = fx
        self._session_factory = session_factory
        self._max_seconds = Decimal(str(max_session_seconds))
        self.reserved_seconds = Decimal(RESERVE_SLICE_SECONDS)
        self._extras: list[Reservation] = []
        self._settled = False

    async def ensure(self, seconds: Decimal) -> bool:
        """Make sure the reservation covers *seconds* of audio plus the margin.

        False when a top-up was refused (a cap is out of headroom, or the
        counters are unavailable): the caller ends the session gracefully.
        """
        while self.reserved_seconds - seconds < TOP_UP_BELOW_SECONDS:
            if self.reserved_seconds >= self._max_seconds:
                return True  # never reserve past the session cap
            slice_seconds = min(
                Decimal(RESERVE_SLICE_SECONDS), self._max_seconds - self.reserved_seconds
            )
            model = self._resolved.model
            cost = await _metered.estimate_cost(
                model,
                TokenCounts(audio_seconds=slice_seconds),
                currency=self._settings.billing_currency,
                fx=self._fx,
            )
            # `requests=0`: the session is one request, already counted by the
            # first reservation.
            amounts = QuotaAmounts(requests=Decimal(0), tokens=Decimal(0), cost=cost.total)
            try:
                async with self._session_factory() as db:
                    reservation = await self._quota.check_and_reserve(
                        db,
                        self._principal.quota_subject,
                        amounts,
                        target=QuotaTarget(provider_id=model.provider_id, model_id=model.id),
                    )
            except QuotaExceeded as exc:
                logger.info(
                    "live transcription top-up refused for %s: %s", self._principal.user.id, exc
                )
                return False
            except QuotaUnavailable:
                return False
            self._extras.append(reservation)
            self.reserved_seconds += slice_seconds
        return True

    async def settle(
        self,
        *,
        seconds: Decimal,
        status: UsageStatus,
        error_code: str | None,
        error_message: str | None,
        reported: Usage | None,
    ) -> tuple[Decimal, str] | None:
        """Write the row and settle every reservation, exactly once.

        Returns what the session cost the caller, for the usage event, when it
        can be priced. Never raises: this runs in a ``finally``.
        """
        if self._settled:
            return None
        self._settled = True
        accounting = self._metered.accounting
        quote: tuple[Decimal, str] | None = None
        try:
            accounting.observe_audio(seconds, audio.MEASURED)
            if reported is not None:
                accounting.observe_payload(
                    {"usage": {"cost": str(reported.cost), "cost_currency": reported.currency}}
                )
            try:
                quote = await accounting.quote()
            except Exception:
                logger.warning("could not quote a live transcription session", exc_info=True)
            actuals = await accounting.finalise(
                status=status, error_code=error_code, error_message=error_message
            )
            await self._quota.settle(self._metered.reservation, actuals)
        except Exception:
            logger.exception(
                "failed to finalise live transcription session %s; its row stays in_progress",
                accounting.request_id,
            )
            try:
                await self._quota.release(self._metered.reservation)
            except Exception:
                logger.exception("failed to release the reservation of %s", accounting.request_id)
        for extra in self._extras:
            try:
                await self._quota.release(extra)
            except Exception:
                logger.exception("failed to release a top-up of %s", accounting.request_id)
        return quote
