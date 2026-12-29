"""Fail closed before publishing a candidate with unfinished operator review."""

from pathlib import Path
import json
import sys

REQUIRED = (
    "operator_identity",
    "contract_and_law",
    "private_support_test",
    "discord_portal_links",
    "provider_inventory_and_terms",
    "lawful_bases_and_transfers",
    "age_eligibility",
    "encryption_at_rest",
    "log_and_backup_retention",
    "workspace_plugin_deletion",
    "backup_restore_suppression",
    "premium_disabled_or_billing_terms",
)


def release_blockers(root):
    """Return actionable blockers even for incomplete or malformed reviews."""
    try:
        data = json.loads((root / "release-readiness.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ["Missing or unreadable release review"]
    if not isinstance(data, dict):
        return ["Release review must be a JSON object"]

    blockers = []
    try:
        version = (root / "VERSION").read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        blockers.append("Missing or unreadable VERSION")
    else:
        if not version or data.get("candidate") != version:
            blockers.append("Review does not match VERSION")
    if data.get("reviewed") is not True or data.get("status") != "approved":
        blockers.append("Operator review is not approved")
    evidence = data.get("evidence", {})
    for name in REQUIRED:
        value = evidence.get(name) if isinstance(evidence, dict) else None
        if (
            not isinstance(value, str)
            or len(value.strip()) < 12
            or any(
                word in value.lower()
                for word in ("todo", "placeholder", "pending", "tbd")
            )
        ):
            blockers.append("Missing reviewed evidence: " + name)

    declared_blockers = data.get("blockers")
    if not isinstance(declared_blockers, list) or any(
        not isinstance(item, str) or not item.strip() for item in declared_blockers
    ):
        blockers.append("Review must contain a blockers list (empty when resolved)")
    else:
        blockers.extend(declared_blockers)
    for name in ("terms", "privacy", "contact"):
        try:
            text = (root / "web" / name / "index.html").read_text(encoding="utf-8")
        except (OSError, ValueError):
            blockers.append(f"Missing or unreadable {name} page")
            continue
        if (
            not text.strip()
            or "review pending" in text.lower()
            or "release candidate has not completed" in text.lower()
            or "[governing law:" in text.lower()
        ):
            blockers.append(f"{name} page still marked for operator review")
    return blockers


if __name__ == "__main__":
    problems = release_blockers(Path(__file__).resolve().parents[1])
    if problems:
        print("Release publication blocked:\n" + "\n".join("- " + p for p in problems))
        sys.exit(1)
    print("Operator evidence supplied; publication may proceed after CI.")
