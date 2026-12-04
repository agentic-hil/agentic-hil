"""The two plan version tests keep holding once the plan schema admits one more version.

Issue #978 derives the newest plan format version from the schema, so adding a
version needs no edit to either test. These tests run both of them against a
schema whose version enum lists one more version, in memory, and against the
contract page with and without that version listed. Only the readers of the
schema and of the page are patched, and only for the length of one test.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import test_can_participant_sessions as can_tests
import test_mcp_reference_resources as reference_tests
from conftest import write_config

from agentic_hil import knowledge
from agentic_hil import test_reactor as reactor
from agentic_hil.config import load_config
from agentic_hil.tools import AgenticHILToolService

CONTRACT_PAGE = Path(__file__).resolve().parents[1] / "docs" / "test-plan-contract.md"
CAN_TEST_NO_LONGER_PASSES = "the CAN participant test no longer passes once the plan schema supports one more version"
PAGE_OMISSION = "does not list every supported plan version"
REFERENCE_TEST_PASSED = "the reference test passed although the contract page omits a plan version the schema supports"


def listed_as(versions: list[int]) -> str:
    """The sentence the contract page uses to list the supported plan versions."""
    head = ", ".join(str(version) for version in versions[:-1])
    return f"`version:` ({head} or {versions[-1]})"


def extend_by_one(monkeypatch: pytest.MonkeyPatch) -> tuple[list[int], list[int]]:
    """Patch the plan schema so its version enum lists one version more.

    The schema reaches a plan through the reactor's `test_config_schema`, and
    reaches a caller of the MCP resource through the packaged text. Both are
    patched. The cached document is read before either patch, so the patch
    cannot be cached under the real text. Returns the real versions and the
    extended ones."""
    document = json.loads(json.dumps(knowledge.plan_schema_document()))
    real = sorted(document["properties"]["version"]["enum"])
    extended = [*real, real[-1] + 1]
    document["properties"]["version"]["enum"] = extended
    text = json.dumps(document)
    monkeypatch.setattr(reactor, "test_config_schema", lambda: document)
    monkeypatch.setattr(knowledge, "plan_schema_text", lambda: text)
    return real, extended


def list_extended_on_page(monkeypatch: pytest.MonkeyPatch, real: list[int], extended: list[int]) -> None:
    """Make the contract page read as if it listed the extended versions.

    Only the sentence that lists the versions changes, and only for the contract
    page. Every other read is the real one."""
    real_sentence = listed_as(real)
    assert real_sentence in CONTRACT_PAGE.read_text(encoding="utf-8")
    extended_sentence = listed_as(extended)
    original_read_text = Path.read_text

    def read_text(self: Path, *args: object, **kwargs: object) -> str:
        text = original_read_text(self, *args, **kwargs)
        if self.resolve() == CONTRACT_PAGE:
            return text.replace(real_sentence, extended_sentence)
        return text

    monkeypatch.setattr(Path, "read_text", read_text)


def service_for(tmp_path: Path) -> AgenticHILToolService:
    """The service the reference test's fixture builds, for one call."""
    return AgenticHILToolService(load_config(str(write_config(tmp_path))))


def test_the_unknown_version_refusal_still_holds_when_the_schema_gains_a_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    extend_by_one(monkeypatch)
    try:
        can_tests.test_reactor_plan_declares_the_named_participant_and_gates_new_plan_syntax(tmp_path)
    except (AssertionError, pytest.fail.Exception) as failure:
        raise AssertionError(CAN_TEST_NO_LONGER_PASSES) from failure


def test_the_contract_check_still_passes_when_schema_and_page_gain_a_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, extended = extend_by_one(monkeypatch)
    list_extended_on_page(monkeypatch, real, extended)
    tools = service_for(tmp_path)
    try:
        reference_tests.test_defmt_plan_timeout_and_generated_references(tools)
    finally:
        tools.close()


def test_the_contract_check_fails_when_the_schema_gains_a_version_the_page_omits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, extended = extend_by_one(monkeypatch)
    assert listed_as(extended) not in CONTRACT_PAGE.read_text(encoding="utf-8")
    tools = service_for(tmp_path)
    try:
        reference_tests.test_defmt_plan_timeout_and_generated_references(tools)
    except AssertionError as failure:
        if PAGE_OMISSION in str(failure):
            return
        raise
    finally:
        tools.close()
    raise AssertionError(REFERENCE_TEST_PASSED)
