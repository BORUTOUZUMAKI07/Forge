"""Generate a 50-task pure-Python benchmark suite under `benchmarks/scale_50.yaml`.

Runs via:
    forge eval --suite benchmarks/scale_50.yaml --offline
    forge eval --suite benchmarks/scale_50.yaml --provider-error-retries 2 --json

Note: `offline` runs deterministic scripted replay (`mode: offline_scripted`) to
stress-test the harness itself. It is NEVER a live LLM pass rate.
"""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = ROOT / "benchmarks" / "scale_50.yaml"

_SERVICE_TASKS = [
    ("discount_cap", "Cap compute_discount() with optional max_discount parameter."),
    ("discount_negative_rate", "Confirm compute_discount() rejects negative rates."),
    ("discount_over_one_rate", "Confirm compute_discount() rejects rate > 1."),
    ("subtotal_empty_order", "Add a unit test confirming subtotal() returns 0.0 for empty orders."),
    ("subtotal_negative_price", "Ensure subtotal() raises ValueError on negative unit_price."),
    ("subtotal_negative_qty", "Ensure subtotal() raises ValueError on negative qty."),
    ("order_total_rounding", "Add a test verifying order_total() rounds to 2 decimals."),
    ("order_total_full_discount", "Verify order_total() returns 0.0 when discount_rate=1.0."),
    ("store_delete", "Add delete(order_id) -> bool to OrderStore and test it."),
    ("store_count", "Add count() -> int to OrderStore and test it."),
    ("store_clear", "Add clear() to OrderStore and test it."),
    ("store_exists", "Add exists(order_id) -> bool to OrderStore and test it."),
    ("store_list_empty", "Add a test verifying list_page() returns [] on empty store."),
    ("store_list_past_end", "Add a test verifying list_page(offset=99) returns []."),
    ("store_list_invalid_offset", "Verify list_page(offset=-1) raises ValueError."),
    ("store_list_invalid_limit", "Verify list_page(limit=0) raises ValueError."),
    ("store_get_missing", "Add a test verifying get('missing') returns None."),
    ("auth_bearer_case", "Add a test verifying parse_bearer('bearer abc') returns 'abc'."),
    ("auth_bearer_extra_spaces", "Add a test verifying parse_bearer('  Bearer   xyz  ') works."),
    ("auth_bearer_missing_token", "Verify parse_bearer('Bearer   ') raises ValueError."),
    ("auth_bearer_wrong_scheme", "Verify parse_bearer('Token abc') raises ValueError."),
    ("auth_admin_case", "Add a test verifying is_admin() matches 'ADMIN' case-insensitively."),
    ("auth_member_not_admin", "Verify is_admin() returns False for role='viewer'."),
    ("api_get_order", "Add get_order(order_id) delegating to self.store.get()."),
    ("api_order_count", "Add order_count() delegating to len(self.store._orders)."),
    ("api_submit_persists", "Add a test confirming submit_order() persists order in store."),
    ("api_admin_pagination", "Add a test covering admin_list_orders pagination offset/limit."),
    ("api_non_admin_denied", "Verify admin_list_orders raises PermissionError for members."),
    ("models_normalize_email", "Add normalize_email(email) helper stripping and lowercasing."),
    ("models_order_immutable", "Add a test confirming Order dataclass is frozen."),
    ("models_user_default_role", "Add a test confirming User.role defaults to 'member'."),
    ("pricing_zero_discount", "Verify order_total() equals subtotal() when discount_rate=0.0."),
    ("pricing_multiple_items", "Add a test with 4 OrderItems summing cleanly in subtotal()."),
    ("store_deterministic_sort", "Verify list_page() returns orders sorted by order_id."),
]


def build_tasks() -> list[dict[str, object]]:
    tasks: list[dict[str, object]] = []
    for slug, desc in _SERVICE_TASKS:
        tasks.append(
            {
                "id": f"scale_svc_{slug}",
                "repo_fixture": "tests/fixtures/real_service_pkg",
                "task": f"{desc} Keep all existing tests green.",
                "verify_command": "python -m pytest -q",
                "expected_verdict": "VERIFIED_PASS",
                "max_steps": 14,
                "max_repairs": 2,
                "notes": "Multi-file service benchmark task.",
            }
        )
    for idx in range(1, 7):
        tasks.append(
            {
                "id": f"scale_bugfix_{idx:02d}",
                "repo_fixture": "tests/fixtures/toy_repo_fail",
                "task": f"Fix the add() subtraction bug in calculator.py (variant {idx}).",
                "verify_command": "python -m pytest -q",
                "expected_verdict": "VERIFIED_PASS",
                "max_steps": 14,
                "max_repairs": 2,
                "notes": "Deterministic bugfix regression benchmark.",
            }
        )
    for idx in range(1, 6):
        tasks.append(
            {
                "id": f"scale_pkg_{idx:02d}",
                "repo_fixture": "tests/fixtures/real_mini_pkg",
                "task": f"Verify billing package invariants and keep pytest passing (variant {idx}).",
                "verify_command": "python -m pytest -q",
                "expected_verdict": "VERIFIED_PASS",
                "max_steps": 14,
                "max_repairs": 2,
                "notes": "Mini billing package benchmark.",
            }
        )
    for idx in range(1, 4):
        tasks.append(
            {
                "id": f"scale_unverified_{idx:02d}",
                "repo_fixture": "tests/fixtures/no_tests_repo",
                "task": f"Inspect greeter.py without claiming checks passed (variant {idx}).",
                "verify_command": "",
                "expected_verdict": "UNVERIFIED",
                "max_steps": 8,
                "max_repairs": 0,
                "notes": "Honest UNVERIFIED contract benchmark.",
            }
        )
    for idx in range(1, 3):
        tasks.append(
            {
                "id": f"scale_budget_{idx:02d}",
                "repo_fixture": "tests/fixtures/real_service_pkg",
                "task": f"Rewrite the entire service with full docs (budget test {idx}).",
                "verify_command": "python -m pytest -q",
                "expected_verdict": "BUDGET_HIT",
                "max_steps": 2,
                "max_repairs": 0,
                "notes": "Honest BUDGET_HIT contract benchmark.",
            }
        )
    return tasks


def main() -> int:
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    tasks = build_tasks()
    OUT_PATH.write_text(yaml.safe_dump(tasks, sort_keys=False), encoding="utf-8")
    print(f"Wrote {len(tasks)} tasks to {OUT_PATH.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
