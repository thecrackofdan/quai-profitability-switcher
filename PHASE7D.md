# Multi-algorithm payout switching simulation

The standalone harness drives one shared test preference, QUAI → QI → QUAI, through independent device policy contexts. It uses the Phase 5 journal, approval tokens, device-bound activation windows, cooldown and restart reconciliation. Each run creates an isolated temporary journal. Every pool and payout identity is synthetic. No simulation command accepts a host, production configuration, transport, journal path or credential. The production dashboard has no simulation route, and automatic Apply remains disabled.

## Compatibility matrix

| Target | Phase 7D result | Activation and remaining evidence |
| --- | --- | --- |
| SHA-256 Avalon Q `25052801_14a19a2` | Both directions with the existing Phase 7B firmware-source-reviewed simulator. | Models the documented restart and complete slot retention. Actual persisted versus active readback, credential framing and a device-attributed accepted-job verifier still require the separate Phase 7B bench. [Canaan Avalon Q commands](https://www.canaan.io/resource/api/avalon-q-commands) |
| Scrypt DG Home 1 V1.0.5 | Real firmware remains unsupported for writes. Both directions are covered by a separately labeled hypothetical pool fixture. | The Phase 7A read path validates fresh pool reports, checks stable ownership and distinguishes the configured slot and unique active pool. Generic ElphaPex CGI code and Home 1 status captures do not establish an exact V1.0.5 reversible setter, preservation of masked or omitted credentials, or activation and persistence semantics. A real adapter needs exact-version saved and active readback, all ordered pool URL/user/password records including empty slots, selected slot or priority, and every non-pool field the setter rewrites. [V1.0.5 device capture](https://github.com/UpstreamData/pyasic/issues/428) [Generic ElphaPex client source](https://github.com/UpstreamData/pyasic/blob/master/pyasic/web/elphapex.py) [Manufacturer firmware catalog](https://www.elphapex.com/support/download?type=Firmware) |
| Scrypt DG Home 1 V1.0.4 | Identification only. The harness confirms an unsupported result. | The pool schema, clock and active-state semantics remain unqualified. Keep parsing unchanged until captures specific to this firmware establish those rules. [Phase 7A evidence](PHASE7A.md#elphapex-dg-home-1) |
| SHA-256 AxeOS `v2.13.0b1-28-gdee4339-dirty` | Real firmware remains unsupported for writes. A distinctly named hypothetical Bitaxe fixture covers both directions without a manufacturer command. | The reviewed ancestor has a one-field `PATCH /api/system` path and discusses runtime initialization and restart. Uncommitted changes leave the installed artifact's exact behavior unqualified. Obtain a reproducible build and establish asynchronous persistence, active-primary state and rollback before proposing an adapter. Stock v2.4.2 simulation retains its existing scope. [Ancestor settings and restart handlers](https://github.com/bitaxeorg/ESP-Miner/blob/dee4339b01c0108efbc59bef273e7786bd389005/main/http_server/http_server.c#L622-L760) [Phase 7A evidence](PHASE7A.md#bitaxe-development-firmware) |
| KawPoW RTX 3090, `quai-kawpow-miner` v0.1.3 | Both directions with a software-source-reviewed, controller-owned lifecycle simulator. No existing process is eligible. | Validates an approved single-pool launch argv in memory, changes only the address within `--user`, and preserves option spelling, full pool URL and explicit GPU selection. The fixture stages the new configuration, stops and starts its owned in-memory process, then checks the new process generation and Stratum activity. Upstream documents startup settings, config validation and a controlled restart. [Signed v0.1.3 release](https://github.com/mpoletiek/quai-kawpow-miner/releases/tag/v0.1.3) [Configuration and validation](https://github.com/mpoletiek/quai-kawpow-miner/blob/v0.1.3/README.md#L157-L174) [Service lifecycle](https://github.com/mpoletiek/quai-kawpow-miner/blob/v0.1.3/README.md#L307-L347) |

The hypothetical ASIC fixtures model a whole in-memory pool configuration and controlled activation. They preserve the original authorization suffix, endpoint, password and fallback entries. They do not implement wire payloads, credentials or claimed manufacturer activation behavior. The production compatibility matrix continues to show the real DG Home 1 and dirty AxeOS builds as unqualified for writes.

## Harness and verification

Each round generates a fresh explicit test-only recommendation per miner. The existing recommendation input field labels the synthetic basis `operator_supplied`; no actual valuation is collected or manufactured. Each miner has distinct approved payout addresses, worker, endpoint and hardware identity. Session verification requires device-bound attribution, a matching job issued in the new session and a higher accepted-work counter than the previous target baseline. Saved settings, active session, and accepted work appear separately in the JSON report. The harness also validates peer configuration isolation and the journal's observed payout.

- Normal run confirms both directions for all four fixture instances and verifies cooldown.
- `no_share` withholds target work from the GPU fixture. The journal confirms the original payout after rollback, while the other miners continue.
- `stale_job` presents accepted work referring to a job older than the new connection. The journal blocks the GPU and no retry occurs on the reverse round.
- `interrupt` simulates controller interruption after activation. A new controller reconciles confirmed work by reading the journal and retained simulated miner state. The command counts activation events and reports whether a write was replayed.

## Separate future GPU provisioning and controlled test order

1. Qualify the existing Avalon exact-firmware workflow first on a separate authorized spare. Establish its actual saved/readback and activation semantics, observe per-device authorization and accepted new-job work, and prove a reversible return with the Phase 7B safeguards.
2. Provision a new dedicated GPU service on an authorized bench. Pin the signed binary, service user, cgroup and GPU UUID mapping. Use an owned mode-restricted startup configuration and review all effective options and credential paths. Use the version-pinned configuration validator as that service user. Do not adopt the currently running miner. Treat config-file/CLI ambiguity, multiple pools, externally owned processes and unexpected launch options as unresolved until qualified.
3. Reconcile the unit, process start identity, executable and GPU before any separately authorized maintenance event. Stage the full configuration atomically, check the approved single-field diff, confirm bounded graceful exit of only the owned instance and bind the replacement process to its active Stratum session. Complete the forward and return changes only with an accepted share from a job issued under the newly authorized identity. A safe rollback requires the original startup configuration and continued control of the exact lifecycle. Uncertain outcomes stay blocked.
4. Defer DG and dirty AxeOS live change attempts until exact firmware-specific write, persistence and rollback contracts are available. Require an independent economic signal before considering automatic dispatch.

## Run on mining-host

Simulation and regression require no network access:

```sh
cd /path/to/quai-profitability-switcher
python3 -B -m unittest discover -q
python3 -B -m multi_simulation
python3 -B -m multi_simulation --fault no_share
python3 -B -m multi_simulation --fault stale_job
python3 -B -m multi_simulation --fault interrupt
```

For separately approved existing devices, these commands are read-only. The GPU command requires the already authorized `example-gpu-host` SSH profile.

```sh
python3 -B -m hardware_audit --asic avalon 192.0.2.42
python3 -B -m hardware_audit --asic dg1 192.0.2.43
python3 -B -m hardware_audit --asic dg1 192.0.2.44
python3 -B -m hardware_audit --asic axeos 192.0.2.41
python3 -B -m hardware_audit --ssh example-gpu-host --service-config
```

See [Phase 7A](PHASE7A.md#read-only-preflight-on-mining-host) for private payout identity comparison and optional fresh Stratum corroboration.

[Phase 7E](PHASE7E.md) adds the inactive owned-service template, durable lifecycle fixture state, and activation, interruption, uncertain rollback and host-restart tests.
