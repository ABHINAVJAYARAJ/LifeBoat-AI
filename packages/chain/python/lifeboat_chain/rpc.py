"""Minimal JSON-RPC client for a Solana validator (standard library only)."""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request
from typing import Any

from solders.pubkey import Pubkey

CLOCK_SYSVAR = Pubkey.from_string("SysvarC1ock11111111111111111111111111111111")


class RpcError(RuntimeError):
    """The node answered with a JSON-RPC error. `unreachable` marks transport failures."""

    def __init__(self, message: str, *, data: Any = None, unreachable: bool = False):
        super().__init__(message)
        self.data = data
        self.unreachable = unreachable


class Rpc:
    def __init__(self, url: str, *, commitment: str = "confirmed", timeout: float = 10.0):
        self.url = url
        self.commitment = commitment
        self.timeout = timeout

    def call(self, method: str, *params: Any) -> Any:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": list(params)}).encode()
        request = urllib.request.Request(self.url, data=body, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                answer = json.loads(response.read())
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            raise RpcError(f"{method}: node unreachable: {exc}", unreachable=True) from exc
        if "error" in answer:
            error = answer["error"]
            raise RpcError(f"{method}: {error.get('message')}", data=error.get("data"))
        return answer["result"]

    def healthy(self) -> bool:
        try:
            return self.call("getHealth") == "ok"
        except RpcError:
            return False

    def latest_blockhash(self) -> tuple[str, int]:
        value = self.call("getLatestBlockhash", {"commitment": self.commitment})["value"]
        return value["blockhash"], value["lastValidBlockHeight"]

    def block_height(self) -> int:
        return self.call("getBlockHeight", {"commitment": self.commitment})

    def send_raw(self, raw: bytes, *, skip_preflight: bool = False) -> str:
        return self.call(
            "sendTransaction",
            base64.b64encode(raw).decode(),
            {"encoding": "base64", "skipPreflight": skip_preflight, "preflightCommitment": self.commitment},
        )

    def signature_status(self, signature: str) -> dict | None:
        """None when the node has never seen the signature."""
        return self.call("getSignatureStatuses", [signature], {"searchTransactionHistory": True})["value"][0]

    def account_data(self, address: Pubkey) -> bytes | None:
        value = self.call("getAccountInfo", str(address), {"encoding": "base64", "commitment": self.commitment})[
            "value"
        ]
        return None if value is None else base64.b64decode(value["data"][0])

    def token_balance(self, address: Pubkey) -> int:
        value = self.call("getTokenAccountBalance", str(address), {"commitment": self.commitment})["value"]
        return int(value["amount"])

    def lamports(self, address: Pubkey) -> int:
        return self.call("getBalance", str(address), {"commitment": self.commitment})["value"]

    def rent_exempt_minimum(self, size: int) -> int:
        return self.call("getMinimumBalanceForRentExemption", size)

    def chain_time(self) -> int:
        """Unix time of the cluster clock, which is what the programme compares deadlines against."""
        data = self.account_data(CLOCK_SYSVAR)
        if data is None:
            raise RpcError("clock sysvar missing")
        return int.from_bytes(data[32:40], "little", signed=True)

    def transaction(self, signature: str) -> dict | None:
        return self.call(
            "getTransaction",
            signature,
            {"encoding": "json", "commitment": self.commitment, "maxSupportedTransactionVersion": 0},
        )
