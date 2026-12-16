"""Which shop does a text belong to, when every shop shares one number?

A call says which shop it is for: the dialled number. A text does not. With one
shared texting number the only evidence is who sent it, so this module answers
that question and never guesses: one match is an answer, two matches are
ambiguous, no match is unassigned.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from app.tenants.models import Tenant

logger = logging.getLogger(__name__)

SHOP = "shop"
AMBIGUOUS = "ambiguous"
UNASSIGNED = "unassigned"


@dataclass(frozen=True)
class TextRoute:
    """The routing decision for one inbound text on the shared number."""

    kind: str
    tenant: Tenant | None = None
    candidates: tuple[str, ...] = ()
    owners: tuple[str, ...] = ()

    @property
    def needs_owner_choice(self) -> bool:
        """True when the sender owns more than one shop and has to say which."""
        return self.kind == AMBIGUOUS and len(self.owners) > 1


async def resolve_shared_text(
    tenants: list[Tenant], store: Any, phone: str
) -> TextRoute:
    """Decide the shop for a text from `phone` on the shared number.

    A match is either the shop's owner number or a number the shop already knows
    as a contact. Anything else is not a guess we are allowed to make.
    """
    if store is None or not tenants:
        return TextRoute(UNASSIGNED)
    matched: list[Tenant] = []
    owners: list[str] = []
    lookup_failed = False
    for tenant in tenants:
        owner_number = tenant.owner_sms.owner_number
        is_owner = bool(owner_number) and owner_number == phone
        if is_owner:
            owners.append(tenant.id)
            matched.append(tenant)
            continue
        try:
            contact = await store.contact(tenant.id, phone)
        except Exception as exc:
            # A failed lookup must not read as "not a customer": the sender may
            # belong to that shop too, and answering from another shop's number
            # would show one shop's customer to a different owner.
            lookup_failed = True
            logger.warning(
                "Contact lookup failed for tenant %s (%s)", tenant.id, type(exc).__name__
            )
            contact = None
        if contact is not None:
            matched.append(tenant)
    if len(matched) == 1:
        if lookup_failed and not owners:
            # The one match is a saved contact, and another shop's contact row
            # could not be read. Hold the text for a person instead of guessing.
            logger.warning(
                "Holding a shared-number text: a contact lookup failed, so %s "
                "cannot be shown to be the only shop that knows this number",
                matched[0].id,
            )
            return TextRoute(UNASSIGNED)
        return TextRoute(SHOP, tenant=matched[0], candidates=(matched[0].id,), owners=tuple(owners))
    if not matched:
        return TextRoute(UNASSIGNED)
    return TextRoute(
        AMBIGUOUS,
        candidates=tuple(tenant.id for tenant in matched),
        owners=tuple(owners),
    )


def shop_names(tenants: list[Tenant], ids: tuple[str, ...]) -> list[str]:
    by_id = {tenant.id: tenant for tenant in tenants}
    return [by_id[item].business.name for item in ids if item in by_id]
