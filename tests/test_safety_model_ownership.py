import re
from pathlib import Path


def test_ownership_rule_distinguishes_local_and_served_benches() -> None:
    document = Path(__file__).resolve().parents[1] / "docs" / "safety-model.md"
    bullets = re.findall(r"(?m)^- .+(?:\n[ \t]+.+)*", document.read_text(encoding="utf-8"))
    ownership = next((bullet for bullet in bullets if "`resource_busy`" in bullet), "")
    rule = " ".join(ownership.lower().split())
    clauses = re.split(r"[.!?;]\s+", rule)

    local_project = any(
        "local" in clause and "project" in clause and re.search(r"\b(?:one|single|sole) (?:live )?owner\b", clause)
        for clause in clauses
    )
    disjoint_jobs = any(
        "job" in clause
        and re.search(r"\b(?:disjoint|distinct|different|separate|non-overlapping) (?:sets of )?devices\b", clause)
        and re.search(r"\b(?:overlap|concurrent\w*|simultaneous\w*|at the same time|in parallel)\b", clause)
        for clause in clauses
    )
    exclusive_device = any(
        re.search(r"\bphysical (?:devices?|probes?|(?:com )?ports?|(?:can )?bus(?:es)?)\b", clause)
        and re.search(r"\b(?:exclusiv\w*|only one (?:job|owner)|one (?:job|owner) at a time)\b", clause)
        for clause in clauses
    )

    if not (local_project and ("served bench" in rule or "agentic-hil serve" in rule) and disjoint_jobs and exclusive_device):
        raise AssertionError(
            "The ownership rule must distinguish one local project owner from concurrent served jobs on disjoint "
            "devices and preserve per-device exclusivity."
        )
