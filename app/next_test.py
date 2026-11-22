"""Next-test configuration gate. Default is local-only, never dials or sends.

Use --database to perform a rollback-only check against the configured database.
External delivery, model quality, calendar ACLs and audible speech remain unverified.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import asdict, dataclass, field
from uuid import uuid4

from app.core.config import Settings
from app.preflight import check_environment, check_phone_configuration
from app.tenants.registry import load_tenant_registry


@dataclass
class NextTestReadiness:
    blockers: list[str] = field(default_factory=list)
    proven: list[str] = field(default_factory=list)
    unverified: list[str] = field(
        default_factory=lambda: [
            "Deployed revision, public HTTPS/webhook and Telnyx routing",
            "Real model quality, interruptions and speech-end to useful audio latency",
            "Fresh exact dial approval and independent enforceable carrier duration cap",
        ]
    )

    @property
    def configured(self) -> bool:
        return not self.blockers


async def check_next_test(
    settings: Settings, *, database: bool = False, delivery: str = "local", booking: str = "request"
) -> NextTestReadiness:
    result = NextTestReadiness()
    if settings.tenants_file is not None:
        result.blockers.append(
            "This gate covers single-tenant env mode only; inspect selected tenant overrides"
        )
    env = check_environment(settings)
    result.blockers.extend(env.problems)
    registry = load_tenant_registry(settings)
    tenants = await registry.list_tenants()
    phone = check_phone_configuration(
        settings, tenants, default_tenant_id=settings.default_tenant_id
    )
    result.blockers.extend(phone.blockers)
    if not settings.phone_max_call_seconds or settings.phone_max_call_seconds > 180:
        result.blockers.append("Set a positive PHONE_MAX_CALL_SECONDS of at most 180 for the test")
    if settings.phone_max_call_seconds < settings.phone_min_viable_call_seconds:
        result.blockers.append("Call cap is below PHONE_MIN_VIABLE_CALL_SECONDS admission minimum")
    if settings.call_state_database_url is None:
        result.blockers.append("Postgres CALL_STATE_DATABASE_URL is missing")
    elif database:
        from app.agent.state import SCHEMA as STATE_SCHEMA
        from app.agent.state import PostgresCallStateStore
        from app.reporting.outbox import SCHEMA as OUTBOX_SCHEMA

        store = PostgresCallStateStore(settings.call_state_database_url.get_secret_value())
        try:
            async with asyncio.timeout(5):
                async with await store._connection() as conn:
                    async with conn.transaction(force_rollback=True):
                        await conn.execute(STATE_SCHEMA)
                        await conn.execute(OUTBOX_SCHEMA)
                        probe = uuid4().hex
                        await conn.execute(
                            "INSERT INTO call_state (tenant,call_id,intake) VALUES (%s,%s,%s)",
                            ("__local_readiness__", probe, "{}"),
                        )
                        row = await (
                            await conn.execute(
                                "SELECT intake FROM call_state WHERE tenant=%s AND call_id=%s",
                                ("__local_readiness__", probe),
                            )
                        ).fetchone()
                        if row != ({},):
                            raise ValueError("Database roundtrip mismatch")
            result.proven.append("Configured Postgres schema/read/write transaction, rolled back")
        except Exception as exc:
            result.blockers.append(f"Postgres probe failed ({type(exc).__name__})")
    else:
        result.unverified.append("Postgres connection/schema/read/write, use --database")
    if delivery == "local":
        if settings.call_report_path is None:
            result.blockers.append("Local report delivery needs CALL_REPORT_PATH")
        result.unverified.append("Report file volume survives the chosen deployment restart")
    elif delivery == "email":
        if not settings.report_email_to or settings.report_email_dry_run:
            result.blockers.append("Email recipient/live mode is not configured")
        if not settings.smtp_username or not settings.smtp_password:
            result.blockers.append("SMTP login is missing")
        result.unverified.append("Approved email sender/recipient and real inbox receipt")
    elif delivery == "webhook":
        if not settings.report_webhook_url or settings.report_webhook_dry_run:
            result.blockers.append("Live report webhook is not configured")
        result.unverified.append("Approved report webhook destination and real receipt")
    if not settings.google_calendar_id and not settings.work_calendar_path:
        result.blockers.append("Appointment request destination is missing")
    if booking == "reservation":
        if not settings.calendar_slot_booking_enabled:
            result.blockers.append("Calendar slot reservations are disabled")
        if not settings.google_calendar_id:
            result.blockers.append("Real reservations require a configured Google calendar")
        result.unverified.append(
            "Shop-approved working days, holidays, hours, capacity and timezone"
        )
    if settings.google_calendar_id:
        result.unverified.append(
            "Google Calendar identity, current writer ACL and actual event receipt"
        )
    if settings.call_summary_enabled:
        result.unverified.append("Summary model account access and real paid quality test")
    else:
        result.proven.append("Summary model is OFF: deterministic stored-fact summary only")
    return result


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", action="store_true")
    parser.add_argument("--delivery", choices=["local", "email", "webhook"], default="local")
    parser.add_argument("--booking", choices=["request", "reservation"], default="request")
    args = parser.parse_args()
    try:
        report = await check_next_test(
            Settings(), database=args.database, delivery=args.delivery, booking=args.booking
        )
        print(
            json.dumps(
                {
                    "configuration_passed": report.configured,
                    "live_call_verified": False,
                    **asdict(report),
                },
                indent=2,
            )
        )
        return 0 if report.configured else 1
    except Exception as exc:
        print(
            json.dumps(
                {
                    "configuration_passed": False,
                    "live_call_verified": False,
                    "error_type": type(exc).__name__,
                }
            )
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
