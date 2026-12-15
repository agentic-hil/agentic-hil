"""Replay the catalogue and CLI defects whose source moved after suite reduction."""

from __future__ import annotations

import json
from pathlib import Path

from suite_defect_sample import INVENTORIES, ROOT, archive_base, copy_working_tree, on_revision

# Each slice identifies the original defect by cluster ID and zero-based index.
# Some clusters contain a second, unrelated mutation.
AFFECTED = (
    (
        "definitions_and_catalogue",
        "9f2769017ebc3525317dee008b4944834e307331",
        {
            "the_entry_resolves_at_its_reference_uri@error_catalogue_can": 0,
            "remediation_fields_hand_a_refusal_the_entry@error_catalogue_can": 0,
            "every_new_entry_says_what_its_refusal_means@error_catalogue_can": 0,
            "advice_that_fits_any_refusal_fits_none@error_catalogue_can": 1,
            "every_new_step_names_something_the_code_has@error_catalogue_can": 0,
            "an_entry_that_makes_the_forbidden_claim_fails_on_that_claim_alone@error_catalogue_can": 1,
            "every_com_error_type_has_a_catalogue_entry@error_catalogue_com": 0,
            "the_reference_resolves_every_com_error_type@error_catalogue_com": 0,
            "a_new_entry_says_what_the_code_does@error_catalogue_com": 0,
            "a_new_entry_orders_its_steps_the_way_the_state_needs@error_catalogue_com": 0,
            "a_refusal_the_bare_key_cannot_answer_has_its_own@error_catalogue_ec1_debug": 0,
            "the_reference_resolves_every_debug_refusal@error_catalogue_ec1_debug": 0,
            "the_bare_entries_this_area_writes_resolve_at_their_own_uri@error_catalogue_ec1_debug": 0,
            "the_entry_says_what_its_producers_make_true@error_catalogue_ec1_debug": 0,
            "the_settle_detector_reads_each_clause_on_its_own@error_catalogue_ec1_debug": 1,
            "an_unsettled_stop_names_the_call_that_settles_it@error_catalogue_ec1_debug": 0,
            "a_teardown_entry_counts_the_proofs_a_stop_takes@error_catalogue_ec1_debug": 0,
            "each_new_entry_is_complete@error_catalogue_ec2_artifacts_reports": 0,
            "each_new_entry_says_what_its_refusal_means_and_what_to_do@error_catalogue_ec2_artifacts_reports": 0,
            "each_new_entry_resolves_as_a_reference_resource@error_catalogue_ec2_artifacts_reports": 0,
            "the_meaning_check_refuses_an_inverted_entry@error_catalogue_ec2_artifacts_reports": 1,
            "each_entry_says_what_the_code_does@error_catalogue_ec3_run_coordination": 0,
            "the_reference_resource_serves_each_entry@error_catalogue_ec3_run_coordination": 0,
            "an_entry_that_holds_a_lease_state_against_a_record_the_check_lets_through_fails@error_catalogue_whole": 1,
            "an_entry_that_lets_each_passing_lease_state_through_another_way_passes@error_catalogue_whole": 1,
            "a_meaning_that_says_a_refusal_carries_fields_it_does_not_fails@error_catalogue_whole": 1,
            "a_meaning_that_says_each_refusal_carries_its_fields_another_way_passes@error_catalogue_whole": 1,
            "the_catalogue_says_what_the_definitions_leave_to_it@tool_definition_td6_config_recovery_upgrade": 0,
        },
    ),
    (
        "parameter_tables",
        "8d270ba7fa7bda4a51a23d05f79cea492a5f1dc6",
        {
            "test_the_flash_failed_stlink_content_check_accepts_advice_true_for_both_causes@debug_backend_refusals": 1,
            "test_the_flash_failed_stlink_content_check_refuses_advice_the_out_of_range_recording_contradicts@debug_backend_refusals": 1,
            "test_each_bucket_the_catalogue_left_unanswered_has_its_own_backend_scoped_entry@debug_backend_refusals": 0,
            "test_a_bucket_on_a_backend_the_catalogue_does_not_name_stays_silent@debug_backend_refusals": 0,
            "test_the_three_buckets_grow_no_unscoped_entry@debug_backend_refusals": 0,
            "test_each_new_error_type_has_a_catalogue_entry@power_supply_tools": 0,
            "test_the_scoped_entries_carry_advice@power_supply_tools": 0,
            "test_pyocd_flash_remedy_does_not_claim_an_unperformed_readback@pyocd_issue_regressions": 0,
            "test_every_command_exits_with_its_verdict@renderings_and_exit_codes": 0,
        },
    ),
)

REPLAY_FAILURE = (
    "The 28 definitions and 9 parameter-table defects did not all match exactly once "
    "and replay with their designated witnesses on both revisions"
)


def test_replay_catalogue_and_cli_defects_on_working_and_original_revisions(tmp_path: Path) -> None:
    for index, (name, base, defects) in enumerate(AFFECTED):
        inventory = json.loads((ROOT / INVENTORIES / f"{name}.json").read_text(encoding="utf-8"))
        clusters = [
            {**cluster, "defects": [cluster["defects"][defects[cluster["id"]]]]}
            for cluster in inventory["clusters"]
            if cluster["id"] in defects and len(cluster["defects"]) > defects[cluster["id"]]
        ]
        if len(clusters) != len(defects) or {cluster["id"] for cluster in clusters} != defects.keys():
            print(f"{name}: expected the affected defect in every selected cluster")
            raise AssertionError(REPLAY_FAILURE)

        working = tmp_path / str(index) / "a" / "r"
        original = tmp_path / str(index) / "b" / "r"
        copy_working_tree(working, tmp_path)
        for tree, witness_key in ((working, "caught_after"), (original, "caught_before")):
            if tree == original:
                original.parent.mkdir(parents=True)
                archive_base(base, original)
            results: dict[str, list[str]] = {cluster["id"]: [] for cluster in clusters}
            on_revision(tree, clusters, witness_key, results)
            if any(results.values()):
                for cluster_id, failures in results.items():
                    for failure in failures:
                        print(f"{cluster_id}: {failure}")
                raise AssertionError(REPLAY_FAILURE)
