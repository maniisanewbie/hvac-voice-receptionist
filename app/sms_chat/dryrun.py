"""Offline dry run for the conversational SMS agent. Zero network, zero cost.

    python -m app.sms_chat.dryrun --demo
    python -m app.sms_chat.dryrun --script /tmp/chat.txt

A script is one message per line: `them: text` for an inbound text,
`shop: text` is ignored (replies are printed, not scripted). Lines starting
with `#` are comments. The memory after every turn is printed so a change in
what the AI remembers is visible without a phone.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path

from app.sms_chat.agent import SmsChatAgent
from app.sms_chat.consent import InMemoryConsentStore
from app.sms_chat.memory_admin import InMemoryMemoryAdminStore, MemoryAdminService
from app.sms_chat.model import OfflineChatModel
from app.tenants.models import Tenant
from app.unified_sms.store import InMemoryContactMemoryStore

SENDER = "+13175550100"
DEMO = """# Offline demo: one client, then a second client on the same number.
them: hi
them: what are your hours?
them: my name is Dana
them: what is my name?
them: do you cover Round Rock?
them: how much to fix my AC?
them: STOP
them: are you there?
them: START
"""


class _Settings:
    sms_chat_auto_reply = False
    sms_chat_dry_run = True
    sms_chat_timeout_seconds = 5
    sms_chat_max_reply_chars = 600
    sms_chat_context_max_chars = 4000


def demo_tenant() -> Tenant:
    return Tenant(
        id="demo-shop",
        business={
            "name": "Demo HVAC",
            "hours": "Mon-Sat 8am-6pm",
            "service_area": "Round Rock and north Austin",
            "services": ["AC repair", "furnace repair"],
        },
        owner_sms={
            "enabled": True,
            "number": "+18885550100",
            "owner_number": SENDER,
            "messaging_profile_id": "dryrun-profile",
        },
    )


def read_script(path: Path | None) -> list[str]:
    if path is None:
        return DEMO.splitlines()
    return path.read_text(encoding="utf-8").splitlines()


async def run(lines: list[str], *, sender: str = SENDER) -> int:
    store = InMemoryContactMemoryStore()
    admin_store = InMemoryMemoryAdminStore()
    consent = InMemoryConsentStore()
    admin = MemoryAdminService(store, admin_store, consent)
    await admin.edit_shop("demo-shop", "notes", "Owner prefers texts before 9am.", actor="dryrun")
    agent = SmsChatAgent(
        _Settings(), store, model=OfflineChatModel(), memory_admin=admin, consent=consent
    )
    tenant = demo_tenant()
    replies = 0
    for index, raw in enumerate(lines):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("shop:"):
            continue
        text = line.split(":", 1)[1].strip() if ":" in line else line
        result = await agent.handle(
            tenant,
            sender=sender,
            text=text,
            event_id=f"dryrun-{index}",
            occurred_at=datetime.now(UTC),
        )
        contact = await store.contact(tenant.id, sender)
        facts = dict(contact.facts) if contact else {}
        opted_out = bool(contact and contact.opted_out)
        print(f"them: {text}")
        print(f"shop [{result.status}/{result.model}]: {result.reply or '(no reply)'}")
        ledger = await consent.get(tenant.id, sender)
        last = ledger.history[-1]["event"] if ledger and ledger.history else "none"
        print(f"  memory: facts={facts} opted_out={opted_out} ledger={last}")
        if result.reply:
            replies += 1
    print(f"\n{replies} replies composed, none sent, 0 network calls, $0.00")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline SMS chat dry run")
    parser.add_argument("--script", type=Path, default=None)
    parser.add_argument("--demo", action="store_true")
    args = parser.parse_args(argv)
    return asyncio.run(run(read_script(args.script)))


if __name__ == "__main__":
    sys.exit(main())
