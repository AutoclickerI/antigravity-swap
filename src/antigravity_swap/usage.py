"""Quota readings, from the same two RPCs the Antigravity CLI uses.

    POST /v1internal:loadCodeAssist            -> {cloudaicompanionProject}
    POST /v1internal:retrieveUserQuotaSummary  -> {groups: [{displayName, buckets: [
           {bucketId, window, remainingFraction, resetTime}]}]}

Buckets seen so far: ``gemini-5h`` and ``gemini-weekly`` (Gemini models), ``3p-5h`` and
``3p-weekly`` (Claude and GPT models through agy). agy reports what is *left*; aswap shows
what is *used*, so the numbers read like claude-swap's.

Not every limit is visible here. Accounts also hit an "Individual quota reached" ceiling
that this endpoint does not report; ``aswap exec`` catches that one when it happens.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
import uuid

from antigravity_swap import __version__
from antigravity_swap.credentials import parse_rfc3339

HOSTS = ("daily-cloudcode-pa.googleapis.com", "cloudcode-pa.googleapis.com")
TIMEOUT = 15
WINDOW_ORDER = ("gemini-5h", "gemini-weekly", "3p-5h", "3p-weekly")


# The server shapes the quota summary by client. Any User-Agent other than agy's own
# "antigravity/cli/<version>" gets only the Claude and GPT group, with no Gemini 5h or
# weekly buckets. The version after the prefix is required; its value is not checked.
USER_AGENT = f"antigravity/cli/1.5.14 (antigravity-swap/{__version__})"


class UsageError(Exception):
    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind  # "auth", "http-<code>", "network", "empty"


def _call(host: str, path: str, body: dict, token: str) -> dict:
    req = urllib.request.Request(
        f"https://{host}{path}",
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch(token: str, project: str | None = None, *, include_tier: bool = False) -> dict:
    """Fetch and normalize one account's quota. Raises UsageError."""
    last: UsageError | None = None
    for host in HOSTS:
        proj = project
        tier = None
        for attempt in range(2):
            try:
                if not proj or include_tier:
                    lca = _call(host, "/v1internal:loadCodeAssist", {}, token)
                    proj = lca.get("cloudaicompanionProject") or proj
                    tier = normalize_tier(lca)
                if not proj:
                    last = UsageError("empty", f"{host}: no project in loadCodeAssist")
                    break
                resp = _call(host, "/v1internal:retrieveUserQuotaSummary", {"project": proj}, token)
                out = {"ts": time.time(), "project": proj, "host": host, "groups": normalize(resp)}
                if tier:
                    out["tier"] = tier
                resets = normalize_banked_resets(resp.get("bankedResets") or resp.get("banked_resets"))
                if resets:
                    out["banked_resets"] = resets
                return out
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    raise UsageError("auth", "access token rejected (401)") from None
                if proj and attempt == 0 and e.code in (403, 404):
                    proj = None  # a stale cached project; ask for it again
                    continue
                last = UsageError(f"http-{e.code}", f"HTTP {e.code} from {host}")
                break
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
                last = UsageError("network", f"{host}: {e}")
                break
    raise last or UsageError("network", "no host answered")


def claim_banked_reset(token: str, project: str, reset_id: str, host: str | None = None) -> dict:
    """Redeem one banked quota reset coupon (single POST, never retried). Raises UsageError."""
    target = host if host in HOSTS else HOSTS[0]
    body = {"project": project, "resetId": reset_id, "requestId": str(uuid.uuid4())}
    try:
        resp = _call(target, "/v1internal:claimBankedQuotaReset", body, token)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise UsageError("auth", "access token rejected (401)") from None
        raise UsageError(f"http-{e.code}", f"HTTP {e.code} from {target}") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        raise UsageError("network", f"{target}: {e}") from None
    qs = resp.get("quotaSummary") or resp.get("quota_summary")
    out: dict = {"raw": resp}
    if isinstance(qs, dict):
        reading = {"ts": time.time(), "project": project, "host": target, "groups": normalize(qs)}
        resets = normalize_banked_resets(qs.get("bankedResets") or qs.get("banked_resets"))
        if resets:
            reading["banked_resets"] = resets
        out["reading"] = reading
    return out


def from_agy(text: str) -> dict:
    """The reading in what ``agy usage --json`` prints. Raises UsageError."""
    try:
        data = json.loads(text)["command"]["data"]
        groups = normalize({"groups": [
            {"displayName": g.get("name"), "buckets": [
                {"bucketId": b.get("id"), "window": b.get("window"), "disabled": b.get("disabled"),
                 "remainingFraction": b.get("remaining_fraction"), "resetTime": b.get("reset_time")}
                for b in g.get("buckets") or []]}
            for g in data.get("groups") or []]})
    except (ValueError, KeyError, TypeError, AttributeError):
        raise UsageError("empty", "agy usage printed no quota") from None
    if not groups:
        raise UsageError("empty", "agy usage printed no quota")
    out = {"ts": time.time(), "groups": groups}
    resets = normalize_banked_resets(data.get("banked_resets") or data.get("bankedResets"))
    if resets:
        out["banked_resets"] = resets
    return out


def normalize_tier(lca: dict | None) -> dict | None:
    """Extract tier id/name and any available G1 AI credits from loadCodeAssist."""
    if not isinstance(lca, dict):
        return None
    tier = lca.get("paidTier") or lca.get("currentTier")
    if not isinstance(tier, dict):
        return None
    credits = []
    for c in tier.get("availableCredits") or []:
        if not isinstance(c, dict):
            continue
        item = {
            "credit_type": str(c.get("creditType") or c.get("credit_type") or ""),
            "minimum_for_usage": c.get("minimumCreditAmountForUsage") or c.get("minimum_credit_amount_for_usage"),
        }
        amt = c.get("creditAmount") if "creditAmount" in c else c.get("credit_amount")
        if amt is not None:
            item["credit_amount"] = amt
        credits.append(item)
    return {
        "id": str(tier.get("id") or ""),
        "name": str(tier.get("name") or ""),
        "credits": credits,
    }


