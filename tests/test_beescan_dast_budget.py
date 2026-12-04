import pytest

from beeagent_module.integrations.beescan.dast_budget import traversal_budget_plan


@pytest.mark.parametrize(
    ("budgets", "effective", "sufficient"),
    [
        ((9, 9, 9), 9, True),
        ((20, 7, 30), 7, False),
        ((30, 20, 5), 5, False),
        ((4, 20, 30), 4, False),
        ((0, 9, 9), 0, False),
    ],
)
def test_budget_plan_accounts_for_all_authority_limits(budgets, effective, sufficient):
    plan = traversal_budget_plan("/read?file=example", *budgets)
    assert plan == {
        "baseline_requests": 5,
        "conditional_requests": 4,
        "required_requests": 9,
        "effective_requests": effective,
        "sufficient": sufficient,
    }


@pytest.mark.parametrize("budget", [-1, 101, True, None, "9"])
def test_budget_plan_rejects_invalid_limits(budget):
    with pytest.raises(ValueError, match="invalid_verification_budget"):
        traversal_budget_plan("/read?file=example", budget, 9, 9)


def test_budget_plan_rejects_unsafe_entry():
    with pytest.raises(ValueError):
        traversal_budget_plan("https://foreign/read?file=example", 9, 9, 9)


def test_start_prefix_budget_has_no_conditional_fallback():
    plan = traversal_budget_plan(
        "/read?file=images/logo.png",
        5,
        8,
        9,
        profile="traversal-start-prefix-v1",
    )
    assert plan == {
        "baseline_requests": 5,
        "conditional_requests": 0,
        "required_requests": 5,
        "effective_requests": 5,
        "sufficient": True,
    }
