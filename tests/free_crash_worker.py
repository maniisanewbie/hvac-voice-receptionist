"""Subprocess used only by the free crash-boundary validation test."""

import asyncio
import json
import os
import socket
import sys
from dataclasses import replace
from pathlib import Path

from app.agent.agent import process_user_message
from app.agent.intake import CallIntake
from app.core.config import Settings
from app.reporting.outbox import ReportOutbox
from app.reporting.report import report_call
from app.reporting.summary import generate_summary
from tests.test_receptionist import scripted_model
from tests.test_reporting import make_deps
from tests.test_summary_outbox import fake_summary


async def main():
    original_connect = socket.socket.connect

    def guarded(sock, address):
        if isinstance(address, tuple):
            assert address[0] in {"127.0.0.1", "::1", "localhost"}, "External network forbidden"
        return original_connect(sock, address)

    socket.socket.connect = guarded
    call_id, marker, result, phase = sys.argv[1:]
    marker = Path(marker)
    dsn = os.environ["LOCAL_TEST_POSTGRES_DSN"]
    assert "@127.0.0.1:55432/" in dsn
    outbox = ReportOutbox(dsn)
    await outbox.initialize()
    settings = Settings(
        realtime_voice_api_key="synthetic-no-paid-access",
        call_state_database_url=dsn,
        call_summary_enabled=True,
        call_log_path=None,
    )
    deps = make_deps(settings)
    deps.call = replace(deps.call, call_id=call_id)
    deps.agent.model = scripted_model(
        ("request_appointment", {"preferred_window": "tomorrow morning"})
    )

    class MockCalendar:
        async def submit_request(self, request):
            with marker.open("a") as stream:
                stream.write(json.dumps({"synthetic_calendar_accepted": call_id}) + "\n")
            # Simulate death after a calendar accepted the write but before its
            # acknowledgement reached the app. The parent kills this process.
            await asyncio.Event().wait()

    deps.calendar = MockCalendar()
    if phase == "before-kill":
        deps.intake = CallIntake(
            caller_name="Synthetic crash caller",
            callback_phone="5550101234",
            service_address="1 Test Lane",
            issue_summary="Synthetic furnace fault",
        )
    else:
        import app.reporting.summary as summary

        async def local_summary(intake, settings):
            return await generate_summary(intake, settings, model=fake_summary())

        summary.generate_summary = local_summary
    await process_user_message("Please request tomorrow morning.", deps)
    assert phase == "after-restart"
    assert deps.intake.appointment.status == "unknown"
    await report_call(deps)
    saved = await outbox.read("default", call_id)
    Path(result).write_text(json.dumps(saved[0]))


if __name__ == "__main__":
    asyncio.run(main())
