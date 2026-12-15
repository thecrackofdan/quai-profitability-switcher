# Phase 7A read-only hardware compatibility audit

The audit separates an identified device, a readable configured authorization, hardware active-pool evidence, and independent Stratum corroboration. Documented writes and a successful simulation establish different capabilities. **No audited unit is ready for a supervised live pilot or eligible for automatic Apply.**

## Observed results

The target labels and addresses below are anonymized examples. The firmware observations and unsuccessful read outcomes are retained.

| Target | Reported hardware and expected firmware | Live read outcome here | Current approved payout match |
| --- | --- | --- | --- |
| `192.0.2.41` | Bitaxe / AxeOS SHA-256, `v2.13.0b1-28-gdee4339-dirty` | Sandbox denied the management socket | Unavailable |
| `192.0.2.42` | Avalon Q SHA-256, `25052801_14a19a2` | Sandbox denied the management socket | Unavailable |
| `192.0.2.43` | DG Home 1 Scrypt, V1.0.5 expected | Sandbox denied the management socket | Unavailable |
| `192.0.2.44` | DG Home 1 Scrypt, V1.0.4 expected | Sandbox denied the management socket | Unavailable |
| `example-gpu-host` | RTX 3090 KawPoW, quai-kawpow-miner v0.1.3 expected | An existing authorized SSH registration was found. The bounded read-only connection failed before inspection. | Unavailable |

Firmware strings and target assignments in this table were supplied for the audit. They still need live readback from mining-host. No fresh identity, endpoint, payout, worker, process, or active-pool claim is made for these devices. No approved address pair was supplied to this run, and no private capture was produced.

## Firmware evidence and capability matrix

| Profile | Read and active-pool evidence | Write classification | Remaining pilot requirement |
| --- | --- | --- | --- |
| AxeOS `v2.13.0b1-28-gdee4339-dirty` | Configuration readable when the schema and device identity corroborate. Runtime fallback flag is a hint and cannot establish active authorization. | Upstream ancestor documents a write. The installed dirty build remains unqualified. | Exact build provenance, asynchronous commit and reboot behavior on the actual build, reproducible preservation of fallback and unrelated fields, rollback and independent accepted-job evidence. |
| Avalon Q `25052801_14a19a2` | The read adapter validates configuration slot reports and a unique, coherent runtime active flag. A running pool table does not establish persisted readback before activation. | Vendor-documented exact-profile write. No controller write sequence is qualified. | Credential and delimiter behavior, storage and reboot semantics, stable identity and unique active connection after activation, complete reversible config capture. |
| DG Home 1 V1.0.5 | Configuration and active-pool evidence are readable with the supported schema and fresh timestamps. Authentication may be required. | Identification and read capability only. | Exact firmware management contract, verified write shape, preservation of all pool fields, activation and rollback. |
| DG Home 1 V1.0.4 | Identification only. Runtime status and clock semantics are unqualified. | Write unsupported. | Separate validated read path and manufacturer evidence for this version before any write research proceeds to a bench. |
| NVIDIA / quai-kawpow-miner v0.1.3 | Supported read-only GPU, process and standard service inspection. A process socket is transport evidence. | Startup configuration documented. No controller-owned lifecycle is provisioned. | Qualify a newly provisioned dedicated service and bind its process, GPU, configuration, socket, authorized identity and accepted work. |
| Stock AxeOS v2.4.2 | Existing configured-primary read and Phase 5 preview. | Source documented and simulated/tested for the stock profile only. | An isolated stock unit, independent live/effective primary and accepted-job proof, qualified restart and rollback. |

### Bitaxe development firmware

The reported version identifies ancestor `dee4339b01c0108efbc59bef273e7786bd389005` and indicates uncommitted build inputs. The upstream ancestor reads primary pool settings from NVS as `stratumURL`, `stratumPort`, `stratumUser` and transport-related fields. Fallback has its own settings. A supported direct Quai authorization is the full payout address with an optional `.worker` suffix. The audit compares the address canonically and preserves the original capitalization and suffix privately.

