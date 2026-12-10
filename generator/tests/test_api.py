import os, tempfile, pytest
from unittest.mock import patch
from src import db as dbmod
from src import api as apimod
from src import config as cfg


@pytest.fixture
def client(monkeypatch):
    # No-op the kickoff so tests don't spawn background threads that
    # would try to reach the (unmocked) fetcher and race tempdir teardown.
    monkeypatch.setattr(apimod, "_kickoff_prefetch_async", lambda *_a, **_kw: None)
    # Same reason for the new async-fetch hook used by the OAuth callback.
    monkeypatch.setattr(apimod, "_request_fetch_async", lambda *_a, **_kw: None)
    with tempfile.TemporaryDirectory() as d:
        monkeypatch.setattr(dbmod, "SETTINGS_DB_PATH", os.path.join(d, "s.db"))
        monkeypatch.setattr(dbmod, "WIDGETS_DB_PATH", os.path.join(d, "w.db"))
        monkeypatch.setattr(dbmod, "ANALYTICS_DB_PATH", os.path.join(d, "a.db"))
        dbmod.init_dbs()
        # Configure OAuth fixture with allowed origins and insecure cookies for testing.
        monkeypatch.setattr(cfg, "ALLOWED_ORIGINS", ("https://gh-stats.com",))
        app = apimod.app
        app.config["TESTING"] = True
        app.config["SESSION_COOKIE_SECURE"] = False
        with app.test_client() as c:
            yield c
    # Clear rate limit state after each test to prevent pollution.
    apimod._rate_hits.clear()
    apimod._rate_hits_per_login.clear()


