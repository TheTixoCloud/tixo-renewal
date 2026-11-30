import json
import os
import sys
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "implementation"))

import policy as pol


def write_config(tmp_path, data):
    path = str(tmp_path / "policy.json")
    open(path, "w").write(json.dumps(data))
    return path


def base_global(**overrides):
    d = {
        "initial_allocation_gb": "100", "monthly_grant_gb": "100",
        "carryover_enabled": True, "carryover_cap_gb": None,
        "billing_anchor": "verified_creation", "auto_renewal_enabled": False,
    }
    d.update(overrides)
    return d


# 1. Validation -----------------------------------------------------------------------------

def test_global_defaults_missing_field_rejected(tmp_path):
    data = {"schema_version": 1, "global_defaults": {"monthly_grant_gb": "100"}}
    path = write_config(tmp_path, data)
    with pytest.raises(pol.PolicyValidationError):
        pol.load_policy_config(path)


def test_wrong_schema_version_rejected(tmp_path):
    data = {"schema_version": 999, "global_defaults": base_global()}
    path = write_config(tmp_path, data)
    with pytest.raises(pol.PolicyValidationError):
        pol.load_policy_config(path)


def test_negative_amount_rejected(tmp_path):
    data = {"schema_version": 1, "global_defaults": base_global(monthly_grant_gb="-5")}
    path = write_config(tmp_path, data)
    with pytest.raises(pol.PolicyValidationError):
        pol.load_policy_config(path)


def test_explicit_anchor_without_epoch_rejected(tmp_path):
    data = {"schema_version": 1, "global_defaults": base_global(billing_anchor="explicit")}
    path = write_config(tmp_path, data)
    with pytest.raises(pol.PolicyValidationError):
        pol.load_policy_config(path)


def test_valid_config_loads(tmp_path):
    data = {"schema_version": 1, "global_defaults": base_global()}
    path = write_config(tmp_path, data)
    cfg = pol.load_policy_config(path)
    assert cfg.global_defaults.monthly_grant_gb == Decimal("100")


def test_write_default_policy_config_is_idempotent(tmp_path):
    path = str(tmp_path / "policy.json")
    pol.write_default_policy_config(path)
    data = json.loads(open(path).read())
    data["global_defaults"]["monthly_grant_gb"] = "250"
    open(path, "w").write(json.dumps(data))
    pol.write_default_policy_config(path)  # must not overwrite
    reloaded = json.loads(open(path).read())
    assert reloaded["global_defaults"]["monthly_grant_gb"] == "250"


def test_write_default_policy_config_honors_custom_monthly_base(tmp_path):
    """The monthly base/initial grant must be configurable AT install time (e.g. via
    TIXO_RENEWAL_MONTHLY_BASE_GB in deploy/install.sh), not just by hand-editing the file
    after the fact."""
    path = str(tmp_path / "policy.json")
    pol.write_default_policy_config(path, initial_allocation_gb=Decimal("250"),
                                     monthly_grant_gb=Decimal("250"))
    cfg = pol.load_policy_config(path)
    assert cfg.global_defaults.monthly_grant_gb == Decimal("250")
    assert cfg.global_defaults.initial_allocation_gb == Decimal("250")


def test_default_policy_auto_renewal_disabled_by_default(tmp_path):
    path = str(tmp_path / "policy.json")
    pol.write_default_policy_config(path)
    cfg = pol.load_policy_config(path)
    assert cfg.global_defaults.auto_renewal_enabled is False


# 2. Precedence: global -> host -> vps --------------------------------------------------------

def test_vps_with_no_overrides_gets_global_defaults(tmp_path):
    data = {"schema_version": 1, "global_defaults": base_global(monthly_grant_gb="100")}
    cfg = pol.load_policy_config(write_config(tmp_path, data))
    p = pol.resolve_policy(cfg, "hostA", 1)
    assert p.monthly_grant_gb == Decimal("100")
    assert p.source == "global"