The ancestor accepts JSON `PATCH /api/system` with just the `stratumUser` string. The handler processes only present keys, so the narrow upstream operation omits other primary and fallback fields. The handler can return an empty success before the NVS queue commits. Runtime pool settings come from initialization. Plan to verify saved readback and explicitly activate through the documented restart path on an independently qualified unit. The restart route responds before rebooting. A private-network/IP/Origin or AP-mode gate constrains the management interface and does not supply credential identity. The fallback signal and pool connection information are distinct from authorization and fresh accepted work. [Exact ancestor](https://github.com/bitaxeorg/ESP-Miner/commit/dee4339b01c0108efbc59bef273e7786bd389005) [Schema](https://github.com/bitaxeorg/ESP-Miner/blob/dee4339b01c0108efbc59bef273e7786bd389005/main/http_server/openapi.yaml#L529-L548) [Network gate](https://github.com/bitaxeorg/ESP-Miner/blob/dee4339b01c0108efbc59bef273e7786bd389005/main/http_server/http_server.c#L264-L301) [Settings and restart handlers](https://github.com/bitaxeorg/ESP-Miner/blob/dee4339b01c0108efbc59bef273e7786bd389005/main/http_server/http_server.c#L622-L760) [Configuration readback](https://github.com/bitaxeorg/ESP-Miner/blob/dee4339b01c0108efbc59bef273e7786bd389005/main/http_server/http_server.c#L841-L891) [NVS queue](https://github.com/bitaxeorg/ESP-Miner/blob/dee4339b01c0108efbc59bef273e7786bd389005/main/nvs_config.c#L158-L205) [Runtime initialization](https://github.com/bitaxeorg/ESP-Miner/blob/dee4339b01c0108efbc59bef273e7786bd389005/main/system.c#L58-L93) [Fallback and authorize sequence](https://github.com/bitaxeorg/ESP-Miner/blob/dee4339b01c0108efbc59bef273e7786bd389005/main/tasks/stratum_task.c#L420-L547)

### Avalon Q

Canaan publishes the exact firmware's `version` capture alongside the TCP 4028 pool commands. The documented setter is `setpool|<web-user>,<web-password>,<slot>,<pool-url>,<worker>,<pool-password>` for slots 0–2. Here `worker` is the complete configured pool username. Its success response is S/133, can echo sensitive configuration, and asks for a manual restart to activate. The separate reboot operation is documented but was not sent. The `pools` response carries configured slot fields and runtime flags including `Stratum Active`. The audit checks slot 0 separately from the unique active slot, which may differ. Do not equate a successful setter or a runtime table with verified persisted pre-reboot readback.

The vendor reference leaves authentication failure responses, setter escaping, empty credential behavior, persistence after interrupted updates, and unambiguous rollback unverified. A future adapter must preserve the complete same-slot URL and pool password and prove changes are isolated to the intended slot. Plaintext request and response paths require an operator-approved isolated management network and redaction. [Canaan Avalon Q API](https://www.canaan.io/resource/api/avalon-q-commands)

### ElphaPex DG Home 1

V1.0.5 has device captures for `/cgi-bin/pools.cgi` and `/cgi-bin/stats.cgi`. The configured authorization is the pool `user` field. A single recognized `Alive` row on a validated fresh response supports active-pool observation. It still needs Stratum confirmation. V1.0.4 can identify but the existing adapter makes no equivalent payout or freshness assertion.

The vendor-authored Home 1 manual documents a web save workflow with three prioritized pools for an older build. The generic PyASIC ElphaPex HTTP client shows Digest auth and configuration read/write CGI, but the serializer can include operating settings in addition to pools. That implementation does not establish exact Home 1 V1.0.4 or V1.0.5 payload, password preservation, persistence, restart, or rollback. The audit sends only the existing supported pool/statistics reads and can use separately supplied environment-backed auth settings. [Vendor releases](https://www.elphapex.com/support/download?type=Firmware) [Home 1 manual](https://manuals.plus/elphapex/dg-home-1-server-manual.pdf) [V1.0.5 device captures](https://github.com/UpstreamData/pyasic/issues/428) [Generic PyASIC CGI implementation](https://github.com/UpstreamData/pyasic/blob/master/pyasic/web/elphapex.py) [Generic config serializer](https://github.com/UpstreamData/pyasic/blob/master/pyasic/config/__init__.py)

### Linux NVIDIA

The signed v0.1.3 release configures the pool with `[[pool]]` TOML and a `user` field, or explicit CLI arguments that take precedence. The documented flow restarts its systemd unit after editing. The standard service can use a configurable service account, runs privileged tuning in its startup sequence, and has its own restart policy. A controller should provision a separate dedicated lifecycle on an approved bench, pin the executable and configuration, verify effective CLI overrides and token-file permissions without reading token contents, and match NVIDIA PID attribution to executable, start time, unit MainPID and cgroup. The audit can read the existing standard unit and its membership. This provides evidence about the current supervisor and never grants lifecycle control. An on-disk TOML file is configured-only evidence because it may have changed since startup. [Signed release](https://github.com/mpoletiek/quai-kawpow-miner/releases/tag/v0.1.3) [Pool and CLI config](https://github.com/mpoletiek/quai-kawpow-miner/blob/v0.1.3/README.md#L157-L174) [Service operations](https://github.com/mpoletiek/quai-kawpow-miner/blob/v0.1.3/README.md#L307-L347) [Standard unit](https://github.com/mpoletiek/quai-kawpow-miner/blob/v0.1.3/dist/quai-kawpow-miner.service#L18-L34)

## Read-only preflight on mining-host

Provide a private `addresses.json` with fields `quai` and `qi` for the operator-approved same-zone pair. Without this file, the audit can classify the ledger of a valid reported address, but the exact match is unknown. Provide a different pair for a miner when applicable. The examples opt into a fresh Stratum workers GET against the existing named profile. Omit `--live-stratum` to read only the existing cache. Neither path writes the inventory database. Add `--dg-config ./devices.json` for a DG read when that file contains the target and pre-existing authorized environment references.

```sh
cd /path/to/quai-profitability-switcher
python3 -B -m unittest discover -q
audit_dir="$(mktemp -d /tmp/quai-phase7a.XXXXXX)"
approved="$HOME/.local/state/quai-switcher/addresses.json"

python3 -B -m hardware_audit --asic axeos 192.0.2.41 --config nodes.json --node mining-host --live-stratum --addresses "$approved" --private-out "$audit_dir/bitaxe.json"
python3 -B -m hardware_audit --asic avalon 192.0.2.42 --config nodes.json --node mining-host --live-stratum --addresses "$approved" --private-out "$audit_dir/avalon.json"
python3 -B -m hardware_audit --asic dg1 192.0.2.43 --config nodes.json --node mining-host --live-stratum --addresses "$approved" --private-out "$audit_dir/dg1-171.json"
python3 -B -m hardware_audit --asic dg1 192.0.2.44 --config nodes.json --node mining-host --live-stratum --addresses "$approved" --private-out "$audit_dir/dg1-219.json"
python3 -B -m hardware_audit --ssh example-gpu-host --service-config --config nodes.json --node mining-host --live-stratum --addresses "$approved" --private-out "$audit_dir/gpu.json"
```

The audit repeats bounded ASIC reads to detect differences in identity, firmware, endpoint or complete authorization, and suppresses a private baseline if there is a contradiction. Output separates configured and active matches from the Stratum result. Worker suffixes, full payout addresses and recorded endpoints go only to the explicitly requested, newly created mode-0600 file. Credentials and raw management payloads are excluded from both outputs. The capture is an authorization baseline. Future rollback of a full slot still needs verified access to all fields that a setter rewrites.

## First supervised candidate and Phase 7B plan

**Start with a spare Avalon Q on the exact documented firmware.** It is the strongest candidate among the five audited profiles because the manufacturer publishes both read evidence and the firmware-matched setter. It still needs a separately authorized maintenance window and an isolated non-production device. A reproducible stock Bitaxe build could become a narrower candidate once active-pool evidence and activation are qualified. The reported dirty Bitaxe is unsuitable as the initial pilot.

1. Run the read-only checks and establish an approved QUAI/QI pair, device and firmware fingerprint, fixed endpoint and exact worker suffix. Capture all fields needed to restore the original slot through a future setter. Keep secrets in a private authorization store.
2. Implement an exact-firmware, simulated adapter with minimum changed fields. For Avalon qualify secure credential provisioning, framing and escaping, readable pending versus active state, and a bounded activation procedure. Test the old and new configurations as distinct states.
3. Exercise interruptions before write, after write, before activation, and during rollback. Bind one approval to the specific device, expected before/after configuration and activation window. Journal intent before write. Reconcile after restart without replaying an uncertain command.
4. Verify readback, new active authorization, a fresh job issued under that same payout, and accepted work from the specific device session. Require independent evidence before commit and cooldown. If verification fails, restore only an unambiguously known state and confirm the restore. Latch ambiguous outcomes for review.
5. Request separate authorization for one supervised bench switch and return sweep. Keep automatic Apply disabled until hardware, independent upstream evidence, and actionable profitability have all been qualified.

The exact Avalon Q profile now has an in-memory, journal-integrated write simulation. The [Phase 7B guide](PHASE7B.md) documents the simulation, read-only check, and remaining bench qualification.
