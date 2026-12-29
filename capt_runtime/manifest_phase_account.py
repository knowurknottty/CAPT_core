"""Signed, non-resettable offline phase pool; pure predicates, no grant minting."""
from dataclasses import asdict, dataclass
import base64
import json
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from .manifest_execution_contract import Liability, Manifest, ManifestDenied, _SHA, _integer, _require, _string, digest

DOMAIN="inversion-labs.manhattan.offline-account-budget.v1"

@dataclass(frozen=True,slots=True)
class AccountBudget:
    budget_id: str
    account_id: str
    credential_identity: str
    operator_key_digest: str
    token_limit: int
    cost_limit: int

    def __post_init__(self):
        _string(self.budget_id);_string(self.account_id)
        _string(self.credential_identity,_SHA);_string(self.operator_key_digest,_SHA)
        _integer(self.token_limit,1);_integer(self.cost_limit,1)

    def message(self):
        return json.dumps({"domain":DOMAIN,**asdict(self)},sort_keys=True,separators=(",",":")).encode("ascii")

    @property
    def commitment(self):
        return digest(self.message())

def verify_budget(budget,signature,public_key,key_digest):
    _require(type(budget) is AccountBudget and type(public_key) is bytes and len(public_key)==32
             and digest(public_key)==_string(key_digest,_SHA)==budget.operator_key_digest,"MEA_ACCOUNT_TRUST_ANCHOR")
    _require(type(signature) is str and len(signature)==88,"MEA_ACCOUNT_SIGNATURE")
    try:
        raw=base64.b64decode(signature,validate=True)
        _require(len(raw)==64 and base64.b64encode(raw).decode()==signature,"MEA_ACCOUNT_SIGNATURE")
        Ed25519PublicKey.from_public_bytes(public_key).verify(raw,budget.message())
    except (ValueError,InvalidSignature) as exc:
        raise ManifestDenied("MEA_ACCOUNT_SIGNATURE") from exc
    return budget.commitment

def parse_budget(raw):
    _require(type(raw) is bytes and len(raw)<=2048,"MEA_ACCOUNT_BUDGET")
    try:
        obj=json.loads(raw)
        _require(type(obj) is dict and obj.pop("domain",None)==DOMAIN,"MEA_ACCOUNT_BUDGET")
        budget=AccountBudget(**obj)
    except (ValueError,TypeError) as exc:raise ManifestDenied("MEA_ACCOUNT_BUDGET") from exc
    _require(raw==budget.message(),"MEA_ACCOUNT_BUDGET_CANONICAL")
    return budget

@dataclass(frozen=True,slots=True)
class PhaseExposure:
    grant_id: str
    account_id: str
    credential_identity: str
    budget_commitment: str
    liability: Liability
    fenced: bool=False

    def __post_init__(self):
        _string(self.grant_id);_string(self.account_id)
        _string(self.credential_identity,_SHA);_string(self.budget_commitment,_SHA)
        _require(type(self.liability) is Liability and type(self.fenced) is bool,"MEA_ACCOUNT_EXPOSURE")

def census(budget,exposures):
    seen=set();tokens=cost=0
    for e in exposures:
        _require(type(e) is PhaseExposure and e.grant_id not in seen,"MEA_ACCOUNT_DUPLICATE_GRANT")
        seen.add(e.grant_id)
        same=e.account_id==budget.account_id
        _require(same==(e.credential_identity==budget.credential_identity),"MEA_ACCOUNT_IDENTITY_ALIAS")
        if not same:continue
        _require(e.budget_commitment==budget.commitment,"MEA_ACCOUNT_BUDGET_REPLACEMENT")
        tokens+=e.liability.tokens;cost+=e.liability.cost_units
    return Liability(tokens,cost)

def require_binding(budget,manifest,account_id,key_digest):
    _require(type(manifest) is Manifest and manifest.phase in {"P1a","P1b","P2"}
             and budget.account_id==account_id and budget.operator_key_digest==key_digest
             and budget.credential_identity==manifest.credential_identity,"MEA_ACCOUNT_MANIFEST_BINDING")
    _require(manifest.token_ceiling<=budget.token_limit and manifest.cost_ceiling_units<=budget.cost_limit,
             "MEA_ACCOUNT_MANIFEST_CEILING")

def capacity(budget,exposures,grant_id,increment,*,attach=False):
    phases=tuple(exposures);total=census(budget,phases)
    _require(not any(e.account_id==budget.account_id and e.fenced for e in phases),"MEA_ACCOUNT_FENCED")
    found=any(e.grant_id==grant_id for e in phases)
    _require(found != attach,"MEA_ACCOUNT_GRANT_STATE")
    if not attach:
        _require(any(e.grant_id==grant_id and e.account_id==budget.account_id for e in phases),"MEA_ACCOUNT_GRANT_STATE")
    t=total.tokens+increment.tokens;c=total.cost_units+increment.cost_units
    _require(t<=budget.token_limit,"MEA_ACCOUNT_TOKEN_LIABILITY")
    _require(c<=budget.cost_limit,"MEA_ACCOUNT_COST_LIABILITY")
    return Liability(t,c)
