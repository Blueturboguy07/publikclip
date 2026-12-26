"""Sequence tests for GeminiCliClient.

Tests multi-try and multi-call behavior against an independent state-machine
model of the client rules using real product code and a fake subprocess.run.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import itertools
import json
import os
from pathlib import Path
import subprocess
from typing import Any

import pytest

from publikclip_pipeline.scoring import llm

CORE_OUTCOMES = (
    "good",
    "timeout",
    "quota",
    "model_not_found",
    "wrong_shape",
    "other_not_found",
)

EXTRA_KEEP_MODEL_OUTCOMES = (
    "network",
    "prose",
    "crash_rc",
    "crash_oserror",
    "bad_login",
    "command_not_found",
    "json_list_shape",
    "json_stdout_error",
    "empty_stdout",
)


@dataclass(frozen=True)
class ScriptedTry:
    kind: str
    marker: str
    missing_key: str | None = None


@dataclass(frozen=True)
class ExpectedReason:
    kind: str
    marker: str
    token: str
    missing_key: str | None = None


@dataclass
class ExpectedCallOutcome:
    ok: bool
    asked: list[str]
    answer: dict[str, Any] | None = None
    last_reason_by_model: dict[str, ExpectedReason] = field(default_factory=dict)
    earlier_reasons_by_model: dict[str, list[ExpectedReason]] = field(default_factory=dict)
    all_failed_markers: list[str] = field(default_factory=list)
    all_failed_keys: list[str] = field(default_factory=list)


def _schema_for_call(call_id: int, max_tries: int = 4) -> dict[str, Any]:
    req_keys = ["ok"] + [f"req_c{call_id}_t{i}" for i in range(1, max_tries + 1)]
    return {"type": "object", "required": req_keys}


def _script_for_call(call_id: int, kinds: tuple[str, ...] | list[str]) -> list[ScriptedTry]:
    script: list[ScriptedTry] = []
    for idx, kind in enumerate(kinds, start=1):
        marker = f"MK_C{call_id}_T{idx}_{kind.upper()}"
        missing_key = f"req_c{call_id}_t{idx}" if kind == "wrong_shape" else None
        script.append(ScriptedTry(kind=kind, marker=marker, missing_key=missing_key))
    return script


def _good_payload(schema: dict[str, Any], marker: str) -> dict[str, Any]:
    data: dict[str, Any] = {"tag": marker}
    for key in schema["required"]:
        data[key] = True if key == "ok" else 1
    return data


def _reason_for_failure(step: ScriptedTry) -> ExpectedReason:
    if step.kind == "timeout":
        token = f"no answer within {llm.GEMINI_CLI_TIMEOUT:.0f} seconds"
    elif step.kind == "wrong_shape":
        assert step.missing_key is not None
        token = f"missing keys ['{step.missing_key}']"
    elif step.kind in ("prose", "empty_stdout"):
        token = "no JSON in the model's answer"
    elif step.kind == "json_list_shape":
        token = "the answer was not a JSON object"
    else:
        token = step.marker
    return ExpectedReason(
        kind=step.kind,
        marker=step.marker,
        token=token,
        missing_key=step.missing_key,
    )


class SequenceSpecModel:
    """Independent model of GeminiCliClient's retry, fallback, error, and cache rules."""

    def __init__(self, primary: str, backup: str) -> None:
        self.models = list(dict.fromkeys((primary, backup)))
        self.removed: set[str] = set()
        self.cache: dict[tuple[str, str], dict[str, Any]] = {}
        self.failure_markers_seen: list[str] = []
        self.failure_keys_seen: list[str] = []

    def saved_answers(self) -> list[dict[str, Any]]:
        return list(self.cache.values())

    def run_call(
        self,
        prompt: str,
        schema: dict[str, Any],
        script: list[ScriptedTry],
    ) -> ExpectedCallOutcome:
        cache_id = (prompt, json.dumps(schema, sort_keys=True))
        if cache_id in self.cache:
            return ExpectedCallOutcome(
                ok=True,
                asked=[],
                answer=self.cache[cache_id],
            )

        candidates = [m for m in self.models if m not in self.removed]
        if not candidates:
            # When every model in the list was already marked missing, a later call still tries them.
            candidates = list(self.models)

        asked: list[str] = []
        last_reason_by_model: dict[str, ExpectedReason] = {}
        earlier_reasons_by_model: dict[str, list[ExpectedReason]] = {}
        call_failed_markers: list[str] = []
        call_failed_keys: list[str] = []
        step_index = 0

        for model in candidates:
            for _attempt in (1, 2):
                step = script[step_index]
                step_index += 1
                asked.append(model)

                if step.kind == "good":
                    answer = _good_payload(schema, step.marker)
                    self.cache[cache_id] = answer
                    return ExpectedCallOutcome(
                        ok=True,
                        asked=asked,
                        answer=answer,
                        all_failed_markers=call_failed_markers,
                        all_failed_keys=call_failed_keys,
                    )

                reason = _reason_for_failure(step)
                call_failed_markers.append(step.marker)
                self.failure_markers_seen.append(step.marker)
                if step.missing_key is not None:
                    call_failed_keys.append(step.missing_key)
                    self.failure_keys_seen.append(step.missing_key)

                if model in last_reason_by_model:
                    earlier_reasons_by_model.setdefault(model, []).append(last_reason_by_model[model])
                last_reason_by_model[model] = reason

                if step.kind in ("model_not_found", "model_not_found_plain", "model_not_found_json"):
                    self.removed.add(model)
                    break

        return ExpectedCallOutcome(
            ok=False,
            asked=asked,
            last_reason_by_model=last_reason_by_model,
            earlier_reasons_by_model=earlier_reasons_by_model,
            all_failed_markers=call_failed_markers,
            all_failed_keys=call_failed_keys,
        )


