"""Shared helpers for X filtered-stream user tracking."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
USERS_FILE = ROOT / "stream" / "users.txt"
USERNAMES_DIR = ROOT / "stream" / "usernames"
ALL_USERNAMES_FILE = USERNAMES_DIR / "all.txt"
ON_STREAM_FILE = USERNAMES_DIR / "on-stream.txt"
PENDING_FILE = USERNAMES_DIR / "pending.txt"
INVALID_FILE = USERNAMES_DIR / "invalid.txt"
STATE_FILE = ROOT / "stream" / "users-state.json"
RULES_URL = "https://api.x.com/2/tweets/search/stream/rules"
STREAM_URL = "https://api.x.com/2/tweets/search/stream"
USERS_LOOKUP_URL = "https://api.x.com/2/users/by"
USER_RULE_TAG_PREFIX = "user:"
RULES_CACHE_TTL_SECONDS = 30
MAX_RETRY_SLEEP_SECONDS = 75

PAYLOAD_ACTION_KEYS = frozenset(
    {
        "username",
        "usernames",
        "add",
        "remove",
        "mode",
        "action",
        "sync",
        "dry_run",
        "sync_to_x",
        "twitter_username",
        "twitter_handle",
        "handle",
        "x_username",
    }
)

# Reentrant: apply_stream_changes() holds this while calling helpers such as
# mark_users_synced() that re-acquire it. A plain Lock here self-deadlocks.
_stream_lock = threading.RLock()
_rules_cache: dict = {"fetched_at": 0.0, "rules": []}
_SYNC_LOCK_FILE = ROOT / "stream" / ".sync.lock"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _clear_stale_lock() -> None:
    """Remove the lock file if the owning PID is no longer running."""
    try:
        raw = _SYNC_LOCK_FILE.read_text().strip()
    except (FileNotFoundError, OSError):
        return
    try:
        owner_pid = int(raw)
    except ValueError:
        _SYNC_LOCK_FILE.unlink(missing_ok=True)
        return
    if owner_pid == os.getpid() or not _pid_alive(owner_pid):
        _SYNC_LOCK_FILE.unlink(missing_ok=True)


@contextmanager
def sync_process_lock(*, wait_seconds: int = 30):
    """Prevent concurrent sync/setup runs across CLI processes.

    Detects and clears stale locks left by dead processes so a crashed run
    can't block future syncs indefinitely.
    """
    _SYNC_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    _clear_stale_lock()
    for _ in range(wait_seconds):
        try:
            fd = os.open(str(_SYNC_LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            break
        except FileExistsError:
            _clear_stale_lock()
            time.sleep(1)
    else:
        raise RuntimeError(
            f"Another sync is already running (lock: {_SYNC_LOCK_FILE}). "
            "Wait for it to finish or remove the lock file if stale."
        )
    try:
        yield
    finally:
        try:
            _SYNC_LOCK_FILE.unlink(missing_ok=True)
        except OSError:
            pass


class StreamApiError(Exception):
    def __init__(self, status: int, payload: dict | str):
        self.status = status
        self.payload = payload
        super().__init__(f"HTTP {status}: {payload}")


def load_env() -> None:
    env_path = ROOT / ".env"
    if not env_path.exists():
        raise FileNotFoundError("Missing .env — copy .env.example and add your credentials.")
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


def bearer() -> str:
    token = os.environ.get("X_BEARER_TOKEN", "")
    if not token:
        raise RuntimeError("X_BEARER_TOKEN is not set in .env")
    return token


def api_request(
    method: str,
    url: str,
    *,
    body: dict | None = None,
    retries: int = 4,
) -> dict:
    headers = {"Authorization": f"Bearer {bearer()}"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()

    last_error: StreamApiError | None = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode()
            try:
                payload = json.loads(detail)
            except json.JSONDecodeError:
                payload = {"raw": detail}
            last_error = StreamApiError(exc.code, payload)
            retryable = exc.code == 429 or 500 <= exc.code < 600
            if retryable and attempt < retries - 1:
                retry_after = 0
                if exc.headers:
                    try:
                        retry_after = int(exc.headers.get("Retry-After", "0") or "0")
                    except ValueError:
                        retry_after = 0
                # Cap the wait so a large Retry-After (e.g. a full 15-min
                # window) can't silently freeze the process.
                wait = retry_after or min(2**attempt * 5, 60)
                wait = min(wait, MAX_RETRY_SLEEP_SECONDS)
                print(
                    f"[x-api] {exc.code} retryable; sleeping {wait}s "
                    f"(attempt {attempt + 1}/{retries})",
                    flush=True,
                )
                time.sleep(wait)
                continue
            raise last_error from exc
    if last_error:
        raise last_error
    return {}


def invalidate_rules_cache() -> None:
    _rules_cache["fetched_at"] = 0.0
    _rules_cache["rules"] = []


def normalize_username(value: str) -> str:
    value = value.strip()
    if not value:
        return ""
    value = value.lstrip("@")
    if "x.com/" in value or "twitter.com/" in value:
        value = value.rstrip("/").split("/")[-1]
    value = value.split("?")[0]
    return value.lower()


def parse_usernames(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        parts = re.split(r"[\n,;\s]+", value)
        return [normalize_username(p) for p in parts if normalize_username(p)]
    if isinstance(value, list):
        names: list[str] = []
        for item in value:
            names.extend(parse_usernames(item))
        return names
    return []


def extract_usernames_from_payload(payload: dict | list) -> dict:
    """Return action dict: mode, usernames, add, remove."""
    if isinstance(payload, list):
        return {"mode": "add", "usernames": parse_usernames(payload)}

    if not isinstance(payload, dict):
        raise ValueError("JSON body must be an object or array")

    mode = str(payload.get("mode", payload.get("action", "add"))).lower()
    sync = payload.get("sync") is True or mode == "sync"

    usernames = parse_usernames(payload.get("usernames"))
    usernames.extend(parse_usernames(payload.get("username")))
    usernames.extend(parse_usernames(payload.get("twitter_username")))
    usernames.extend(parse_usernames(payload.get("twitter_handle")))
    usernames.extend(parse_usernames(payload.get("handle")))
    usernames.extend(parse_usernames(payload.get("x_username")))

    to_add = parse_usernames(payload.get("add"))
    to_remove = parse_usernames(payload.get("remove"))

    if sync:
        return {"mode": "sync", "usernames": dedupe(usernames)}

    to_add = dedupe(to_add + usernames)
    return {
        "mode": "patch",
        "add": to_add,
        "remove": dedupe(to_remove),
    }


def extract_metadata(payload: dict) -> dict:
    return {
        key: value
        for key, value in payload.items()
        if key not in PAYLOAD_ACTION_KEYS and value not in (None, "", [])
    }


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_state_data() -> dict:
    if not STATE_FILE.exists():
        return {"users": {}}
    try:
        data = json.loads(STATE_FILE.read_text())
    except json.JSONDecodeError:
        return {"users": {}}

    if isinstance(data.get("users"), dict):
        return data

    users: dict[str, dict] = {}
    for username in dedupe(parse_usernames(data.get("usernames", []))):
        users[username] = {
            "synced_to_x": False,
            "metadata": {},
            "stored_at": _utc_now(),
        }
    return {"users": users}


def _save_state_data(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2) + "\n")


def get_store_summary() -> dict:
    state = _load_state_data()
    users = state["users"]
    pending = [
        u
        for u, record in users.items()
        if not record.get("synced_to_x") and not record.get("sync_error")
    ]
    synced = [u for u, record in users.items() if record.get("synced_to_x")]
    invalid = [u for u, record in users.items() if record.get("sync_error")]
    return {
        "total_stored": len(users),
        "pending_sync_to_x": len(pending),
        "synced_to_x": len(synced),
        "invalid": len(invalid),
        "usernames": sorted(users.keys()),
        "pending_usernames": sorted(pending),
    }


def pending_sync_usernames() -> list[str]:
    return get_store_summary()["pending_usernames"]


def store_users_from_payload(payload: dict | list) -> dict:
    """Phase 1: save usernames locally. Does not call X."""
    with _stream_lock:
        action = extract_usernames_from_payload(payload)
        metadata = extract_metadata(payload) if isinstance(payload, dict) else {}
        state = _load_state_data()
        users: dict[str, dict] = state["users"]
        now = _utc_now()
        added: list[str] = []
        skipped: list[str] = []
        removed: list[str] = []

        if action["mode"] == "sync":
            target = dedupe(action["usernames"])
            target_set = set(target)
            for username in list(users):
                if username not in target_set:
                    removed.append(username)
                    del users[username]
            for username in target:
                if username in users:
                    skipped.append(username)
                    if metadata:
                        users[username]["metadata"].update(metadata)
                    continue
                users[username] = {
                    "synced_to_x": False,
                    "metadata": dict(metadata),
                    "stored_at": now,
                }
                added.append(username)
        else:
            for username in action["remove"]:
                if username in users:
                    removed.append(username)
                    del users[username]
            for username in action["add"]:
                if username in users:
                    skipped.append(username)
                    if metadata:
                        users[username]["metadata"].update(metadata)
                    continue
                users[username] = {
                    "synced_to_x": False,
                    "metadata": dict(metadata),
                    "stored_at": now,
                }
                added.append(username)

        if action["mode"] != "sync" and not action["add"] and not action["remove"]:
            raise ValueError(
                "Provide username(s) via username, usernames, add, or remove"
            )

        _save_state_data(_merge_preserved_fields({"users": users}))
        export_username_files()
        summary = get_store_summary()
        return {
            "phase": "store_only",
            "added": added,
            "skipped_already_stored": skipped,
            "removed": removed,
            **summary,
        }


def mark_users_synced(usernames: list[str]) -> None:
    with _stream_lock:
        state = _load_state_data()
        for username in usernames:
            if username in state["users"]:
                state["users"][username]["synced_to_x"] = True
                state["users"][username]["synced_at"] = _utc_now()
                state["users"][username].pop("sync_error", None)
        _save_state_data(state)


def _merge_preserved_fields(state: dict) -> dict:
    """Keep sync flags if Clay webhook wrote concurrently."""
    current = _load_state_data()
    for username, record in state.get("users", {}).items():
        prior = current["users"].get(username)
        if not prior:
            continue
        if prior.get("synced_to_x"):
            record["synced_to_x"] = True
            record["synced_at"] = prior.get("synced_at")
        if prior.get("sync_error") and not record.get("synced_to_x"):
            record["sync_error"] = prior["sync_error"]
            record["sync_error_at"] = prior.get("sync_error_at")
    return state


def load_usernames_from_file(path: Path) -> list[str]:
    names: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip().strip('"').strip("'")
        if not line or line.startswith("#"):
            continue
        username = normalize_username(line)
        if username:
            names.append(username)
    return dedupe(names)


def import_users_from_file(path: Path) -> dict:
    """Replace local store with usernames read from a txt file (one per line)."""
    with _stream_lock:
        incoming = load_usernames_from_file(path)
        if not incoming:
            raise ValueError(f"No usernames found in {path}")

        old = _load_state_data()["users"]
        now = _utc_now()
        users: dict[str, dict] = {}
        preserved_sync = 0
        for username in incoming:
            prior = old.get(username, {})
            synced = bool(prior.get("synced_to_x"))
            if synced:
                preserved_sync += 1
            users[username] = {
                "synced_to_x": synced,
                "metadata": prior.get("metadata") or {"source": "file_import"},
                "stored_at": prior.get("stored_at") or now,
            }
            if synced and prior.get("synced_at"):
                users[username]["synced_at"] = prior["synced_at"]

        _save_state_data({"users": users})
        export_result = export_username_files()
        return {
            "imported_from": str(path),
            "total": len(incoming),
            "preserved_sync_flags": preserved_sync,
            **export_result,
        }


def dedupe(names: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for name in names:
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return out


def validate_usernames(usernames: list[str]) -> dict[str, dict]:
    found, missing = validate_usernames_split(usernames)
    if missing:
        raise ValueError(f"Unknown usernames: {', '.join(missing)}")
    return found


def validate_usernames_split(usernames: list[str]) -> tuple[dict[str, dict], list[str]]:
    if not usernames:
        return {}, []
    chunks = [usernames[i : i + 100] for i in range(0, len(usernames), 100)]
    found: dict[str, dict] = {}
    for chunk in chunks:
        params = urllib.parse.urlencode(
            [("usernames", u) for u in chunk]
            + [("user.fields", "name,username,public_metrics")]
        )
        payload = api_request("GET", f"{USERS_LOOKUP_URL}?{params}")
        for user in payload.get("data", []):
            found[user["username"].lower()] = user
    missing = [u for u in usernames if u not in found]
    return found, missing


def mark_users_invalid(usernames: list[str], reason: str = "unknown_on_x") -> None:
    state = _load_state_data()
    now = _utc_now()
    for username in usernames:
        if username in state["users"]:
            state["users"][username]["sync_error"] = reason
            state["users"][username]["sync_error_at"] = now
    _save_state_data(state)


def desired_rules(usernames: list[str]) -> list[dict]:
    return [
        {"value": f"from:{username}", "tag": f"{USER_RULE_TAG_PREFIX}{username}"}
        for username in usernames
    ]


def get_rules(*, force_refresh: bool = False) -> list[dict]:
    now = time.time()
    if (
        not force_refresh
        and _rules_cache["rules"]
        and now - _rules_cache["fetched_at"] < RULES_CACHE_TTL_SECONDS
    ):
        return list(_rules_cache["rules"])

    payload = api_request("GET", RULES_URL)
    rules = payload.get("data", []) or []
    _rules_cache["fetched_at"] = now
    _rules_cache["rules"] = rules
    return list(rules)


def user_managed_rules(rules: list[dict] | None = None) -> list[dict]:
    rules = rules if rules is not None else get_rules()
    return [r for r in rules if (r.get("tag") or "").startswith(USER_RULE_TAG_PREFIX)]


def username_from_tag(tag: str) -> str:
    return tag.removeprefix(USER_RULE_TAG_PREFIX)


def _write_username_list(path: Path, usernames: list[str], *, header: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    if header:
        lines.append(f"# {header}")
    lines.extend(usernames)
    lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def export_username_files(*, include_x_rules: bool = False) -> dict:
    """Write clean txt files from local state (and optionally X stream rules)."""
    state = _load_state_data()
    users: dict[str, dict] = state.get("users", {})
    all_names = sorted(users.keys())
    on_stream = sorted(u for u, r in users.items() if r.get("synced_to_x"))
    pending = sorted(
        u for u, r in users.items() if not r.get("synced_to_x") and not r.get("sync_error")
    )
    invalid = sorted(u for u, r in users.items() if r.get("sync_error"))

    if include_x_rules:
        try:
            rules = user_managed_rules(get_rules(force_refresh=True))
            on_stream = sorted(
                {
                    username_from_tag(rule["tag"])
                    for rule in rules
                    if rule.get("tag", "").startswith(USER_RULE_TAG_PREFIX)
                }
            )
            mark_users_synced(on_stream)
        except StreamApiError:
            pass
        else:
            pending = sorted(u for u in all_names if u not in set(on_stream) and u not in set(invalid))

    _write_username_list(
        ALL_USERNAMES_FILE,
        all_names,
        header=f"All usernames collected from Clay ({len(all_names)} total)",
    )
    _write_username_list(
        ON_STREAM_FILE,
        on_stream,
        header=f"On X filtered stream ({len(on_stream)} total)",
    )
    _write_username_list(
        PENDING_FILE,
        pending,
        header=f"Stored locally, not yet on X stream ({len(pending)} total)",
    )
    _write_username_list(
        INVALID_FILE,
        invalid,
        header=f"Invalid / not found on X ({len(invalid)} total)",
    )
    _write_username_list(
        USERS_FILE,
        all_names,
        header="Managed by stream webhook — one username per line",
    )

    return {
        "all": len(all_names),
        "on_stream": len(on_stream),
        "pending": len(pending),
        "invalid": len(invalid),
        "files": {
            "all": str(ALL_USERNAMES_FILE),
            "on_stream": str(ON_STREAM_FILE),
            "pending": str(PENDING_FILE),
            "invalid": str(INVALID_FILE),
            "legacy": str(USERS_FILE),
        },
    }


def save_users_file(usernames: list[str]) -> None:
    USERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    _write_username_list(
        USERS_FILE,
        sorted(usernames),
        header="Managed by stream webhook — one username per line",
    )


def save_state(usernames: list[str]) -> None:
    """Legacy helper — prefer _save_state_data via store_users_from_payload."""
    state = _load_state_data()
    now = _utc_now()
    for username in usernames:
        if username not in state["users"]:
            state["users"][username] = {
                "synced_to_x": False,
                "metadata": {},
                "stored_at": now,
            }
    _save_state_data(state)


def load_state_usernames() -> list[str]:
    return get_store_summary()["usernames"]


def apply_stream_changes(
    *,
    mode: str,
    usernames: list[str] | None = None,
    to_add: list[str] | None = None,
    to_remove: list[str] | None = None,
    dry_run: bool = False,
) -> dict:
    with sync_process_lock():
        with _stream_lock:
            return _apply_stream_changes_unlocked(
                mode=mode,
                usernames=usernames,
                to_add=to_add,
                to_remove=to_remove,
                dry_run=dry_run,
            )


def _apply_stream_changes_unlocked(
    *,
    mode: str,
    usernames: list[str] | None = None,
    to_add: list[str] | None = None,
    to_remove: list[str] | None = None,
    dry_run: bool = False,
) -> dict:
    existing = get_rules()
    managed = user_managed_rules(existing)
    managed_by_tag = {r["tag"]: r for r in managed if r.get("tag")}
    other_rules = [r for r in existing if r not in managed]
    known_local = set(load_state_usernames())
    skipped_already_tracked: list[str] = []
    invalid_usernames: list[str] = []

    if mode == "sync":
        target = dedupe(usernames or [])
        new_names = [u for u in target if f"{USER_RULE_TAG_PREFIX}{u}" not in managed_by_tag]
        if new_names:
            validate_usernames(new_names)
        target_tags = {f"{USER_RULE_TAG_PREFIX}{u}" for u in target}
        add_rules = [
            rule for rule in desired_rules(target) if rule["tag"] not in managed_by_tag
        ]
        remove_ids = [
            r["id"] for tag, r in managed_by_tag.items() if tag not in target_tags
        ]
        final_users = target
    else:
        add_names = dedupe(to_add or [])
        remove_names = dedupe(to_remove or [])
        requested_add = list(add_names)
        add_names = [
            u for u in add_names if f"{USER_RULE_TAG_PREFIX}{u}" not in managed_by_tag
        ]
        add_rules: list[dict] = []
        if add_names:
            _, invalid = validate_usernames_split(add_names)
            if invalid:
                mark_users_invalid(invalid)
                invalid_usernames = invalid
            add_names = [u for u in add_names if u not in invalid]
            add_rules = [
                rule
                for rule in desired_rules(add_names)
                if rule["tag"] not in managed_by_tag
            ]
        current = [username_from_tag(r["tag"]) for r in managed if r.get("tag")]
        final_set = {u for u in current if u not in remove_names}
        final_set.update(requested_add)
        final_users = dedupe(sorted(final_set))
        remove_ids = [
            managed_by_tag[f"{USER_RULE_TAG_PREFIX}{u}"]["id"]
            for u in remove_names
            if f"{USER_RULE_TAG_PREFIX}{u}" in managed_by_tag
        ]
        skipped_already_tracked = [
            u for u in requested_add if f"{USER_RULE_TAG_PREFIX}{u}" in managed_by_tag
        ]

    result = {
        "mode": mode,
        "dry_run": dry_run,
        "added_rules": [],
        "removed_rule_ids": remove_ids,
        "tracked_users": final_users,
        "other_rules_preserved": len(other_rules),
        "skipped_already_tracked": skipped_already_tracked if mode == "patch" else [],
        "invalid_usernames": invalid_usernames if mode == "patch" else [],
    }

    if mode == "patch" and not add_rules and not remove_ids:
        result["active_user_rules"] = len(managed)
        if skipped_already_tracked:
            mark_users_synced(skipped_already_tracked)
        return result

    if dry_run:
        result["would_add"] = add_rules
        return result

    if remove_ids:
        api_request("POST", RULES_URL, body={"delete": {"ids": remove_ids}})
        invalidate_rules_cache()

    synced_usernames: list[str] = list(skipped_already_tracked)
    if add_rules:
        for i in range(0, len(add_rules), 100):
            chunk = add_rules[i : i + 100]
            payload = api_request("POST", RULES_URL, body={"add": chunk})
            result["added_rules"].extend(payload.get("data", []))
            synced_usernames.extend(
                username_from_tag(rule["tag"])
                for rule in chunk
                if rule.get("tag", "").startswith(USER_RULE_TAG_PREFIX)
            )
        invalidate_rules_cache()

    if mode == "sync":
        save_users_file(final_users)
        mark_users_synced(final_users)
    else:
        mark_users_synced(dedupe(synced_usernames))

    export_username_files()
    result["active_user_rules"] = len(user_managed_rules(get_rules(force_refresh=True)))
    result["synced_usernames"] = dedupe(synced_usernames)
    return result
