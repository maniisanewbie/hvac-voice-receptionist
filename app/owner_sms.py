"""Owner conversation operations. All access uses the already-bound tenant."""

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from app.owner_sms_intents import RequestDraft, basic_intent, parse_intent
from app.owner_sms_store import OwnerSmsStore, binding_for
from app.reporting.report import CallReport
from app.reporting.sms import send_owner_sms
from app.reporting.sms_text import report_reference, sms_text, summary_sms
from app.requests_feed import board_reply
from app.tenants.models import openai_api_key_for

logger = logging.getLogger(__name__)
TONES = {
    "calm": "Calm, patient and concise",
    "friendly": "Warm, friendly and concise",
    "formal": "Polite, professional and concise",
    "concise": "Direct, brief and clear",
}
QUESTIONS = {
    "contact_name": "What is the customer's name?",
    "callback_phone": "What callback number did the customer provide?",
    "service_address": "What is the service address?",
    "description": "What work or items are requested?",
    "preferred_window": "What service window is requested? This will not confirm availability.",
}
STOP_WORDS = frozenset(
    {
        "STOP",
        "STOPALL",
        "STOP ALL",
        "UNSUBSCRIBE",
        "CANCEL",
        "END",
        "QUIT",
        "REVOKE",
        "OPT OUT",
        "OPTOUT",
        "OPT-OUT",
    }
)
START_WORDS = frozenset({"START", "UNSTOP"})
HELP = (
    "Ask about calls/orders from the last 28 days, a Ref, or a new booking/job/order "
    "request. I ask one question at a time, then give a CONFIRM code. Saved requests "
    "still need staff action, not booked, dispatched or purchased. "
    "DISCARD DRAFT clears a draft. STOP opts out."
)


def date_window(tenant, period, now):
    if period in {"four_weeks", "seven_days"}:
        days = 28 if period == "four_weeks" else 7
        return now.astimezone(UTC) - timedelta(days=days), now.astimezone(UTC)
    local = now.astimezone(ZoneInfo(tenant.business.timezone))
    if period in {"week", "last_week"}:
        monday = local.date() - timedelta(days=local.weekday())
        day = monday - timedelta(days=7) if period == "last_week" else monday
        end_day = monday if period == "last_week" else local.date() + timedelta(days=1)
        return (
            datetime.combine(day, datetime.min.time(), tzinfo=local.tzinfo).astimezone(UTC),
            datetime.combine(end_day, datetime.min.time(), tzinfo=local.tzinfo).astimezone(UTC),
        )
    day = local.date() - timedelta(days=1 if period == "yesterday" else 0)
    start = datetime.combine(day, datetime.min.time(), tzinfo=local.tzinfo)
    end_day = local.date() if period == "yesterday" else local.date() + timedelta(days=1)
    end = datetime.combine(end_day, datetime.min.time(), tzinfo=local.tzinfo)
    return start.astimezone(UTC), end.astimezone(UTC)


async def apply_owner_tone(tenant, settings):
    if not tenant.owner_sms.allow_tone_changes:
        return tenant
    if not settings.call_state_database_url:
        raise RuntimeError("Owner voice settings need durable storage")
    store = OwnerSmsStore(settings.call_state_database_url.get_secret_value())
    async with asyncio.timeout(settings.call_state_timeout_seconds):
        tone, _ = await store.tone(tenant.id)
    if tone not in TONES:
        return tenant
    return tenant.model_copy(
        update={"business": tenant.business.model_copy(update={"tone": TONES[tone]})}
    )


