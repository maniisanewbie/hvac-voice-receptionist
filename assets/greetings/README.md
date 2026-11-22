# Demo opening clips

`demo-hvac-en-gleam.pcm` is the candidate opening recorded from the actual
`gpt-live-1` model using its `gleam` voice on November 22, 2026.
`demo-hvac-en-gleam.wav` is the same audio in a player-friendly container.
It keeps the existing Demo HVAC Co / Alex wording and virtual-assistant disclosure.
It is saved for listening approval, not selected in the suspended deployment.

`demo-hvac-en-previous.pcm` preserves the exact previously deployed recording.
Do not confuse it with the unrelated Acme/Riley example in `assets/examples`.
All PCM files here are raw mono PCM16 little-endian at 24 kHz, without a WAV header.
The candidate is 6.4 seconds. Its manifest records the format and generation checks.

## Future activation, only after listening and deployment approval

The Docker image includes these assets, but no default is changed to play them.
For the current single-demo service, select the approved candidate with
`PHONE_GREETING_FIXTURE_FILE=/app/assets/greetings/demo-hvac-en-gleam.pcm`.
An explicit raw-PCM path takes precedence over a mounted base64 greeting file.
Do not put a WAV path in that setting. For a tenant-specific demo, select the
matching `greeting_fixture_file` instead of changing other tenants' greetings.
The business profile must still say Demo HVAC Co / Alex.

For rollback, select `/app/assets/greetings/demo-hvac-en-previous.pcm`, or remove
the raw-PCM override to return to the unchanged mounted base64 clip. Keep the old
mount until the new opening has passed its listening and controlled-call checks.
Do not resume the service just to change a recording.

## One-take recorder

`python -m app.voice.greeting_recorder --dry-run` prepares a free plan when its
required config and output paths are supplied. Running a generation additionally
requires verified user spending approval, an explicit execution flag, and a key
file. It has no carrier or reasoning-backend path. Do not rerun a failed take
without fresh approval. Its private attempt ledger is excluded from Git.

The successful take finalized at 7.0 billed session seconds with zero retries.
At the published $0.05/minute rate, that calculates to about $0.00583. This is not
a posted billing-page charge. The dashboard still showed the prior $0.11 total
immediately afterward, so attribution is pending a later check.

Mechanical checks establish a matching model transcript, valid PCM, non-silence,
a quiet ending, and no clipped samples. Independent transcription compressed the
business-name phrase, so the listener must judge its pronunciation. These checks
do not establish that the voice sounds human. No second take is authorized.
