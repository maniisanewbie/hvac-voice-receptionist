"""One look for every admin screen.

Every page the operator or a shop owner sees is built from this module: the
same stylesheet, the same top bar, the same tab row, the same banners. Screens
differ in their content, not in their chrome, and every screen links to the
others so nothing is a dead end.

Phone first: the layout is one column at 390px, buttons go full width, tables
turn into stacked label/value rows, and the tab row wraps instead of
scrolling out of view.
"""

from __future__ import annotations

import json
from html import escape
from typing import Any

CSS = """
:root { color-scheme: dark; --bg:#0e1116; --panel:#131820; --line:#232a33;
  --ink:#e6e8eb; --dim:#8b949e; --link:#7cc4ff; --ok:#1f5136; --bad:#6b2b2b; }
* { box-sizing: border-box; }
body { background:var(--bg); color:var(--ink); margin:0;
  font-family:system-ui,-apple-system,sans-serif; font-size:16px; line-height:1.45;
  -webkit-text-size-adjust:100%; }
a { color:var(--link); text-decoration:none; }
a:hover, a:focus { text-decoration:underline; }
.topbar { position:sticky; top:0; z-index:5; background:#0b0f14;
  border-bottom:1px solid var(--line); }
.topbar .brand { display:flex; flex-wrap:wrap; align-items:baseline; gap:.1rem .6rem;
  padding:.6rem 1rem .4rem; font-size:.95rem; font-weight:600; }
.topbar .brand .shop { color:var(--dim); font-weight:400; font-size:.8rem; }
.topbar .actions { margin-left:auto; display:flex; align-items:center; gap:.35rem; }
.topbar .actions form { margin:0; }
.topbar .actions button { background:none; font:inherit; cursor:pointer; }
.tabs { display:flex; flex-wrap:wrap; gap:.25rem; padding:0 .6rem .5rem; }
.tab { flex:0 0 auto; padding:.35rem .6rem; border-radius:999px;
  border:1px solid var(--line); color:var(--dim); font-size:.85rem; white-space:nowrap; }
.tab.on { background:#1b2430; border-color:#3a4757; color:var(--ink); }
/* The shop list is the only primary tab; everything below it is a view of a shop. */
.tabs.secondary { padding-top:0; }
.tabs.secondary .tab { border-color:transparent; font-size:.8rem; padding:.25rem .5rem; }
.tabs.secondary .tab.on { border-color:#3a4757; }
.wrap { max-width:46rem; margin:0 auto; padding:1rem 1rem 4rem; }
h1 { font-size:1.3rem; margin:0 0 .3rem; }
h2 { font-size:1.05rem; margin:1.7rem 0 .5rem; border-bottom:1px solid var(--line);
  padding-bottom:.3rem; }
h3 { font-size:.95rem; margin:1rem 0 .4rem; }
p { margin:.5rem 0; }
.muted { color:var(--dim); font-size:.85rem; }
.card { border:1px solid var(--line); border-radius:.6rem; padding:.8rem;
  margin:.7rem 0; background:var(--panel); }
.card > :first-child { margin-top:0; }
.card > :last-child { margin-bottom:0; }
table { border-collapse:collapse; width:100%; }
td, th { border-bottom:1px solid var(--line); padding:.4rem .45rem; text-align:left;
  font-size:.85rem; vertical-align:top; overflow-wrap:anywhere; }
th { color:var(--dim); font-weight:500; white-space:nowrap; }
/* Ids and codes stay whole: a shop id broken across two lines reads as two shops. */
td code { white-space:nowrap; overflow-wrap:normal; }
label { display:block; color:var(--dim); font-size:.8rem; margin:.7rem 0 .25rem; }
input, textarea, select, button { font:inherit; background:#0b0f14; color:var(--ink);
  border:1px solid #2c343f; border-radius:.4rem; padding:.5rem .55rem; }
input[type=text], input[type=password], input[type=search], textarea, select { width:100%; }
input, textarea, select { max-width:100%; min-width:0; }
textarea { min-height:4.5rem; }
button { background:#1b2430; cursor:pointer; }
button.primary { background:#1d3a5f; border-color:#2f5f96; }
button.danger { border-color:#7a2b2b; color:#ffb4b4; }
button:disabled { opacity:.5; cursor:not-allowed; }
form { margin:.5rem 0; }
.banner { border-radius:.5rem; padding:.6rem .8rem; margin:.7rem 0; font-size:.9rem;
  border-left:4px solid #3a4757; background:var(--panel); }
.banner.ok { background:#10251a; border-left-color:var(--ok); }
.banner.err { background:#2a1414; border-left-color:var(--bad); }
.banner .next { display:block; color:var(--dim); font-size:.85rem; margin-top:.3rem; }
.row { display:flex; gap:.5rem; flex-wrap:wrap; align-items:flex-end; }
.grow { flex:1 1 12rem; }
code { background:#0b0f14; padding:.05rem .3rem; border-radius:.3rem; font-size:.85em;
  overflow-wrap:anywhere; }
pre { white-space:pre-wrap; overflow-wrap:anywhere; font-size:.8rem; color:var(--dim); }
summary { cursor:pointer; color:var(--dim); font-size:.85rem; }
ul.list { list-style:none; padding:0; margin:0; }
.pill { display:inline-block; border:1px solid var(--line); border-radius:999px;
  padding:.05rem .5rem; font-size:.75rem; color:var(--dim); }
.pill.on { color:#8ee6b4; border-color:var(--ok); }
.pill.off { color:#ffb4b4; border-color:var(--bad); }
@media (max-width: 520px) {
  .wrap { padding:.8rem .8rem 3.5rem; }
  table, tbody, tr, td { display:block; width:100%; }
  tr { border-bottom:1px solid var(--line); padding:.5rem 0; }
  tr:last-child { border-bottom:0; }
  th { display:none; }
  thead { display:none; }
  td { border:0; padding:.15rem 0; }
  td[data-label]::before { content:attr(data-label) ": "; color:var(--dim); }
  td.item { display:none; }
  .row { display:block; }
  .row > * { width:100%; margin:.3rem 0; }
  button { width:100%; }
  .row button { width:100%; }
}
"""

