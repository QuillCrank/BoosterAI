# Windows runner evidence

Use this standalone checker to compare an authorized Windows runner export to
the independently reviewed scope of an existing request. Preserve the original
export and its provenance. If the host uses another format, keep a documented
mapping of the original source records to the version 1 receipt. Obtain the raw
SHA-256 of the normalized receipt from that reviewed mapping and the raw SHA-256
of the scope from its separate approved record.

```powershell
py -3.12 -I -S -B scripts/windows_runner_evidence_7f4c1ad2.py --scope scope.json --scope-sha256 SCOPE_SHA256 --receipt receipt.json --receipt-sha256 RECEIPT_SHA256
```

Both files are strict UTF-8 JSON, up to 256 KiB each. Identifiers are short ASCII
tokens. Times are UTC with `Z` and optional fractional seconds up to six digits.
The checker only opens the two supplied files. It never interprets evidence
labels or runner identifiers as local paths or commands.

| Object | Version 1 fields |
| --- | --- |
| Scope | `version: 1`, `request`, `files`. The `files` array names the exact case-insensitively distinct logical labels to observe, up to 256. Keep their mapping to actual file roles in the approved scope. |
| Request | `host`, `thread`, `turn`, `action`, `request`, `command_sha256`. Use the original backend request identifier and the hash of the exact reviewed command bytes. The same fields are required in scope and receipt. |
| Receipt | `version: 1`, `platform: "windows"`, `request`, `disposition`, `lifecycle`, `effects`. |
| Start and exit | For `exited`, `lifecycle` contains `start` and `exit`. Start has `record`, `pid`, `started_at`, `launch`. Exit has `record`, `child`, `exited_at`, unsigned Windows `exit_code`, `stdout`, and `stderr`. `child` matches the start PID, creation time and launch token. Each stream supplies `size` and `sha256` of its exact bytes. |
| Effect coverage | `record`, `child`, `covered: true`, `before_at`, `after_at`, `files`. Inventory times bracket start and exit. `files` maps each approved label to `before`, `after`, `effect` and `record`. Match `child` to the start and use a distinct original process-attributed effect record for a changed file. |
| File snapshots | `null` for absence, or `volume` (16 lowercase hexadecimal digits), `file_id` (32), `size`, `mtime_ns`, `sha256`. The comparison recognizes `created`, `removed`, `modified`, `replaced`, and `unchanged`. For `unchanged`, set `record` to `null`. |
| Definitive no launch | `disposition: "not_launched"`, `effects: null`, `lifecycle` with `record`, `recorded_at` and `source_state: "request_rejected_before_launch"`. Use an authoritative runner record that places rejection before launch. |
| Unknown | `disposition: "unknown"`, `lifecycle: null`, `effects: null`. Use this when only a transport outcome is available. |

Exit 0 returns `VERIFIED_EXIT` or `VERIFIED_NO_LAUNCH` with
`evidence_authenticated: false`. The selected packet passed its byte, identity,
chronology and consistency checks. The host or reviewer must establish the
issuer and its authority separately. Equal before and after snapshots describe
file state at the two observation times. A claim about intervening activity
requires original runner evidence supporting that claim. The report's file
counts cover the approved labels.

Exit 1 returns `AMBIGUOUS`. Exit 2 returns `INVALID` for a rejected input, such
as substituted request coordinates, missing effect coverage, child identity
mismatch or a stale digest. A host transport failure without an attributable
process disposition leaves the historical action pending. Use a supported
original runner record or export to resolve it.
