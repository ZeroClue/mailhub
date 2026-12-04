# 0.1.31 pooled acceptance findings

Date: 2026-12-04

## Initial pooled REST run

The first pooled live attempt bundled DMS folder listing, the Gmail bridge
search, two sends, and Sent-folder searches into one `TestClient` process. It
had no per-step timeout or timing output, so it was not a useful isolation
probe. It remained stuck for approximately 29 minutes, well above the expected
2–4 minute total, and was stopped before any sends.

Observed order:

1. The DMS folder-list request completed and the script advanced to the next
request.
2. The pooled Gmail bridge search for `cloud.co.za` in `INBOX` raised
   `imaplib.IMAP4.error: EXAMINE command error: BAD [b'Could not parse command']`.
3. The planned sends and Sent-folder searches did not run.

The older 0.1.30 unpooled bridge search returned 50 messages. Isolated probes
below confirmed that both pooled and unpooled paths return 50 messages in
roughly 22 seconds; the earlier error was not reproduced.

## Next probes

Run one operation per process, print elapsed time and status, and enforce an
outer timeout. Compare pool-enabled and pool-disabled paths for DMS send, Gmail
send, DMS Sent search, Gmail Sent search, then back-to-back same-account sends.
Keep account configuration changes in memory; do not write the live config.

The Gmail Sent probe exposed a separate mailbox syntax bug shared by pooled
and unpooled paths: the search operation passed `[Gmail]/Sent Mail` to
`imaplib.select()` without IMAP quoting, and both modes received `EXAMINE BAD`.
The search path now quotes the mailbox, with a regression test. The post-fix
probes both succeed.

## Isolated results

- Pooled DMS send (`armin_coolminds`): **PASS**, 0.88 s; `sent_copy=true`,
  `sent_copy_error=false`. The first harness attempt was denied immediately
  because it omitted the configured send policy; the harness now initializes
  Core the same way as the REST app, and this corrected retry sent successfully.
- Unpooled DMS send (`armin_coolminds`): **PASS**, 0.49 s;
  `sent_copy=true`, `sent_copy_error=false`. Pooled latency was 1.8x the
  unpooled send (difference 0.39 s), with no hang or sent-copy regression.
- Pooled Gmail send (`zeroclue_gmail`): **PASS**, 8.39 s;
  `sent_copy=true`, `sent_copy_error=false`.
- Unpooled Gmail send (`zeroclue_gmail`): **PASS**, 6.25 s;
  `sent_copy=true`, `sent_copy_error=false`. Pooled latency was 1.3x the
  unpooled send (difference 2.14 s), with no hang or sent-copy regression.
- DMS Sent-folder search: pooled **PASS** in 0.16 s, one result; unpooled
  **PASS** in 0.16 s, one result.
- Gmail Sent-folder search: pooled **FAIL** in 1.71 s and unpooled **FAIL** in
  2.06 s, both with `EXAMINE command error: BAD [Could not parse command]`.
- After quoting the mailbox, pooled Gmail Sent-folder search **PASS** in
  2.76 s, one result; unpooled **PASS** in 2.99 s, one result.
- Required Gmail bridge search (`cloud.co.za`, `INBOX`): pooled **PASS** in
  22.07 s, 50 results; unpooled **PASS** in 22.36 s, 50 results.
- Two overlapping DMS sends: initial pooled pair completed in 0.65 s and
  0.68 s, both with sent-copy success; unpooled pair completed in 0.67 s and
  0.65 s, also with sent-copy success. A repeated instrumented pooled pair
  reported lease-acquire calls at 0.140 s and 0.183 s, with sends completing
  in 0.48 s and 0.53 s. A final occupancy-instrumented pooled pair logged
  the second acquire with one connection opening, waited 0.196 s (versus
  0.139 s for the first acquire), and completed both sends in 0.50 s and
  0.54 s. This confirms the single-connection pool serialized connection
  acquisition without a material delay or hang.

All isolated probes used a 45 s per-operation deadline and a 55 s outer
process timeout. Pool settings were changed in memory only. The original
bundled TestClient run had no bounded per-operation deadlines and was stopped;
its long elapsed time was not reproduced in the isolated acceptance probes.
