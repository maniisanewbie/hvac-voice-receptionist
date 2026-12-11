# Recording notice clip

`recording-notice.pcm` is the line played at the very start of a recorded
call, before the approved greeting, with recording already running. Raw mono
PCM16 little-endian at 24 kHz, no container header, a few seconds at most.

It does not exist yet. Recording stays off until it does, because a recorded
call without the spoken notice is the state that carries legal risk. Nothing
in the repo creates it: one take is a billable OpenAI request.

Generate it once, after the user approves that spend:

```bash
python -m app.voice.greeting_recorder \
  --config-file <config.json> \
  --output assets/notices/recording-notice.pcm \
  --api-key-file <key file> \
  --text "This call is recorded." \
  --billable-approved
```

A `--dry-run` first prints the plan for free. The same one-take flow, checks
and attempt ledger as the greeting apply, and the recorder refuses to overwrite
an existing file so a second paid take cannot happen by accident.

Then set `RECORDING_NOTICE_FILE=assets/notices/recording-notice.pcm` and
`RECORDING_NOTICE_SECONDS` to the clip length printed by the recorder.

Why the notice is a separate clip and not part of the greeting: the greeting is
approved and listening-checked, and Washington requires the announcement itself
to be inside the recording (RCW 9.73.030(3)). Playing it first, with recording
already running, satisfies that without re-recording the greeting.
