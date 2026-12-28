"""J20: a separately domain-bound, one-use account-reopening statement.

No grant, reservation, retry or budget increase is conveyed. Public evidence
carries nonsecret credential-name hashes only, never actual key digests.
"""
from __future__ import annotations

import base64
import binascii
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from .contracts import canonical_json
from .manifest_execution_contract import _require,_integer,_string,_SHA,_COMMIT,ManifestDenied,digest

DOMAIN="inversion-labs.manhattan.account-reopen.v1"
FIELDS=frozenset({"accountId","oldCredentialIdentity","newCredentialIdentity","refusalDigest",
    "refusalGrantId","ledgerSequence","streamVersion","heldTokens","heldCostUnits","codeCommit",
    "notBeforeEpoch","expiresAtEpoch","operatorKeyDigest"})


def reopening_message(statement):
    _require(type(statement) is dict and set(statement)==FIELDS,"R0_REOPEN_FIELDS")
    for field in ("accountId","refusalGrantId"):
        _string(statement[field])
    for field in ("oldCredentialIdentity","newCredentialIdentity","refusalDigest","operatorKeyDigest"):
        _string(statement[field],_SHA)
    _string(statement["codeCommit"],_COMMIT)
    for field in ("ledgerSequence","streamVersion","notBeforeEpoch"):
        _integer(statement[field],1,2**53-1)
    for field in ("heldTokens","heldCostUnits"):
        _integer(statement[field],0,2**53-1)
    _integer(statement["expiresAtEpoch"],statement["notBeforeEpoch"]+1,2**53-1)
    return canonical_json({"domain":DOMAIN,**statement}).encode()


def verify_reopening(statement,*,signature_b64,public_key,now):
    message=reopening_message(statement)
    _require(type(public_key) is bytes and len(public_key)==32
             and digest(public_key)==statement["operatorKeyDigest"],"R0_REOPEN_KEY")
    _require(statement["notBeforeEpoch"]<=now<statement["expiresAtEpoch"],"R0_REOPEN_TIME")
    _require(type(signature_b64) is str and len(signature_b64)==88,"R0_REOPEN_SIGNATURE")
    try:
        sig=base64.b64decode(signature_b64,validate=True)
        _require(len(sig)==64 and base64.b64encode(sig).decode()==signature_b64,"R0_REOPEN_SIGNATURE")
        Ed25519PublicKey.from_public_bytes(public_key).verify(sig,message)
    except (ValueError,binascii.Error,InvalidSignature) as exc:
        raise ManifestDenied("R0_REOPEN_SIGNATURE") from exc
    return digest(message)


def check_reopening_state(state,statement,now):
    from .aggregates.offline_probe import account_liability,project
    reopening_message(statement)
    account=state["accounts"].get(statement["accountId"])
    _require(account is not None and account.get("providerBound") and account.get("refusal") is not None,
             "R0_REOPEN_NO_REFUSAL")
    _require(account.get("refusalDigest")==statement["refusalDigest"]
             and account.get("refusalGrantId")==statement["refusalGrantId"]
             and account.get("credentialIdentity")==statement["oldCredentialIdentity"],
             "R0_REOPEN_REFUSAL_BINDING")
    phase=state["phases"][statement["refusalGrantId"]]
    m,_=project(phase["manifestRaw"])
    _require(m["approval_key_digest"]==statement["operatorKeyDigest"],"R0_REOPEN_KEY")
    _require(all(p["paused"] for p in state["phases"].values() if p["accountId"]==statement["accountId"]),
             "R0_REOPEN_OLD_GRANT_ACTIVE")
    _require(not any(a["state"] in {"reserved","started"} for p in state["phases"].values()
                     if p["accountId"]==statement["accountId"] for a in p["attempts"].values()),
             "R0_REOPEN_ACTIVE_ATTEMPTS")
    held=account_liability(state,statement["accountId"])
    _require((held.tokens,held.cost_units)==(statement["heldTokens"],statement["heldCostUnits"]),
             "R0_REOPEN_LIABILITY")
    _require(statement["notBeforeEpoch"]<=now<statement["expiresAtEpoch"],"R0_REOPEN_TIME")
    return phase