def test_host_override_wins_over_global(tmp_path):
    data = {"schema_version": 1, "global_defaults": base_global(monthly_grant_gb="100"),
            "host_overrides": {"hostB": {"monthly_grant_gb": "500"}}}
    cfg = pol.load_policy_config(write_config(tmp_path, data))
    p_b = pol.resolve_policy(cfg, "hostB", 1)
    p_a = pol.resolve_policy(cfg, "hostA", 1)
    assert p_b.monthly_grant_gb == Decimal("500")
    assert p_a.monthly_grant_gb == Decimal("100")  # unaffected


def test_vps_override_wins_over_host_and_global(tmp_path):
    data = {"schema_version": 1, "global_defaults": base_global(monthly_grant_gb="100"),
            "host_overrides": {"hostA": {"monthly_grant_gb": "500"}},
            "vps_overrides": {"hostA:42": {"monthly_grant_gb": "999", "carryover_cap_gb": "2000"}}}
    cfg = pol.load_policy_config(write_config(tmp_path, data))
    p = pol.resolve_policy(cfg, "hostA", 42)
    assert p.monthly_grant_gb == Decimal("999")
    assert p.carryover_cap_gb == Decimal("2000")
    other_vps = pol.resolve_policy(cfg, "hostA", 43)
    assert other_vps.monthly_grant_gb == Decimal("500")  # falls back to host, not vps 42's value


# 3. Zero-value correctness (the explicit regression this module exists to prevent) ------------

def test_zero_monthly_grant_is_respected_not_defaulted_to_100(tmp_path):
    data = {"schema_version": 1, "global_defaults": base_global(monthly_grant_gb="100"),
            "host_overrides": {"hostC": {"monthly_grant_gb": "0", "carryover_enabled": False}}}
    cfg = pol.load_policy_config(write_config(tmp_path, data))
    p = pol.resolve_policy(cfg, "hostC", 1)
    assert p.monthly_grant_gb == Decimal("0")
    assert p.monthly_grant_gb is not None


def test_zero_initial_allocation_is_respected(tmp_path):
    data = {"schema_version": 1, "global_defaults": base_global(initial_allocation_gb="0")}
    cfg = pol.load_policy_config(write_config(tmp_path, data))
    p = pol.resolve_policy(cfg, "anyhost", 1)
    assert p.initial_allocation_gb == Decimal("0")


# 4. Carryover cap / disabled -------------------------------------------------------------------

def test_carryover_disabled_discards_remaining(tmp_path):
    data = {"schema_version": 1, "global_defaults": base_global(carryover_enabled=False)}
    cfg = pol.load_policy_config(write_config(tmp_path, data))
    p = pol.resolve_policy(cfg, "h", 1)
    new_q = pol.compute_renewal_quota(p, Decimal("1000"), Decimal("200"))
    assert new_q == Decimal("100")  # just the monthly grant, remaining 800 discarded


def test_carryover_unlimited_by_default(tmp_path):
    data = {"schema_version": 1, "global_defaults": base_global()}
    cfg = pol.load_policy_config(write_config(tmp_path, data))
    p = pol.resolve_policy(cfg, "h", 1)
    new_q = pol.compute_renewal_quota(p, Decimal("100000"), Decimal("1"))
    assert new_q == Decimal("100099")  # 99999 remaining + 100 grant


def test_carryover_cap_clamps_large_remaining(tmp_path):
    data = {"schema_version": 1, "global_defaults": base_global(carryover_cap_gb="500")}
    cfg = pol.load_policy_config(write_config(tmp_path, data))
    p = pol.resolve_policy(cfg, "h", 1)
    new_q = pol.compute_renewal_quota(p, Decimal("10000"), Decimal("1"))
    assert new_q == Decimal("600")  # 500 capped carryover + 100 grant


def test_carryover_cap_does_not_affect_small_remaining(tmp_path):
    data = {"schema_version": 1, "global_defaults": base_global(carryover_cap_gb="500")}
    cfg = pol.load_policy_config(write_config(tmp_path, data))
    p = pol.resolve_policy(cfg, "h", 1)
    new_q = pol.compute_renewal_quota(p, Decimal("1000"), Decimal("900"))
    assert new_q == Decimal("200")  # 100 remaining (under cap) + 100 grant


