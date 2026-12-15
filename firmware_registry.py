"""Compatibility profiles for validated discovery evidence, never registration hints."""

from dataclasses import dataclass

from dg1 import SUPPORTED_FIRMWARE
from hardware_adapters import ADAPTERS


@dataclass(frozen=True)
class FirmwareProfile:
    family: str
    manufacturer: str
    model: str
    adapter: str | None = None
    algorithm: str | None = None
    versions: tuple[str, ...] = ()
    detection: str = "No independently validated identity parser"
    transport: str | None = None
    authorization: str | None = None
    configured: bool = False
    active: bool = False
    simulated_write: str | None = None
    activation: str | None = None
    rollback: str | None = None
    evidence: str = "documentation only"
    blocker: str = "An exact-build identity and management response contract are required."
    schema: str | None = None
    sources: tuple[str, ...] = ()


QUAI_USER = "Quai address with optional dot-delimited worker in the pool username"
AVALON = dict(adapter="avalon", algorithm="sha256", detection="Avalon version model, build and DNA",
              transport="avalon_tcp", authorization=QUAI_USER)
DG = dict(adapter="dg1", algorithm="scrypt", detection="DG INFO model, miner_version and dev_sn",
          transport="http_read", authorization=QUAI_USER)
AXE = dict(adapter="axeos", algorithm="sha256", detection="AxeOS board, ASIC, build and stable MAC",
           transport="http_read", authorization=QUAI_USER)

PROFILES = (
    FirmwareProfile("Avalon stock", "Canaan", "Avalon Q", **AVALON,
                    versions=(ADAPTERS["avalon"].q_pool_firmware,), configured=True, active=True,
                    simulated_write="Vendor setpool contract exercised in simulation",
                    activation="Bench confirmation of the documented restart",
                    rollback="Restore complete original pool slots and verify accepted work",
                    evidence="documented interface and tested simulation",
                    blocker="Bench validation must establish persistence, activation, rollback and accepted work."),
    FirmwareProfile("Avalon stock", "Canaan", "Avalon family", **AVALON, evidence="validated identification",
                    blocker="This Avalon model or build has no reviewed payout write profile."),
    FirmwareProfile("ElphaPex stock", "ElphaPex", "DG Home 1", **DG, versions=(SUPPORTED_FIRMWARE,),
                    configured=True, active=True, evidence="validated configuration and runtime reads",
                    blocker="An exact-build pool setter, activation and complete rollback are unverified."),
    FirmwareProfile("ElphaPex stock", "ElphaPex", "DG Home 1", **DG, versions=("DG-Home1_V1.0.4",),
                    evidence="validated identification",
                    blocker="Pool response and clock behavior are unqualified for this build."),
    FirmwareProfile("ElphaPex stock", "ElphaPex", "DG Home 1", **DG, evidence="validated identification",
                    blocker="This build has no reviewed configuration or payout write profile."),
    FirmwareProfile("AxeOS", "Bitaxe-compatible", "AxeOS board family", **AXE,
                    versions=("v2.4.2", "2.4.2"), configured=True, schema="legacy_v2.4.2",
                    simulated_write="Stock primary username change exercised in simulation",
                    activation="Active primary must be independently confirmed",
                    rollback="Restore saved primary authorization and verify accepted work",
                    evidence="documented interface and tested simulation",
                    blocker="Active-primary attribution and accepted work need bench validation."),
    FirmwareProfile("AxeOS", "Bitaxe-compatible", "AxeOS board family", **AXE,
                    versions=("v2.13.0b1-28-gdee4339-dirty",), configured=True,
                    evidence="validated configuration read",
                    blocker="Exact deployed dirty build, activation and rollback are unqualified."),
    FirmwareProfile("AxeOS", "Bitaxe-compatible", "AxeOS board family", **AXE, configured=True,
                    evidence="validated discovery schema only",
                    blocker="This build or identification schema has no reviewed write profile."),
    FirmwareProfile("quai-kawpow-miner", "NVIDIA", "Linux NVIDIA GPU", adapter="gpu", algorithm="kawpow",
                    detection="Separate host-specific executable and GPU observation", configured=True, active=True,
                    authorization=QUAI_USER, evidence="host inspection and separate owned-service simulation",
                    blocker="A separately provisioned controller-owned miner and verified work are required."),
    FirmwareProfile("Braiins OS", "Braiins", "Supported ASIC families",
                    sources=("https://academy.braiins.com/braiins-os/papi-bosminer",
                             "https://developer.braiins-os.com/latest/openapi.html"),
                    blocker="BOSminer and authenticated gRPC require separately validated identity adapters."),
    FirmwareProfile("VNish", "VNish", "Supported ASIC families",
                    sources=("https://vnish.ru/faq/api/",),
                    blocker="Obtain the authorized on-device API schema for an exact build."),
    FirmwareProfile("LuxOS", "Luxor", "Supported ASIC families",
                    sources=("https://docs.luxor.tech/firmware/api/available_commands",),
                    blocker="Validate exact LUXminer build, device identity and algorithm responses."),
    FirmwareProfile("Bitmain stock", "Bitmain", "Antminer family",
                    sources=("https://docs.bitmain.com/en/antminer/CONTENTS.html",),
                    blocker="Validate the exact Factory build, model and authenticated read schema."),
    FirmwareProfile("WhatsMiner stock", "MicroBT", "WhatsMiner family",
                    sources=("https://apidoc.whatsminer.com/",),
                    blocker="Validate v2 and v3 framing and exact stock build identities separately."),
)