async def owner_reply(
    tenant,
    text,
    settings,
    store,
    *,
    unified_store=None,
    now=None,
    message_id="synthetic",
    intent_parser=None,
    still_current=None,
):
    now = now or datetime.now(UTC)
    command = text.strip()
    if command.upper() in STOP_WORDS:
        await store.subscribe(tenant, False)
        return None
    if command.upper() in START_WORDS:
        await store.subscribe(tenant, True)
        return (
            "Owner SMS resumed for this shop. Existing budgets and live-send "
            "approval gates still apply. STOP opts out."
        )
    subscribed, last_call = await store.contact(tenant)
    if not subscribed:
        return None
    if still_current is not None and not await still_current():
        return None
    confirmed = re.fullmatch(r"CONFIRM ([A-Fa-f0-9]{12})", command, flags=re.IGNORECASE)
    if confirmed:
        identity = await store.confirm_request(tenant, confirmed.group(1))
        if identity:
            return (
                f"Request {identity} saved for staff action. No appointment, dispatch "
                "or purchase was confirmed. Ask SHOW REQUESTS to review."
            )
        if await store.confirm_tone(tenant, confirmed.group(1)):
            return "Tone updated for new calls. Active calls keep their existing voice settings."
        return (
            "That confirmation is expired, used or no longer valid. Nothing changed. "
            "Ask for a new proposal."
        )
    draft = await store.draft(tenant)
    if intent_parser is not None:
        intent = await intent_parser(command, settings, draft=draft)
    elif (
        settings.owner_sms_llm_enabled
        and not settings.owner_sms_dry_run
        and openai_api_key_for(tenant, settings)
        and await store.claim_inference(tenant, message_id)
    ):
        try:
            async with asyncio.timeout(settings.owner_sms_model_timeout_seconds):
                model_settings = settings.model_copy(
                    update={"realtime_voice_api_key": openai_api_key_for(tenant, settings)}
                )
                intent = await parse_intent(command, model_settings, draft=draft)
        except Exception as exc:
            logger.warning("Owner intent unavailable (%s)", type(exc).__name__)
            intent = basic_intent(command, draft)
    else:
        intent = basic_intent(command, draft)
    if still_current is not None and not await still_current():
        return None
    if intent.action == "tone":
        if not tenant.owner_sms.allow_tone_changes:
            return "Tone changes are not enabled for this shop. No setting changed."
        if not intent.tone:
            return (
                "Which tone: calm, friendly, formal or concise? "
                "Say CHANGE TONE followed by your choice."
            )
        nonce = await store.propose_tone(tenant, intent.tone)
        return (
            f"Proposed tone: {intent.tone}, for new calls only. "
            f"Reply CONFIRM {nonce} within 10 minutes. Nothing changed yet."
        )
    if intent.action == "show_settings":
        tone, _ = await store.tone(tenant.id)
        return (
            f"Shop {tenant.id}. Tone override: {tone or 'none'}. Coverage: {tenant.coverage.mode}. "
            f"Summaries: {tenant.owner_sms.summaries}. "
            f"Budget: {tenant.owner_sms.daily_outbound_parts} outbound SMS parts/UTC day. "
            "Paid routes, recipients, safety and budgets cannot be changed here."
        )
    if intent.action in {"list_calls", "stats"}:
        start, end = date_window(tenant, intent.period, now)
        count, rows = await store.calls(tenant, start, end, intent.urgency, intent.search)
        label = {
            "four_weeks": "last 28 days",
            "seven_days": "last 7 days",
            "week": "this week",
            "last_week": "last week",
        }.get(intent.period, intent.period)
        label += ", " + intent.urgency if intent.urgency else ""
        label += ", search " + sms_text(intent.search, 30) if intent.search else ""
        if intent.action == "stats" or not rows:
            return (
                f"{tenant.business.name}: {count} matching calls ({label}). "
                "Stored call records only, not completed or paid jobs."
            )
        parts = [f"{count} matching calls ({label}). Most recent:"]
        tail = " Reply Ref plus its code for details."
        for row in rows:
            report = CallReport.model_validate(row)
            line = (
                f"{sms_text(report.intake.caller_name, 18)}: "
                f"{sms_text(report.intake.issue_summary, 30)}. Ref {report_reference(report)}."
            )
            if len(" ".join(parts)) + len(line) + len(tail) + 1 > 306:
                break
            parts.append(line)
        return " ".join(parts) + tail
    if intent.action == "call_detail":
        row = await store.call_detail(
            tenant,
            intent.reference,
            last_call
            if not intent.reference
            and "latest" not in command.lower()
            and "last call" not in command.lower()
            else None,
            start=now.astimezone(UTC) - timedelta(days=28),
            end=now.astimezone(UTC),
        )
        if not row:
            return (
                "No single matching call in this shop's last 28 days. Check the Ref "
                "or ask for calls."
            )
        report = CallReport.model_validate(row)
        await store.remember(tenant, report.call_id)
        return summary_sms(report)
    if intent.action == "cancel_draft":
        await store.save_draft(tenant, {})
        return "Unfinished draft discarded. Saved staff requests are unchanged."
    if intent.action in {"show_requests", "request_stats"}:
        start, end = date_window(tenant, intent.period, now)
        if unified_store is not None:
            return await board_reply(
                tenant,
                unified_store,
                store,
                start=start,
                end=end,
                stats=intent.action == "request_stats",
                sms_text=sms_text,
            )
        count, rows = await store.requests(tenant, start, end, intent.search)
        if intent.action == "request_stats":
            return (
                f"{count} matching saved requests in this shop's requested period. "
                "Includes stored call-booking requests and owner-SMS requests, "
                "not proof of completed jobs or purchases."
            )
        if not rows:
            return "No matching saved staff requests in this shop's requested period."
        parts = [f"{count} saved requests. Most recent:"]
        tail = " Stored request states, not live availability or proof of purchase."
        for identity, details, status in rows:
            line = (
                f"{identity[:8]} {details.get('kind', 'request')}: "
                f"{sms_text(details.get('description'), 30)} ({status})."
            )
            if len(" ".join(parts)) + len(line) + len(tail) + 1 > 306:
                break
            parts.append(line)
        return " ".join(parts) + tail
    if intent.action == "request_draft":
        values = dict(draft)
        if intent.draft:
            values.update(intent.draft.model_dump(exclude_none=True, exclude_unset=True))
        current = RequestDraft.model_validate(values)
        await store.save_draft(tenant, current.model_dump(exclude_none=True))
        if current.missing():
            return QUESTIONS[current.missing()[0]] + " Draft only. DISCARD DRAFT clears it."
        nonce = await store.propose_request(tenant, current.model_dump(exclude_none=True))
        tail = (
            f" Reply CONFIRM {nonce} within 10 min to save for staff. "
            "Not booked, dispatched or purchased."
        )
        preview = (
            f"Draft preview {current.kind}: {sms_text(current.contact_name, 20)}; "
            f"callback {sms_text(current.callback_phone, 30)} (unverified); "
            f"requested {sms_text(current.preferred_window, 40)}; "
            f"{sms_text(current.service_address, 35)}; {sms_text(current.description, 45)}."
        )
        return sms_text(preview, 306 - len(tail)) + tail
    return HELP