def _model_from_cmd(cmd: list[str]) -> str:
    for idx, token in enumerate(cmd):
        if token in ("-m", "--model") and idx + 1 < len(cmd):
            return str(cmd[idx + 1])
        if str(token).startswith("--model="):
            return str(token).split("=", 1)[1]
        if str(token).startswith("-m="):
            return str(token).split("=", 1)[1]
    raise AssertionError(f"no model flag found in command: {cmd!r}")


def _simulate_try(cmd: list[str], model: str, step: ScriptedTry, schema: dict[str, Any], timeout: float):
    kind = step.kind
    marker = step.marker

    if kind == "good":
        payload = {"response": json.dumps(_good_payload(schema, marker))}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

    if kind == "timeout":
        raise subprocess.TimeoutExpired(
            cmd=cmd,
            timeout=timeout,
            output=f"timeout stdout {marker}",
            stderr=f"timeout stderr {marker}",
        )

    if kind == "quota":
        return subprocess.CompletedProcess(
            cmd, 1, "", f"QuotaExceededError: rate limit reached ({marker})"
        )

    if kind == "model_not_found":
        return subprocess.CompletedProcess(
            cmd,
            1,
            "",
            f"ModelNotFoundError: Publisher model {model} was not found ({marker})",
        )

    if kind == "model_not_found_plain":
        return subprocess.CompletedProcess(
            cmd,
            1,
            "",
            f"Error: requested model {model} is not found for this account ({marker})",
        )

    if kind == "model_not_found_json":
        payload = {
            "error": {
                "message": f"ModelNotFoundError: Publisher model {model} was not found ({marker})"
            }
        }
        return subprocess.CompletedProcess(cmd, 1, json.dumps(payload), "")

    if kind == "wrong_shape":
        bad_obj = _good_payload(schema, marker)
        assert step.missing_key is not None
        del bad_obj[step.missing_key]
        payload = {"response": json.dumps(bad_obj)}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

    if kind == "other_not_found":
        return subprocess.CompletedProcess(
            cmd, 1, "", f"Error: file /tmp/missing_{marker}.jpg not found"
        )

    if kind == "command_not_found":
        return subprocess.CompletedProcess(
            cmd, 127, "", f"sh: helper_{marker}: command not found"
        )

    if kind == "network":
        return subprocess.CompletedProcess(
            cmd, 1, "", f"NetworkError: connection reset by peer ({marker})"
        )

    if kind == "prose":
        payload = {"response": f"I cannot return JSON right now ({marker})."}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

    if kind == "crash_rc":
        return subprocess.CompletedProcess(
            cmd, 139, "", f"FatalError: process crashed with segfault ({marker})"
        )

    if kind == "crash_oserror":
        raise OSError(f"cannot launch binary ({marker})")

    if kind == "bad_login":
        return subprocess.CompletedProcess(
            cmd, 1, "", f"AuthError: login session expired ({marker})"
        )

    if kind == "json_list_shape":
        payload = {"response": json.dumps([marker])}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

    if kind == "json_stdout_error":
        payload = {"is_error": True, "error": {"message": f"Backend failure ({marker})"}}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

    if kind == "empty_stdout":
        return subprocess.CompletedProcess(cmd, 0, "", "")

    raise ValueError(f"unknown scripted outcome kind: {kind!r}")


