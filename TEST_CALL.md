# First phone test call — operator runbook

Follow these steps in order. Each step has a check; do not move on until the
check passes. Steps marked **(you)** need your accounts and only you can do
them. Everything else was verified on 2026-10-17 against this codebase:
public HTTPS tunnel -> `POST /webhooks/openai` -> signature check with your real
`OPENAI_WEBHOOK_SECRET` -> tenant routing -> `accept` request to OpenAI.

Sources: [OpenAI Telephony and SIP](https://platform.openai.com/docs/guides/voice-sip?api=live),
[Telnyx: Connect Telnyx to GPT-Live over SIP](https://developers.telnyx.com/docs/voice/sip-trunking/gpt-live-configuration-guide).

## 0. Stop any old server (you)

An old `uvicorn ... --port 8060` started on Oct 10 may still be running old
code. Stop it in its terminal (Ctrl+C), or run `lsof -nP -iTCP:8060 -sTCP:LISTEN`
to find its PID and stop it. Only one server should receive webhooks.

## 1. Replace the OpenAI API key (you) — current blocker

On 2026-10-17 OpenAI rejected the key in `.env` with
`401 invalid_api_key`. Every OpenAI call (accept, voice, reasoning) needs a
valid key.

1. In the [OpenAI Platform](https://platform.openai.com/), select the project
   that has **GPT-Live SIP access**. Copy its project ID (**Project > General**,
   starts with `proj_`). You need it in step 6.
2. In that **same project**, create a key (**Project > API keys**). A key from
   another project gets a 404 when accepting calls, even though webhooks arrive.
3. Put it in `.env` as `REALTIME_VOICE_API_KEY=sk-...` (no quotes or spaces).
   `.env` is git-ignored; never commit it.

**Check:**

```bash
uv run python -m app.preflight --auth
```

Expected: `"openai_key_checks": {"default": "passed"}` and
`"reasoning_access": "passed"`. The two warnings (example company name, no
transfer target) are fine for a first call.

Optional, costs a few cents (no phone call):

```bash
uv run python -m app.preflight --live
```

Expected: `"reasoning": "passed"` and `"voice_greeting": "passed"`. This proves
the key can run GPT-Live and the receptionist agent.

## 2. Optional: set your company details (you)

In `.env`, set `BUSINESS_NAME`, `BUSINESS_ASSISTANT_NAME`, `BUSINESS_HOURS`,
`BUSINESS_TIMEZONE` (IANA name, e.g. `America/Chicago`). To test transfer,
set `BUSINESS_TRANSFER_TARGET_URI=tel:+1XXXXXXXXXX`. Restart the server after
any `.env` change.

## 3. Start the server

Use one worker and **no `--reload`** (a reload hangs up active calls):

```bash
WEBHOOK_ONLY=true uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

**Check:** the log shows `Application startup complete` and **no** line saying
`REALTIME_VOICE_API_KEY was rejected`. If you see that line, go back to step 1.

## 4. Open a public HTTPS tunnel

In a second terminal:

```bash
cloudflared tunnel --no-autoupdate --url http://127.0.0.1:8000
```

Copy the `https://<random>.trycloudflare.com` URL it prints. A quick tunnel
gets a **new URL every time it starts**, and it can expire. If cloudflared keeps
logging `Unauthorized: Tunnel not found`, that tunnel is dead: restart
cloudflared and update the webhook URL from step 5.

The tunnel only carries webhooks, so it is needed at the moment a call arrives.
If it drops **during** a call, that call keeps working (audio flows
Telnyx ↔ OpenAI and control flows server ↔ OpenAI), but no new call can start
until the tunnel is back and the webhook URL is updated.

**Check** (replace the URL):

```bash
curl -s -X POST https://<random>.trycloudflare.com/webhooks/openai -d '{}'
```

Expected: `{"status":"invalid_signature"}`. That means the public URL reaches
your app. Anything else (timeout, HTML page, 502) means the tunnel or server
is not up.

## 5. Point the OpenAI webhook at the tunnel (you)

In the same OpenAI project, open
[webhook settings](https://platform.openai.com/settings/project/webhooks):

- Endpoint URL: `https://<random>.trycloudflare.com/webhooks/openai`
  (the exact path; `/` will not work)
- Event: `live.transport.incoming`

If OpenAI shows a **new signing secret** (for example because you created a new
endpoint), put it in `.env` as `OPENAI_WEBHOOK_SECRET=whsec_...` and restart
the server (step 3). The tunnel can stay running.

## 6. Configure Telnyx (you)

In the Telnyx Mission Control Portal:

1. **Voice > SIP Trunking > Add SIP Connection**, type **FQDN**, name e.g.
   `OpenAI GPT-Live`.
2. Add FQDN: DNS record type `A`, FQDN `sip.api.openai.com`, port `5061`.
3. Inbound **SIP transport protocol: TLS**.
4. **Encrypted media: SRTP Mandatory**. TLS alone is not enough.
5. Codecs: enable **Opus**, plus **PCMU/PCMA** as fallback.
6. **Numbers > My Numbers >** your number: assign this SIP connection. Under
   **Voice**, set **Translated Number** to your `proj_...` ID from step 1. Save.

No Telnyx API key is needed for this app.

## 7. Make the call (you)

Call your Telnyx number from a normal phone.

Expected server log lines, in order:

```
Incoming SIP call: session=live_...
Routing call live_... to tenant default (default)
Phone conversation ready: tenant=default session=live_...
```

You should hear the greeting, which says it is a virtual assistant. If
`BUSINESS_NAME` is still unset it says "Your HVAC Company" — cosmetic only.
Then say:

1. "My AC is not cooling. My name is Alex."
2. "Correction: my name is Jordan."

The assistant should answer each turn and use **Jordan** afterwards. Hang up;
the log shows `Phone call ended: ... reason=remote`. 30 s of silence ends the
call on purpose (`reason=idle_timeout`).

## Troubleshooting by symptom

| What you see | Cause | Fix |
| --- | --- | --- |
| Call fails and the server logs nothing | The webhook never arrived | Check the Translated Number is the right `proj_`, the project has SIP access, the webhook URL is the **current** tunnel URL + `/webhooks/openai`, and the tunnel is alive (step 4 check). |
| `Rejected OpenAI webhook: ... signature` | Wrong `OPENAI_WEBHOOK_SECRET` | Copy the secret from that webhook endpoint, update `.env`, restart. |
| `Accept failed ... status=401` | Invalid key | Step 1. |
| `Accept failed ... status=404` + "same project" hint | Key from a different project than the `proj_` in Telnyx | Create the key in the project used as the Translated Number. |
| Rings, call connects, no audio either way | SIP/SRTP/codec | Check TLS, SRTP Mandatory, and codecs (step 6); look in Telnyx SIP diagnostics. |
| Greeting plays, but assistant gives fallback answers ("trouble…") | Reasoning failing | Run `uv run python -m app.preflight --auth`. |
| `Sideband attach failed` | Network or key problem reaching `wss://api.openai.com` | Check the key; retry the call. The app transfers or hangs up safely. |

## What cannot be tested from this machine

Telnyx routing, SRTP audio, and your project's SIP access only get exercised by
a real inbound call. Everything up to the OpenAI accept request has been tested
end to end.

