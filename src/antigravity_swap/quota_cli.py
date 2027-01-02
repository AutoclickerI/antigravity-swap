"""codex-quota-style terminal dashboard, cap manager, and banked reset ticket redeemer for AGY."""

from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TextIO

from antigravity_swap import views
from antigravity_swap.fsutil import locked
from antigravity_swap.manager import EXHAUSTED, Manager
from antigravity_swap.store import Account, Registry, load_cred
from antigravity_swap.usage import (
    UsageError,
    banked_reset_summary,
    claim_banked_reset,
    weekly_remaining,
    windows,
)


def _fmt_pct(val: float | None) -> str:
    return "?" if val is None else f"{val:3.0f}%"


def _pool_status(acct: Account, reading: dict | None, pool: str, now: float) -> tuple[str, str]:
    if acct.disabled:
        return "BLOCKED", "disabled"
    if acct.quarantined:
        return "BLOCKED", f"quarantined ({acct.quarantine_reason or 'login'})"
    if acct.is_limited(now, pool):
        until = acct.pool_limited_until(pool)
        return "BLOCKED", f"held until {views.fmt_reset(until, now)} (in {views.fmt_in(until - now)})"
    w = windows(reading)
    w7 = w.get(f"{pool}-weekly")
    w5 = w.get(f"{pool}-5h")
    if w7 is None and w5 is None:
        return "UNKNOWN", "no usage reading"
    if w7 is not None and w7["used"] >= EXHAUSTED:
        return "BLOCKED", f"7d exhausted (resets in {views.fmt_in(w7['resets_at'] - now)})" if w7["resets_at"] else "7d exhausted"
    if w5 is not None and w5["used"] >= EXHAUSTED:
        return "BLOCKED", f"5h exhausted (resets in {views.fmt_in(w5['resets_at'] - now)})" if w5["resets_at"] else "5h exhausted"
    cap = float(acct.cap_7d_min_remaining_pct or 0.0)
    rem7 = weekly_remaining(reading, pool)
    if cap > 0 and rem7 is not None and rem7 <= cap:
        return "BLOCKED", f"7d reserve cap ({rem7:.0f}% <= {cap:g}%)"
    return "USABLE", ""


def _tier_short(reading: dict | None) -> str:
    tier = (reading or {}).get("tier") or {}
    tid = str(tier.get("id") or "").lower()
    name = str(tier.get("name") or "")
    if "ultra-lite" in tid:
        return "ultra-lite"
    if "ultra" in tid or "ultra" in name.lower():
        return "ultra"
    if "pro" in tid or "pro" in name.lower():
        return "pro"
    return name or "-"


def _credit_text(reading: dict | None) -> str:
    credits = ((reading or {}).get("tier") or {}).get("credits") or []
    parts = []
    for c in credits:
        if not isinstance(c, dict):
            continue
        amt = c.get("credit_amount")
        if amt is not None:
            parts.append(f"{c.get('credit_type', 'AI')}: {amt}")
    return ", ".join(parts)


def collect_snapshot(mgr: Manager, *, refresh: bool = True) -> dict:
    """Refresh (unless cached) and build a structured codex-quota-style snapshot."""
    now = time.time()
    with locked():
        reg = Registry.load()
        active = mgr.capture_active(reg)
        if refresh:
            targets = [a for a in reg.ordered() if not a.disabled]
            # Refresh in parallel where logins are non-unified; unified accounts serialize cleanly.
            def _one(acct: Account) -> None:
                mgr.refresh_usage(reg, acct, force=True, active=active)

            with ThreadPoolExecutor(max_workers=min(4, max(1, len(targets)))) as ex:
                list(ex.map(_one, targets))
        reg.save()
    instances = views.instance_rows(mgr, reg, active)
    rows = []
    for a in reg.ordered():
        rec = mgr.cached(a)
        reading = rec.get("reading") or {}
        w = windows(reading)
        g_st, g_why = _pool_status(a, reading, "gemini", now)
        p_st, p_why = _pool_status(a, reading, "3p", now)
        resets = banked_reset_summary(reading, now)
        rows.append({
            "slot": a.slot,
            "email": a.email,
            "alias": a.alias,
            "active": bool(active and active.slot == a.slot),
            "usage_status": rec.get("status") or "unavailable",
            "usage_error": rec.get("error"),
            "tier": reading.get("tier"),
            "tier_short": _tier_short(reading),
            "cap_7d_min_remaining_pct": float(a.cap_7d_min_remaining_pct or 0.0),
            "gemini": {
                "status": g_st,
                "reason": g_why,
                "5h_used": w["gemini-5h"]["used"] if "gemini-5h" in w else None,
                "7d_used": w["gemini-weekly"]["used"] if "gemini-weekly" in w else None,
                "5h_resets_at": w["gemini-5h"]["resets_at"] if "gemini-5h" in w else None,
                "7d_resets_at": w["gemini-weekly"]["resets_at"] if "gemini-weekly" in w else None,
            },
            "3p": {
                "status": p_st,
                "reason": p_why,
                "5h_used": w["3p-5h"]["used"] if "3p-5h" in w else None,
                "7d_used": w["3p-weekly"]["used"] if "3p-weekly" in w else None,
                "5h_resets_at": w["3p-5h"]["resets_at"] if "3p-5h" in w else None,
                "7d_resets_at": w["3p-weekly"]["resets_at"] if "3p-weekly" in w else None,
            },
            "banked_resets": resets,
            "credits_text": _credit_text(reading),
            "project": reading.get("project"),
            "host": reading.get("host"),
        })
    return {
        "schema_version": 1,
        "checked_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "checked_at_epoch": round(now, 3),
        "account_count": len(rows),
        "gemini_usable": sum(1 for r in rows if r["gemini"]["status"] == "USABLE"),
        "3p_usable": sum(1 for r in rows if r["3p"]["status"] == "USABLE"),
        "banked_resets_total": sum(r["banked_resets"]["available_count"] for r in rows),
        "accounts": rows,
        "running_instances": instances,
    }