def _setup_env(monkeypatch: pytest.MonkeyPatch, cache_dir: Path) -> None:
    for key in list(os.environ):
        if key.startswith("GOOGLE_") or key in {
            "PUBLIKCLIP_GEMINI_KEY_DIR",
            "PUBLIKCLIP_GEMINI_CLI_MODEL",
        }:
            monkeypatch.delenv(key, raising=False)
    llm.GeminiCliClient._missing.clear()
    cache_dir.mkdir(parents=True, exist_ok=True)
    for existing in cache_dir.iterdir():
        existing.unlink()
    monkeypatch.setattr(llm, "_cache_dir", lambda: cache_dir)
    monkeypatch.setattr(llm, "gemini_cli_bin", lambda: "fake-gemini")


def _assert_cache_matches(
    cache_dir: Path,
    spec: SequenceSpecModel,
    context_label: str,
) -> None:
    files = sorted(cache_dir.iterdir())
    assert all(p.is_file() and p.suffix == ".json" for p in files), (
        f"{context_label}: unexpected entries in cache dir: {files}"
    )
    assert len(files) == len(spec.saved_answers()), (
        f"{context_label}: expected {len(spec.saved_answers())} cache files, found {len(files)}"
    )

    actual_raw = [p.read_text(encoding="utf-8") for p in files]
    actual_parsed = sorted(
        (json.loads(text) for text in actual_raw),
        key=lambda obj: json.dumps(obj, sort_keys=True),
    )
    expected_parsed = sorted(
        spec.saved_answers(),
        key=lambda obj: json.dumps(obj, sort_keys=True),
    )
    assert actual_parsed == expected_parsed, (
        f"{context_label}: cache content mismatch: {actual_parsed!r} != {expected_parsed!r}"
    )

    for raw in actual_raw:
        for marker in spec.failure_markers_seen:
            assert marker not in raw, (
                f"{context_label}: failed try marker {marker!r} leaked into cache file"
            )


def _assert_error_message_matches(
    msg: str,
    expected: ExpectedCallOutcome,
    all_models: list[str],
    prior_call_tokens: list[str],
    context_label: str,
) -> None:
    prefix = "Gemini CLI failed: "
    assert msg.startswith(prefix), f"{context_label}: unexpected error prefix in {msg!r}"
    body = msg[len(prefix):]
    segments = body.split("; ") if body else []

    expected_models = list(expected.last_reason_by_model.keys())
    assert len(segments) == len(expected_models), (
        f"{context_label}: expected {len(expected_models)} model segments "
        f"({expected_models}), got {segments!r}"
    )

    for model, seg in zip(expected_models, segments):
        model_prefix = f"{model}: "
        assert seg.startswith(model_prefix), (
            f"{context_label}: segment {seg!r} did not start with {model_prefix!r}"
        )
        reason_text = seg[len(model_prefix):]
        last_reason = expected.last_reason_by_model[model]
        assert last_reason.token in reason_text, (
            f"{context_label}: expected last reason {last_reason.token!r} for {model}, "
            f"got {reason_text!r}"
        )
        for prev_reason in expected.earlier_reasons_by_model.get(model, []):
            if prev_reason.token != last_reason.token:
                assert prev_reason.token not in reason_text, (
                    f"{context_label}: earlier reason {prev_reason.token!r} leaked into "
                    f"{model} segment {reason_text!r}"
                )
            if prev_reason.marker != last_reason.marker:
                assert prev_reason.marker not in msg, (
                    f"{context_label}: earlier try marker {prev_reason.marker!r} leaked into {msg!r}"
                )
            if prev_reason.missing_key and prev_reason.missing_key != last_reason.missing_key:
                assert prev_reason.missing_key not in msg, (
                    f"{context_label}: earlier missing key {prev_reason.missing_key!r} leaked into {msg!r}"
                )

    for model in all_models:
        if model not in expected.last_reason_by_model:
            assert model not in msg, (
                f"{context_label}: unasked model {model!r} should not appear in {msg!r}"
            )

    for old_token in prior_call_tokens:
        assert old_token not in msg, (
            f"{context_label}: prior call token {old_token!r} leaked into {msg!r}"
        )


