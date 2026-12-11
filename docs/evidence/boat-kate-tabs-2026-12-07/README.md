# Same-window Kate tab regression

The pilot and all three repeat runs passed on Fedora 45 with signed KWin
`6.8.3-2.fc45`, Qt `6.11.2-3.fc45` and Kate `26.08.3-1.fc45`. The guest
KWin executable and library hashes matched the JamesOS hashes retained in
the [earlier qualification](../boat-parity-2026-12-07/README.md).
The public MCP production code came from `c5b6b93`.

Two distinct documents contained `A🧪|old|Z\n` and selected `old` at
Unicode offsets `[3, 6)`. Ctrl+PageDown switched the active document from
A to B while retaining the same window UUID, registered Qt root, compositor
generation, active window and pointer position. Kate's Copy confirmed B's
selected text. The next public text call used A's original receipt without
a new accessibility snapshot or text inspection. Its age was bounded by
2.189 to 2.657 seconds across the runs, within the 30-second lifetime.

All four submissions returned `refused` with `dispatched: false` from the
registered control's text-profile check. Native Copy of each full buffer
and the saved files agreed byte for byte. The fresh B receipt then
verified `A🧪|é🧪-longer|Z\n` in B alone, preserving the decomposed accent,
astral character, and newline.

The [raw archive](qualification.tar.gz) contains the per-run tool catalogs,
MCP transcripts, signature and ABI checks, and test logs. The
[validated outcomes](summary.json) include both buffers, exact saved
UTF-8 bytes, and receipt timing for each run. The [cleanup record](sandbox.json)
covers the single trial sandbox.
