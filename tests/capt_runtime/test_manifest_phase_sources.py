"""Synthetic independent source-binding fixtures; no study files or keys."""
import json
from dataclasses import replace

import pytest

from capt_runtime.manifest_execution_contract import ManifestDenied, digest
from capt_runtime.manifest_phase_sources import (
    COMPILER_FILES, VALIDATOR_FILES, verify_compiler, verify_validator, verify_derivations, verify_task,
)
from test_manifest_execution_contract import candidate, load


def canon(value):
    # Same format the independently authored study builder uses.
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def fixture(phase="P1a"):
    compiler = {name: ("synthetic compiler " + name).encode() for name in COMPILER_FILES}
    validator = {name: ("synthetic validator " + name).encode() for name in VALIDATOR_FILES}
    service = digest(b"synthetic service")
    keys = digest(b"synthetic commitment, not a key") if phase == "P2" else None
    text, slots = "Synthetic task, é", ("S1", "S3", "S6", "S8")
    task_hash = digest(json.dumps([text, slots], separators=(",", ":"), ensure_ascii=False).encode())
    obj = candidate()
    obj["phase"] = phase
    obj["compiler_hash"] = digest(canon({name: digest(raw) for name, raw in compiler.items()}))
    val = {name: digest(raw) for name, raw in validator.items()}
    val["public check service"] = service
    if keys is not None:
        val["P2 sealed keys"] = keys
    obj["validator_hash"] = digest(canon(val))
    for row in obj["rows"]:
        row["task_hash"] = task_hash
    for call in obj["calls"]:
        del call["derivation_hash"]
        call["derivation_hash"] = digest(canon(dict(task_hash=task_hash, compiler_hash=obj["compiler_hash"],
                                                   call=call)))
    return obj, compiler, validator, service, keys, text, slots


@pytest.mark.parametrize("phase", ["P1a", "P1b", "P2"])
def test_exact_source_bindings_and_task(phase):
    obj, compiler, validator, service, keys, text, slots = fixture(phase)
    m = load(obj)
    verify_compiler(m, compiler)
    verify_validator(m, validator, checker_service_digest=service, sealed_keys_digest=keys)
    verify_derivations(m)
    verify_task(m, "r1", text=text, covered=slots)
    with pytest.raises(ManifestDenied, match="SOURCE_COMPILER"):
        verify_compiler(m, dict(compiler, **{"p1a_inputs.py": b"changed"}))
    with pytest.raises(ManifestDenied, match="SOURCE_FILE_SET"):
        verify_compiler(m, dict(compiler, unexpected=b"changed"))
    with pytest.raises(ManifestDenied, match="SOURCE_VALIDATOR"):
        verify_validator(m, validator, checker_service_digest=digest(b"wrong"), sealed_keys_digest=keys)
    with pytest.raises(ManifestDenied, match="SOURCE_TASK_HASH"):
        verify_task(m, "r1", text=text+" ", covered=slots)
    with pytest.raises(ManifestDenied, match="SOURCE_TASK_FIELDS"):
        verify_task(m, "r1", text=text, covered=tuple(reversed(slots)))
    with pytest.raises(ManifestDenied, match="SOURCE_DERIVATION"):
        obj["calls"][0]["derivation_hash"] = digest(b"wrong but shaped")
        verify_derivations(load(obj))
    with pytest.raises(ManifestDenied, match="SOURCE_DERIVATION"):
        verify_derivations(replace(m, compiler_hash=digest(b"changed compiler")))


def test_changed_call_limits_cannot_reuse_old_derivation():
    obj, *_ = fixture()
    obj["calls"][0]["execution_seconds"] += 1
    with pytest.raises(ManifestDenied, match="SOURCE_DERIVATION"):
        verify_derivations(load(obj))


def test_route_and_tokenizer_binding():
    from capt_runtime.manifest_phase_sources import verify_route, verify_tokenizer
    obj, *_ = fixture()
    obj["endpoint"] = "synthetic/host/fp8"
    model = "DSV41F"
    settings = canon({"models": {model: {"model": obj["model"], "provider_order": [obj["endpoint"]]}}})
    files = {"tokenizer.json": b"synthetic tokenizer data", "encoding/encoding.py": b"synthetic encoding data"}
    module = b"synthetic module"
    pins = canon({model: {"files": {name: digest(raw)[7:] for name, raw in files.items()}}})
    obj["route_hash"] = digest(canon({"model_key": model, "settings": digest(settings)}))
    obj["tokenizer_hash"] = digest(canon({name: digest(raw) for name, raw in
                                         dict(files, **{"PINS.json": pins, "manhattan_tokens.py": module}).items()}))
    m = load(obj)
    args = dict(model_key=model, settings=settings, pins=pins, tokenizer_module=module, files=files)
    verify_route(m, model_key=model, settings=settings)
    verify_tokenizer(m, **args)
    with pytest.raises(ManifestDenied, match="SOURCE_SETTINGS_HASH"):
        verify_tokenizer(m, **dict(args, settings=settings+b" "))
    with pytest.raises(ManifestDenied, match="SOURCE_TOKENIZER_FILE"):
        verify_tokenizer(m, **dict(args, files=dict(files, **{"tokenizer.json": b"changed"})))
    with pytest.raises(ManifestDenied, match="SOURCE_TOKENIZER_HASH"):
        verify_tokenizer(m, **dict(args, tokenizer_module=b"changed"))
    with pytest.raises(ManifestDenied, match="SOURCE_TOKENIZER_PATH"):
        verify_tokenizer(m, **dict(args, pins=canon({model: {"files": {"../escape": "1"*64}}})))
    with pytest.raises(ManifestDenied, match="SOURCE_MODEL_KEY"):
        verify_tokenizer(m, **dict(args, model_key="HY41F"))