def _run_and_compare(
    monkeypatch: pytest.MonkeyPatch,
    client: llm.GeminiCliClient,
    spec: SequenceSpecModel,
    cache_dir: Path,
    prompt: str,
    schema: dict[str, Any],
    script: list[ScriptedTry],
    context_label: str,
) -> ExpectedCallOutcome:
    prior_tokens = list(spec.failure_markers_seen) + list(spec.failure_keys_seen)
    expected = spec.run_call(prompt, schema, script)

    asked: list[str] = []
    call_idx = 0

    def fake_run(cmd, **kwargs):
        nonlocal call_idx
        model = _model_from_cmd(list(cmd))
        asked.append(model)
        if call_idx < len(script):
            step = script[call_idx]
        else:
            step = ScriptedTry(kind="quota", marker=f"OVERFLOW_{call_idx}")
        call_idx += 1
        return _simulate_try(list(cmd), model, step, schema, float(kwargs["timeout"]))

    monkeypatch.setattr(llm.subprocess, "run", fake_run)

    if expected.ok:
        actual = client.generate_json(prompt, schema)
        assert asked == expected.asked, (
            f"{context_label}: asked models {asked!r} != expected {expected.asked!r}"
        )
        assert actual == expected.answer, (
            f"{context_label}: returned {actual!r} != expected {expected.answer!r}"
        )
        serialized = json.dumps(actual)
        for marker in spec.failure_markers_seen:
            assert marker not in serialized, (
                f"{context_label}: failure marker {marker!r} leaked into returned answer"
            )
    else:
        with pytest.raises(llm.LlmError) as exc_info:
            client.generate_json(prompt, schema)
        assert asked == expected.asked, (
            f"{context_label}: asked models {asked!r} != expected {expected.asked!r}"
        )
        _assert_error_message_matches(
            str(exc_info.value),
            expected,
            spec.models,
            prior_tokens,
            context_label,
        )

    _assert_cache_matches(cache_dir, spec, context_label)
    return expected


@pytest.fixture(autouse=True)
def _clean_missing_after_test():
    llm.GeminiCliClient._missing.clear()
    yield
    llm.GeminiCliClient._missing.clear()


@pytest.mark.parametrize(
    ("o0", "o1"),
    list(itertools.product(CORE_OUTCOMES, repeat=2)),
    ids=lambda val: val,
)
def test_exhaustive_four_try_sequences_and_followup_call(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    o0: str,
    o1: str,
) -> None:
    """Compare product against SequenceSpecModel for all 6^4 = 1,296 four-try combinations,
    each followed by a second distinct call where M1 (or the remaining model) answers well."""
    cache_dir = tmp_path / "cache"
    primary = llm.GEMINI_CLI_MODEL_LARGE
    backup = llm.GEMINI_CLI_FALLBACK_MODEL
    assert primary != backup

    schema1 = _schema_for_call(1)
    schema2 = _schema_for_call(2)

    for sub_idx, (o2, o3) in enumerate(itertools.product(CORE_OUTCOMES, repeat=2)):
        outcomes = (o0, o1, o2, o3)
        _setup_env(monkeypatch, cache_dir)
        spec = SequenceSpecModel(primary, backup)
        client1 = llm.GeminiCliClient()

        _run_and_compare(
            monkeypatch,
            client1,
            spec,
            cache_dir,
            prompt="call-1-prompt",
            schema=schema1,
            script=_script_for_call(1, outcomes),
            context_label=f"call1{outcomes}",
        )

        # Second distinct call in the same process: alternate same client and fresh client.
        client2 = client1 if sub_idx % 2 == 0 else llm.GeminiCliClient()
        _run_and_compare(
            monkeypatch,
            client2,
            spec,
            cache_dir,
            prompt="call-2-different-prompt",
            schema=schema2,
            script=_script_for_call(2, ("good",)),
            context_label=f"call2_after{outcomes}",
        )