# Five screens, in the order a day uses them. Everything the old eleven-area
# nav offered is reached from one of these, or from a shop.
# One menu, one level: the shop list. Every other screen still exists as a route,
# but a shop page carries its own calls, queue and money, so nothing else needs
# to be a menu item.
ADMIN_TABS: tuple[tuple[str, str, str], ...] = (
    ("shops", "Shops", "/admin"),
)

# Kept empty on purpose. The routes behind these names still work.
ADMIN_UTILITY_TABS: tuple[tuple[str, str, str], ...] = ()


CLIENT_TABS: tuple[tuple[str, str, str], ...] = (
    ("calls", "Calls", ""),
    ("jobs", "Jobs and texts", "/requests"),
)


def _tabs(tabs: tuple[tuple[str, str, str], ...], active: str, tenant_id: str | None) -> str:
    items = []
    for key, label, href in tabs:
        if tenant_id is not None:
            href = f"/client/{escape(tenant_id)}{href}"
        on = " on" if key == active else ""
        current = ' aria-current="page"' if on else ""
        items.append(f'<a class="tab{on}" href="{href}"{current}>{escape(label)}</a>')
    return '<nav class="tabs">' + "".join(items) + "</nav>"


def shell(
    title: str,
    body: str,
    *,
    active: str = "",
    brand: str = "ServiceRing",
    subtitle: str = "",
    tabs: tuple[tuple[str, str, str], ...] = (),
    tenant_id: str | None = None,
    actions: str = "",
) -> str:
    """A full page: the shared head, the top bar, the tab row, then the body."""
    sub = f'<span class="shop">{escape(subtitle)}</span>' if subtitle else ""
    nav = _tabs(tabs, active, tenant_id) if tabs else ""
    tools = f'<span class="actions">{actions}</span>' if actions else ""
    return (
        "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{escape(title)}</title>\n<style>{CSS}</style>\n</head>\n<body>\n"
        f'<div class="topbar"><div class="brand">{escape(brand)}{sub}{tools}</div>{nav}</div>\n'
        f'<main class="wrap">\n{body}\n</main>\n</body>\n</html>'
    )


