"""Operations on accounts: add, switch, read quota, pick the next one."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from antigravity_swap import agy, paths
from antigravity_swap.credentials import Backend, Credential, CredentialError, FileBackend, default_backend
from antigravity_swap.fsutil import locked, read_json, write_json
from antigravity_swap.settings import Settings
from antigravity_swap.store import Account, Registry, StoreError, capture, load_cred, owns, save_cred, usage_path
from antigravity_swap.usage import (
    UsageError,
    binding_used,
    fetch,
    from_agy,
    weekly_pace,
    weekly_remaining,
    weekly_reset,
)

EXHAUSTED = 99.5
RECONCILE_MAX_USED = 95.0
RECONCILE_MARGIN_S = 60.0


def reconcile_limits(acct: Account, reading: dict | None, *, fresh: bool, now: float | None = None) -> bool:
    """Prune expired holds and clear stale quota holds contradicted by a newer live reading.

    Manual holds (``limited_reason == "set by hand"`` or any non-quota ``limited_until``)
    are never auto-cleared before they expire. A hold recorded within ``RECONCILE_MARGIN_S``
    of the reading is kept so a lagging backend meter cannot wipe a fresh quota hit.
    Returns True if any limit field on ``acct`` changed.
    """
    t = time.time() if now is None else now
    changed = False

    old_pools = dict(acct.limited_pools or {})
    old_pools_at = dict(acct.limited_pools_at or {})
    pools = {k: float(v) for k, v in old_pools.items() if k in ("3p", "gemini") and float(v) > t}
    pools_at = {k: float(v) for k, v in old_pools_at.items() if k in pools and float(v) > 0}
    if pools != old_pools or pools_at != old_pools_at:
        acct.limited_pools = pools
        acct.limited_pools_at = pools_at
        changed = True

    if acct.limited_until > 0 and acct.limited_until <= t:
        acct.limited_until, acct.limited_reason, acct.limited_at = 0.0, None, 0.0
        changed = True

    if not isinstance(reading, dict) or not reading.get("groups"):
        return changed

    reading_ts = float(reading.get("ts") or t)
    for pool in list(pools):
        set_at = pools_at.get(pool, 0.0)
        newer = (reading_ts >= set_at + RECONCILE_MARGIN_S) if set_at > 0 else fresh
        if not newer:
            continue
        used = binding_used(reading, pool)
        if used is not None and used < RECONCILE_MAX_USED:
            pools.pop(pool, None)
            pools_at.pop(pool, None)
            changed = True
    if changed:
        acct.limited_pools = pools
        acct.limited_pools_at = pools_at

    if (
        acct.limited_until > t
        and isinstance(acct.limited_reason, str)
        and acct.limited_reason.lower().startswith("quota")
    ):
        set_at = float(acct.limited_at or 0.0)
        newer = (reading_ts >= set_at + RECONCILE_MARGIN_S) if set_at > 0 else fresh
        if newer:
            used = binding_used(reading, "all")
            if used is not None and used < RECONCILE_MAX_USED:
                acct.limited_until, acct.limited_reason, acct.limited_at = 0.0, None, 0.0
                changed = True

    return changed


class SwitchError(Exception):
    pass


@dataclass
class SwitchResult:
    switched: bool
    frm: Account | None
    to: Account
    reason: str
    verified: bool | None = None

    def as_json(self) -> dict:
        def ref(a):
            return None if a is None else {"number": a.slot, "email": a.email, "alias": a.alias}

        return {"switched": self.switched, "from": ref(self.frm), "to": ref(self.to),
                "reason": self.reason, "verified": self.verified}


class Manager:
    def __init__(self, settings: Settings | None = None, backend: Backend | None = None):
        self.settings = settings or Settings.load()
        self.gdir = paths.gemini_dir()
        self.backend = backend or default_backend(self.gdir)
        self._agy: list[str] | None = None
        self.on_swap = None  # callback(account) before a renew-by-swap, for progress output

    # -- basics -----------------------------------------------------------------------

    @property
    def isolates(self) -> bool:
        """True when each account can run in its own directory at the same time."""
        return self.backend.isolates_sessions

    def agy_cmd(self) -> list[str]:
        if self._agy is None:
            self._agy = agy.find_agy(self.settings.get("agy.path"))
        return self._agy

    def current_login(self) -> Credential | None:
        try:
            return self.backend.read()
        except (OSError, CredentialError):
            return None

    def active(self, reg: Registry) -> Account | None:
        cred = self.current_login()
        return reg.find_identity(cred.identity()) if cred else None

    def capture_active(self, reg: Registry) -> Account | None:
        """Save the live default login back to its slot, so a renewed token is never lost."""
        cred = self.current_login()
        if cred is None:
            return None
        acct = reg.find_identity(cred.identity())
        if acct:
            capture(acct, cred)
        return acct

    # -- add --------------------------------------------------------------------------

    def add(self, reg: Registry, slot: int | None = None, alias: str | None = None,
            from_dir: Path | None = None, force: bool = False) -> tuple[Account, str]:
        if from_dir is not None:
            cred = FileBackend(Path(from_dir)).read()
            if cred is None:
                raise StoreError(f"no agy login in {from_dir}")
        else:
            cred = self.current_login()
            if cred is None:
                raise StoreError("agy is not signed in. Run agy, sign in, then: aswap add")
        ident = cred.identity()
        if not ident.email and not ident.sub:
            raise StoreError("this login names no account (no id_token or id_token_email); sign in again with agy")
        existing = reg.find_identity(ident)
        if existing and (slot is None or slot == existing.slot):
            save_cred(existing.slot, cred)
            existing.email, existing.sub = ident.email or existing.email, ident.sub or existing.sub
            if alias:
                self._check_alias(reg, alias, existing.slot)
                existing.alias = alias
            existing.quarantined, existing.quarantine_reason = False, None
            return existing, "updated"
        if existing and slot is not None and slot != existing.slot:
            raise StoreError(f"{ident.email} is already account {existing.slot}")
        if slot is not None and reg.get(slot):
            if not force:
                raise StoreError(f"slot {slot} holds {reg.get(slot).label}; pass --force to overwrite")
            reg.remove(slot)
        slot = slot or reg.free_slot()
        if alias:
            self._check_alias(reg, alias, slot)
        acct = Account(slot=slot, email=ident.email, sub=ident.sub, alias=alias, added_at=time.time())
        reg.accounts.append(acct)
        reg.accounts.sort(key=lambda a: a.slot)
        save_cred(slot, cred)
        return acct, "added"

    @staticmethod
    def _check_alias(reg: Registry, alias: str, slot: int) -> None:
        if alias.isdigit():
            raise StoreError("an alias cannot be a number; numbers are slots")
        for a in reg.accounts:
            if a.slot != slot and a.alias and a.alias.lower() == alias.lower():
                raise StoreError(f"alias '{alias}' already names account {a.slot}")

    # -- switch -----------------------------------------------------------------------

    def switch(self, reg: Registry, target: Account, verify: bool | None = None,
               force: bool = False) -> SwitchResult:
        """Make ``target`` the login plain ``agy`` uses. New agy launches pick it up."""
        if target.quarantined and not force:
            raise SwitchError(f"account {target.slot} is quarantined ({target.quarantine_reason}). "
                              f"After signing in or verifying it, run aswap refresh {target.slot}.")
        prev = self.capture_active(reg)
        if prev and prev.slot == target.slot and not force:
            return SwitchResult(False, prev, target, "already active")
        cred = self._freshest(target)
        if cred is None:
            raise SwitchError(f"no stored login for account {target.slot}")
        before = self.current_login()
        self.backend.write(cred)
        verify = self.settings.get("switch.verify") if verify is None else verify
        verified = None
        if verify:
            try:
                check = agy.check_login(self.agy_cmd(), self.gdir)
            except agy.AgyNotFound:
                check = None
            if check is not None:
                verified = check.ok
                if not check.ok and check.kind in ("signin", "verify"):
                    target.quarantined = True
                    target.quarantine_reason = "login rejected" if check.kind == "signin" else "account needs verification"
                    if before is not None:
                        self.backend.write(before)
                    raise SwitchError(f"account {target.slot} login does not work ({check.message}). "
                                      f"Switched back. After verification, run aswap refresh {target.slot}.")
                if check.ok:
                    capture(target, self.current_login())
        record_switch(target.slot)
        return SwitchResult(True, prev, target, "switched", verified)

    def _freshest(self, acct: Account) -> Credential | None:
        """The stored login, or the session directory's copy if agy renewed it there."""
        stored = load_cred(acct)
        if self.isolates:
            sess = FileBackend(paths.session_dir(acct.slot))
            if sess.exists():
                try:
                    live = sess.read()
                except CredentialError:
                    live = None
                if live is not None and live.identity().matches(acct.email, acct.sub) and live.newer_than(stored):
                    save_cred(acct.slot, live)
                    return live
        return stored

    # -- quota ------------------------------------------------------------------------

    def cached(self, acct: Account) -> dict:
        return read_json(usage_path(acct.slot), default={}) or {}

    def usage_age(self, acct: Account) -> float | None:
        rec = self.cached(acct)
        ts = (rec.get("reading") or {}).get("ts")
        return None if not ts else time.time() - ts

    def refresh_usage(self, reg: Registry, acct: Account, force: bool = False,
                      active: Account | None = None, max_age: float | None = None) -> dict:
        """Fetch quota for one account unless the cached reading is fresh enough."""
        rec = self.cached(acct)
        if max_age is None:
            max_age = float(self.settings.get("usage.max_age_seconds"))
        age = self.usage_age(acct)
        if not force and age is not None and age < max_age and rec.get("status") == "ok":
            reconcile_limits(acct, rec.get("reading"), fresh=False)
            return rec
        is_active = active is not None and active.slot == acct.slot
        cred, renewed = self._usage_cred(acct, is_active)
        status, err = "ok", None
        reading = None
        for attempt in range(2):
            if cred is None:
                status, err = "no_login", "no stored login"
                break
            if not owns(acct, cred):
                status, err = "no_login", "login changed during refresh"
                break
            if cred.unified:
                status, err, reading = self._usage_through_agy(acct, cred, is_active)
                break
            if cred.expired() and not renewed:
                cred, renewed, renew_status = self._renew(reg, acct, is_active)
                if renew_status:
                    status, err = renew_status
                    break
            try:
                prev_reading = rec.get("reading") or {}
                prev_proj = prev_reading.get("project") if prev_reading.get("tier") else None
                reading = fetch(cred.access_token or "", prev_proj)
                if isinstance(reading, dict) and not reading.get("tier") and prev_reading.get("tier"):
                    reading["tier"] = prev_reading["tier"]
                status, err = "ok", None
                break
            except UsageError as e:
                if e.kind == "auth" and not renewed and attempt == 0:
                    cred, renewed, renew_status = self._renew(reg, acct, is_active)
                    if renew_status:
                        status, err = renew_status
                        break
                    continue
                status = "token_expired" if e.kind == "auth" else "unavailable"
                err = e.kind
                break
        # The quota endpoint can succeed while agy still rejects the login. Require
        # a fresh reading and a successful agy models check for the same account.
        if (acct.quarantined and acct.quarantine_reason in ("login rejected", "account needs verification")
                and not acct.disabled and (is_active or self.isolates) and self.settings.get("usage.renew")
                and status == "ok" and reading and reading.get("groups")):
            failure = None
            if not renewed:
                cred, _, failure = self._renew(reg, acct, is_active)
            if failure:
                status, err = failure
            else:
                acct.quarantined, acct.quarantine_reason = False, None
        if status == "ok" and reading and reading.get("groups"):
            reconcile_limits(acct, reading, fresh=True)
        else:
            reconcile_limits(acct, None, fresh=False)
        # With no login of its own, an older reading may be another account's numbers.
        new = {"status": status, "error": err, "checked_at": time.time(),
               "reading": None if status == "no_login" else reading or rec.get("reading")}
        write_json(usage_path(acct.slot), new, private=True)
        return new

    def _usage_cred(self, acct: Account, is_active: bool) -> tuple[Credential | None, bool]:
        if is_active:
            cred = self.current_login()
            if cred is not None:
                capture(acct, cred)
                return cred, False
        return self._freshest(acct), False

    def _usage_through_agy(self, acct: Account, cred: Credential, is_active: bool):
        """Quota of a unified login, which only agy itself can read. Returns (status, error, reading)."""
        try:
            cmd = self.agy_cmd()
        except agy.AgyNotFound:
            return "unavailable", "agy not found", None
        if is_active:
            gdir, backend = self.gdir, self.backend
        elif self.isolates:
            gdir = paths.session_dir(acct.slot)
            backend = FileBackend(gdir)
            try:
                live = backend.read()
            except CredentialError:
                live = None
            if live is None or live.raw != cred.raw:
                agy.prepare_session(acct, default_gdir=self.gdir)
        else:
            return "unavailable", "only the active login can be read on this platform", None
        check, out = agy.read_usage(cmd, gdir)
        try:
            live = backend.read()
            capture(acct, live)  # agy may have renewed it
        except (OSError, CredentialError):
            live = None
        if not check.ok:
            if check.kind in ("signin", "verify"):
                acct.quarantined = True
                acct.quarantine_reason = "login rejected" if check.kind == "signin" else "account needs verification"
                return "dead_login", check.message, None
            return "unavailable", check.message or check.kind, None
        if not owns(acct, live):
            return "no_login", "login changed during usage check", None
        try:
            return "ok", None, from_agy(out)
        except UsageError as e:
            return "unavailable", e.kind, None

    def _renew(self, reg: Registry, acct: Account, is_active: bool):
        """Renew one account's access token with ``agy models``. Returns (cred, renewed, failure)."""
        if not self.settings.get("usage.renew"):
            return load_cred(acct), True, ("token_expired", "renew disabled")
        try:
            cmd = self.agy_cmd()
        except agy.AgyNotFound:
            return load_cred(acct), True, ("token_expired", "agy not found")
        if is_active:
            check = agy.check_login(cmd, self.gdir)
            cred = self.current_login()
            if cred is not None:
                capture(acct, cred)
        elif self.isolates:
            sdir = agy.prepare_session(acct, default_gdir=self.gdir)
            check = agy.check_login(cmd, sdir)
            cred = FileBackend(sdir).read()
            capture(acct, cred)
        elif self.settings.get("usage.renew_inactive"):
            check, cred = self._renew_by_swap(cmd, acct)
            if check is None:
                return load_cred(acct), True, ("no_login", "no stored login")
        else:
            return load_cred(acct), True, ("token_expired", "only the active login renews on this platform")
        if not check.ok:
            if check.kind in ("signin", "verify"):
                acct.quarantined = True
                acct.quarantine_reason = "login rejected" if check.kind == "signin" else "account needs verification"
                return cred, True, ("dead_login", check.message)
            return cred, True, ("unavailable", check.message or check.kind)
        if not owns(acct, cred):
            return None, True, ("no_login", "login changed during verification")
        return cred, True, None

    def _renew_by_swap(self, cmd: list[str], acct: Account):
        """Renew a non-active account where agy has one global login (Windows, keyrings).

        The account's login goes in for the few seconds `agy models` takes, then the
        original comes back. Running sessions are unaffected (they hold their token in
        memory). The renewed login is kept only if it is still this account, so a
        running session that happens to write its own token meanwhile is never saved
        into the wrong slot.
        """
        stored = load_cred(acct)
        if stored is None:
            return None, None
        before = self.current_login()
        if self.on_swap:
            self.on_swap(acct)
        try:
            self.backend.write(stored)
            check = agy.check_login(cmd, self.gdir)
            after = self.current_login()
        finally:
            if before is not None:
                self.backend.write(before)
        if after is not None and after.identity().matches(acct.email, acct.sub):
            capture(acct, after)
            return check, after
        return check, stored

    def refresh_all(self, reg: Registry, force: bool = False) -> None:
        active = self.active(reg)
        for a in reg.ordered():
            if a.disabled and not force:
                continue
            self.refresh_usage(reg, a, force=force, active=active)

    # -- picking ----------------------------------------------------------------------

    def used(self, acct: Account, pool: str) -> float | None:
        return binding_used(self.cached(acct).get("reading"), pool)

    def cap_blocks(self, acct: Account, pool: str) -> bool:
        cap = float(acct.cap_7d_min_remaining_pct or 0.0)
        if cap <= 0.0:
            return False
        rem = weekly_remaining(self.cached(acct).get("reading"), pool)
        return rem is not None and rem <= cap

    def pick(self, reg: Registry, strategy: str, pool: str, current: Account | None = None,
             exclude: set[int] | None = None, threshold: float = 90.0) -> Account | None:
        exclude = set(exclude or ())
        now = time.time()
        order = reg.ordered()
        pool_ = [a for a in order if a.rotatable(now, pool) and a.slot not in exclude
                 and not self.cap_blocks(a, pool)]
        if current is not None:
            pool_ = [a for a in pool_ if a.slot != current.slot]
        if not pool_:
            return None
        if strategy in ("rotate", "next-available"):
            if strategy == "next-available":
                pool_ = [a for a in pool_ if (self.used(a, pool) or 0) < EXHAUSTED]
                if not pool_:
                    return None
            start = current.slot if current else 0
            after = [a for a in pool_ if a.slot > start]
            return (after or pool_)[0]
        scored = [(a, self.used(a, pool)) for a in pool_]
        scored = [(a, u) for a, u in scored if u is None or u < EXHAUSTED]
        if not scored:
            return None
        if strategy == "pace":
            room = [(a, u) for a, u in scored if u is None or u < threshold] or scored
            def pace_key(item):
                a, _u = item
                reading = self.cached(a).get("reading")
                p = weekly_pace(reading, pool, now)
                wr = weekly_reset(reading, pool)
                return (p is None, -(p or 0.0), wr if wr is not None else float("inf"), a.slot)
            return min(room, key=pace_key)[0]
        if strategy == "consume-first":
            room = [(a, u) for a, u in scored if u is None or u < threshold]
            if not room:
                room = scored
            def key(item):
                a, u = item
                wr = weekly_reset(self.cached(a).get("reading"), pool)
                return (u is None, wr if wr is not None else float("inf"), u or 0, a.slot)
            return min(room, key=key)[0]
        return min(scored, key=lambda item: (item[1] is None, item[1] or 0, item[0].slot))[0]


SWITCH_LOG_LEN = 200


def record_switch(slot: int, when: float | None = None) -> None:
    """Remember when the default login changed, so running sessions can be attributed."""
    st = read_json(paths.state_file(), default={}) or {}
    log = st.get("switches") or []
    log.append({"ts": when or time.time(), "slot": slot})
    st["switches"] = log[-SWITCH_LOG_LEN:]
    write_json(paths.state_file(), st)


def default_account_at(ts: float | None, current_slot: int | None) -> int | None:
    """Which slot the default login was at time ``ts``. None when it cannot be known."""
    log = (read_json(paths.state_file(), default={}) or {}).get("switches") or []
    if ts is None:
        return current_slot if not log else None
    later = [e for e in log if e["ts"] > ts]
    if not later:
        return current_slot
    earlier = [e for e in log if e["ts"] <= ts]
    return earlier[-1]["slot"] if earlier else None


def with_registry(fn):
    """Run ``fn(reg)`` under the store lock and save the registry afterwards."""
    with locked():
        reg = Registry.load()
        out = fn(reg)
        reg.save()
        return out
