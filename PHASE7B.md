# Avalon Q payout switching simulation

**Scope:** Canaan Avalon Q, firmware `25052801_14a19a2`, SHA-256. The operator's Phase 7A observations established consistent readback, exact approved QUAI matches for configured and active payout, and independently correlated Stratum authorization on the production unit. Phase 7B used that baseline as context and made no requests to the production miner.

## Firmware command evidence

Canaan documents plaintext TCP port 4028 with one ASCII command, illustrated without a newline. The setter is `setpool|<web-user>,<web-password>,<slot>,<pool-url>,<worker>,<pool-password>`. Slots are 0–2. The worker field carries the complete Stratum authorization string. The documented S/133 reply echoes the slot, URL, username and pool password and says activation requires a restart. Canaan documents `ascset|0,reboot,0` separately with an S/119 acknowledgement. The simulator uses those frames and checks the expected response structure, echo and timestamp before proceeding. [Canaan Avalon Q command reference](https://www.canaan.io/resource/api/avalon-q-commands)

Canaan supplies no exact setter escaping or empty-field contract for this profile. The simulator rejects empty fields sent to the setter, whitespace, control characters, commas, pipes and backslashes. It never guesses credentials or uses vendor defaults. The production read path remains the existing allowlisted `version` and `pools` probes. Live framing, authentication failures, persistence, and command behavior still need bench qualification. The simulator's separate saved-state view is an explicit fixture. Canaan's runtime `pools` response does not establish that view on an actual miner.

## Transaction and safeguards

The in-memory adapter requires a complete snapshot of slots 0–2 in both saved and runtime views, the exact firmware and hardware identity, the same active slot, valid operator-supplied address pair, and a fresh recommendation with an independent fixture price basis. Empty unused slots are explicit records. A payout replacement preserves the selected slot's original URL, password, priority and exact worker suffix. It also preserves all secondary and fallback records. Only the address in the selected slot's authorization changes.

Simulated Apply requires a fresh preview token and a device-bound grant with an explicit opening and closing time of at most ten minutes. The token binds hardware identity, firmware, endpoint, worker, current and target payout, recommendation, and a keyed digest of the untouched slot fields. Before the setter and activation, the adapter checks the permission and deadline again. Credentials are injected in memory with redacted representations. The complete rollback snapshot stays in memory. The existing private Phase 5 journal stores intent, before/after fingerprints, and the original authorization username. The journal omits web and pool passwords and does not record raw command frames or device responses.

The simulator models setter acknowledgement, saved-config readback, activation, active-pool readback and accepted work separately. Commit requires a newer connected session and valid new accepted work, attributable to the simulator's device identity and a matching job issued under the intended payout. A settled but unverified new payout can be rolled back within the approved window if all retained hardware state still matches the expected before/after states. Rollback uses the same readback, activation and accepted-work checks. An uncertain setter or restart result latches the journal. A controller restart can confirm a clearly completed in-flight transaction from fresh evidence, but never replays a setter or restart. Missing or ambiguous evidence requires review.

The bench entry point accepts only the concrete in-memory simulator and has no socket writer. The dashboard shows that the exact firmware has simulation coverage while keeping pilot and Apply ineligible. No browser endpoint can invoke the Avalon bench adapter. Protocol-implied price parity cannot supply its recommendation.

## Separately authorized bench requirements

1. Use a spare isolated Avalon Q with the exact firmware, verified controller identity, and a confirmed one-device maintenance window. Securely provision explicit web credentials. Use an isolated management network because Canaan's example supplies credentials over plaintext and the response can echo a pool secret.
2. Record every slot and prove how to read original and pending persisted values separately from runtime values. Qualify documented framing, actual acknowledgement, credentials and authentication failures, empty-slot and delimiter behavior, preservation of unrelated settings, and latency from acknowledgement to usable readback. If any preserved field is unreadable or masked with no approved trusted baseline, defer the test.
3. Collect device-bound upstream authorization and new-job accepted-share evidence. Aggregate worker counters alone cannot prove which physical miner received and worked on that new job. Confirm the revert route and the expected behavior if the command or restart acknowledgement is lost.
4. Obtain explicit authorization for the exact expiring plan, the single activation, and a bounded rollback window. Journal before each operation. If persisted or active state is uncertain, freeze the transaction and reconcile read-only before requesting any additional action. Verify the return change just as strictly as the forward change.
5. Keep automatic Apply unavailable. A successful maintenance-window test is one qualification step and does not establish independently actionable economics or portability to other firmware.

## Read-only mining-host verification

Use the already approved address-pair file, with permissions 0600 and JSON keys `quai` and `qi`. The following commands run the simulation and perform the existing read-only audit on the specific enrolled machine. Private capture is optional and is written to a newly created file only.

```sh
cd /path/to/quai-profitability-switcher
python3 -B -m unittest -q test_avalon_control
audit_dir="$(mktemp -d /tmp/quai-avalon-audit.XXXXXX)"
python3 -B -m hardware_audit --asic avalon 192.0.2.42 \
  --config nodes.json --node mining-host --live-stratum \
  --addresses "$HOME/.local/state/quai-switcher/addresses.json" \
  --private-out "$audit_dir/avalon.json"
```

The audit issues only the existing management reads and a Stratum workers GET. The regression suite uses simulated hardware and temporary journals.

The [Phase 7D harness](PHASE7D.md) reuses this Avalon simulation alongside the independent KawPoW lifecycle and hypothetical ASIC fixtures.