def test_renewal_formula_matches_user_worked_example(tmp_path):
    data = {"schema_version": 1, "global_defaults": base_global()}
    cfg = pol.load_policy_config(write_config(tmp_path, data))
    p = pol.resolve_policy(cfg, "h", 1)
    assert pol.compute_renewal_quota(p, Decimal("8100"), Decimal("5000")) == Decimal("3200")


# 5. Excluded VPS ---------------------------------------------------------------------------

def test_excluded_vps_forces_auto_renewal_disabled(tmp_path):
    data = {"schema_version": 1, "global_defaults": base_global(auto_renewal_enabled=True),
            "vps_overrides": {"h:99": {"excluded": True}}}
    cfg = pol.load_policy_config(write_config(tmp_path, data))
    p = pol.resolve_policy(cfg, "h", 99)
    assert p.excluded is True
    assert p.auto_renewal_enabled is False  # excluded always wins, even over an explicit True


# 6. Explicit billing anchor -----------------------------------------------------------------

def test_explicit_billing_anchor_at_vps_level(tmp_path):
    data = {"schema_version": 1, "global_defaults": base_global(),
            "vps_overrides": {"h:5": {"billing_anchor": "explicit", "explicit_anchor_epoch": 1700000000}}}
    cfg = pol.load_policy_config(write_config(tmp_path, data))
    p = pol.resolve_policy(cfg, "h", 5)
    assert p.billing_anchor == "explicit"
    assert p.explicit_anchor_epoch == 1700000000


# 7. PERMANENT FIX: fractional-GB quota normalization for Virtualizor's integer-only
# `bandwidth` column. Real production incident: vpsid 106, 2026-11-15, requested 1009.59 GB,
# Virtualizor silently truncated to 1009 GB -- the write succeeded but our own live read-back
# correctly refused to call it APPLIED, requiring a manual resolve-operation afterward.
# Business decision (2026-11-16): round UP (ceiling), never down -- never grant less than the
# calculated entitlement.

def test_round_quota_for_virtualizor_rounds_up_fractional():
    assert pol.round_quota_for_virtualizor(Decimal("1009.59")) == Decimal("1010")


def test_round_quota_for_virtualizor_reproduces_the_real_vps106_case():
    """The exact real-world numbers from the VPS 106 incident: old_quota=1100,
    old_used=190.41, monthly_grant=100 -> exact 1009.59 -> must now round to 1010, NOT the
    1009 Virtualizor silently truncated to historically."""
    remaining = Decimal("1100") - Decimal("190.41")
    exact = remaining + Decimal("100")
    assert exact == Decimal("1009.59")
    assert pol.round_quota_for_virtualizor(exact) == Decimal("1010")


def test_round_quota_for_virtualizor_leaves_exact_integers_unchanged():
    """Idempotency / no-op for the common whole-GB case -- must never add a spurious +1."""
    assert pol.round_quota_for_virtualizor(Decimal("200")) == Decimal("200")


def test_round_quota_for_virtualizor_is_idempotent_when_applied_twice():
    once = pol.round_quota_for_virtualizor(Decimal("1009.59"))
    twice = pol.round_quota_for_virtualizor(once)
    assert once == twice == Decimal("1010")


def test_round_quota_for_virtualizor_handles_none():
    assert pol.round_quota_for_virtualizor(None) is None


def test_round_quota_for_virtualizor_tiny_fraction_still_rounds_up():
    """Even a 0.01 GB fraction must round up, not down -- any truncation at all would
    under-credit the customer versus their calculated entitlement."""
    assert pol.round_quota_for_virtualizor(Decimal("99.01")) == Decimal("100")


def test_round_quota_respects_carryover_cap_before_rounding():
    """Rounding must happen AFTER the cap is applied (via compute_renewal_quota), so a cap is
    never exceeded by more than the same <1GB rounding amount -- not bypassed by rounding
    somehow happening first."""
    p = pol.Policy(initial_allocation_gb=Decimal("100"), monthly_grant_gb=Decimal("100"),
                    carryover_enabled=True, carryover_cap_gb=Decimal("500.5"),
                    billing_anchor="verified_creation", explicit_anchor_epoch=None,
                    auto_renewal_enabled=True, excluded=False, source="global")
    exact = pol.compute_renewal_quota(p, Decimal("10000"), Decimal("1"))  # remaining >> cap
    assert exact == Decimal("600.5")  # 500.5 cap + 100 grant
    assert pol.round_quota_for_virtualizor(exact) == Decimal("601")


