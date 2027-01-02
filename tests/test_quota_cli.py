"""Tests for AGY banked reset coupons, tier/credit normalization, 7d caps, and agy-quota CLI."""

from __future__ import annotations

import io
import json
import time

from antigravity_swap import cli, quota_cli, usage
from antigravity_swap.store import Registry

from test_core import add_accounts, put_usage, reading


def test_normalize_banked_resets_and_tier():
    future = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 7200))
    past = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60))
    r = {
        "banked_resets": usage.normalize_banked_resets([
            {
                "resetId": "r-live",
                "displayLabel": "Weekly Reset",
                "expireTime": future,
                "claimable": True,
                "remainingCount": 2,
                "bucketIds": ["gemini-weekly"],
            },
            {
                "resetId": "r-old",
                "expireTime": past,
                "claimable": True,
                "remainingCount": 1,
            },
        ])
    }
    summary = usage.banked_reset_summary(r)
    assert summary["available_count"] == 2
    assert summary["claimable_count"] == 2
    assert summary["earliest_expiration_utc"] == future
    assert [it["reset_id"] for it in summary["items"]] == ["r-live"]

    tier = usage.normalize_tier({
        "paidTier": {
            "id": "g1-ultra-tier",
            "name": "Google AI Ultra",
            "availableCredits": [{"creditType": "GOOGLE_ONE_AI", "creditAmount": "250", "minimumCreditAmountForUsage": "50"}],
        }
    })
    assert tier["id"] == "g1-ultra-tier"
    assert tier["credits"][0]["credit_amount"] == "250"


def test_cap_blocks_picking_and_shows_in_quota_json(env, capsys):
    mgr, reg = add_accounts(env, "a@x.io", "b@x.io")
    r1 = reading(g5=10, gw=82)  # 18% remaining
    r1["tier"] = {"id": "g1-pro-tier", "name": "Google AI Pro", "credits": []}
    r2 = reading(g5=10, gw=50)  # 50% remaining
    r2["tier"] = {"id": "g1-ultra-tier", "name": "Google AI Ultra", "credits": []}
    put_usage(1, r1)
    put_usage(2, r2)

    assert cli.main(["cap", "1", "20"]) == 0
    reg = Registry.load()
    assert reg.get(1).cap_7d_min_remaining_pct == 20.0
    # Account 1 has 18% left <= 20% cap -> pick skips it and picks account 2
    picked = mgr.pick(reg, "best", "gemini")
    assert picked is not None and picked.slot == 2

    capsys.readouterr()
    assert quota_cli.main(["--cached", "--json"]) == 0
    snap = json.loads(capsys.readouterr().out)
    a1 = next(r for r in snap["accounts"] if r["slot"] == 1)
    a2 = next(r for r in snap["accounts"] if r["slot"] == 2)
    assert a1["gemini"]["status"] == "BLOCKED"
    assert "cap" in a1["gemini"]["reason"]
    assert a2["gemini"]["status"] == "USABLE"
    assert a2["tier_short"] == "ultra"


def test_redeem_interactive_requires_yes_and_sends_single_post(env, monkeypatch):
    mgr, reg = add_accounts(env, "a@x.io")
    future = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
    r1 = reading(g5=100, gw=100)
    r1["banked_resets"] = usage.normalize_banked_resets([
        {"resetId": "rst-1", "displayLabel": "Reset", "expireTime": future, "claimable": True, "remainingCount": 1}
    ])
    put_usage(1, r1)
    snap = quota_cli.collect_snapshot(mgr, refresh=False)
    row = snap["accounts"][0]

    calls = []
    monkeypatch.setattr(quota_cli, "claim_banked_reset", lambda tok, proj, rid, host=None: calls.append((proj, rid)) or {})
    monkeypatch.setattr(mgr, "refresh_usage", lambda *a, **kw: {"status": "ok"})

    # Reject on "no"
    monkeypatch.setattr("builtins.input", lambda _: "no")
    buf = io.StringIO()
    assert quota_cli.redeem_interactive(mgr, row, out=buf) == 0
    assert calls == []

    # Send exactly one POST on "yes"
    monkeypatch.setattr("builtins.input", lambda _: "yes")
    buf = io.StringIO()
    assert quota_cli.redeem_interactive(mgr, row, out=buf) == 0
    assert calls == [("p", "rst-1")]