# The panel's own account controls. Not tabs: the one nav item stays the shop
# list, and these two live at the far end of the top bar.
ADMIN_ACTIONS = (
    '<a class="tab" href="/admin/password">Password</a>'
    '<form method="post" action="/admin/logout">'
    '<button class="tab" type="submit">Sign out</button></form>'
)


def admin_shell(title: str, body: str, *, active: str = "", subtitle: str = "") -> str:
    """The admin chrome: the shop list, then every view of a shop below it."""
    page = shell(
        title, body, active=active, subtitle=subtitle, tabs=ADMIN_TABS, actions=ADMIN_ACTIONS
    )
    if not ADMIN_UTILITY_TABS:
        return page
    utility = _tabs(ADMIN_UTILITY_TABS, active, None).replace(
        'class="tabs"', 'class="tabs secondary"', 1
    )
    return page.replace("</nav>", "</nav>" + utility, 1)


def client_shell(
    title: str, body: str, *, tenant_id: str, active: str = "", subtitle: str = ""
) -> str:
    return shell(
        title, body, active=active, subtitle=subtitle or tenant_id,
        tabs=CLIENT_TABS, tenant_id=tenant_id, brand="ServiceRing shop",
    )


def banner(text: str, *, kind: str = "ok", next_step: str = "") -> str:
    """A message with an optional line saying what to do about it."""
    if not text:
        return ""
    css = "" if kind == "ok" else f" {kind}"
    tail = f'<span class="next">{escape(next_step)}</span>' if next_step else ""
    return f'<div class="banner{css}">{escape(text)}{tail}</div>'


def provider_sentence(raw: str) -> tuple[str, str]:
    """Turn a provider response into a sentence for the operator.

    Returns (sentence, raw). The sentence never contains JSON punctuation; the
    raw response is returned separately so a page can hide it behind a
    disclosure instead of putting it in the operator's face.
    """
    raw = (raw or "").strip()
    if not raw:
        return ("The provider did not say what went wrong.", "")
    try:
        parsed: Any = json.loads(raw)
    except (ValueError, TypeError):
        parsed = None
    found: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key in ("detail", "title", "message", "error", "reason", "description"):
                value = node.get(key)
                if isinstance(value, str) and value.strip():
                    found.append(value.strip())
            for value in node.values():
                if isinstance(value, (dict, list)):
                    walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    if parsed is not None:
        walk(parsed)
    else:
        found.append(raw)
    sentence = found[0] if found else "The provider did not say what went wrong."
    if len(sentence) > 240:
        sentence = sentence[:237].rstrip() + "..."
    if sentence.endswith(".") or sentence.endswith("!"):
        sentence = sentence[:-1]
    return (sentence, raw if parsed is not None else "")


HINTS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("401", "403", "unauthorized", "forbidden", "authentication"),
     "Check TELNYX_API_KEY on the server, then try again."),
    (("balance", "insufficient", "funds", "payment"),
     "Top up the Telnyx balance, then try again. Nothing was charged here."),
    (("already", "in use", "assigned"),
     "That number or connection is already in use on the account. Search again and pick "
     "another, or detach it in the Telnyx portal first."),
    (("not found", "404", "no such"),
     "The provider no longer has that record. Search again to get current choices."),
    (("rate", "too many", "429", "limit"),
     "The provider is rate limiting us. Wait a minute, then try again."),
    (("verification", "verified", "rejected"),
     "Fix the document or the details in the Telnyx portal, then file again."),
)


def provider_hint(raw: str) -> str:
    """What the operator should do about a provider refusal."""
    text = (raw or "").lower()
    for needles, hint in HINTS:
        if any(needle in text for needle in needles):
            return hint
    return "Nothing was changed on our side. Try again, and if it repeats send this to Telnyx."


def provider_banner(raw: str, *, what: str = "Telnyx") -> str:
    """A refusal banner: a sentence, what to do, and the raw response folded away."""
    sentence, detail = provider_sentence(raw)
    hint = provider_hint(raw)
    folded = (
        f"<details><summary>What {what} actually returned</summary><pre>{escape(detail)}</pre>"
        "</details>"
        if detail
        else ""
    )
    return (
        f'<div class="banner err">{escape(what)} refused this: {escape(sentence)}.'
        f'<span class="next">{escape(hint)}</span>{folded}</div>'
    )
