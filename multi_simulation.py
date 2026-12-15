"""Run the payout state machines in isolated memory with a temporary journal."""

import argparse
import json
import sqlite3
from contextlib import closing
from dataclasses import astuple
from pathlib import Path
from tempfile import TemporaryDirectory

from avalon_control import AvalonBench, AvalonQSimulator, Credentials, FIRMWARE, Grant, Slot
from dg1 import pool_target
from inventory import classify_address
from hardware_adapters import payout_identity
from offline_miner import GPU_BINARY, GPU_FIRMWARE, GPUConfiguration, HypotheticalPools, OfflineBench, OfflineMiner
from owned_kawpow import LaunchSpec, PrivateLaunchState
from switching import Controller, Device, Mode, Recommendation, Unsupported


class Clock:
    def __init__(self):
        self.now = 2_100_000_000

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Context:
    def __init__(self, journal, name, algorithm, profile, ordinal, clock):
        self.clock = clock
        self.rec = None
        port = {"sha256": 3333, "scrypt": 3334, "kawpow": 3335}[algorithm]
        endpoint = f"stratum+tcp://{name}.test:{port}"
        worker = f"fixture-{ordinal}"
        quai = "0x0010" + f"{ordinal:02x}" * 18
        qi = "0x0090" + f"{ordinal:02x}" * 18
        identity = f"{ordinal:016x}"
        self.device = Device(name, identity, profile, algorithm, pool_target(endpoint), worker,
                             0, quai, qi, cooldown=30)
        user = f"{quai}.{worker}"
        self.journal = journal
        self.kind = ("firmware-source-reviewed" if profile == FIRMWARE else
                     "software-source-reviewed-lifecycle" if profile == GPU_FIRMWARE else "hypothetical")
        if profile == FIRMWARE:
            self.credentials = Credentials("fixture", "fictional-management-password")
            self.miner = AvalonQSimulator(identity, (Slot(0, endpoint, user, "x", 0),
                                                     Slot(1, "stratum+tcp://backup.test:9000", user, "x", 1),
                                                     Slot(2, "", "", "", 2)), self.credentials, clock=clock)
        elif profile == GPU_FIRMWARE:
            spec = LaunchSpec("GPU-00000000-1111-2222-3333-444444444444", 0, "a" * 64,
                              endpoint, worker, quai, qi, "x")
            config = GPUConfiguration(spec.argv("QUAI", executable=GPU_BINARY))
            location = Path(journal).parent / f"{name}-launch"
            location.mkdir(mode=0o700)
            self.miner = OfflineMiner(identity, profile, config, clock,
                                      private_state=PrivateLaunchState(location), launch_spec=spec)
        else:
            config = HypotheticalPools(endpoint, user, "x", (("stratum+tcp://backup.test:9000", user, "x"),))
            self.miner = OfflineMiner(identity, profile, config, clock)
        self.baseline = self.config()[1]

    def bench(self):
        if self.device.firmware == FIRMWARE:
            return AvalonBench(self.journal, self.miner, 0, self.credentials, lambda: self.rec,
                               clock=self.clock, monotonic=self.clock, sleep=self.clock.advance, timeout=5)
        return OfflineBench(self.journal, self.miner, lambda: self.rec, self.clock, self.clock.advance)

    def config(self):
        if self.device.firmware == FIRMWARE:
            first, *fallback = self.miner.saved
            return first.username, (pool_target(first.url), first.password, first.priority, tuple(map(astuple, fallback)))
        endpoint, username, other = self.miner.saved.settings()
        return username, (endpoint, other)

    def active(self):
        if self.device.firmware == FIRMWARE:
            return self.miner.runtime[self.miner.slot].username
        return self.miner.runtime().settings()[1]

    def target_activity(self, asset):
        target = "0x" + self.device.address(asset).removeprefix("0x").lower()
        try:
            return next((row for row in self.miner.sessions(None) if row.address == target
                         and row.device_identity == self.device.hardware_id
                         and row.algorithm == self.device.algorithm and row.worker == self.device.worker), None)
        except (OSError, ValueError):
            return None

    def transition(self, target, peers):
        device = self.device
        original, other = self.config()
        initial = classify_address(payout_identity(original)[1])
        # A failed earlier switch may have left a saved payout pending. The shared
        # journal remains authoritative even when saved configuration matches target.
        current = "QI" if target == "QUAI" else "QUAI"
        self.rec = Recommendation(device.name, device.algorithm, current, target, self.clock(),
                                  "operator_supplied")
        other_miners = [miner.config() for miner in peers if miner is not self]
        bench = self.bench()
        preview = bench.run(device, Mode.DRY_RUN)
        before = len(self.miner.events)
        previous_activity = self.target_activity(target)
        recovery = None
        replayed = False
        try:
            outcome = (bench.run(device, Mode.APPLY, Grant(device.name, preview.plan.token,
                                                          self.clock(), self.clock() + 60))
                       if preview.plan else preview)
        except KeyboardInterrupt:
            after = len(self.miner.events)
            self.clock.advance(1)
            outcome = self.bench().recover(device)
            recovery = outcome.status
            replayed = len(self.miner.events) != after
        operations = self.miner.events[before:]
        saved, after_other = self.config()
        verified = outcome.status == "complete"
        restored = outcome.status == "rolled_back"
        final = classify_address(payout_identity(self.active())[1]) if verified or restored else None
        cooldown = None
        if final:
            reverse = "QUAI" if final == "QI" else "QI"
            self.rec = Recommendation(device.name, device.algorithm, final, reverse, self.clock(),
                                      "operator_supplied")
            cooldown = self.bench().run(device, Mode.DRY_RUN).status
        activity = self.target_activity(target)
        reasons = {
            "complete": "Saved configuration and fresh device-attributed work agree.",
            "rolled_back": "Target accepted work was unverified. Restore verified.",
            "needs_review": "Ambiguous or stale evidence. Journal blocks further writes.",
            "unchanged": "Already mining the requested payout.",
        }
        with closing(sqlite3.connect(self.journal.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            observed = db.execute("SELECT asset FROM phase5_observed WHERE device=?", (device.name,)).fetchone()
        return {"miner": device.name, "algorithm": device.algorithm, "profile": self.kind,
                "initial": initial, "target": target, "status": outcome.status,
                "write": "simulated" if {"setpool", "saved"}.intersection(operations) else "not attempted",
                "activation": ("simulated" if {"activate", "started"}.intersection(operations)
                               else "failed before start" if "stopped" in operations else "not attempted"),
                "stratum_authorization": ("verified" if verified else "original verified" if restored else "not verified"),
                "accepted_share": "verified" if verified else "not verified",
                "target_accepted_before": previous_activity.accepted if previous_activity else 0,
                "target_accepted_after": activity.accepted if activity else 0,
                "final_payout": final, "cooldown_check": cooldown,
                "saved_payout": classify_address(payout_identity(saved)[1]),
                "journal_observed_payout": observed[0] if observed else None,
                "rollback": restored, "blocked": outcome.status == "needs_review",
                "preserved_configuration": (after_other == other == self.baseline
                                            and original.partition(".")[2] == saved.partition(".")[2]),
                "peer_configuration_unchanged": other_miners == [miner.config() for miner in peers if miner is not self],
                "restart_recovery": recovery, "replayed_write": replayed,
                "reason": reasons.get(outcome.status, outcome.status.replace("_", " "))}


class UnsupportedControl:
    def read(self, deadline):
        raise Unsupported


def unsupported_profiles(journal, clock):
    result = []
    for index, (firmware, algorithm) in enumerate((
        ("DG-Home1_V1.0.5", "scrypt"), ("DG-Home1_V1.0.4", "scrypt"),
        ("v2.13.0b1-28-gdee4339-dirty", "sha256"),
    )):
        name = f"unsupported-{index}"
        device = Device(name, name, firmware, algorithm, ("stratum+tcp", "fixture.test", 3333),
                        name, 0, "0x0010" + "12" * 18, "0x0090" + "34" * 18)
        rec = Recommendation(name, algorithm, "QUAI", "QI", clock(), "operator_supplied")
        controller = Controller(journal, UnsupportedControl(), lambda _: [], lambda: rec,
                                experimental=True, simulation=True, clock=clock)
        outcome = controller.run(device, Mode.DRY_RUN)
        result.append({"firmware": firmware, "algorithm": algorithm, "status": outcome.status,
                       "reason": "Exact deployed firmware write contract is unqualified."})
    return result


def simulation(fault=None):
    if fault not in (None, *FAULTS):
        raise ValueError("Unsupported simulation fault")
    clock = Clock()
    with TemporaryDirectory(prefix="quai-offline-") as directory:
        journal = Path(directory) / "journal.sqlite3"
        fleet = [Context(journal, name, algorithm, profile, number, clock)
                 for number, (name, algorithm, profile) in enumerate((
                     ("avalon-q", "sha256", FIRMWARE),
                     ("scrypt-fixture", "scrypt", "hypothetical-scrypt-v1"),
                     ("owned-gpu-fixture", "kawpow", GPU_FIRMWARE),
                     ("bitaxe-fixture", "sha256", "hypothetical-bitaxe-v1"),
                 ), 1)]
        fleet[2].miner.fault = fault
        rounds = []
        for target in ("QI", "QUAI"):
            rounds.append({"target": target, "devices": [item.transition(target, fleet) for item in fleet]})
            clock.advance(35)
            # Produce a fresh share for continuing miners; an injected stale-job
            # incident remains latched regardless of subsequent evidence.
            for item in fleet:
                if item.kind == "firmware-source-reviewed" or item.miner.process is None:
                    continue
                item.miner.produce_share()
        return {"mode": "offline simulation", "rounds": rounds, "unsupported": unsupported_profiles(journal, clock)}


FAULTS = ("no_share", "stale_job", "interrupt", "activation_failure", "interrupted_write", "uncertain_rollback", "host_restart")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fault", choices=FAULTS)
    args = parser.parse_args()
    report = simulation(args.fault)
    print(json.dumps(report, indent=2))
    if args.fault is None and any(row["status"] != "complete" for stage in report["rounds"]
                                  for row in stage["devices"]):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
