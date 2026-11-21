# Turning on call forwarding (the one client step)

The AI receptionist answers calls on the number we assign. The shop owner's
only setup step is forwarding their existing business line to that number -
usually the "unanswered/busy" flavor, so their phone still rings first and the
AI catches what they miss.

Codes below are from the carriers' own support pages, checked 2026-11-19.
Carriers change menus; if a code fails, the carrier's support line or app
handles it too. Replace `NXXNXXXXXX` with the 10-digit number we assign.

## Verizon mobile (source: verizon.com/support/call-forwarding-faqs)
- All calls: dial `*72` + number (e.g. `*72-317-555-0142`)
- Only unanswered calls: dial `*71` + number
- Off: dial `*73` (a confirmation tone or busy-sounding signal is normal)
- Must be on the Verizon network when setting up; US numbers only.

## T-Mobile (codes from T-Mobile's self-service short-codes page)
T-Mobile writes the assigned number with a leading `1`.
- Unanswered (no reply): `**61*1NXXNXXXXXX#` then call; off: `##61#`
- Busy: `**67*1NXXNXXXXXX#`; off: `##67#`
- Phone off / no signal: `**62*1NXXNXXXXXX#`; off: `##62#`
- All calls: `**21*1NXXNXXXXXX#`; off: `##21#`
- Reset all forwarding to default: `##004#`
- Some plans (business, prepaid, DIGITS) behave differently; confirm on the
  line in use.

## AT&T
- Wireless uses the same GSM codes as T-Mobile above (`**61*`, `**67*`,
  `**62*`, `**21*`); confirm on AT&T support for the specific plan.
- AT&T home/office phone (source: att.com/support/article/home-phone/KM1000459):
  all calls ON `*72` + number + `#`, OFF `*73#`; busy-line forwarding ON `*90`
  + number + `#`.

## Landline / cable phone (Comcast Business, Spectrum, Frontier, etc.)
Nearly all use `*72` + number to forward all calls and `*73` to cancel;
conditional (busy/no-answer) forwarding is set in the provider's online
account portal. Confirm with the provider.

## What "one step" means for the pilot
1. We assign the shop its AI number and send these exact instructions.
2. The owner dials one code (typically `*71` on Verizon or `**61*...` on
   T-Mobile) - missed calls now reach the AI.
That is the entire client-side installation. Undo is one code (`*73` /
`##61#`), so the trial is risk-free for the shop.
