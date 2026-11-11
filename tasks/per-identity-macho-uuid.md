# Per-identity Mach-O UUID for each launcher

Status: released 2026-11-11 as v0.2.4 (Moritz: "Release v0.2.4"; GitHub release + PyPI, uv tool upgraded). Open only until hav-assistant confirms the re-wrap. HAV re-wrap commands handed to hav-assistant. Dispatched from hav-assistant (session 563e9fee), Moritz approved ("tcc-venv-fix: yes").

## Problem (measured 2026-11-11)

1. tcc-venv compiles `trampoline.c` once per arch and only re-signs it per identity, so every
   launcher of one build shares the Mach-O `LC_UUID`. Read with `dwarfdump --uuid` or
   `otool -l <bin> | grep -A2 LC_UUID`: `12A76CE9-06F3-34B2-8B7A-C810227E3BBC` for hav,
   webshell and fileindex-mcp; `D1E3F3B9-…` for whatsapp-mcp and winmgr (older build).
2. macOS Local Network privacy (NetworkExtension) caches UUID → signing identifier in
   `/Library/Preferences/com.apple.networkextension.uuidcache.plist`. That UUID maps to the
   first identifier it saw, `local.tcc-venv.hav.1a4b43cc`.
3. hav-assistant moved from `~/workspace/hav-assistant` to `~/workspace/iot/hav-assistant`;
   its identifier became `local.tcc-venv.hav.c4a3013f`. Every new Local Network entry in
   `/Library/Preferences/com.apple.networkextension.plist` (even after a fresh dialog and
   Allow for a renamed launcher) was recorded with the stale `hav.1a4b43cc`, the running
   `c4a3013f` binary never matched, and the HAV daemon gets `[Errno 65] No route to host`
   to the Voice PE (192.168.10.55:6053). Allow changes nothing.
4. Side note: the dialog cuts the process name at 15 chars ("python-tcc-hav-").

## Goal

Each identity gets its own `LC_UUID`, derived deterministically from the identifier (e.g.
UUIDv5/sha256 of `<identifier>` truncated to 16 bytes with version bits), patched into the
Mach-O **before** codesigning, so the cached signed bytes stay stable per identifier and
re-wraps after `uv sync` keep cdhash and grants.

## Constraints

1. List every tcc-venv launcher on this machine first (`find ~/workspace -path '*/bin/python-tcc-*' -type f -not -path '*/node_modules/*'`, plus `~/.cache/tcc-venv`) with its identifier, UUID and which TCC services it holds (FDA, Local Network, Automation) if visible.
2. Do not force a re-grant on projects that work today. Preferred: existing signed-cache entries keep being used unchanged; only identities without a cache entry, or an explicit `wrap --rebuild`/similar for one venv, get the new per-identity UUID. If that is not clean, report the trade-off and ask Moritz before changing behaviour for all projects.
3. HAV's identity `local.tcc-venv.hav.c4a3013f` already has a (shared-UUID) cache entry; it must end up with its own UUID. The HAV venv is `/Users/mmoeller/workspace/iot/hav-assistant/.venv` (pyvenv.cfg `prompt = hav`).
4. Work in tcc-venv only. Do not edit, commit or restart services in hav-assistant; when the release is ready, report the exact commands for hav-assistant (re-wrap HAV, `control --config control.yaml start gpt`) and the hav-assistant session runs them. `gpt` is stopped until then.
5. Tests: add a regression test (two identities from one build → distinct UUIDs; same identity re-wrap → identical bytes/cdhash; signature verifies with `codesign -v`).
6. Releases/tags/publishing need Moritz's direct confirmation.

## Acceptance

1. `otool -l` on two freshly wrapped launchers shows different `LC_UUID`s; `codesign -dv` shows the expected identifiers.
2. Re-wrap of the same venv reproduces identical bytes.
3. Report lists every affected launcher and whether its grants change.

## Result (2026-11-11)

1. `_atomic_install(sign=True)` replaces every `LC_UUID` with
   `uuid5(LC_UUID_NAMESPACE, identifier + "\0" + cputype)` before `codesign`; a restore
   (`sign=False`) still copies cached signed bytes verbatim. Cache key unchanged, so no
   launcher that works today is re-signed. Cache miss or `wrap --rebuild` → per-identity.
2. Side finding: without the patch a cold-cache rebuild of the same identity was NOT
   byte-identical (the linker hashes the random `mkstemp` staging name into its
   UUID/linker signature). With the patch it is, so a lost cache no longer costs a grant.
3. Tests: `tests/test_identity_uuid.py` (4 cases); with the patch disabled 3 fail.
   `wrap`/`status` print the UUID and flag a shared one.
4. HAV will get `A3AFBD1F-B9E1-559C-B149-19B2ACF5A97E` (identifier `local.tcc-venv.hav.c4a3013f`).

## Inventory (2026-11-11, before the change)

Grants read from `/Library/Application Support/com.apple.TCC/TCC.db` (path-keyed rows,
cdhash csreq) and `com.apple.networkextension.plist` (Local Network, by identifier).
The user TCC.db (Automation) is not readable from this session, so Automation is unknown.

| Launcher | Identifier | LC_UUID | Visible grants | Changes with this fix? |
|---|---|---|---|---|
| iot/hav-assistant `python-tcc-hav` | local.tcc-venv.hav.c4a3013f | 12A76CE9 (shared) | none under this identity; LN entries (4) recorded for stale `hav.1a4b43cc`; FDA row for the old path, denied | yes, after `wrap --rebuild` (new cdhash + UUID → re-allow LN once) |
| file-butler | local.tcc-venv.file-butler.c58853ca | 12A76CE9 | FDA row, auth 0 (off) | no |
| webshell/backend | de.mxs.webshell.webshell.9b554593 | 12A76CE9 | FDA row, auth 0 (off) | no |
| mcp/gmail-mcp | local.tcc-venv.gmail-mcp.079e8577 | 12A76CE9 | none visible | no |
| mcp/fileindex-mcp | local.tcc-venv.fileindex-mcp.0287383c | 12A76CE9 | none visible | no |
| mcp/whatsapp-mcp | local.tcc-venv.whatsapp-mcp.2e3b666f | D1E3F3B9 (older build) | Local Network entry; FDA row auth 0 | no |
| winmgr | local.tcc-venv.winmgr.74c85b72 | D1E3F3B9 | Accessibility allowed (cdhash matches) | no |
| laboda/laboda-concile | local.tcc-venv.laboda.a3bf6128 | D1E3F3B9 | none visible | no |
| tcc-venv (own .venv) | local.tcc-venv.tcc-venv.d7fd6a62 | D1E3F3B9 | none visible | no |

Every installed binary is byte-identical to its signed-cache entry, so plain re-wraps
restore them unchanged. Residual risk: the eight unchanged launchers still share a
build UUID; if one of them needs Local Network and gets attributed to a sibling,
`tcc-venv wrap --rebuild <venv>` fixes it (one re-grant). The NE uuidcache no longer
contained 12A76CE9 at 14:33 today; D1E3F3B9 appears twice.

Stale signed-cache entries (not touched): `hav.1a4b43cc`, `hav-assistant.c4a3013f`, the
`30a706af…`/untagged generations — see `tasks/explain-cache-wrapper-identities.md`.
