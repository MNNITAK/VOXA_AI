# Test fixtures

`speech_16k_mono.pcm` - 4 seconds of raw s16le PCM, 16 kHz mono: a single
speaker saying "Hello, I would like to book an appointment for next
Tuesday."

Synthesised locally with the Windows SAPI voice, so it carries no licence
and identifies nobody. It exists because a speech detector cannot be
honestly tested on tones and white noise - Silero returns ~0.001 on a
synthetic harmonic stack that sounds vaguely voice-like, and would have
passed a test built from one while failing on every real call.

The file lives in `core/sim/assets/` (the call simulator ships it); the copy
here is a symlink.

Raw PCM rather than WAV: it is exactly what `VoiceSession.push_audio`
receives, so a test can feed it frame by frame with no decoding step in
between to get wrong.

`legacy_create_all.sql` - the Postgres schema that every image before W0-1
built with `Base.metadata.create_all` (models as of 79ef884) and never
stamped. The live database has this shape. Frozen: a migration must adapt to
it, not the other way round.