def render_report(snap: dict, *, compact: bool = False, out: TextIO | None = None) -> None:
    out = sys.stdout if out is None else out
    now = snap.get("checked_at_epoch") or time.time()
    rows = snap.get("accounts") or []
    if not compact:
        out.write("Antigravity (AGY) quota status\n")
        out.write("=" * 72 + "\n")
        out.write(f"Checked at: {snap['checked_at_utc']}\n")
        out.write(
            f"Summary:    {snap['account_count']} accounts | "
            f"Gemini {snap['gemini_usable']}/{snap['account_count']} usable | "
            f"3P {snap['3p_usable']}/{snap['account_count']} usable | "
            f"reset tickets {snap['banked_resets_total']}\n\n"
        )
        for r in rows:
            tag = " [ACTIVE]" if r["active"] else ""
            alias = f" ({r['alias']})" if r.get("alias") else ""
            out.write(f"Account #{r['slot']}{tag}\n")
            out.write("-" * 13 + "\n")
            out.write(f"  email:       {r['email'] or '?'}{alias}\n")
            out.write(f"  tier:        {r['tier_short']}\n")
            if r["cap_7d_min_remaining_pct"] > 0:
                out.write(f"  7d cap:      {r['cap_7d_min_remaining_pct']:g}% min remaining\n")
            for label, key in (("Gemini", "gemini"), ("3P", "3p")):
                p = r[key]
                why = f" ({p['reason']})" if p["reason"] else ""
                r7 = views.fmt_in(p["7d_resets_at"] - now) if p["7d_resets_at"] else "-"
                out.write(
                    f"  {label + ':':<12} {p['status']}{why}  "
                    f"5h {_fmt_pct(p['5h_used']).strip()} used | "
                    f"7d {_fmt_pct(p['7d_used']).strip()} used (resets in {r7})\n"
                )
            br = r["banked_resets"]
            exp = f" (earliest exp {br['earliest_expiration_utc']})" if br.get("earliest_expiration_utc") else ""
            out.write(f"  resets:      available={br['available_count']} claimable={br['claimable_count']}{exp}\n")
            if r.get("credits_text"):
                out.write(f"  credits:     {r['credits_text']}\n")
            out.write("\n")

    out.write("  #  Account                       Tier        Gem5h  Gem7d  3P7d   Cap  Tickets\n")
    for r in rows:
        name = (r["alias"] or r["email"] or f"account-{r['slot']}")[:28]
        star = "*" if r["active"] else " "
        cap_s = f"{r['cap_7d_min_remaining_pct']:g}%" if r["cap_7d_min_remaining_pct"] > 0 else "-"
        tkt = str(r["banked_resets"]["available_count"])
        out.write(
            f"{star}{r['slot']:>2}  {name:<28}  {r['tier_short']:<10}  "
            f"{_fmt_pct(r['gemini']['5h_used']):>5}  {_fmt_pct(r['gemini']['7d_used']):>5}  "
            f"{_fmt_pct(r['3p']['7d_used']):>5}  {cap_s:>4}  {tkt}\n"
        )
    insts = snap.get("running_instances") or []
    if insts:
        out.write("\nRunning instances:\n")
        for i in insts:
            who = f"{i['accountNumber']}: {i['account']}" if i.get("accountNumber") else "unknown"
            out.write(f"  ● {i['mode']:<5}  {i['cwd']}  [{who}]\n")


