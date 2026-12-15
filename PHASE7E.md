# Scrypt qualification and owned KawPoW lifecycle

Phase 7E keeps real miner control disabled. The KawPoW implementation adds an offline launch specification, private atomic staging, lifecycle faults, and controller and host restart reconciliation to the Phase 7D simulator. The Linux service file is an inactive template with a launch interlock. No service was installed or enabled. The existing RTX 3090 process remains outside the controller's ownership.

## Firmware and service readiness

| Target | Evidence and current status | Required before a supervised hardware test |
| --- | --- | --- |
| DG Home 1 V1.0.5 | The operator reported consistent readback, active pool observation and Stratum agreement. The exact-version captures show `/cgi-bin/pools.cgi` and `/cgi-bin/stats.cgi` reads and an operating-mode write. They do not show a pool setter. The capture author used Basic authentication, while the generic PyASIC ElphaPex client uses Digest. The generic setter and older three-slot web Save workflow do not qualify this build. No firmware-backed write simulator was added. | Obtain an exact-firmware authorized trace or documented contract for the write endpoint and authentication, partial versus complete fields, credential and fallback preservation, saved readback separate from active evidence, activation and persistence, and restoration of the full original settings. |
| DG Home 1 V1.0.4 | Identification only in this controller. Exact-version raw pool and clock evidence remains missing. In the V1.0.5 capture, `STATUS.when` and `STATUS.timestamp` advance together across samples while appearing on elapsed and epoch scales. This does not identify the clock on V1.0.4. No reader change was made. | Obtain independently timed V1.0.4 samples spanning connection states or a separately authorized controlled bench reset. Establish freshness, slot count and runtime meaning for this build. Qualify writes separately. |
| Avalon Q `25052801_14a19a2` | Source-reviewed command and both directions covered by its existing simulation. | Phase 7B saved-state, reboot, firmware, accepted-work and rollback bench qualification. |
| Dirty AxeOS `v2.13.0b1-28-gdee4339-dirty` | A hypothetical fixture exercises the state machine. The actual binary remains unsupported for writes. | Exact deployed build provenance and verified activation, readback and rollback. |
| RTX 3090 / quai-kawpow-miner v0.1.3 | Source-reviewed single-pool launch specification, durable private fixture state, verified rollback in simulation. No owned service provisioned. | A separate account and service, version-pinned binary, GPU UUID and logical index verification, trusted PID/start time/cgroup attribution, verified Stratum jobs and accepted shares, and separately authorized supervised activation. |

