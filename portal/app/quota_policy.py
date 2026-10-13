"""Policy adapter for a trusted journal context, not an authorization endpoint."""
from app.telegram_store import QuotaPolicyConflict, TelegramStore
from app.quota_commands import QuotaCommands
from app.quota_gate import WorkerGate
from app.quota_transport import Principal


class QuotaPolicyFinalizer:
    def __init__(self, store: TelegramStore, commands: QuotaCommands, *, gate: WorkerGate,
                 accounts: dict[str, str], actor_id: int | None = None,
                 principal: Principal | None = None) -> None:
        if gate is None or commands.gate is not gate:
            raise ValueError("SHARED_WORKER_GATE_REQUIRED")
        if principal is not None:
            if (not isinstance(principal, Principal) or principal.kind == "system"
                    or actor_id is not None):
                raise ValueError("TRUSTED_PRINCIPAL_REQUIRED")
        elif type(actor_id) is not int or not 0 < actor_id <= 2**63-1:
            raise ValueError("TRUSTED_ACTOR_REQUIRED")
        self.store, self.commands, self.gate = store, commands, gate
        self.accounts, self.actor_id = dict(accounts), actor_id
        self.principal = principal

    def __call__(self, prepared: dict, execution: dict) -> dict:
        with self.gate.hold():
            if self.principal is not None:
                actor_matches = (prepared.get("principal") == self.principal.to_dict()
                                 and "actor_id" not in prepared)
            else:
                actor_matches = ("principal" not in prepared
                                 and prepared.get("actor_id") == self.actor_id)
            if (self.accounts.get(prepared["account"]) != prepared["email"] or not actor_matches):
                raise QuotaPolicyConflict("UNTRUSTED_POLICY_MAPPING")
            record = self.commands.get(prepared["command_id"])
            if record["prepared"] != prepared or record["state"] != "awaiting_policy":
                raise QuotaPolicyConflict("POLICY_JOURNAL_MISMATCH")
            persisted = record["execution"]
            if (persisted is None or execution["target"] != persisted["target"]
                    or execution["applied"] != persisted["applied"]
                    or any(execution["target"][key] != prepared["target"][key] for key in ("expiry", "paid"))
                    or type(execution["target"]["enable"]) is not bool
                    or (execution["target"]["enable"] and not prepared["target"]["enable"])):
                raise QuotaPolicyConflict("POLICY_TARGET_MISMATCH")
            # Receipt binds immutable prepared target. A later safety downgrade of
            # execution enable does not change this financial operation's identity.
            return self.store.finalize_quota_policy(prepared)