def normalize_banked_resets(raw) -> list[dict]:
    """Normalize Google's bankedResets / banked_resets entries."""
    out = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        rid = str(item.get("resetId") or item.get("reset_id") or "")
        if not rid:
            continue
        cnt_raw = item.get("remainingCount") if "remainingCount" in item else item.get("remaining_count")
        try:
            cnt = int(cnt_raw) if cnt_raw is not None else 1
        except (TypeError, ValueError):
            cnt = 1
        buckets = item.get("bucketIds") if "bucketIds" in item else item.get("bucket_ids")
        out.append({
            "reset_id": rid,
            "display_label": str(item.get("displayLabel") or item.get("display_label") or ""),
            "expire_time": str(item.get("expireTime") or item.get("expire_time") or ""),
            "claimable": bool(item.get("claimable", False)),
            "ineligible_reason": str(item.get("ineligibleReason") or item.get("ineligible_reason") or ""),
            "remaining_count": max(0, cnt),
            "bucket_ids": [str(b) for b in (buckets or []) if b],
        })
    return out


def banked_reset_summary(reading: dict | None, now: float | None = None) -> dict:
    """Summarize non-expired banked reset coupons on a reading."""
    t = time.time() if now is None else now
    items = []
    available = 0
    claimable = 0
    earliest_ep: float | None = None
    earliest_iso: str | None = None
    for item in (reading or {}).get("banked_resets") or []:
        if not isinstance(item, dict):
            continue
        cnt = int(item.get("remaining_count") or 0)
        if cnt <= 0:
            continue
        exp_iso = str(item.get("expire_time") or "")
        exp_ep = parse_rfc3339(exp_iso) if exp_iso else None
        if exp_ep is not None and exp_ep <= t:
            continue
        items.append(item)
        available += cnt
        if item.get("claimable"):
            claimable += cnt
        if exp_ep is not None and (earliest_ep is None or exp_ep < earliest_ep):
            earliest_ep = exp_ep
            earliest_iso = exp_iso
    return {
        "available_count": available,
        "claimable_count": claimable,
        "earliest_expiration_epoch": earliest_ep,
        "earliest_expiration_utc": earliest_iso,
        "items": items,
    }


def weekly_remaining(reading: dict | None, pool: str) -> float | None:
    """Lowest remaining weekly percentage across buckets in ``pool``."""
    vals = [max(0.0, 100.0 - float(w["used"])) for b, w in windows(reading).items()
            if in_pool(b, pool) and b.endswith("weekly")]
    return min(vals) if vals else None


def normalize(resp: dict) -> list[dict]:
    groups = []
    for g in resp.get("groups") or []:
        buckets = []
        for b in g.get("buckets") or []:
            if b.get("disabled") or b.get("remainingFraction") is None:
                continue
            buckets.append({
                "bucket_id": b.get("bucketId") or "",
                "window": b.get("window") or "",
                "remaining_fraction": float(b["remainingFraction"]),
                "reset_time": b.get("resetTime") or "",
            })
        if buckets:
            groups.append({"display_name": g.get("displayName") or "", "buckets": buckets})
    return groups


def windows(reading: dict | None) -> dict[str, dict]:
    """{bucket_id: {"used": pct, "resets_at": epoch|None}} for one reading."""
    out: dict[str, dict] = {}
    for g in (reading or {}).get("groups") or []:
        for b in g.get("buckets") or []:
            used = round((1.0 - float(b.get("remaining_fraction", 1.0))) * 100.0, 1)
            out[b.get("bucket_id", "")] = {"used": max(0.0, min(100.0, used)),
                                           "resets_at": parse_rfc3339(b.get("reset_time"))}
    return out


def in_pool(bucket_id: str, pool: str) -> bool:
    if pool == "all":
        return True
    if pool == "3p":
        return bucket_id.startswith("3p-")
    return bucket_id.startswith("gemini-")


def binding_used(reading: dict | None, pool: str) -> float | None:
    """The most-used window in the pool: the one that will stop you first."""
    vals = [w["used"] for b, w in windows(reading).items() if in_pool(b, pool)]
    return max(vals) if vals else None


def weekly_reset(reading: dict | None, pool: str) -> float | None:
    ts = [w["resets_at"] for b, w in windows(reading).items()
          if in_pool(b, pool) and b.endswith("weekly") and w["resets_at"]]
    return min(ts) if ts else None


WEEK_S = 604800.0
MIN_PACE_RESET_S = 3600.0


def weekly_pace(reading: dict | None, pool: str, now: float) -> float | None:
    """Remaining weekly fraction divided by remaining week fraction: (rem/100) / (reset_s/WEEK_S)."""
    vals = []
    for b, w in windows(reading).items():
        if in_pool(b, pool) and b.endswith("weekly"):
            rem = max(0.0, 100.0 - float(w["used"]))
            rs = WEEK_S if not w["resets_at"] else max(0.0, float(w["resets_at"]) - now)
            vals.append((rem / 100.0) / min(1.0, max(rs, MIN_PACE_RESET_S) / WEEK_S))
    return min(vals) if vals else None


def earliest_recovery(reading: dict | None, pool: str, threshold: float) -> float | None:
    """When the binding window in the pool drops back under ``threshold``: its reset."""
    ts = [w["resets_at"] for b, w in windows(reading).items()
          if in_pool(b, pool) and w["used"] >= threshold and w["resets_at"]]
    return max(ts) if ts else None