Sources for DG are the [exact V1.0.5 capture](https://github.com/UpstreamData/pyasic/issues/428), [firmware catalog](https://www.elphapex.com/support/download?type=Firmware), [generic client](https://github.com/UpstreamData/pyasic/blob/master/pyasic/web/elphapex.py), and [vendor-authored older Home 1 manual](https://manuals.plus/elphapex/dg-home-1-server-manual.pdf). A safe V1.0.5 qualification can start by reviewing the firmware image or a sanitized browser capture from an isolated authorized spare. Record ordered pool and fallback URL/worker/password fields and any other settings replaced by Save. A mask or omission is insufficient to reconstruct the original password. Do not probe a write endpoint to establish its behavior. No new live captures were made here.

## Provisioning and lifecycle

[The inactive systemd template](deployment/quai-owned-kawpow.service) describes a separate bench service, account, private state/runtime directories and bounded startup and shutdown. It has no boot-install section, disables automatic restart, and contains an always-failing `ExecCondition`. Nothing in this release installs the template, removes its interlock, signals a process, or replaces an existing miner. Static assertions validated the template. The sandbox blocked `systemd-analyze verify` at socket setup with `SO_PASSCRED failed: Operation not permitted`.

The launch specification validates a selected logical GPU index and stable GPU UUID, a SHA-256 pin for the v0.1.3 binary, an explicit Stratum URL and worker, and independently supplied QUAI and QI addresses from the same zone. It can render an argv or a single-pool TOML draft. Supported arguments preserve the full endpoint, password and selected GPU, including the temperature and status interval options. The simulator retains the complete argv in both directions and refuses a different observed executable version, digest or UUID/index mapping. This is a deliberately restricted single-pool provisioning path. Existing mixed CLI/TOML setups, fallback lists and unreviewed settings must be qualified before adoption into a new service. [Signed v0.1.3 release](https://github.com/mpoletiek/quai-kawpow-miner/releases/tag/v0.1.3) [Exact config and CLI](https://github.com/mpoletiek/quai-kawpow-miner/blob/v0.1.3/README.md#L157-L174) [Example TOML](https://github.com/mpoletiek/quai-kawpow-miner/blob/v0.1.3/dist/miner.example.toml#L57-L81) [Service lifecycle](https://github.com/mpoletiek/quai-kawpow-miner/blob/v0.1.3/README.md#L307-L347)

Draft output is separate from the future service's active TOML path. The private lifecycle record stores both complete launch vectors through atomic mode-0600 replacement in an owner-private directory. The Phase 5 per-device lock serializes the transaction. The GPU simulator records prepared, stopped, and started states, checks ownership and deadline before changing process state, and checks that the new process generation and launch digest match the durable record. Its process evidence includes boot identity, PID, start identity, cgroup, binary pin and GPU mapping. These observations are simulated. A future Linux adapter must obtain each value independently from the installed unit, executable, procfs and GPU inventory.

Recovery reads the durable lifecycle record and switching journal. If the expected process from the same boot still matches, the controller can check active Stratum and fresh accepted work before committing. A changed boot, incomplete stage, wrong process identity or missing evidence blocks the attempt and never launches another process or replays a write. Rollback is also journaled and requires an unambiguous recorded before/after state. A verified simulation is distinct from a hardware-qualified rollback or supervised approval, which remain off in the dashboard.

## mining-host verification

From the project checkout, run the offline simulation and all regressions:

```sh
cd /path/to/quai-profitability-switcher
python3 -B -m unittest discover -q
python3 -B -m multi_simulation
python3 -B -m multi_simulation --fault activation_failure
python3 -B -m multi_simulation --fault interrupted_write
python3 -B -m multi_simulation --fault uncertain_rollback
python3 -B -m multi_simulation --fault host_restart
python3 -B -m multi_simulation --fault no_share
python3 -B -m multi_simulation --fault stale_job
python3 -B -m multi_simulation --fault interrupt
```

The ordinary run completes both directions across the Avalon, owned KawPoW and clearly labeled hypothetical fixtures. A missing share verifies the original payout after rollback. Activation failure, interrupted staging, stale jobs, uncertain rollback and a changed boot latch the GPU context. An interruption after a proven activation can reconcile with no replay. Other miners continue under every GPU fault.

The following are read-only. The SSH check requires the existing authorized `example-gpu-host` profile. The offline verifier accepts a private JSON file with the `LaunchSpec` fields `gpu_uuid`, `gpu_index`, `executable_sha256`, `endpoint`, `worker`, `quai`, `qi`, `pool_password`, and optional `temp_limit` and `status_secs`. It emits a redacted result and starts no process.

```sh
python3 -B -m hardware_audit --asic dg1 192.0.2.43
python3 -B -m hardware_audit --asic dg1 192.0.2.44
python3 -B -m hardware_audit --ssh example-gpu-host --service-config
python3 -B -m owned_kawpow --validate "$HOME/.local/state/quai-switcher/owned-kawpow.json"
```

## First supervised test prerequisites

For **Scrypt**, first obtain the evidence in the matrix on an authorized exact-firmware spare. Confirm save and activation behavior from a controlled capture, including each field needed to restore the original config. Test the isolated simulator before seeking separate per-device approval. Confirm accepted work belongs to a newly authorized job at the unchanged Stratum destination.

For **KawPoW**, provision a separate GPU and service identity and pin binary and GPU mapping through an independent inventory check. Confirm there is no competing miner on the selected GPU. Review atomic promotion from the private draft to the dedicated active TOML and run the pinned miner's documented config check as the service account in a separately authorized bench. Verify a stop completes and the owned cgroup is empty before starting a new generation. If graceful stop times out, block without starting a second process. Bind the new invocation, active configuration and accepted work before commit. Requalify rollback and restart behavior under actual Linux/systemd supervision, then request one expiring per-device forward and revert authorization. This release keeps the interlock in place. Protocol-implied QUAI/QI parity stays informational and cannot authorize dispatch.