@pytest.mark.parametrize("failure_kind", EXTRA_KEEP_MODEL_OUTCOMES)
def test_all_other_failure_kinds_keep_models_and_retry_twice_on_next_call(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure_kind: str,
) -> None:
    """Every non-model-not-found failure keeps M1 and M2, so later calls start with M1
    and try it twice again, with no error text leaking across calls."""
    cache_dir = tmp_path / "cache"
    _setup_env(monkeypatch, cache_dir)
    spec = SequenceSpecModel(llm.GEMINI_CLI_MODEL_LARGE, llm.GEMINI_CLI_FALLBACK_MODEL)
    client = llm.GeminiCliClient()

    # Call 1: fails all 4 tries with this kind.
    _run_and_compare(
        monkeypatch,
        client,
        spec,
        cache_dir,
        prompt="extra-call-1",
        schema=_schema_for_call(1),
        script=_script_for_call(1, (failure_kind, failure_kind, failure_kind, failure_kind)),
        context_label=f"extra_call1_{failure_kind}",
    )

    # Call 2: M1 fails once with this kind and succeeds on try 2 (proves M1 is tried twice again).
    _run_and_compare(
        monkeypatch,
        llm.GeminiCliClient(),
        spec,
        cache_dir,
        prompt="extra-call-2",
        schema=_schema_for_call(2),
        script=_script_for_call(2, (failure_kind, "good")),
        context_label=f"extra_call2_{failure_kind}",
    )

    # Call 3: fails all 4 tries; must not contain any marker from Call 1 or Call 2.
    _run_and_compare(
        monkeypatch,
        client,
        spec,
        cache_dir,
        prompt="extra-call-3",
        schema=_schema_for_call(3),
        script=_script_for_call(3, (failure_kind, "quota", "timeout", failure_kind)),
        context_label=f"extra_call3_{failure_kind}",
    )


@pytest.mark.parametrize("missing_kind", ("model_not_found", "model_not_found_plain", "model_not_found_json"))
def test_model_not_found_variants_skip_m1_and_keep_error_clean_on_later_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    missing_kind: str,
) -> None:
    """When M1 is removed by any model-not-found spelling, Call 2 skips M1 completely
    and if M2 also fails on Call 2, the error names only M2 with Call 2's last try."""
    cache_dir = tmp_path / "cache"
    _setup_env(monkeypatch, cache_dir)
    spec = SequenceSpecModel(llm.GEMINI_CLI_MODEL_LARGE, llm.GEMINI_CLI_FALLBACK_MODEL)

    # Call 1: M1 missing, M2 fails twice (timeout then quota).
    _run_and_compare(
        monkeypatch,
        llm.GeminiCliClient(),
        spec,
        cache_dir,
        prompt="mnf-call-1",
        schema=_schema_for_call(1),
        script=_script_for_call(1, (missing_kind, "timeout", "quota")),
        context_label=f"mnf_call1_{missing_kind}",
    )

    # Call 2: M1 must be skipped; M2 gets two tries and fails with other_not_found.
    _run_and_compare(
        monkeypatch,
        llm.GeminiCliClient(),
        spec,
        cache_dir,
        prompt="mnf-call-2",
        schema=_schema_for_call(2),
        script=_script_for_call(2, ("quota", "other_not_found")),
        context_label=f"mnf_call2_{missing_kind}",
    )


def test_only_backup_removed_skips_m2_on_later_failed_call(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """When M1 stays healthy-eligible and only M2 reports model-not-found,
    a later failing call tries M1 twice, skips M2, and names only M1."""
    cache_dir = tmp_path / "cache"
    _setup_env(monkeypatch, cache_dir)
    spec = SequenceSpecModel(llm.GEMINI_CLI_MODEL_LARGE, llm.GEMINI_CLI_FALLBACK_MODEL)
    client = llm.GeminiCliClient()

    # Call 1: M1 fails twice (quota, timeout), M2 reports model_not_found.
    _run_and_compare(
        monkeypatch,
        client,
        spec,
        cache_dir,
        prompt="m2-missing-call-1",
        schema=_schema_for_call(1),
        script=_script_for_call(1, ("quota", "timeout", "model_not_found")),
        context_label="m2_missing_call1",
    )

    # Call 2: M1 fails twice (other_not_found, wrong_shape); M2 must not be asked or named.
    _run_and_compare(
        monkeypatch,
        llm.GeminiCliClient(),
        spec,
        cache_dir,
        prompt="m2-missing-call-2",
        schema=_schema_for_call(2),
        script=_script_for_call(2, ("other_not_found", "wrong_shape")),
        context_label="m2_missing_call2",
    )


@pytest.mark.parametrize(
    "call1_kinds",
    [
        ("quota", "good"),
        ("timeout", "wrong_shape", "good"),
        ("model_not_found", "other_not_found", "good"),
        ("other_not_found", "model_not_found", "timeout", "good"),
    ],
)
def test_successful_call_caches_cleanly_hits_on_repeat_and_leaks_nothing_to_next_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    call1_kinds: tuple[str, ...],
) -> None:
    """A call that recovers after failures saves only the clean answer, serves repeats
    from cache without running the CLI, and leaves no error trace for a later failed call."""
    cache_dir = tmp_path / "cache"
    _setup_env(monkeypatch, cache_dir)
    spec = SequenceSpecModel(llm.GEMINI_CLI_MODEL_LARGE, llm.GEMINI_CLI_FALLBACK_MODEL)
    client = llm.GeminiCliClient()
    schema1 = _schema_for_call(1)

    _run_and_compare(
        monkeypatch,
        client,
        spec,
        cache_dir,
        prompt="recover-prompt",
        schema=schema1,
        script=_script_for_call(1, call1_kinds),
        context_label=f"recover_call1_{call1_kinds}",
    )

    # Exact repeat must hit disk cache with zero subprocess calls.
    _run_and_compare(
        monkeypatch,
        llm.GeminiCliClient(),
        spec,
        cache_dir,
        prompt="recover-prompt",
        schema=schema1,
        script=[],
        context_label=f"recover_repeat_{call1_kinds}",
    )

    # Different prompt that fails all active models must carry zero markers from Call 1.
    _run_and_compare(
        monkeypatch,
        client,
        spec,
        cache_dir,
        prompt="later-failing-prompt",
        schema=_schema_for_call(2),
        script=_script_for_call(2, ("timeout", "quota", "wrong_shape", "other_not_found")),
        context_label=f"recover_later_fail_{call1_kinds}",
    )


