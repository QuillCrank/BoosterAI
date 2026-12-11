"""Evaluate a read-only Codex quota observation at a workflow boundary."""

from decimal import Decimal, InvalidOperation, MAX_EMAX, MIN_ETINY


MAX_AGE_SECONDS = 60
IDLE_USED = {10_080: 97, 300: 92}
RESET_USED = {10_080: 98, 300: 96}
SCOPE_KEYS = {"client", "hostId", "accountId", "sessionId", "title"}


def _bound_result(expected, observation, now):
    """Select only a fresh response attributed to the exact authorized task."""
    if (not isinstance(expected, dict) or set(expected) != SCOPE_KEYS
            or expected["client"] != "codex"
            or any(not isinstance(value, str) or not value.strip() for value in expected.values())
            or not isinstance(observation, dict) or observation.get("scope") != expected):
        return None
    observed_at = observation.get("observedAt")
    result = observation.get("result")
    if (type(observed_at) is not int or not 0 <= now - observed_at <= MAX_AGE_SECONDS
            or not isinstance(result, dict)
            or result.get("accountId", expected["accountId"]) != expected["accountId"]):
        return None
    return result


def _bucket(result):
    """Use the exact Codex bucket, preferring the per-limit view when available."""
    buckets = result.get("rateLimitsByLimitId")
    if buckets is not None:
        if not isinstance(buckets, dict):
            return {}
        if "codex" in buckets:
            bucket = buckets["codex"]
            return bucket if isinstance(bucket, dict) and bucket.get("limitId", "codex") == "codex" else {}
    bucket = result.get("rateLimits")
    return bucket if isinstance(bucket, dict) and bucket.get("limitId") == "codex" else {}


def _low_balance(credits):
    """Return the verified finite credit comparison, or None when unavailable."""
    if not isinstance(credits, dict):
        return None
    if credits.get("unlimited") is True:
        return False
    value = credits.get("balance")
    if type(value) not in (str, int, Decimal):
        return None
    try:
        balance = Decimal(value)
    except InvalidOperation:
        return None
    if (not balance.is_finite() or balance.adjusted() > MAX_EMAX
            or balance.as_tuple().exponent < MIN_ETINY or balance < 0):
        return None
    return balance < 2000


def _windows(bucket, observed_at, now):
    """Return unambiguous windows active at observation and decision time."""
    windows = {minutes: [] for minutes in IDLE_USED}
    for name in ("primary", "secondary"):
        window = bucket.get(name)
        if not isinstance(window, dict):
            continue
        minutes = window.get("windowDurationMins")
        reset = window.get("resetsAt")
        used = window.get("usedPercent")
        if type(minutes) is not int or minutes not in windows:
            continue
        if type(reset) is not int or reset <= now or reset > observed_at + minutes * 60:
            continue
        valid = type(used) is int or isinstance(used, Decimal) and used.is_finite()
        windows[minutes].append((used, reset) if valid and 0 <= used <= 100 else None)
    return {minutes: values[0] if len(values) == 1 else None for minutes, values in windows.items()}


def _bank(result, authority, now):
    """Return independently covered active credits and whether the inventory is complete."""
    resets = result.get("rateLimitResetCredits")
    count = resets.get("availableCount") if isinstance(resets, dict) else None
    if type(count) is not int or count < 0:
        return {}, False
    details = resets.get("credits")
    if count == 0:
        has_available = isinstance(details, list) and any(
            isinstance(row, dict) and row.get("status") == "available" for row in details)
        return {}, not has_available
    scope = authority.get("coverageByCreditId")
    if not isinstance(details, list) or not isinstance(scope, dict):
        return {}, False
    offers = {}
    seen = set()
    ambiguous = set()
    for row in details:
        if not isinstance(row, dict):
            continue
        identity = row.get("id")
        if not isinstance(identity, str) or not identity.strip():
            continue
        if identity in seen:
            ambiguous.add(identity)
        seen.add(identity)
        covered = scope.get(identity)
        expiry = row.get("expiresAt", False)
        if (row.get("resetType") == "codexRateLimits" and row.get("status") == "available"
                and (expiry is None or type(expiry) is int and expiry > now)
                and isinstance(covered, list) and covered
                and all(type(minutes) is int and minutes in IDLE_USED for minutes in covered)):
            offers[identity] = frozenset(covered)
    for identity in ambiguous:
        offers.pop(identity, None)
    if len(offers) > count:
        return {}, False
    return offers, len(details) == len(offers) == count


