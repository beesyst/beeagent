from beeagent_module.integrations.beescan.dast_worker import verification_targets


def traversal_budget_plan(
    entry,
    approval_budget,
    assessment_budget,
    global_budget,
    *,
    profile="traversal-nonrecursive-v1",
):
    budgets = (approval_budget, assessment_budget, global_budget)
    if any(type(value) is not int or not 0 <= value <= 100 for value in budgets):
        raise ValueError("invalid_verification_budget")
    if profile == "traversal-start-prefix-v1":
        baseline = verification_targets(entry, "start-prefix")
        fallback = ()
    elif profile == "traversal-nonrecursive-v1":
        baseline = verification_targets(entry)
        fallback = verification_targets(entry, "superfluous-url-decode")[1:]
    else:
        raise ValueError("invalid_verification_profile")
    required = len(baseline) + len(fallback)
    effective = min(budgets)
    return {
        "baseline_requests": len(baseline),
        "conditional_requests": len(fallback),
        "required_requests": required,
        "effective_requests": effective,
        "sufficient": effective >= required,
    }
