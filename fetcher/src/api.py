"""Flask app for the fetcher service. All endpoints require X-Internal-Token."""
import fcntl
import hmac
import logging
import os
import re
import threading
import time
import requests
import tempfile
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, jsonify, request, Response
from functools import wraps

from . import analytics, config, db, github

app = Flask(__name__)
log = logging.getLogger("fetcher.api")

analytics.start_flush_thread()

# Background pool for /fetch-async. The fetch routinely takes 10-20s of
# wall clock even after parallelization, which is too long to hold an HTTP
# request open from the generator (it would block the worker on its hot
# path). Submitting to this pool lets us return 202 immediately and call
# the generator back when the fetch finishes.
_BG_POOL = ThreadPoolExecutor(
    max_workers=max(1, config.ASYNC_FETCH_WORKERS),
    thread_name_prefix="fetch-bg",
)
# Per-process in-flight set. If two callers ask us to fetch the same user
# while the first fetch is still running, we ack the second one without
# starting a duplicate GitHub call. Per-process only — fine for v1's single
# fetcher container; a multi-replica deploy would need a distributed lock.
_INFLIGHT: set[str] = set()
_INFLIGHT_LOCK = threading.Lock()
# /data misses for the same user (worker build, ad hoc renders, cron) used to
# each run a full GitHub fetch. gunicorn runs sync worker processes, so the
# lock is a per-username file lock that all workers in the container share.
_MISS_LOCK_DIR = tempfile.gettempdir()

# Must stay in sync with github.py's _USERNAME_RE. Trust boundary: the
# fetcher is called only by the generator over the internal network, but
# a compromised/bugged generator must not be able to turn us into an
# arbitrary GitHub URL fetcher.
_USERNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")


def _valid_username(u) -> bool:
    return isinstance(u, str) and bool(_USERNAME_RE.match(u))


def require_internal_token(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        token = request.headers.get("X-Internal-Token", "")
        if not config.INTERNAL_TOKEN or not hmac.compare_digest(token, config.INTERNAL_TOKEN):
            return jsonify({"error": "unauthorized"}), 401
        return fn(*args, **kwargs)
    return wrapper


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "service": "fetcher", "users": len(db.list_usernames())})


@app.route("/metrics", methods=["GET"])
def metrics():
    """Prometheus-format fetch-outcome counters for the monitoring stack.

    Deliberately unauthenticated (the rest of the API requires the internal
    token): it exposes only aggregate counts — no usernames, no payloads — and
    the scraper (vmagent) can't send our internal header. The counts are read
    from fetcher.db, so they include the cron container's fetches too."""
    counts = db.read_fetch_metrics()
    lines = [
        "# HELP ghstats_fetch_total GitHub fetch outcomes by result.",
        "# TYPE ghstats_fetch_total counter",
    ]
    for outcome, n in counts.items():
        lines.append(f'ghstats_fetch_total{{outcome="{outcome}"}} {n}')
    return Response("\n".join(lines) + "\n", mimetype="text/plain; version=0.0.4")