def model_matches(profile, model):
    if profile.model == "Avalon family":
        return isinstance(model, str) and model in ADAPTERS["avalon"].models
    if profile.model == "AxeOS board family":
        return isinstance(model, str) and model.startswith("AxeOS board ")
    return profile.adapter == "gpu" or model == profile.model


def select(adapter, manufacturer, model, algorithm, firmware, schema):
    candidates = [
        p for p in PROFILES if p.adapter and p.adapter == adapter and p.manufacturer == manufacturer
        and model_matches(p, model) and p.algorithm == algorithm
    ]
    exact = next((p for p in candidates if firmware in p.versions and (p.schema is None or p.schema == schema)), None)
    return exact or next((p for p in candidates if not p.versions), None)


def assess(adapter, model, firmware, *, manufacturer=None, algorithm=None, identification_schema=None,
           readable=False, active=False, identified=True):
    profile = select(adapter, manufacturer, model, algorithm, firmware, identification_schema) if identified else None
    readable = bool(profile and profile.configured and readable)
    active = bool(profile and profile.active and active)
    simulated = bool(profile and profile.simulated_write)
    levels = []
    if readable:
        levels.append("configuration readable")
    elif identified:
        levels.append("identification only")
    if active:
        levels.append("active-pool verifiable")
    if simulated:
        levels.extend(("write interface documented", "write interface simulated and tested"))
    return {
        "levels": levels, "identified": identified, "pool_read_profile": bool(profile and profile.configured),
        "configuration_readable": readable,
        "active_pool_verifiable": active, "write_documented": simulated, "write_simulated": simulated,
        "rollback_simulated": simulated, "rollback_qualified": False, "pilot_ready": False,
        "hardware_switching_qualified": False, "supervised_approved": False, "automatic_apply_eligible": False,
        "owned_lifecycle": ("v0.1.3 lifecycle tested offline; no owned service provisioned"
                            if profile and profile.adapter == "gpu" else None),
        "firmware_family": profile.family if profile else None,
        "firmware_status": ("simulated" if simulated else "unsupported" if profile else "unrecognized"),
        "evidence_level": profile.evidence if profile else "no matching verified identity",
        "blockers": [profile.blocker if profile else "Verify actual device identity and firmware using a reviewed reader."],
    }


def public_profiles():
    """Return advanced registration choices. These are hints only."""
    return [
        {"family": p.family, "manufacturer": p.manufacturer, "model": p.model, "transport": p.transport,
         "versions": list(p.versions), "evidence_level": p.evidence, "blocker": p.blocker,
         "sources": list(p.sources)}
        for p in PROFILES
    ]


def assess_observation(row, *, fresh=True):
    """Classify an inventory row or direct approved discovery observation."""
    identified = (row.get("latest_status", row.get("status")) == "identified"
                  and row.get("identity_basis") == "device_identifier")
    verification = row.get("verification_at_observation", row.get("verification"))
    active = row.get("active_pool_state_at_observation", row.get("active_pool_state"))
    return assess(
        row.get("adapter"), row.get("model"), row.get("firmware"),
        manufacturer=row.get("manufacturer"), algorithm=row.get("algorithm"), identified=identified,
        identification_schema=row.get("hardware_details", {}).get("identification_schema"),
        readable=fresh and row.get("configuration_state") in {"observed_configured", "observed_live"},
        active=fresh and active == "observed" and (row.get("adapter") != "gpu" or verification == "verified"),
    )