# 8. Business-rule worked examples (exhausted quota, slight overrun, configurable gift
# including explicit 0) -- verbatim from the confirmed business requirements.

def _policy(gift_gb, carryover_enabled=True, cap=None):
    return pol.Policy(initial_allocation_gb=Decimal(str(gift_gb)), monthly_grant_gb=Decimal(str(gift_gb)),
                       carryover_enabled=carryover_enabled, carryover_cap_gb=cap,
                       billing_anchor="verified_creation", explicit_anchor_epoch=None,
                       auto_renewal_enabled=True, excluded=False, source="global")


def test_example_exact_exhaustion_gift_100():
    assert pol.compute_renewal_quota(_policy(100), Decimal("5000"), Decimal("5000")) == Decimal("100")


def test_example_slight_overrun_gift_100_never_subtracts_the_overrun():
    """Quota 5000, USED 5001 (1 GB over) -> 100 GB, NOT 99 GB."""
    result = pol.compute_renewal_quota(_policy(100), Decimal("5000"), Decimal("5001"))
    assert result == Decimal("100")
    assert result != Decimal("99")


def test_example_remaining_balance_preserved_gift_100():
    assert pol.compute_renewal_quota(_policy(100), Decimal("5000"), Decimal("4000")) == Decimal("1100")


def test_example_exact_exhaustion_gift_zero():
    """Explicit 0 GB gift is valid and must be preserved -- mathematical result is 0, not
    silently replaced by 100 or any other default."""
    result = pol.compute_renewal_quota(_policy(0), Decimal("5000"), Decimal("5000"))
    assert result == Decimal("0")


def test_example_slight_overrun_gift_zero_still_clamps_not_negative():
    result = pol.compute_renewal_quota(_policy(0), Decimal("5000"), Decimal("5001"))
    assert result == Decimal("0")
    assert result >= Decimal("0")


def test_gift_of_zero_is_not_falsy_replaced_in_policy_override_parsing():
    """REGRESSION-STYLE GUARD: PolicyOverride.from_dict must use 'in dict', never
    dict.get(key, default) or truthiness, so an explicit 0 is never confused with 'not
    configured'."""
    ov = pol.PolicyOverride.from_dict({"monthly_grant_gb": "0"})
    assert ov.monthly_grant_gb == Decimal("0")
    assert ov.monthly_grant_gb is not None


def test_gift_of_zero_survives_full_three_tier_resolution(tmp_path):
    data = {"schema_version": 1, "global_defaults": base_global(monthly_grant_gb="100"),
            "vps_overrides": {"hostA:1": {"monthly_grant_gb": "0"}}}
    cfg = pol.load_policy_config(write_config(tmp_path, data))
    p = pol.resolve_policy(cfg, "hostA", 1)
    assert p.monthly_grant_gb == Decimal("0")


def test_gift_of_zero_global_default_is_valid_and_not_rejected(tmp_path):
    data = {"schema_version": 1, "global_defaults": base_global(monthly_grant_gb="0")}
    cfg = pol.load_policy_config(write_config(tmp_path, data))  # must not raise
    assert cfg.global_defaults.monthly_grant_gb == Decimal("0")


# 9. apply_minimum_renewal_floor -- the owner-approved minimum effective quota (2026-11-16).

def test_minimum_floor_raises_zero_to_one():
    assert pol.apply_minimum_renewal_floor(Decimal("0")) == Decimal("1")


def test_minimum_floor_leaves_values_above_one_unchanged():
    assert pol.apply_minimum_renewal_floor(Decimal("100")) == Decimal("100")


def test_minimum_floor_leaves_exactly_one_unchanged():
    assert pol.apply_minimum_renewal_floor(Decimal("1")) == Decimal("1")