def redeem_interactive(mgr: Manager, row: dict, out: TextIO | None = None) -> int:
    """Preview and optionally redeem one claimable banked reset ticket (single POST, explicit yes)."""
    out = sys.stdout if out is None else out
    items = [it for it in row["banked_resets"].get("items") or [] if it.get("remaining_count", 0) > 0]
    out.write(f"\nAccount #{row['slot']} ({row['email']}) — {row['banked_resets']['available_count']} reset ticket(s)\n")
    out.write(f"  Gemini 7d used: {_fmt_pct(row['gemini']['7d_used']).strip()}  |  "
              f"3P 7d used: {_fmt_pct(row['3p']['7d_used']).strip()}\n")
    claimable = [it for it in items if it.get("claimable")]
    if not claimable:
        reasons = ", ".join(sorted({it["ineligible_reason"] for it in items if it.get("ineligible_reason")}))
        out.write(f"No claimable AGY reset ticket right now{f' ({reasons})' if reasons else ''}.\n")
        return 0
    ticket = claimable[0]
    lbl = ticket.get("display_label") or ticket["reset_id"]
    out.write(f"  Next ticket: {lbl} (buckets: {', '.join(ticket.get('bucket_ids') or ['all'])})\n")
    if ticket.get("expire_time"):
        out.write(f"  Expires:     {ticket['expire_time']}\n")
    try:
        ans = input(f"Use ONE banked reset ticket on #{row['slot']} ({row['email']})? Type yes to confirm [no]: ")
    except (EOFError, KeyboardInterrupt):
        out.write("\nCancelled.\n")
        return 0
    if ans.strip().lower() != "yes":
        out.write("Cancelled. No reset ticket used.\n")
        return 0
    reg = Registry.load()
    acct = reg.get(row["slot"])
    cred = load_cred(acct) if acct else None
    if not acct or not cred or not cred.access_token or not row.get("project"):
        out.write("Cannot redeem directly: missing OAuth token or project (use agy CLI for unified logins).\n")
        return 1
    try:
        claim_banked_reset(cred.access_token, row["project"], ticket["reset_id"], host=row.get("host"))
    except UsageError as exc:
        out.write(f"Reset outcome unknown ({exc}). Check quota before trying again; no retry sent.\n")
        return 1
    out.write("Reset confirmed by the service. Refreshing quota...\n")
    with locked():
        reg = Registry.load()
        a = reg.get(row["slot"])
        if a:
            mgr.refresh_usage(reg, a, force=True, active=mgr.active(reg))
            reg.save()
    return 0


def run_quota(mgr: Manager, args, out: TextIO | None = None) -> int:
    out = sys.stdout if out is None else out
    snap = collect_snapshot(mgr, refresh=not getattr(args, "cached", False))
    if getattr(args, "json", False):
        out.write(json.dumps(snap, indent=2) + "\n")
        return 0
    render_report(snap, compact=getattr(args, "compact", False), out=out)
    if (
        not getattr(args, "no_prompt", False)
        and not getattr(args, "read_only", False)
        and sys.stdin.isatty()
        and sys.stdout.isatty()
        and snap["accounts"]
    ):
        by_slot = {str(r["slot"]): r for r in snap["accounts"]}
        while True:
            try:
                choice = input("\nSelect account number to preview a reset [Enter/q to quit]: ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not choice or choice.lower() in ("q", "quit"):
                break
            if choice not in by_slot:
                out.write(f"Unknown account #{choice}.\n")
                continue
            redeem_interactive(mgr, by_slot[choice], out=out)
            break
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="agy-quota", description="AGY quota status, caps, and banked reset tickets.")
    p.add_argument("--json", action="store_true", help="print machine-readable JSON")
    p.add_argument("--compact", action="store_true", help="print compact table only")
    p.add_argument("--cached", action="store_true", help="use cached usage without refreshing")
    p.add_argument("--no-prompt", action="store_true", help="do not prompt interactively")
    p.add_argument("--read-only", action="store_true", help="never prompt for mutations")
    args = p.parse_args(argv)
    return run_quota(Manager(), args)


if __name__ == "__main__":
    raise SystemExit(main())
