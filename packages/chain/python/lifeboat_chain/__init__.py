"""Adapter for the `lifeboat_escrow` programme: instruction builders, account
decoding and a journalled, reconciling transaction submitter.

Needs the optional `chain` extra (`pip install -e ".[chain]"`).
"""

from .agreement import AgreementClient, MeteringStalled
from .client import EscrowClient, Intent, IntentConflict, Outcome
from .instructions import PROGRAM_ID, Parties, Recipient
from .rpc import Rpc, RpcError
from .state import Agreement, State, decode_agreement, error_name

__all__ = [
    "PROGRAM_ID",
    "Agreement",
    "AgreementClient",
    "EscrowClient",
    "Intent",
    "IntentConflict",
    "MeteringStalled",
    "Outcome",
    "Parties",
    "Recipient",
    "Rpc",
    "RpcError",
    "State",
    "decode_agreement",
    "error_name",
]