class OwnerSmsWorker:
    def __init__(self, settings, tenants, *, intent_parser=None, unified_store=None):
        self.settings, self.tenants, self.intent_parser = settings, tenants, intent_parser
        # The one job list: the same feed the admin page reads, so the text reply
        # and the page cannot disagree about how many jobs the shop has.
        self.unified_store = unified_store
        self.store = OwnerSmsStore(settings.call_state_database_url.get_secret_value())

    async def once(self):
        if not self.settings.owner_sms_enabled:
            return False
        row = await self.store.claim_inbound()
        if row is None:
            return False
        tenant_id, message_id, binding, text, created_at = row
        status = "unknown"
        try:
            tenant = await self.tenants.get(tenant_id)
            if (
                tenant is None
                or not tenant.enabled
                or not tenant.owner_sms.enabled
                or binding_for(tenant) != binding
                or not tenant.owner_sms.chat
                or datetime.now(UTC) - created_at > timedelta(minutes=10)
            ):
                status = "ignored"
            else:

                async def still_current():
                    return (
                        self.settings.owner_sms_enabled
                        and await self.tenants.get(tenant_id) == tenant
                    )

                reply = await owner_reply(
                    tenant,
                    text,
                    self.settings,
                    self.store,
                    unified_store=self.unified_store,
                    now=created_at,
                    message_id=message_id,
                    intent_parser=self.intent_parser,
                    still_current=still_current,
                )
                current = await self.tenants.get(tenant_id)
                if current != tenant or binding_for(current) != binding:
                    status = "held_configuration_changed"
                else:
                    status = (
                        await send_owner_sms(self.settings, current, "reply:" + message_id, reply)
                        if reply
                        else "no_reply"
                    )
        except Exception as exc:
            logger.warning("Owner SMS processing held (%s)", type(exc).__name__)
        await self.store.finish_inbound(tenant_id, message_id, status)
        return True

    async def run(self):
        while True:
            try:
                handled = await self.once()
            except Exception as exc:
                logger.warning("Owner SMS queue unavailable (%s)", type(exc).__name__)
                handled = False
            if not handled:
                await asyncio.sleep(self.settings.owner_sms_poll_seconds)