def observation_at(request, now):
    """Return the bound response, trusted adapter assertions, and active windows for a read."""
    observation = request.get("observation")
    result = _bound_result(request.get("expected"), observation, now)
    if result is None:
        return None, {}, {}
    authority = observation.get("resetAuthority")
    windows = _windows(_bucket(result), observation["observedAt"], now)
    return result, authority if isinstance(authority, dict) else {}, windows


def assess(request, *, now):
    """Return the quota decision and a selected banked offer only when eligible."""
    if not isinstance(request, dict) or type(request.get("checkpointed")) is not bool:
        return "QUOTA_UNKNOWN", None
    checkpointed = request["checkpointed"]
    unknown = "QUOTA_UNKNOWN"
    clear = "RESUME_ELIGIBLE" if checkpointed else "QUOTA_CLEAR"
    result, authority, windows = observation_at(request, now)
    if result is None:
        return unknown, None
    balance = _low_balance(_bucket(result).get("credits"))
    if balance is False:
        return clear, None
    offers, complete = _bank(result, authority, now)
    if balance is None:
        return unknown, None
    # A valid weekly window takes precedence; the short window is a fallback.
    selected = 10_080 if windows[10_080] is not None else 300
    if windows[selected] is None:
        return unknown, None
    covered = set().union(*offers.values())
    threatened = {selected} if windows[selected][0] >= IDLE_USED[selected] else set()
    if complete and threatened - covered:
        return ("QUOTA_HOLD" if checkpointed else "CHECKPOINT_REQUIRED"), None
    if threatened - covered:
        return unknown, None
    due = {minutes for minutes, threshold in RESET_USED.items()
           if minutes in covered and windows[minutes] is not None
           and windows[minutes][0] >= threshold}
    if due:
        if authority.get("assistantAllowed") is False or authority.get("customerApproved") is False:
            return "RESET_PERMISSION_REQUIRED", None
        if authority.get("assistantAllowed") is not True or authority.get("customerApproved") is not True:
            return unknown, None
        executor = authority.get("accountWideExecutor")
        account_store = authority.get("accountStore")
        if (not isinstance(executor, str) or not executor.strip()
                or not isinstance(account_store, str) or not account_store.strip()):
            return "RESET_AUTOMATION_DISABLED", None
        credit = authority.get("approvedCreditId")
        if not isinstance(credit, str) or not offers.get(credit, set()) & due:
            return "RESET_PERMISSION_REQUIRED", None
        refreshed = {m: value for m, value in windows.items()
                     if m in offers[credit] and value is not None and value[0] > 0}
        if any(windows[m] is None for m in offers[credit]):
            return unknown, None
        return "RESET_CANDIDATE", {"executor": executor, "creditId": credit,
                                   "coverage": offers[credit], "windows": refreshed}
    return clear, None


def decide(request, *, now):
    """Describe the quota decision without changing task, account, or checkpoint state."""
    if isinstance(request, dict):
        _, authority, _ = observation_at(request, now)
        if authority.get("accountReceipt") == "pending":
            return "RESET_PENDING"
        if (authority.get("accountWideExecutor") and authority.get("accountStore")
                and authority.get("accountReceipt") != "clear"):
            return "RESET_RECEIPT_UNVERIFIED"
    return assess(request, now=now)[0]
