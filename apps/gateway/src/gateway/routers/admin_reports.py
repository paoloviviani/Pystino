"""Admin: usage reports and the request log."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, Response
from fastapi.responses import PlainTextResponse
from sqlalchemy import (
    case,
    func,
    select,
)

from gateway.deps import (
    AdminUserDep,
    SessionDep,
    SettingsDep,
)
from gateway.errors import (
    BadRequestError,
)
from gateway.models import (
    Group,
    UsageRecord,
    UsageSource,
    UsageStatus,
)
from gateway.pagination import Page, PageDep
from gateway.reporting import (
    GroupBy,
    GroupByParam,
    ReportFilter,
    SplitByParam,
    build_report,
    report_to_csv,
    resolve_period,
)
from gateway.request_log import RequestLogFilter, list_requests, requests_to_csv
from gateway.routers.admin_common import (
    _pairs,
)
from gateway.schemas import (
    GroupUsageRow,
    RequestLogRow,
    UsageReport,
)
from gateway.types import utcnow

router = APIRouter(prefix="/api/admin", tags=["administration"])

# -- reports ------------------------------------------------------------------


@router.get("/reports/usage", response_model=UsageReport)
async def usage_report(
    admin: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
    period: str = "",
    start: datetime | None = None,
    end: datetime | None = None,
    group_by: GroupByParam = "group",
    split_by: SplitByParam | None = None,
    group_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    api_key_id: uuid.UUID | None = None,
    model: str | None = None,
) -> UsageReport:
    """Chargeback reporting: spend over a calendar period, broken down.

    ``period`` is a name — ``2026-08``, ``2026-Q3``, ``2026``, ``2026-W33``,
    ``2026-08-15`` — resolved in the billing timezone
    (``GATEWAY_BILLING_TIMEZONE``, default Europe/Rome), so the same request
    returns the same numbers next year. Defaults to the current month. Pass
    ``start`` and ``end`` instead for an arbitrary range.

    The boundaries are the ones calendar quotas use, so a monthly budget and this
    report cannot disagree about when August began.
    """
    return await build_report(
        session,
        ReportFilter(
            period=resolve_period(period, start, end, settings.billing_timezone),
            group_by=GroupBy(group_by),
            split_by=GroupBy(split_by) if split_by else None,
            group_id=group_id,
            user_id=user_id,
            api_key_id=api_key_id,
            model_name=model,
        ),
        currency=settings.billing_currency,
        timezone=settings.billing_timezone,
        metering_enabled=settings.accounting.enabled,
    )


@router.get("/reports/usage.csv", response_class=PlainTextResponse)
async def usage_report_csv(
    admin: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
    period: str = "",
    start: datetime | None = None,
    end: datetime | None = None,
    group_by: GroupByParam = "group",
    split_by: SplitByParam | None = None,
    group_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    api_key_id: uuid.UUID | None = None,
    model: str | None = None,
) -> Response:
    """The same report as CSV, for finance.

    A separate path rather than a ``format=csv`` parameter, so the JSON endpoint
    keeps one response type and the download has a filename a browser will use.
    """
    report = await usage_report(
        admin,
        session,
        settings,
        period,
        start,
        end,
        group_by,
        split_by,
        group_id,
        user_id,
        api_key_id,
        model,
    )
    filename = f"usage-{report.period.label}-by-{report.group_by}.csv"
    return Response(
        content=report_to_csv(report),
        media_type="text/csv; charset=utf-8",
        headers={"content-disposition": f'attachment; filename="{filename}"'},
    )


# -- request log --------------------------------------------------------------


def _request_log_filter(
    settings: SettingsDep,
    period: str,
    start: datetime | None,
    end: datetime | None,
    user_id: uuid.UUID | None,
    group_id: uuid.UUID | None,
    model: str | None,
    status: UsageStatus | None,
) -> RequestLogFilter:
    return RequestLogFilter(
        period=resolve_period(period, start, end, settings.billing_timezone),
        user_id=user_id,
        group_id=group_id,
        model=model,
        status=status,
    )


@router.get("/requests", response_model=Page[RequestLogRow])
async def request_log(
    admin: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
    page: PageDep,
    period: str = "",
    start: datetime | None = None,
    end: datetime | None = None,
    user_id: uuid.UUID | None = None,
    group_id: uuid.UUID | None = None,
    model: str | None = None,
    status: UsageStatus | None = None,
) -> Page[RequestLogRow]:
    """One line per request, newest first, with no prompt or completion text.

    ``model`` matches the alias the caller asked for or the model that served
    it. The period is resolved as in the reports (default: the current month).
    """
    f = _request_log_filter(settings, period, start, end, user_id, group_id, model, status)
    return await list_requests(session, f, page)


@router.get("/requests.csv", response_class=PlainTextResponse)
async def request_log_csv(
    admin: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
    period: str = "",
    start: datetime | None = None,
    end: datetime | None = None,
    user_id: uuid.UUID | None = None,
    group_id: uuid.UUID | None = None,
    model: str | None = None,
    status: UsageStatus | None = None,
) -> Response:
    """The same filtered set as CSV (refused above 100,000 rows, never cut)."""
    f = _request_log_filter(settings, period, start, end, user_id, group_id, model, status)
    return Response(
        content=await requests_to_csv(session, f),
        media_type="text/csv; charset=utf-8",
        headers={"content-disposition": f'attachment; filename="requests-{f.period.label}.csv"'},
    )


# -- usage ------------------------------------------------------------------


@router.get("/usage", response_model=list[GroupUsageRow])
async def usage_by_group(
    admin: AdminUserDep,
    session: SessionDep,
    settings: SettingsDep,
    window_seconds: int = 86_400,
) -> list[GroupUsageRow]:
    """Spend per group over a rolling window, highest first."""
    if not 60 <= window_seconds <= 366 * 86_400:
        raise BadRequestError("window_seconds must be between 60 and one year.")

    since = utcnow() - timedelta(seconds=window_seconds)
    rows = (
        await session.execute(
            select(
                UsageRecord.group_id,
                func.count(UsageRecord.id),
                func.coalesce(func.sum(UsageRecord.total_tokens), 0),
                func.coalesce(func.sum(UsageRecord.cost), 0),
                func.coalesce(
                    func.sum(case((UsageRecord.usage_source == UsageSource.ESTIMATED, 1), else_=0)),
                    0,
                ),
            )
            .where(
                UsageRecord.created_at >= since,
                UsageRecord.status != UsageStatus.IN_PROGRESS,
                # Bring-your-own-key usage is not charged to a group.
                UsageRecord.byok.is_(False),
            )
            .group_by(UsageRecord.group_id)
        )
    ).all()

    names: dict[uuid.UUID, str] = _pairs(
        (await session.execute(select(Group.id, Group.name))).all()
    )
    result = [
        GroupUsageRow(
            group_id=group_id,
            # A usage row whose group was deleted keeps its spend visible rather
            # than vanishing from the totals.
            group_name=names.get(group_id, "(deleted group)") if group_id else "(no group)",
            requests=int(requests or 0),
            total_tokens=int(tokens or 0),
            cost=Decimal(str(cost or 0)),
            estimated_requests=int(estimated or 0),
        )
        for group_id, requests, tokens, cost, estimated in rows
    ]
    return sorted(result, key=lambda row: row.cost, reverse=True)
