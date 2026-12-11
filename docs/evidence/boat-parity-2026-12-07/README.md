# Boat qualification evidence

The archive contains the final runs on two KWin ABIs and the preliminary
attempts used to diagnose the guest setup and Kate reopen. The input text,
user data and application homes were disposable fixtures.

- `kwin-6.8.4/` and `kwin-6.8.3/` contain the environment manifests, harness
  status and per-case logs. The nested MCP directories contain the initialized
  tool catalog, request and response pairs and server stderr.
- `preflight/` and `boat/` contain the preliminary outcomes, signed RPM
  checks and matched source header hashes for the disposable test guest.
- `summary.json` gives per-ABI counts. `sha256.txt` identifies the archive.
  `sandbox.json` records trial usage and cleanup.

The Kate log cases record the exact UTF-8 bytes and a native Undo observation.
KWin UUIDs and observed pointer coordinates are retained. Expired handles
and private bus addresses were specific to deleted test sessions.
[Qualification matrix](../../MACOS_COMPUTER_USE_PARITY.md).