def test_health(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.get_json()["service"] == "generator"


def test_root_with_username_param_force_renders_grade_widget(client, monkeypatch):
    """`GET /?username=<u>` auto-enrolls and returns just the grade widget SVG,
    force-generated from fresh fetcher data. No composite, no other widgets."""
    from src.models import GradeData
    monkeypatch.setattr(
        "src.api.fetcher_client.get_data",
        lambda u: {"data": {"user": {}, "repos": [], "events": []}, "payload_hash": "h"},
    )
    monkeypatch.setattr(
        "src.api.processor.compute_grade",
        lambda *a, **kw: GradeData(grade="A", score=88.0, stats={}, tags=[]),
    )
    monkeypatch.setattr("src.api.render_grade_widget", lambda *a, **kw: "<svg id='grade'/>")
    r = client.get("/?username=alice")
    assert r.status_code == 200
    assert r.mimetype == "image/svg+xml"
    assert r.headers["X-Widget-Status"] == "ready"
    assert dbmod.get_settings("alice") is not None
    body = r.data.decode()
    assert "<svg" in body
    assert "composite" not in body


def test_api_with_username_param_also_works(client, monkeypatch):
    """Same shortcut is available at `/api/?username=<u>` so the /api prefix
    stays consistent for callers that expect it."""
    from src.models import GradeData
    monkeypatch.setattr(
        "src.api.fetcher_client.get_data",
        lambda u: {"data": {"user": {}, "repos": [], "events": []}, "payload_hash": "h"},
    )
    monkeypatch.setattr(
        "src.api.processor.compute_grade",
        lambda *a, **kw: GradeData(grade="A", score=88.0, stats={}, tags=[]),
    )
    monkeypatch.setattr("src.api.render_grade_widget", lambda *a, **kw: "<svg id='grade'/>")
    r = client.get("/api/?username=bob")
    assert r.status_code == 200
    assert r.mimetype == "image/svg+xml"
    assert r.headers["X-Widget-Status"] == "ready"


def test_root_without_username_serves_spa(client):
    """Plain `/` still returns the SPA (or the 'frontend not built' fallback
    in test, where static assets aren't bundled)."""
    r = client.get("/")
    # Either 200 (static built) or 503 (not built) — the important thing is we
    # don't accidentally route to the grade-widget handler.
    assert r.status_code in (200, 503)
    assert r.mimetype != "image/svg+xml"


def test_get_unknown_user_auto_enrolls_and_returns_building(client):
    """The SVG embed endpoint must kick off enrollment + prefetch on first
    hit — otherwise a README embed for a never-seen username would return
    'building' forever with nothing ever advancing the build."""
    r = client.get("/api/alice")
    assert r.status_code == 200
    assert r.headers["X-Widget-Status"] == "building"
    assert "Building" in r.data.decode()
    assert dbmod.get_settings("alice") is not None


def test_enrolled_but_not_generated_returns_building(client):
    """After enrollment (via /data) but before /generate is clicked the SVG
    endpoint returns a building placeholder."""
    dbmod.enroll("alice", {"theme": "dark"})
    r = client.get("/api/alice")
    assert r.headers["X-Widget-Status"] == "building"


def test_enrolled_user_with_built_widget_returns_ready(client):
    dbmod.enroll("alice", {"theme": "dark"})
    dbmod.put_widgets("alice", "h1", {"composite": "<svg>ready</svg>"})
    dbmod.point_current_widget("alice", "h1")
    r = client.get("/api/alice")
    assert r.status_code == 200
    assert r.headers["X-Widget-Status"] == "ready"
    assert b"ready" in r.data


def test_get_widget_is_case_insensitive(client):
    """GitHub usernames are case-insensitive, so records are stored under the
    canonical lowercase. A request for `/api/Alice` must resolve to the
    existing `alice` record instead of missing it and returning 'building'
    (or re-enrolling a duplicate)."""
    dbmod.enroll("alice", {"theme": "dark"})
    dbmod.put_widgets("alice", "h1", {"composite": "<svg>ready</svg>"})
    dbmod.point_current_widget("alice", "h1")
    r = client.get("/api/Alice")
    assert r.status_code == 200
    assert r.headers["X-Widget-Status"] == "ready"
    assert b"ready" in r.data


def test_get_widget_named_is_case_insensitive(client):
    dbmod.enroll("alice", {"theme": "dark"})
    dbmod.put_widgets("alice", "h1", {"grade": "<svg>gradesvg</svg>"})
    dbmod.point_current_widget("alice", "h1")
    r = client.get("/api/Alice/grade.svg")
    assert r.status_code == 200
    assert r.headers["X-Widget-Status"] == "ready"
    assert b"gradesvg" in r.data


def test_settings_get_is_case_insensitive(client):
    dbmod.enroll("alice", {"theme": "dark"})
    r = client.get("/api/Alice/settings")
    assert r.status_code == 200
    assert r.get_json()["settings"]["theme"] == "dark"


# ---- widget-first compat format: /api/<widget>/<username> ----------------
# Reversed shape (`/api/streak/<u>`) that people copy from other badge
# services. Must resolve to the named widget and auto-enroll/build on miss.


def test_widget_first_streak_alias_serves_streaks_widget(client):
    dbmod.enroll("alice", {"theme": "dark"})
    dbmod.put_widgets("alice", "h1", {"streaks": "<svg>streaksvg</svg>"})
    dbmod.point_current_widget("alice", "h1")
    r = client.get("/api/streak/alice")
    assert r.status_code == 200
    assert r.headers["X-Widget-Status"] == "ready"
    assert b"streaksvg" in r.data


def test_widget_first_canonical_name_serves_widget(client):
    dbmod.enroll("alice", {"theme": "dark"})
    dbmod.put_widgets("alice", "h1", {"grade": "<svg>gradesvg</svg>"})
    dbmod.point_current_widget("alice", "h1")
    r = client.get("/api/grade/alice")
    assert r.status_code == 200
    assert b"gradesvg" in r.data


def test_widget_first_unknown_user_auto_enrolls_and_builds(client):
    """The whole point: a never-seen user in widget-first form must queue a
    build instead of returning 404."""
    r = client.get("/api/streak/newcomer")
    assert r.status_code == 200
    assert r.headers["X-Widget-Status"] == "building"
    assert dbmod.get_settings("newcomer") is not None


def test_widget_first_is_case_insensitive(client):
    r = client.get("/api/streak/Newcomer")
    assert r.status_code == 200
    assert dbmod.get_settings("newcomer") is not None


def test_widget_first_unknown_widget_rejected(client):
    r = client.get("/api/boguswidget/alice")
    assert r.status_code == 400
    assert r.get_json()["error"] == "unknown_widget"


def test_widget_first_does_not_shadow_named_svg_route(client):
    """The native `/api/<u>/<widget>.svg` route must still win for .svg URLs."""
    dbmod.enroll("alice", {"theme": "dark"})
    dbmod.put_widgets("alice", "h1", {"grade": "<svg>namedsvg</svg>"})
    dbmod.point_current_widget("alice", "h1")
    r = client.get("/api/alice/grade.svg")
    assert r.status_code == 200
    assert b"namedsvg" in r.data


def test_widget_first_does_not_shadow_data_route(client):
    dbmod.enroll("alice", {"theme": "dark"})
    r = client.get("/api/alice/data")
    assert r.is_json  # data route returns JSON status, not an SVG


def test_settings_patch_enqueues_rebuild(client):
    dbmod.enroll("alice", {"theme": "dark"})
    with client.session_transaction() as s:
        s["gh_login"] = "alice"
    r = client.patch(
        "/api/alice/settings",
        json={"theme": "light"},
        headers={"Origin": "https://gh-stats.com"},
    )
    assert r.status_code == 200
    assert dbmod.get_settings("alice")["settings"]["theme"] == "light"


def test_settings_patch_without_origin_is_unauthorized(client):
    dbmod.enroll("alice", {"theme": "dark"})
    with client.session_transaction() as s:
        s["gh_login"] = "alice"
    r = client.patch("/api/alice/settings", json={"theme": "light"})
    assert r.status_code == 403
    # Settings must not be mutated when the origin check fails.
    assert dbmod.get_settings("alice")["settings"]["theme"] == "dark"


def test_patch_settings_without_session_is_401(client):
    dbmod.enroll("alice", {"theme": "dark"})
    r = client.patch("/api/alice/settings", json={"theme": "light"},
                     headers={"Origin": "https://gh-stats.com"})
    assert r.status_code == 401


def test_patch_settings_wrong_login_is_403(client):
    dbmod.enroll("alice", {"theme": "dark"})
    with client.session_transaction() as s:
        s["gh_login"] = "bob"
    r = client.patch("/api/alice/settings", json={"theme": "light"},
                     headers={"Origin": "https://gh-stats.com"})
    assert r.status_code == 403


def test_patch_settings_matching_login_succeeds(client):
    dbmod.enroll("alice", {"theme": "dark"})
    with client.session_transaction() as s:
        s["gh_login"] = "alice"
    r = client.patch("/api/alice/settings", json={"theme": "light"},
                     headers={"Origin": "https://gh-stats.com"})
    assert r.status_code == 200


def test_patch_settings_bad_origin_is_403(client):
    dbmod.enroll("alice", {"theme": "dark"})
    with client.session_transaction() as s:
        s["gh_login"] = "alice"
    r = client.patch("/api/alice/settings", json={"theme": "light"},
                     headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


def test_refresh_is_one_shot(client):
    dbmod.enroll("alice", {"theme": "dark"})
    with client.session_transaction() as s:
        s["gh_login"] = "alice"
    with patch("src.api.fetcher_client.force_fetch", return_value={"changed": True, "payload_hash": "x", "stored": True}):
        r1 = client.post("/api/alice/refresh", headers={"Origin": "https://gh-stats.com"})
        assert r1.status_code == 200
        r2 = client.post("/api/alice/refresh", headers={"Origin": "https://gh-stats.com"})
        assert r2.status_code == 409


def test_refresh_without_token_is_unauthorized(client):
    """Old test name; now tests without session but with proper Origin."""
    dbmod.enroll("alice", {"theme": "dark"})
    r = client.post("/api/alice/refresh", headers={"Origin": "https://gh-stats.com"})
    assert r.status_code == 401


def test_not_found_status_header(client):
    dbmod.enroll("ghost", {"theme": "dark"})
    dbmod.put_widgets("ghost", "not_found", {"composite": "<svg>404</svg>"})
    dbmod.point_current_widget("ghost", "not_found")
    r = client.get("/api/ghost")
    assert r.headers["X-Widget-Status"] == "not_found"


def test_generate_endpoint_renders_and_stores_svg(client):
    """POST /api/<u>/generate invokes the on-demand render path and caches
    the composite SVG for subsequent README embeds."""
    dbmod.enroll("alice", {"theme": "dark"})
    with client.session_transaction() as s:
        s["gh_login"] = "alice"
    with patch("src.worker.render_widgets_now",
               return_value={"composite": "<svg>r</svg>", "grade": "<svg>g</svg>"}):
        # Simulate the render path also updating current_widget so the
        # follow-up GET sees ready.
        def fake_render(username):
            dbmod.put_widgets(username, "h1", {"composite": "<svg>r</svg>"})
            dbmod.point_current_widget(username, "h1")
            return {"composite": "<svg>r</svg>"}
        with patch("src.worker.render_widgets_now", side_effect=fake_render):
            r = client.post("/api/alice/generate", headers={"Origin": "https://gh-stats.com"})
    assert r.status_code == 200
    body = r.get_json()
    assert body["status"] == "ready"
    assert body["composite_url"] == "/api/alice"
    r2 = client.get("/api/alice")
    assert r2.headers["X-Widget-Status"] == "ready"
    assert b"<svg>r</svg>" in r2.data


def test_generate_rate_limited_returns_503(client):
    """A spent GitHub quota surfaces as 503 github_rate_limited, not 502."""
    import requests
    dbmod.enroll("alice", {"theme": "dark"})
    with client.session_transaction() as s:
        s["gh_login"] = "alice"
    resp = requests.Response()
    resp.status_code = 503
    err = requests.HTTPError("503 Server Error", response=resp)
    with patch("src.worker.render_widgets_now", side_effect=err):
        r = client.post("/api/alice/generate", headers={"Origin": "https://gh-stats.com"})
    assert r.status_code == 503
    assert r.get_json() == {"error": "github_rate_limited"}


def test_generate_endpoint_rejects_unenrolled(client):
    """With OAuth, unenrolled means having a session but no profile."""
    with client.session_transaction() as s:
        s["gh_login"] = "bob"
    r = client.post("/api/bob/generate", headers={"Origin": "https://gh-stats.com"})
    assert r.status_code == 404


# ---- GET /api/<username>/data: precomputed widget data for client-side rendering ----
# Pure DB lookup — fetcher is never touched on the hot path.


def test_data_endpoint_enrolled_but_unbuilt_returns_building(client):
    dbmod.enroll("alice", {"theme": "dark"})
    r = client.get("/api/alice/data")
    assert r.status_code == 202
    assert r.get_json() == {"status": "building"}


def test_data_endpoint_returns_ready_after_build(client):
    dbmod.enroll("alice", {"theme": "dark"})
    sample = {"grade": {"grade": "A", "score": 80, "stats": {}, "tags": [], "breakdown": {}}}
    dbmod.put_widget_data("alice", "h1", sample)
    with dbmod._widgets_conn() as c:
        c.execute(
            """INSERT INTO current_widget(username, settings_hash, updated_at)
               VALUES ('alice', 'h1', '2026-04-18T00:00:00Z')
               ON CONFLICT(username) DO UPDATE SET settings_hash=excluded.settings_hash""")
        c.commit()
    r = client.get("/api/alice/data")
    assert r.status_code == 200
    body = r.get_json()
    assert body["status"] == "ready"
    assert body["data"] == sample


def test_data_endpoint_returns_not_found_for_unknown_github_user(client):
    dbmod.enroll("ghost", {"theme": "dark"})
    dbmod.put_widget_data("ghost", "not_found", {"not_found": True})
    with dbmod._widgets_conn() as c:
        c.execute(
            """INSERT INTO current_widget(username, settings_hash, updated_at)
               VALUES ('ghost', 'not_found', '2026-04-18T00:00:00Z')
               ON CONFLICT(username) DO UPDATE SET settings_hash=excluded.settings_hash""")
        c.commit()
    r = client.get("/api/ghost/data")
    assert r.status_code == 404
    assert r.get_json()["status"] == "not_found"


def test_generate_without_session_is_401(client):
    dbmod.enroll("alice", {"theme": "dark"})
    r = client.post("/api/alice/generate", headers={"Origin": "https://gh-stats.com"})
    assert r.status_code == 401


def test_generate_wrong_login_is_403(client):
    dbmod.enroll("alice", {"theme": "dark"})
    with client.session_transaction() as s:
        s["gh_login"] = "bob"
    r = client.post("/api/alice/generate", headers={"Origin": "https://gh-stats.com"})
    assert r.status_code == 403


def test_refresh_without_session_is_401(client):
    dbmod.enroll("alice", {"theme": "dark"})
    r = client.post("/api/alice/refresh", headers={"Origin": "https://gh-stats.com"})
    assert r.status_code == 401


def test_data_unknown_user_auto_enrolls_and_returns_building(client):
    """Visitor auto-enroll: typing someone else's username into the workshop
    search bar (which polls /data) must kick off the build pipeline, not
    sit forever on a 404. Daily-cap protected by ENROLLMENT_DAILY_CAP."""
    r = client.get("/api/testuser/data")
    assert r.status_code == 202
    assert r.get_json()["status"] == "building"
    # The user is now in `users` with a build queued, just like an OAuth
    # signup or the /?username=X shortcut would have done.
    assert dbmod.get_settings("testuser") is not None


def test_data_unknown_user_when_cap_reached_returns_429(client, monkeypatch):
    monkeypatch.setattr(cfg, "ENROLLMENT_DAILY_CAP", 0)
    r = client.get("/api/testuser/data")
    assert r.status_code == 429
    assert r.get_json()["status"] == "rate_limited"
    # No enrollment should have happened — cap is the abuse backstop.
    assert dbmod.get_settings("testuser") is None


def test_widget_with_no_output_does_not_reenqueue_forever(client):
    """`name` is drawn inside the composite and never persisted standalone, so
    its SVG is permanently absent. Once a build has landed, requesting it must
    NOT enqueue another build: every request doing so pins the worker and grows
    the prefetch queue without bound under load."""
    dbmod.enroll("alice", {"theme": "dark"})
    dbmod.put_widget_data("alice", "h1", {"some": "data"})
    dbmod.put_widgets("alice", "h1", {"composite": "<svg>ready</svg>"})
    dbmod.point_current_widget("alice", "h1")

    before = dbmod.pending_job_count()
    with patch("src.worker.render_composite_adhoc", return_value=None):
        for _ in range(5):
            r = client.get("/api/alice/name.svg")
            assert r.headers["X-Widget-Status"] == "empty"
    assert dbmod.pending_job_count() == before


def test_missing_widget_still_self_heals_when_no_build_landed(client):
    """The self-heal must survive: no widget_data means the build never
    completed, so one rebuild should still be queued."""
    dbmod.enroll("bob", {"theme": "dark"})
    # Drain the enrollment build without it ever persisting widget_data,
    # i.e. the permanently-failed build the self-heal exists for.
    job = dbmod.claim_next_job()
    dbmod.fail_job(job["id"], "boom", retry=False)
    assert dbmod.pending_job_count() == 0

    r = client.get("/api/bob/grade.svg")
    assert r.headers["X-Widget-Status"] == "building"
    assert dbmod.pending_job_count() == 1


def test_data_unknown_user_when_hourly_cap_reached_returns_429(client, monkeypatch):
    """The hourly burst guard is what protects the PAT during a launch spike:
    a day's budget arriving inside one hour would exhaust it."""
    monkeypatch.setattr(cfg, "ENROLLMENT_DAILY_CAP", 10_000)
    monkeypatch.setattr(cfg, "ENROLLMENT_HOURLY_CAP", 0)
    r = client.get("/api/testuser/data")
    assert r.status_code == 429
    assert r.get_json()["status"] == "rate_limited"
    assert dbmod.get_settings("testuser") is None


def test_data_unknown_user_enrolls_when_under_both_caps(client, monkeypatch):
    monkeypatch.setattr(cfg, "ENROLLMENT_DAILY_CAP", 10_000)
    monkeypatch.setattr(cfg, "ENROLLMENT_HOURLY_CAP", 10_000)
    r = client.get("/api/testuser/data")
    assert r.status_code == 202
    assert dbmod.get_settings("testuser") is not None


# ---- README snippet pasted without substituting the username ----


@pytest.mark.parametrize("name", ["YOUR_USERNAME", "your_username", "yourusername", "username"])
def test_unsubstituted_placeholder_returns_card_not_400(client, name):
    """The README snippet uses YOUR_USERNAME. People paste it as-is, which
    renders a broken image on their profile. Serve instructions instead."""
    r = client.get(f"/api/{name}")
    assert r.status_code == 200
    assert r.mimetype == "image/svg+xml"
    assert r.headers["X-Widget-Status"] == "unsubstituted"
    assert b"Replace YOUR_USERNAME" in r.data


# ---- /api/top-langs compat shim for upstream github-readme-stats URLs ----


def test_top_langs_requires_username_query_param(client):
    r = client.get("/api/top-langs")
    assert r.status_code == 400
    assert r.get_json()["error"] == "invalid_username"


def test_top_langs_rejects_invalid_username(client):
    r = client.get("/api/top-langs?username=../etc/passwd")
    assert r.status_code == 400


def test_top_langs_route_does_not_shadow_real_user_named_top(client):
    """Sanity: Flask matches the literal '/api/top-langs' route before
    falling through to '/api/<username>', but a user literally named
    'top' should still resolve via the variable route."""
    dbmod.enroll("top", {"theme": "dark"})
    dbmod.put_widgets("top", "h1", {"composite": "<svg>top</svg>"})
    dbmod.point_current_widget("top", "h1")
    r = client.get("/api/top")
    assert r.status_code == 200
    assert b"top" in r.data


def test_top_langs_serves_languages_widget_for_existing_user(client):
    """The shim's job is to map upstream's URL shape to this fork's
    languages widget. Cached SVG should come back unchanged."""
    dbmod.enroll("alice", {"theme": "dark"})
    dbmod.put_widgets("alice", "h1", {
        "composite": "<svg>composite</svg>",
        "languages": "<svg>langs</svg>",
    })
    dbmod.point_current_widget("alice", "h1")
    r = client.get("/api/top-langs?username=alice")
    assert r.status_code == 200
    assert r.headers.get("Content-Type", "").startswith("image/svg")
    assert b"langs" in r.data


def test_top_langs_auto_enrolls_unknown_user(client):
    """Visitor copy-pasting an upstream-style URL for a user we've never
    seen should kick off the build pipeline, same as /data does."""
    r = client.get("/api/top-langs?username=newcomer")
    assert r.status_code == 200  # placeholder SVG
    assert dbmod.get_settings("newcomer") is not None


def test_top_langs_when_cap_reached_returns_placeholder(client, monkeypatch):
    monkeypatch.setattr(cfg, "ENROLLMENT_DAILY_CAP", 0)
    r = client.get("/api/top-langs?username=newcomer")
    assert r.status_code == 200
    # Rate-limited placeholder, not enrolled.
    assert dbmod.get_settings("newcomer") is None


def test_top_langs_ignores_upstream_specific_query_params(client):
    """Upstream's layout/title_color/hide/langs_count/etc. params have
    no equivalent in this fork. The shim should not crash on them — it
    should just serve the cached widget and ignore the noise."""
    dbmod.enroll("alice", {"theme": "dark"})
    dbmod.put_widgets("alice", "h1", {"languages": "<svg>langs</svg>"})
    dbmod.point_current_widget("alice", "h1")
    r = client.get(
        "/api/top-langs?username=alice&layout=compact&hide_border=true"
        "&title_color=58C4DD&text_color=58C4DD&bg_color=00000000"
        "&langs_count=6&hide=html,css"
    )
    assert r.status_code == 200
    assert b"langs" in r.data


# ---- Trailing-slash tolerance -----------------------------------------------
# Flask's default strict_slashes turns `/api/top-langs/?username=X` — the exact
# shape upstream github-readme-stats prints (note the '/' before '?') — into a
# hard 404 with no redirect. Every /api route had the same latent bug: any
# copied URL carrying a stray trailing slash 404'd. These pin the lenient
# behavior so both forms resolve.


def test_top_langs_trailing_slash_before_query(client):
    """Upstream's canonical URL is `/api/top-langs/?username=X`. The trailing
    slash must not 404 — it's the single most common broken embed."""
    dbmod.enroll("alice", {"theme": "dark"})
    dbmod.put_widgets("alice", "h1", {"languages": "<svg>langs</svg>"})
    dbmod.point_current_widget("alice", "h1")
    r = client.get("/api/top-langs/?username=alice")
    assert r.status_code == 200
    assert b"langs" in r.data


def test_widget_first_trailing_slash(client):
    """`/api/streak/alice/` must resolve to the same widget as `/api/streak/alice`."""
    dbmod.enroll("alice", {"theme": "dark"})
    dbmod.put_widgets("alice", "h1", {"streaks": "<svg>streaksvg</svg>"})
    dbmod.point_current_widget("alice", "h1")
    r = client.get("/api/streak/alice/")
    assert r.status_code == 200
    assert b"streaksvg" in r.data


def test_composite_trailing_slash(client):
    """`/api/alice/` must resolve like `/api/alice`."""
    dbmod.enroll("alice", {"theme": "dark"})
    dbmod.put_widgets("alice", "h1", {"composite": "<svg>compositesvg</svg>"})
    dbmod.point_current_widget("alice", "h1")
    r = client.get("/api/alice/")
    assert r.status_code == 200
    assert b"compositesvg" in r.data


def test_enroll_endpoint_is_gone(client):
    r = client.post("/api/enroll", json={"username": "alice"},
                    headers={"Origin": "https://gh-stats.com"})
    assert r.status_code == 405


# ---- POST /internal/data-ready: callback from fetcher when an async fetch lands ----


def test_data_ready_requires_internal_token(client, monkeypatch):
    monkeypatch.setattr(cfg, "FETCHER_INTERNAL_TOKEN", "secret")
    r = client.post("/internal/data-ready", json={"username": "alice"})
    assert r.status_code == 401


def test_data_ready_enqueues_build_for_enrolled_user(client, monkeypatch):
    """The whole point of the async path: the build job appears in the queue
    after the fetcher has stored data, not before. Enrolling a user no
    longer adds a job, so /data-ready is the only thing that does."""
    monkeypatch.setattr(cfg, "FETCHER_INTERNAL_TOKEN", "secret")
    dbmod.enroll("alice", {"theme": "dark"}, enqueue_build=False)
    assert dbmod.pending_job_count() == 0

    r = client.post("/internal/data-ready",
                    headers={"X-Internal-Token": "secret"},
                    json={"username": "alice", "payload_hash": "h1", "ok": True})
    assert r.status_code == 200
    assert r.get_json()["queued"] is True
    assert dbmod.pending_job_count() == 1


def test_data_ready_ignores_unknown_user(client, monkeypatch):
    """If we get a callback for someone who hasn't enrolled here we must not
    create a job — the fetcher might be shared or the enrollment might
    have been deleted in between."""
    monkeypatch.setattr(cfg, "FETCHER_INTERNAL_TOKEN", "secret")
    r = client.post("/internal/data-ready",
                    headers={"X-Internal-Token": "secret"},
                    json={"username": "stranger", "payload_hash": "h1", "ok": True})
    assert r.status_code == 200
    assert r.get_json()["ignored"] is True
    assert dbmod.pending_job_count() == 0


def test_data_ready_does_not_enqueue_on_failed_fetch(client, monkeypatch):
    monkeypatch.setattr(cfg, "FETCHER_INTERNAL_TOKEN", "secret")
    dbmod.enroll("alice", {"theme": "dark"}, enqueue_build=False)
    r = client.post("/internal/data-ready",
                    headers={"X-Internal-Token": "secret"},
                    json={"username": "alice", "payload_hash": "", "ok": False})
    assert r.status_code == 200
    assert r.get_json()["ignored"] is True
    assert dbmod.pending_job_count() == 0


def test_data_ready_is_idempotent_when_build_already_pending(client, monkeypatch):
    """The OAuth callback now enqueues a build directly so the worker can
    make progress even if /internal/data-ready never arrives. When the
    callback DOES arrive after that, it must not queue a second build."""
    monkeypatch.setattr(cfg, "FETCHER_INTERNAL_TOKEN", "secret")
    dbmod.enroll("alice", {"theme": "dark"})  # default enqueue_build=True
    assert dbmod.pending_job_count() == 1

    r = client.post("/internal/data-ready",
                    headers={"X-Internal-Token": "secret"},
                    json={"username": "alice", "payload_hash": "h1", "ok": True})
    assert r.status_code == 200
    assert r.get_json()["ignored"] is True
    assert r.get_json()["reason"] == "already_queued"
    # Critically, no second build job — the worker would just process the
    # same widgets twice with no benefit.
    assert dbmod.pending_job_count() == 1


def test_query_override_triggers_adhoc_render_without_persisting(client):
    """GET /api/<u>?theme=... renders on-demand via worker.render_composite_adhoc
    and does not mutate the stored settings blob — this is the path visitors
    use to embed a customized widget of someone else's profile."""
    dbmod.enroll("alice", {"theme": "midnight"})
    dbmod.put_widgets("alice", "h1", {"composite": "<svg>cached</svg>"})
    dbmod.point_current_widget("alice", "h1")

    captured = {}

    def fake_adhoc(username, overrides, widget_name="composite"):
        captured["username"] = username
        captured["overrides"] = overrides
        captured["widget_name"] = widget_name
        return "<svg>adhoc</svg>"

    with patch("src.worker.render_composite_adhoc", side_effect=fake_adhoc):
        r = client.get("/api/alice?theme=onyx&widgets=name,grade")

    assert r.status_code == 200
    assert r.headers["X-Widget-Status"] == "ready"
    assert r.headers["Cache-Control"] == "public, max-age=300"
    assert b"<svg>adhoc</svg>" in r.data
    assert captured["username"] == "alice"
    assert captured["overrides"]["theme"] == "onyx"
    assert captured["overrides"]["enabled"] == ["name", "grade"]
    # Stored settings must remain untouched.
    assert dbmod.get_settings("alice")["settings"]["theme"] == "midnight"


def test_query_override_without_params_uses_cached_composite(client):
    """No query params → fast path serves the pre-rendered composite from
    widgets.db. Ad-hoc render must not be invoked."""
    dbmod.enroll("alice", {"theme": "midnight"})
    dbmod.put_widgets("alice", "h1", {"composite": "<svg>cached</svg>"})
    dbmod.point_current_widget("alice", "h1")

    with patch("src.worker.render_composite_adhoc") as adhoc:
        r = client.get("/api/alice")
        assert adhoc.call_count == 0

    assert r.status_code == 200
    assert r.headers["X-Widget-Status"] == "ready"
    assert b"<svg>cached</svg>" in r.data


def test_query_override_skips_adhoc_render_before_first_build(client):
    """With no build landed yet the fetcher likely has no data, so an ad hoc
    render would start a GitHub fetch per request. Serve the building
    placeholder instead."""
    dbmod.enroll("alice", {"theme": "midnight"})

    with patch("src.worker.render_composite_adhoc") as adhoc:
        r = client.get("/api/alice?theme=onyx&widgets=name,grade")
        assert adhoc.call_count == 0

    assert r.status_code == 200
    assert r.headers["X-Widget-Status"] == "building"


def test_query_override_ignores_unknown_params(client):
    """Keys not in the allow-list are dropped by sanitize_settings_query so
    bogus query strings don't trigger the expensive ad-hoc path."""
    dbmod.enroll("alice", {"theme": "midnight"})
    dbmod.put_widgets("alice", "h1", {"composite": "<svg>cached</svg>"})
    dbmod.point_current_widget("alice", "h1")

    with patch("src.worker.render_composite_adhoc") as adhoc:
        r = client.get("/api/alice?nonsense=1&t=12345")
        assert adhoc.call_count == 0

    assert b"<svg>cached</svg>" in r.data


# ---- ?theme= on the single-widget routes and the compat shims --------------
# READMEs migrating off upstream github-readme-stats carry `&theme=` in the
# URL. Dropping it silently renders the profile in the wrong colors, which
# reads as the product being broken.

_THEME_PAYLOAD = {"user": {"login": "alice"}, "repos": [], "events": [],
                  "commits": [], "total_commits": 0, "recent_commits": 0,
                  "total_prs": 0, "collaborators_data": [], "avatar_b64": ""}


def test_named_widget_honors_theme_query_param(client):
    """`/api/<u>/grade.svg?theme=X` must render in X, not in the owner's
    stored theme, and must not persist anything."""
    dbmod.enroll("alice", {"theme": "midnight", "enabled": ["grade"]})
    dbmod.put_widget_data("alice", "h1", {"some": "data"})
    dbmod.put_widgets("alice", "h1", {"grade": "<svg>cached</svg>"})
    dbmod.point_current_widget("alice", "h1")

    with patch("src.worker.fetcher_client.get_data",
               return_value={"data": _THEME_PAYLOAD, "payload_hash": "h"}):
        paper = client.get("/api/alice/grade.svg?theme=paper")
        onyx = client.get("/api/alice/grade.svg?theme=onyx")

    assert paper.status_code == 200 and onyx.status_code == 200
    assert paper.data != onyx.data
    assert b"#f5f0eb" in paper.data   # paper card_bg
    assert b"#18181b" in onyx.data    # onyx card_bg
    assert paper.headers["X-Widget-Status"] == "ready"
    assert paper.headers["Cache-Control"] == "public, max-age=300"
    assert dbmod.get_settings("alice")["settings"]["theme"] == "midnight"
    assert dbmod.get_current_widget("alice", "grade") == "<svg>cached</svg>"


def test_named_widget_without_theme_serves_cached_svg(client):
    """No overrides → unchanged fast path: cached SVG, hour-long cache."""
    dbmod.enroll("alice", {"theme": "midnight"})
    dbmod.put_widgets("alice", "h1", {"grade": "<svg>cached</svg>"})
    dbmod.point_current_widget("alice", "h1")

    with patch("src.worker.render_composite_adhoc") as adhoc:
        r = client.get("/api/alice/grade.svg")
        assert adhoc.call_count == 0

    assert b"<svg>cached</svg>" in r.data
    assert r.headers["Cache-Control"] == "public, max-age=3600"


def test_compat_shims_honor_theme_query_param(client):
    """Both upstream-shaped shims route through the same override path."""
    dbmod.enroll("alice", {"theme": "midnight"})
    dbmod.put_widgets("alice", "h1", {"languages": "<svg>langs</svg>",
                                      "streaks": "<svg>streak</svg>"})
    dbmod.point_current_widget("alice", "h1")

    calls = []

    def fake_adhoc(username, overrides, widget_name="composite"):
        calls.append((username, overrides, widget_name))
        return f"<svg>{widget_name}-{overrides['theme']}</svg>"

    with patch("src.worker.render_composite_adhoc", side_effect=fake_adhoc):
        langs = client.get("/api/top-langs?username=alice&theme=paper")
        streak = client.get("/api/streak/alice?theme=onyx")

    assert b"languages-paper" in langs.data
    assert b"streaks-onyx" in streak.data
    assert [c[2] for c in calls] == ["languages", "streaks"]


def test_username_shim_honors_theme_query_param(client, monkeypatch):
    """`/api?username=X&theme=Y` renders the grade widget per request, so the
    override applies directly to the theme it renders with."""
    monkeypatch.setattr(
        "src.api.fetcher_client.get_data",
        lambda u: {"data": _THEME_PAYLOAD, "payload_hash": "h"},
    )
    monkeypatch.setattr("src.api.render_grade_widget",
                        lambda grade, theme, **kw: f"<svg>{theme}</svg>")
    dbmod.enroll("alice", {"theme": "midnight"})

    assert b"<svg>paper</svg>" in client.get("/api?username=alice&theme=paper").data
    assert b"<svg>onyx</svg>" in client.get("/?username=alice&theme=onyx").data
    # Unknown theme falls back to the stored one rather than erroring.
    assert b"<svg>midnight</svg>" in client.get("/api?username=alice&theme=bogus").data


def test_invalid_theme_falls_back_to_cached_widget(client):
    """An unknown or malformed theme is dropped by sanitize_settings_query:
    no ad-hoc render, no injection, still a 200 with the default rendering."""
    dbmod.enroll("alice", {"theme": "midnight"})
    dbmod.put_widgets("alice", "h1", {"grade": "<svg>cached</svg>",
                                      "languages": "<svg>langs</svg>"})
    dbmod.point_current_widget("alice", "h1")

    with patch("src.worker.render_composite_adhoc") as adhoc:
        r = client.get("/api/alice/grade.svg?theme=<script>evil</script>")
        shim = client.get("/api/top-langs?username=alice&theme=../../etc/passwd")
        assert adhoc.call_count == 0

    assert r.status_code == 200
    assert b"<svg>cached</svg>" in r.data
    assert b"evil" not in r.data
    assert shim.status_code == 200
    assert b"<svg>langs</svg>" in shim.data


def test_per_login_mutate_rate_limit(client, monkeypatch):
    """Per-login rate limit on mutate routes allows up to MAX requests,
    then rejects with 429."""
    monkeypatch.setattr(cfg, "RATE_LIMIT_MUTATE_PER_LOGIN_MAX", 2)
    monkeypatch.setattr(cfg, "RATE_LIMIT_MUTATE_PER_LOGIN_WINDOW", 60)
    dbmod.enroll("alice", {"theme": "dark"})
    with client.session_transaction() as s:
        s["gh_login"] = "alice"
    h = {"Origin": "https://gh-stats.com"}
    # First two requests should succeed.
    r1 = client.patch("/api/alice/settings", json={}, headers=h)
    assert r1.status_code == 200
    r2 = client.patch("/api/alice/settings", json={}, headers=h)
    assert r2.status_code == 200
    # Third request should be rate-limited.
    r3 = client.patch("/api/alice/settings", json={}, headers=h)
    assert r3.status_code == 429


def test_internal_analytics_events_requires_token(client, monkeypatch):
    monkeypatch.setattr(cfg, "FETCHER_INTERNAL_TOKEN", "secret")
    r = client.post("/internal/analytics/events", json={"events": []})
    assert r.status_code == 401


def test_internal_analytics_events_ingests(client, monkeypatch):
    from src import analytics
    monkeypatch.setattr(cfg, "FETCHER_INTERNAL_TOKEN", "secret")
    analytics._reset_for_tests()
    body = {
        "events": [
            {"ts": 1700000000, "service": "edge", "kind": "request",
             "username": "alice", "endpoint": "/<u>", "widget": "composite",
             "status": 200, "latency_ms": 12, "cache_hit": 1}
        ]
    }
    r = client.post("/internal/analytics/events",
                    headers={"X-Internal-Token": "secret"},
                    json=body)
    assert r.status_code == 200
    assert r.get_json()["ingested"] == 1


def _basic(user="admin", pw="pw"):
    import base64
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}


def test_dev_summary_requires_auth(client, monkeypatch):
    monkeypatch.setattr(cfg, "DEV_DASHBOARD_USER", "admin")
    monkeypatch.setattr(cfg, "DEV_DASHBOARD_PASSWORD", "pw")
    r = client.get("/api/dev/summary")
    assert r.status_code == 401


def test_dev_summary_returns_shape(client, monkeypatch):
    from src import analytics
    monkeypatch.setattr(cfg, "DEV_DASHBOARD_USER", "admin")
    monkeypatch.setattr(cfg, "DEV_DASHBOARD_PASSWORD", "pw")
    analytics._reset_for_tests()
    import time as _time
    analytics.ingest_batch([
        {"ts": int(_time.time()) - 60, "service": "edge", "kind": "request",
         "username": "alice", "endpoint": "/<u>", "widget": "composite",
         "status": 200, "latency_ms": 11, "cache_hit": 1},
    ])
    r = client.get("/api/dev/summary", headers=_basic())
    assert r.status_code == 200
    body = r.get_json()
    for key in ("requests_7d", "active_users_7d", "p50_ms", "p95_ms",
                "renders_7d", "avg_render_ms", "daily_requests"):
        assert key in body
    assert len(body["daily_requests"]) == 7


def test_dev_users_endpoint(client, monkeypatch):
    from src import analytics
    monkeypatch.setattr(cfg, "DEV_DASHBOARD_USER", "admin")
    monkeypatch.setattr(cfg, "DEV_DASHBOARD_PASSWORD", "pw")
    analytics._reset_for_tests()
    import time as _time
    analytics.ingest_batch([
        {"ts": int(_time.time()) - 60, "service": "edge", "kind": "request",
         "username": "alice", "endpoint": "/<u>", "widget": "composite",
         "status": 200, "latency_ms": 11, "cache_hit": 1},
    ])
    r = client.get("/api/dev/users", headers=_basic())
    assert r.status_code == 200
    rows = r.get_json()
    assert any(u["username"] == "alice" for u in rows)


def test_dev_latency_and_health(client, monkeypatch):
    monkeypatch.setattr(cfg, "DEV_DASHBOARD_USER", "admin")
    monkeypatch.setattr(cfg, "DEV_DASHBOARD_PASSWORD", "pw")
    r = client.get("/api/dev/latency", headers=_basic())
    assert r.status_code == 200
    assert isinstance(r.get_json(), list)
    r2 = client.get("/api/dev/health", headers=_basic())
    assert r2.status_code == 200
    body = r2.get_json()
    for key in ("edge_cache_hit_rate", "fetcher_error_rate",
                "events_dropped_24h"):
        assert key in body


def test_dev_page_requires_basic_auth(client, monkeypatch):
    """The /dev page itself must 401 without credentials so the browser pops
    the native Basic-Auth prompt before any HTML loads. Without this gate
    the SPA bundle serves unauthenticated and the dashboard shell renders
    before the XHR 401 lands."""
    monkeypatch.setattr(cfg, "DEV_DASHBOARD_USER", "admin")
    monkeypatch.setattr(cfg, "DEV_DASHBOARD_PASSWORD", "pw")
    r = client.get("/dev")
    assert r.status_code == 401
    assert r.headers.get("WWW-Authenticate", "").startswith("Basic")


def test_dev_page_503_when_dashboard_disabled(client, monkeypatch):
    monkeypatch.setattr(cfg, "DEV_DASHBOARD_USER", "")
    monkeypatch.setattr(cfg, "DEV_DASHBOARD_PASSWORD", "")
    r = client.get("/dev")
    assert r.status_code == 503


def test_dev_page_serves_html_with_good_creds(client, monkeypatch, tmp_path):
    """With valid Basic credentials, /dev should return whatever index.html
    contains (or 503 if the frontend isn't built — both branches mean we
    passed the auth gate)."""
    monkeypatch.setattr(cfg, "DEV_DASHBOARD_USER", "admin")
    monkeypatch.setattr(cfg, "DEV_DASHBOARD_PASSWORD", "pw")
    r = client.get("/dev", headers=_basic())
    # 200 if the bundle is on disk, 503 otherwise — both prove auth passed.
    assert r.status_code in (200, 503)


def test_get_widget_records_request_event(client, monkeypatch):
    """Hitting /api/<u> must emit one analytics 'request' event so the
    dashboard's req_7d/top_endpoint/avg_latency columns actually populate
    in deployments without an edge in front."""
    from src import analytics
    analytics._reset_for_tests()
    monkeypatch.setattr(dbmod, "enroll", lambda *a, **kw: {"job_id": None})
    # Enroll the user so /api/<u> serves a placeholder rather than 4xx;
    # status doesn't matter — we only care that an event is recorded.
    dbmod.enroll("alice", {"theme": "dark", "enabled": ["grade"], "widget_order": ["grade"]})
    client.get("/api/alice")
    # Drain the in-memory queue (the daemon flush thread isn't running in tests)
    analytics.ingest_batch(analytics._drain_queue())
    with dbmod.analytics_conn() as c:
        rows = c.execute(
            "SELECT username, widget, endpoint, kind FROM events WHERE kind='request'"
        ).fetchall()
    assert any(
        r["username"] == "alice" and r["widget"] == "composite"
        and r["endpoint"] == "/api/<u>"
        for r in rows
    )


def test_get_widget_named_records_endpoint_template(client, monkeypatch):
    from src import analytics
    analytics._reset_for_tests()
    dbmod.enroll("bob", {"theme": "dark", "enabled": ["grade"], "widget_order": ["grade"]})
    client.get("/api/bob/grade.svg")
    analytics.ingest_batch(analytics._drain_queue())
    with dbmod.analytics_conn() as c:
        rows = c.execute(
            "SELECT username, widget, endpoint FROM events WHERE kind='request'"
        ).fetchall()
    assert any(
        r["username"] == "bob" and r["widget"] == "grade"
        and r["endpoint"] == "/api/<u>/<widget>.svg"
        for r in rows
    )


def test_get_user_data_records_request_event(client, monkeypatch):
    from src import analytics
    analytics._reset_for_tests()
    dbmod.enroll("carol", {"theme": "dark", "enabled": ["grade"], "widget_order": ["grade"]})
    client.get("/api/carol/data")
    analytics.ingest_batch(analytics._drain_queue())
    with dbmod.analytics_conn() as c:
        rows = c.execute(
            "SELECT username, widget, endpoint FROM events WHERE kind='request'"
        ).fetchall()
    assert any(
        r["username"] == "carol" and r["widget"] == "data"
        and r["endpoint"] == "/api/<u>/data"
        for r in rows
    )


def test_oauth_redirect_uri_is_https_in_production(client, monkeypatch):
    """GitHub matches redirect_uri against the registered callback character for
    character. The tunnel can leave X-Forwarded-Proto unset, which made the app
    send http:// and GitHub reject every sign-in with "The redirect_uri is not
    associated with this application". Only a local dev host may be plaintext."""
    monkeypatch.setattr(cfg, "GITHUB_OAUTH_REDIRECT_URI", "")
    r = client.get("/api/auth/github/login?next=/",
                   headers={"Host": "gh-stats.com"})
    assert r.status_code == 302
    loc = r.headers["Location"]
    assert "redirect_uri=https%3A%2F%2Fgh-stats.com%2Fapi%2Fauth%2Fgithub%2Fcallback" in loc, loc
    assert "http%3A%2F%2Fgh-stats.com" not in loc


def test_oauth_redirect_uri_stays_http_on_localhost(client, monkeypatch):
    """Local development must keep working over plain http."""
    monkeypatch.setattr(cfg, "GITHUB_OAUTH_REDIRECT_URI", "")
    r = client.get("/api/auth/github/login?next=/",
                   headers={"Host": "localhost:5002"})
    assert r.status_code == 302
    assert "redirect_uri=http%3A%2F%2Flocalhost%3A5002" in r.headers["Location"]


def _built_without(username, widget):
    """A finished build whose composite exists but `widget` has no SVG."""
    dbmod.enroll(username, {"theme": "dark"})
    dbmod.put_widgets(username, "h1", {"composite": "<svg>composite</svg>"})
    dbmod.put_widget_data(username, "h1", {"some": "data"})
    dbmod.point_current_widget(username, "h1")


def test_disabled_section_renders_on_demand(client):
    """A section the owner turned off has no stored SVG after the build.
    Its standalone URL renders it on demand instead of 'Building' forever."""
    _built_without("alice", "focus")
    with patch("src.worker.render_composite_adhoc", return_value="<svg>focus</svg>") as adhoc:
        r = client.get("/api/alice/focus.svg")
    assert r.status_code == 200
    assert r.headers["X-Widget-Status"] == "ready"
    assert b"focus" in r.data
    adhoc.assert_called_once_with("alice", {}, "focus")


def test_section_with_nothing_to_draw_says_so(client):
    """No collaborators (or no achievements) means nothing to render. The
    standalone URL says so instead of showing 'Building' forever."""
    _built_without("alice", "collaborators")
    before = dbmod.pending_job_count()
    with patch("src.worker.render_composite_adhoc", return_value=None):
        r = client.get("/api/alice/collaborators.svg")
    assert r.status_code == 200
    assert r.headers["X-Widget-Status"] == "empty"
    assert b"Building" not in r.data
    assert b"Nothing to show" in r.data
    assert dbmod.pending_job_count() == before