@app.route("/data/<username>", methods=["GET"])
@require_internal_token
def get_data(username: str):
    if not _valid_username(username):
        return jsonify({"error": "invalid_username"}), 400
    if db.get_user(username) is None:
        path = os.path.join(_MISS_LOCK_DIR, f"ghstats-miss-{username.lower()}.lock")
        with open(path, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return _get_data(username)
    return _get_data(username)


def _get_data(username: str):
    row = db.get_user(username)
    if row is None:
        # Auto-fetch path
        t0 = time.monotonic()
        try:
            data = github.fetch_github_data(username, token=config.GITHUB_PAT)
        except github.GitHubTransientError as e:
            analytics.record_fetch(username, 503, int((time.monotonic() - t0) * 1000))
            log.warning("github fetch rate-limited for %s: %s", username, e)
            return jsonify({"error": "github_rate_limited"}), 503
        except Exception:
            analytics.record_fetch(username, 502, int((time.monotonic() - t0) * 1000))
            log.exception("github fetch failed for %s", username)
            return jsonify({"error": "fetch_failed"}), 502
        if _is_github_not_found(data):
            data = {"error": "not_found"}
            analytics.record_fetch(username, 404, int((time.monotonic() - t0) * 1000))
        else:
            analytics.record_fetch(username, 200, int((time.monotonic() - t0) * 1000))
        h = db.upsert_user(username, data)
        return jsonify({"data": data, "payload_hash": h, "fetched": True})
    return jsonify({
        "data": row["data"],
        "payload_hash": row["payload_hash"],
        "fetched_at": row["fetched_at"],
        "fetched": False,
    })


@app.route("/fetch", methods=["POST"])
@require_internal_token
def force_fetch():
    body = request.get_json(silent=True) or {}
    username = body.get("username")
    if not _valid_username(username):
        return jsonify({"error": "invalid_username"}), 400
    t0 = time.monotonic()
    try:
        data = github.fetch_github_data(username, token=config.GITHUB_PAT)
    except Exception as e:
        # Previously returned f"fetch failed: {e}" which leaks internal
        # exception text (URLs, stack fragments) across the trust boundary.
        analytics.record_fetch(username, 502, int((time.monotonic() - t0) * 1000))
        _record_fetch_failure(username, e)
        return jsonify({"error": "fetch_failed"}), 502
    if _is_github_not_found(data):
        data = {"error": "not_found"}
        analytics.record_fetch(username, 404, int((time.monotonic() - t0) * 1000))
        db.bump_fetch_metric("not_found")
    else:
        analytics.record_fetch(username, 200, int((time.monotonic() - t0) * 1000))
        db.bump_fetch_metric("ok")
    old = db.get_user(username)
    old_hash = old["payload_hash"] if old else None
    new_hash = db.upsert_user(username, data)
    return jsonify({"stored": True, "payload_hash": new_hash, "changed": old_hash != new_hash})


def _bg_fetch(username: str) -> None:
    """Background fetch + generator callback. Runs on _BG_POOL.

    Always notifies the generator on completion (including not_found and
    failure cases) so the generator can decide whether to enqueue a build,
    persist a not_found marker, or do nothing. Without the callback the
    generator would have to poll, which is exactly the design we're
    removing — the worker used to block on the synchronous /data call and
    time out on long fetches.
    """
    try:
        t0 = time.monotonic()
        try:
            data = github.fetch_github_data(username, token=config.GITHUB_PAT)
            if _is_github_not_found(data):
                data = {"error": "not_found"}
                analytics.record_fetch(username, 404, int((time.monotonic() - t0) * 1000))
                db.bump_fetch_metric("not_found")
            else:
                analytics.record_fetch(username, 200, int((time.monotonic() - t0) * 1000))
                db.bump_fetch_metric("ok")
            payload_hash = db.upsert_user(username, data)
            ok = True
        except Exception as e:
            analytics.record_fetch(username, 502, int((time.monotonic() - t0) * 1000))
            _record_fetch_failure(username, e)
            payload_hash = ""
            ok = False
        _notify_generator_data_ready(username, payload_hash, ok)
    finally:
        with _INFLIGHT_LOCK:
            _INFLIGHT.discard(username)


def _notify_generator_data_ready(username: str, payload_hash: str, ok: bool) -> None:
    if not config.GENERATOR_URL or not config.INTERNAL_TOKEN:
        return
    try:
        requests.post(
            f"{config.GENERATOR_URL}/internal/data-ready",
            headers={"X-Internal-Token": config.INTERNAL_TOKEN},
            json={"username": username, "payload_hash": payload_hash, "ok": ok},
            timeout=5,
        )
    except Exception:
        log.warning("data-ready callback to generator failed for %s", username, exc_info=True)


@app.route("/fetch-async", methods=["POST"])
@require_internal_token
def fetch_async():
    """Kick off a background GitHub fetch and return immediately.

    The generator calls this on enrollment so the user-perceived latency
    isn't bounded by GitHub's response time + the generator's HTTP
    timeout. When the fetch completes the fetcher posts back to
    /internal/data-ready on the generator, which is what enqueues the
    build job.
    """
    body = request.get_json(silent=True) or {}
    username = body.get("username")
    if not _valid_username(username):
        return jsonify({"error": "invalid_username"}), 400
    with _INFLIGHT_LOCK:
        if username in _INFLIGHT:
            return jsonify({"queued": True, "already_inflight": True}), 202
        _INFLIGHT.add(username)
    try:
        _BG_POOL.submit(_bg_fetch, username)
    except RuntimeError:
        # Pool was shut down (process exiting). Drop the in-flight marker
        # so a retry after restart isn't blocked by a stale entry.
        with _INFLIGHT_LOCK:
            _INFLIGHT.discard(username)
        return jsonify({"error": "shutting_down"}), 503
    return jsonify({"queued": True}), 202


@app.route("/avatar/<username>", methods=["GET"])
@require_internal_token
def avatar(username: str):
    # SSRF surface: we build https://github.com/<u>.png from path input. The
    # <username> Flask converter already refuses slashes, but allowlist the
    # shape anyway so any future change to the proxy path can't turn into a
    # URL-smuggling primitive.
    if not _valid_username(username):
        return jsonify({"error": "invalid_username"}), 400
    try:
        r = requests.get(
            f"https://github.com/{username}.png",
            timeout=config.API_TIMEOUT,
            allow_redirects=True,
        )
    except Exception:
        log.exception("avatar fetch failed for %s", username)
        return jsonify({"error": "avatar_unavailable"}), 502
    if r.status_code != 200:
        return jsonify({"error": "avatar unavailable"}), 404
    return Response(r.content, mimetype=r.headers.get("Content-Type", "image/png"))


def _is_github_not_found(data: dict) -> bool:
    user = data.get("user")
    if user is None:
        return True
    if isinstance(user, dict) and user.get("message") == "Not Found":
        return True
    # An error body (rate limit, abuse detection, anything else GitHub answers
    # with a bare {"message": ...}) carries no login. It is not user data and
    # must never be recorded as a successful fetch. github.py raises
    # GitHubTransientError before we get here in practice; this is the backstop.
    if isinstance(user, dict) and "login" not in user:
        return True
    return False


def _record_fetch_failure(username: str, exc: Exception) -> None:
    """Classify a failed fetch for metrics + logs. A transient failure (rate
    limit / 5xx / network) is the signal worth surfacing: it means we aborted
    and kept the last-good record instead of persisting zeros."""
    if isinstance(exc, github.GitHubTransientError):
        db.bump_fetch_metric("rate_limited")
        log.warning("github fetch transient failure for %s (kept last-good): %s", username, exc)
    else:
        db.bump_fetch_metric("error")
        log.exception("github fetch failed for %s", username)


def main():
    db.init_db()
    app.run(host="0.0.0.0", port=config.PORT)


if __name__ == "__main__":
    main()
