"""Automatic dispatch for isolated switching simulations.

The production dashboard only instantiates read-only adapters and never creates a grant.
"""

from dataclasses import astuple, dataclass, field
from math import isfinite
from sqlite3 import Error as SQLiteError

from switching import Approval, Mode, Result, digest


@dataclass(frozen=True)
class SimulationAuthorization:
    device: str
    fingerprint: str = field(repr=False)
    expires_at: float
    recovery_verified: bool = False

    @classmethod
    def for_device(cls, device, *, expires_at, recovery_verified=False):
        device.validate()
        if not isfinite(expires_at):
            raise ValueError("Invalid authorization expiry")
        return cls(device.name, digest(astuple(device)), expires_at, recovery_verified)

    def permits(self, device, now):
        return (self.device == device.name and self.fingerprint == digest(astuple(device))
                and self.recovery_verified is True and 0 < now < self.expires_at)


class AutomaticController:
    """Reuse the journal and verification protocol for routine simulated decisions."""

    def __init__(self, controller, authorization, verify_upstream):
        self.controller = controller
        self.authorization = authorization
        self.verify_upstream = verify_upstream

    def tick(self, device, mode):
        mode = Mode(mode)
        if mode is not Mode.APPLY:
            return self.controller.run(device, mode)
        if not self.controller.experimental or not self.controller.simulation:
            return Result("apply_disabled")

        try:
            return self._tick(device)
        except (OSError, SQLiteError, TypeError, ValueError, KeyError, RecursionError):
            return Result("inputs_unavailable")

    def recover(self, device):
        """Reconcile simulated interruption with no retry or rollback write on startup."""
        if not self.controller.simulation:
            return Result("apply_disabled")
        return self.controller.recover(device)

    def _tick(self, device):
        recommendation = self.controller.recommendation(device)
        if recommendation is None:
            return Result("no_fresh_recommendation")
        # Simulation fixtures can use operator-supplied independent prices. Production
        # requires explicit price provenance and has no Apply entry point.
        if recommendation.price_basis != "operator_supplied":
            return Result("independent_price_required")
        grant = self.authorization()
        if grant is None or not grant.permits(device, self.controller.clock()):
            return Result("approval_required")
        if not self.verify_upstream(device):
            return Result("upstream_unverified")

        preview = self.controller.run(device, Mode.DRY_RUN)
        if preview.plan is None:
            return preview

        def still_approved():
            return (self.authorization() == grant and grant.permits(device, self.controller.clock())
                    and self.controller.recommendation(device) == recommendation
                    and self.verify_upstream(device))

        return self.controller.run(device, Mode.APPLY, Approval(device.name, preview.plan.token),
                                   execution_guard=still_approved)
