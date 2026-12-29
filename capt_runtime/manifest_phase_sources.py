"""P1a/P1b/P2 source integrity predicates, not dispatch authority.

Independently reproduce the source-only manifest builder's canonical hash
rules. No file loading, module import, tokenizer execution, checker access,
private key, or study task bank. Call from the future trusted phase service
using bytes it owns; successful verification is not a proof of custody.
"""
from dataclasses import asdict
import json
import re
from typing import Mapping

from .manifest_execution_contract import Manifest, ManifestDenied, _require, _string, _SHA, _unique_object, digest

COMPILER_FILES = frozenset({"p1a_inputs.py", "manhattan_prompts.py",
                            "prompt-templates.json", "role-texts.json"})
VALIDATOR_FILES = frozenset({"p1a_settle.py", "manhattan_validator.py", "public_check_client.py"})
SLOTS = tuple(f"S{i}" for i in range(1, 9))


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def _file_digests(files: Mapping[str, bytes], expected: frozenset[str]) -> dict[str, str]:
    _require(set(files) == expected, "MEA_SOURCE_FILE_SET")
    _require(all(type(raw) is bytes and raw for raw in files.values()), "MEA_SOURCE_BYTES")
    return {name: digest(raw) for name, raw in files.items()}


def verify_compiler(manifest: Manifest, files: Mapping[str, bytes]) -> None:
    _require(type(manifest) is Manifest and manifest.phase in {"P1a", "P1b", "P2"},
             "MEA_SOURCE_PHASE")
    _require(digest(canonical(_file_digests(files, COMPILER_FILES))) == manifest.compiler_hash,
             "MEA_SOURCE_COMPILER")


def verify_validator(manifest: Manifest, files: Mapping[str, bytes], *,
                     checker_service_digest: str, sealed_keys_digest: str | None = None) -> None:
    """Digests must come from independently reviewed service/key custody.

    This does not access keys or attest that a checker process is running
    the committed program. It only checks the signed manifest's binding.
    """
    _require(type(manifest) is Manifest and manifest.phase in {"P1a", "P1b", "P2"},
             "MEA_SOURCE_PHASE")
    entries = _file_digests(files, VALIDATOR_FILES)
    entries["public check service"] = _string(checker_service_digest, _SHA)
    if manifest.phase == "P2":
        entries["P2 sealed keys"] = _string(sealed_keys_digest, _SHA)
    else:
        _require(sealed_keys_digest is None, "MEA_SOURCE_UNEXPECTED_KEYS")
    _require(digest(canonical(entries)) == manifest.validator_hash, "MEA_SOURCE_VALIDATOR")


def verify_derivations(manifest: Manifest) -> None:
    """Check exact per-call derivation binding independently of builder."""
    _require(type(manifest) is Manifest and manifest.phase in {"P1a", "P1b", "P2"},
             "MEA_SOURCE_PHASE")
    for call in manifest.calls.values():
        entry = asdict(call)
        actual = entry.pop("derivation_hash")
        expected = digest(canonical({"task_hash": manifest.rows[call.row_id].task_hash,
                                     "compiler_hash": manifest.compiler_hash, "call": entry}))
        _require(actual == expected, "MEA_SOURCE_DERIVATION")


def verify_task(manifest: Manifest, row_id: str, *, text: str, covered: tuple[str, ...]) -> None:
    """Verify exact disclosed task and four check slots without reading its key."""
    _require(type(manifest) is Manifest and manifest.phase in {"P1a", "P1b", "P2"},
             "MEA_SOURCE_PHASE")
    _require(row_id in manifest.rows and type(text) is str and bool(text)
             and type(covered) is tuple and len(covered) == 4
             and covered == tuple(slot for slot in SLOTS if slot in covered),
             "MEA_SOURCE_TASK_FIELDS")
    raw = json.dumps([text, covered], separators=(",", ":"), ensure_ascii=False,
                     allow_nan=False).encode("utf-8")
    _require(digest(raw) == manifest.rows[row_id].task_hash, "MEA_SOURCE_TASK_HASH")

def _json_object(raw: bytes) -> dict:
    _require(type(raw) is bytes and raw, "MEA_SOURCE_BYTES")
    try:
        result = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                            parse_constant=lambda _: (_ for _ in ()).throw(
                                ManifestDenied("MEA_SOURCE_NONFINITE")))
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ManifestDenied("MEA_SOURCE_JSON") from exc
    _require(type(result) is dict, "MEA_SOURCE_JSON")
    return result


def verify_route(manifest: Manifest, *, model_key: str, settings: bytes) -> None:
    """Bind the selected model, one host and exact request settings bytes."""
    _require(type(manifest) is Manifest and manifest.phase in {"P1a", "P1b", "P2"},
             "MEA_SOURCE_PHASE")
    _require(type(model_key) is str and model_key in {"DSV41F", "GLM53F", "QW35B"}, "MEA_SOURCE_MODEL_KEY")
    models = _json_object(settings).get("models")
    _require(type(models) is dict and type(models.get(model_key)) is dict, "MEA_SOURCE_SETTINGS")
    model = models[model_key]
    _require(model.get("model") == manifest.model
             and model.get("provider_order") == [manifest.endpoint]
             and manifest.endpoint.endswith("/fp8") and manifest.precision == "fp8",
             "MEA_SOURCE_ROUTE")
    _require(digest(canonical({"model_key": model_key, "settings": digest(settings)}))
             == manifest.route_hash, "MEA_SOURCE_SETTINGS_HASH")


def verify_tokenizer(manifest: Manifest, *, model_key: str, settings: bytes, pins: bytes,
                     tokenizer_module: bytes, files: Mapping[str, bytes]) -> None:
    """Read no paths and run no tokenizer. Verify exact bytes obtained by host."""
    verify_route(manifest, model_key=model_key, settings=settings)
    entry = _json_object(pins).get(model_key)
    _require(type(entry) is dict and type(entry.get("files")) is dict
             and bool(entry["files"]), "MEA_SOURCE_TOKENIZER_PINS")
    expected = entry["files"]
    _require(all(type(name) is str and re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", name)
                 and not any(part in {"", ".", ".."} for part in name.split("/"))
                 and name not in {"PINS.json", "manhattan_tokens.py"}
                 and type(sha) is str and re.fullmatch(r"[0-9a-f]{64}", sha)
                 for name, sha in expected.items()), "MEA_SOURCE_TOKENIZER_PATH")
    entries = _file_digests(files, frozenset(expected))
    _require(all(entries[name] == "sha256:" + sha for name, sha in expected.items()),
             "MEA_SOURCE_TOKENIZER_FILE")
    _require(type(tokenizer_module) is bytes and tokenizer_module, "MEA_SOURCE_BYTES")
    entries.update({"PINS.json": digest(pins), "manhattan_tokens.py": digest(tokenizer_module)})
    _require(digest(canonical(entries)) == manifest.tokenizer_hash, "MEA_SOURCE_TOKENIZER_HASH")