def test_both_models_removed_later_calls_still_try_both_with_two_tries_each(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """When both M1 and M2 were taken out in Call 1, Call 2 still tries the full list
    with two tries each and keeps errors isolated from Call 1, and Call 3 can succeed."""
    cache_dir = tmp_path / "cache"
    _setup_env(monkeypatch, cache_dir)
    spec = SequenceSpecModel(llm.GEMINI_CLI_MODEL_LARGE, llm.GEMINI_CLI_FALLBACK_MODEL)

    # Call 1: both models report model_not_found.
    _run_and_compare(
        monkeypatch,
        llm.GeminiCliClient(),
        spec,
        cache_dir,
        prompt="all-missing-call-1",
        schema=_schema_for_call(1),
        script=_script_for_call(1, ("model_not_found", "model_not_found")),
        context_label="all_missing_call1",
    )

    # Call 2: all-missing fallback tries M1 twice and M2 twice; zero Call 1 markers in error.
    _run_and_compare(
        monkeypatch,
        llm.GeminiCliClient(),
        spec,
        cache_dir,
        prompt="all-missing-call-2",
        schema=_schema_for_call(2),
        script=_script_for_call(2, ("quota", "wrong_shape", "timeout", "other_not_found")),
        context_label="all_missing_call2",
    )

    # Call 3: M1 answers well and saves cleanly.
    _run_and_compare(
        monkeypatch,
        llm.GeminiCliClient(),
        spec,
        cache_dir,
        prompt="all-missing-call-3",
        schema=_schema_for_call(3),
        script=_script_for_call(3, ("good",)),
        context_label="all_missing_call3",
    )


def test_progressive_removal_across_three_calls_then_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Call 1 removes M1 and succeeds on M2; Call 2 skips M1 and removes M2 (naming only M2);
    Call 3 sees all models removed and tries M1 again."""
    cache_dir = tmp_path / "cache"
    _setup_env(monkeypatch, cache_dir)
    spec = SequenceSpecModel(llm.GEMINI_CLI_MODEL_LARGE, llm.GEMINI_CLI_FALLBACK_MODEL)

    # Call 1: M1 missing, M2 succeeds -> saved to cache, M1 removed.
    _run_and_compare(
        monkeypatch,
        llm.GeminiCliClient(),
        spec,
        cache_dir,
        prompt="prog-call-1",
        schema=_schema_for_call(1),
        script=_script_for_call(1, ("model_not_found", "good")),
        context_label="prog_call1",
    )

    # Call 2: M1 skipped, M2 reports model_not_found -> fails naming only M2, cache still has only Call 1.
    _run_and_compare(
        monkeypatch,
        llm.GeminiCliClient(),
        spec,
        cache_dir,
        prompt="prog-call-2",
        schema=_schema_for_call(2),
        script=_script_for_call(2, ("model_not_found",)),
        context_label="prog_call2",
    )

    # Call 3: both M1 and M2 are in _missing, so client falls back to trying M1 again.
    _run_and_compare(
        monkeypatch,
        llm.GeminiCliClient(),
        spec,
        cache_dir,
        prompt="prog-call-3",
        schema=_schema_for_call(3),
        script=_script_for_call(3, ("quota", "good")),
        context_label="prog_call3",
    )
