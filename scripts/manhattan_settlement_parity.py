"""Independent synthetic shape comparison against provided source-only validator.

Usage: PYTHONPATH=. python3 -B scripts/manhattan_settlement_parity.py SOURCE_ROOT
SOURCE_ROOT must be the separately verified source-only packet, not the study
package. The synthetic count is deliberately constant: this measures syntax
and canonicalization parity ONLY, not tokenizer parity or live settlement.
"""
import hashlib
import json
from pathlib import Path
import random
import sys
import types

from capt_runtime.manifest_execution_contract import ManifestDenied
from capt_runtime.manifest_phase_settlement import canonical_artifact

def main():
    root = Path(sys.argv[1]).resolve(strict=True)
    # Bind to the supplied SHA256SUMS before importing the one allowed module.
    lines = (root / "SHA256SUMS").read_text().splitlines()
    pins = {name.lstrip("./"): sha for sha, name in (line.split(maxsplit=1) for line in lines)}
    name = "phase0/manhattan_validator.py"
    raw = (root / name).read_bytes()
    if hashlib.sha256(raw).hexdigest() != pins[name]:
        raise SystemExit("supplied source validator digest mismatch")
    # Execute the exact verified bytes, not a cached bytecode file or a
    # module shadowed by an unrelated path entry.
    module = types.ModuleType("_manhattan_source_validator_parity")
    sys.modules[module.__name__] = module
    exec(compile(raw, str(root / name), "exec"), module.__dict__)
    parse, InvalidArtifact = module.parse, module.InvalidArtifact
    rng = random.Random(20261229)
    n = mismatches = 0
    for _ in range(1000):
        values = {f"S{i}": rng.choice((None, rng.randrange(-10**17, 10**17))) for i in range(1, 9)}
        obj = {"answers": values, "notes": rng.choice(("", "synthetic café", "line\nnewline",
                                                        "quoted \"JSON\"", "x"*100))}
        raw = json.dumps(obj, ensure_ascii=False)
        cases = [raw, "```json\n"+raw+"\n```", "prefix "+raw, raw[:-1],
                 raw.replace('"S1":', '"S9":', 1),
                 raw.replace('"S1":', '"S1": true, "S1":', 1),
                 raw.replace('"notes":', '"notes": false, "notes":', 1),
                 json.dumps(dict(obj, answers=dict(values, S1=True))),
                 json.dumps(dict(obj, answers=dict(values, S1=1.2))),
                 json.dumps(dict(obj, answers=dict(values, S1=10**18))),
                 json.dumps(dict(obj, notes="\ud800"))]
        for candidate in cases:
            n += 1
            try:
                expected = parse(candidate, lambda _: 1).text
            except InvalidArtifact:
                expected = None
            try:
                actual = canonical_artifact(candidate)
            except ManifestDenied:
                actual = None
            if expected != actual:
                mismatches += 1
    print(json.dumps({"validator_sha256": hashlib.sha256((root/name).read_bytes()).hexdigest(),
                      "synthetic_shape_cases": n, "mismatches": mismatches,
                      "tokenizer_parity": False, "checker_authentication": False}))
    return int(bool(mismatches))

if __name__ == "__main__":
    sys.exit(main())
