"""agy 1.6 keeps newer sign-ins in antigravity-oauth-token-unified and, while the empty
-unified-session file exists, reads that one first."""

import json
import time

import pytest

from antigravity_swap import agy, paths
from antigravity_swap.credentials import Credential, FileBackend
from antigravity_swap.store import Registry, load_cred
from antigravity_swap.usage import UsageError, from_agy, windows

from conftest import make_cred


def unified_login(gdir, email, marker=True, **kw):
    f = paths.unified_token_file(gdir)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({**make_cred(email, **kw).data, "unified": True}))
    if marker:
        paths.unified_marker(gdir).touch()


def test_add_from_dir_finds_a_unified_login(env, tmp_path):
    unified_login(tmp_path / "new", "new@x.io")
    acct, what = env.manager().add(Registry.load(), from_dir=tmp_path / "new")
    assert (acct.email, what) == ("new@x.io", "added")


def test_the_marker_decides_which_login_agy_uses(env):
    env.login("old@x.io")
    unified_login(env.gdir, "new@x.io", marker=False)
    assert env.backend.read().identity().email == "old@x.io"
    paths.unified_marker(env.gdir).touch()
    assert env.backend.read().identity().email == "new@x.io"


def test_switching_away_leaves_no_unified_login_to_win(env):
    unified_login(env.gdir, "new@x.io")
    env.login("old@x.io")
    assert env.backend.read().identity().email == "old@x.io"
    assert not paths.unified_marker(env.gdir).exists()
    assert not paths.unified_token_file(env.gdir).exists()


def test_a_renewal_in_the_session_directory_is_kept(env, tmp_path):
    unified_login(tmp_path / "new", "new@x.io", expiry_in=-60)
    mgr, reg = env.manager(), Registry.load()
    acct, _ = mgr.add(reg, from_dir=tmp_path / "new")
    sdir = agy.prepare_session(acct, default_gdir=env.gdir)
    unified_login(sdir, "new@x.io", access="renewed")
    agy.prepare_session(acct, default_gdir=env.gdir)
    assert FileBackend(sdir).read().access_token == "renewed"


def add_unified(env, tmp_path, email="new@x.io", **kw):
    unified_login(tmp_path / email, email, **kw)
    reg = Registry.load()
    acct, _ = env.manager().add(reg, from_dir=tmp_path / email)
    reg.save()
    return reg, acct


@pytest.mark.parametrize("active", [True, False])
def test_quota_of_a_unified_login_comes_from_agy(env, tmp_path, active):
    env.plan({"new@x.io": "ok"})
    reg, acct = add_unified(env, tmp_path, expiry_in=-60)
    if active:
        env.backend.write(load_cred(acct))
    else:
        env.login("old@x.io")
    mgr = env.manager()
    rec = mgr.refresh_usage(reg, acct, force=True, active=mgr.active(reg))
    assert rec["status"] == "ok", rec
    assert windows(rec["reading"])["gemini-weekly"]["used"] == 25.0
    assert mgr.used(acct, "gemini") == 25.0
    assert [c["args"] for c in env.calls()] == [["usage", "--json"]]
    assert load_cred(acct).access_token == "renewed-new@x.io"


def test_a_rejected_unified_login_is_quarantined(env, tmp_path):
    env.plan({"new@x.io": "dead"})
    reg, acct = add_unified(env, tmp_path)
    rec = env.manager().refresh_usage(reg, acct, force=True)
    assert rec["status"] == "dead_login" and acct.quarantined


@pytest.mark.parametrize("active", [True, False])
def test_verified_recovery_keeps_quota_holds(env, tmp_path, active):
    from test_core import put_usage, reading

    mgr = env.manager()
    reg, acct = add_unified(env, tmp_path)
    if active:
        env.backend.write(load_cred(acct))
    current = mgr.active(reg)
    env.plan({acct.email: "verify"})
    assert mgr.refresh_usage(reg, acct, active=current)["status"] == "dead_login"
    assert acct.quarantined and acct.quarantine_reason == "account needs verification"

    env.plan({acct.email: "ok"})
    acct.limited_until = 4000000000
    acct.limited_reason = "set by hand"
    acct.limited_pools = {"gemini": 4000000001}
    acct.limited_pools_at = {"gemini": time.time()}
    put_usage(acct.slot, reading())
    assert mgr.refresh_usage(reg, acct, active=current)["status"] == "ok"
    assert acct.quarantined  # a cached success is not evidence of recovery
    assert mgr.refresh_usage(reg, acct, active=current, force=True)["status"] == "ok"
    assert not acct.quarantined and acct.quarantine_reason is None
    assert acct.limited_until == 4000000000 and acct.limited_pools == {"gemini": 4000000001}
    assert [c["args"] for c in env.calls()] == [["usage", "--json"], ["usage", "--json"], ["models"]]


def test_recheck_rejects_an_identity_change(env, tmp_path, monkeypatch):
    reg, acct = add_unified(env, tmp_path)
    env.backend.write(load_cred(acct))
    env.plan({acct.email: "ok"})
    acct.quarantined, acct.quarantine_reason = True, "login rejected"

    def changed_login(*args):
        env.login("other@x.io")
        return agy.Check(True, "ok")

    monkeypatch.setattr(agy, "check_login", changed_login)
    rec = env.manager().refresh_usage(reg, acct, active=acct, force=True)
    assert acct.quarantined and rec["status"] != "ok"
    assert load_cred(acct).identity().email == acct.email


def test_switching_works_both_ways_after_a_renewal(env, tmp_path):
    env.plan({"new@x.io": "ok", "old@x.io": "ok"})
    env.login("old@x.io")
    reg = Registry.load()
    old, _ = env.manager().add(reg)
    reg.save()
    reg, new = add_unified(env, tmp_path)
    for target in (new, old, new, old):
        mgr = env.manager()
        mgr.switch(reg, target)
        agy.check_login(mgr.agy_cmd(), env.gdir)  # renews, as any agy run may
        assert env.calls()[-1]["email"] == target.email
        assert mgr.active(reg).slot == target.slot


@pytest.mark.parametrize("text", ["", "not json", "{}", '{"command": {"data": {"groups": []}}}'])
def test_unreadable_agy_usage_is_an_error_not_a_full_account(text):
    with pytest.raises(UsageError):
        from_agy(text)


def test_older_logins_are_not_unified():
    assert not make_cred("a@x.io").unified
    assert Credential(json.dumps({**make_cred("a@x.io").data, "unified": True})).unified