def test_minimum_floor_handles_none():
    assert pol.apply_minimum_renewal_floor(None) is None


def test_minimum_floor_composed_with_rounding_matches_all_seven_examples():
    """All seven owner-approved worked examples, exercised through the exact two-function
    pipeline (compute_renewal_quota -> round_quota_for_virtualizor -> apply_minimum_renewal_floor)
    that policy_integration.preview_renewal actually uses."""
    cases = [
        # (old_quota, old_used, gift, expected_effective)
        (Decimal("5000"), Decimal("5000"), Decimal("100"), Decimal("100")),
        (Decimal("5000"), Decimal("5001"), Decimal("100"), Decimal("100")),
        (Decimal("5000"), Decimal("4000"), Decimal("100"), Decimal("1100")),
        (Decimal("5000"), Decimal("5000"), Decimal("0"), Decimal("1")),
        (Decimal("5000"), Decimal("5001"), Decimal("0"), Decimal("1")),
        (Decimal("5000"), Decimal("4999"), Decimal("0"), Decimal("1")),
        (Decimal("5000"), Decimal("4998.5"), Decimal("0"), Decimal("2")),
    ]
    for old_quota, old_used, gift, expected in cases:
        p = _policy(gift)
        exact = pol.compute_renewal_quota(p, old_quota, old_used)
        effective = pol.apply_minimum_renewal_floor(pol.round_quota_for_virtualizor(exact))
        assert effective == expected, f"old_quota={old_quota} old_used={old_used} gift={gift}: got {effective}, expected {expected}"


# v1.11.0 -- real production regression fixtures (IR1 + IR2, historical observations, replayed
# here purely as test data; NEVER against production). new_quota = ceil(max(0, old_quota -
# pre_reset_usage) + monthly_grant_gb), monthly_grant_gb=100, carryover enabled, no cap.
PRODUCTION_RENEWAL_FIXTURES = [
    # (vpsid_label, old_quota_gb, pre_reset_usage_gb, expected_new_quota_gb)
    ("62", Decimal("3058"), Decimal("2093.93"), Decimal("1065")),
    ("63", Decimal("12736"), Decimal("9515.07"), Decimal("3321")),
    ("64", Decimal("9500"), Decimal("7592.81"), Decimal("2008")),
    ("65", Decimal("86"), Decimal("8.95"), Decimal("178")),
    ("68", Decimal("1347"), Decimal("1004.54"), Decimal("443")),
    ("69", Decimal("14213"), Decimal("14214.59"), Decimal("100")),
    ("70", Decimal("9593"), Decimal("9595.09"), Decimal("100")),
    ("71", Decimal("2820"), Decimal("2603.28"), Decimal("317")),
    ("72", Decimal("10494"), Decimal("9641.48"), Decimal("953")),
    ("119", Decimal("25950"), Decimal("22939.28"), Decimal("3111")),
    ("121", Decimal("21100"), Decimal("21106.50"), Decimal("100")),
    ("IR2-11", Decimal("30100"), Decimal("21015.98"), Decimal("9185")),
    ("IR2-13", Decimal("3100"), Decimal("2206.03"), Decimal("994")),
    ("IR2-14", Decimal("400"), Decimal("115.77"), Decimal("385")),
]


def test_production_renewal_fixtures_match_the_official_formula():
    """Every one of these is a historical, already-settled production observation (IR1/IR2) --
    replayed here purely as a correctness fixture for the formula pipeline
    (compute_renewal_quota -> round_quota_for_virtualizor -> apply_minimum_renewal_floor).
    This test NEVER touches production and never re-applies any of these operations."""
    for label, old_quota, old_used, expected in PRODUCTION_RENEWAL_FIXTURES:
        p = _policy(100)
        exact = pol.compute_renewal_quota(p, old_quota, old_used)
        effective = pol.apply_minimum_renewal_floor(pol.round_quota_for_virtualizor(exact))
        assert effective == expected, (
            f"VPS {label}: old_quota={old_quota} old_used={old_used}: "
            f"got {effective}, expected {expected}")
