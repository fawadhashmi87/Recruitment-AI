from app.agent.sp_context import build_router_context, build_tool_context, get_profile, load_context_pack


def test_live_context_pack_contains_three_sp_profiles():
    pack = load_context_pack()
    profiles = pack.get("profiles", [])

    assert len(profiles) == 3
    assert get_profile("SS_sp_CustomerSales_YTD_Excel")
    assert get_profile("Sp_PharmaCRM_SVT")
    assert get_profile("Sp_PharmaCRM_GetIncentiveProcessReport")


def test_router_context_contains_routing_policy_and_ambiguity_rule():
    context = build_router_context()

    assert "PharmaCRM Query Router Context" in context
    assert "customer_sales_report" in context
    assert "sales_vs_target_report" in context
    assert "incentive_summary_report" in context
    assert "ask a clarification" in context


def test_tool_context_preserves_key_behavioral_distinctions():
    detailed = build_tool_context("SS_sp_CustomerSales_YTD_Excel")
    svt = build_tool_context("Sp_PharmaCRM_SVT")
    incentive = build_tool_context("Sp_PharmaCRM_GetIncentiveProcessReport")

    assert "entity breakdown: True" in detailed
    assert "Supports targets: True" in svt
    assert "Supports incentive: True" in incentive
    assert "Result sets:" in svt
    assert "Result sets:" in incentive
