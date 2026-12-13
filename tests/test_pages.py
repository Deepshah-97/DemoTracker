import httpx
from fastapi.testclient import TestClient

from app import db
from app.agent_models import TASK_STATUSES
from app.main import create_app

from .conftest import make_settings, task_json


def test_all_statuses_render(dash, agent_mock):
    tasks = [task_json(f"tsk_{s}", s, external_id=f"EXT-{s}") for s in TASK_STATUSES]
    tasks.append(task_json("tsk_paused", "waiting", paused=True, external_id="EXT-paused"))
    tasks.append(task_json("tsk_more", "followed_up", followup_count=1, max_followups=3, external_id="EXT-more"))
    agent_mock.get("/v1/tasks").respond(json={"data": tasks, "next_cursor": None})
    dash.post("/refresh", {"back": "/tasks"})
    html = dash.c.get("/tasks").text
    for s in TASK_STATUSES:
        assert f"EXT-{s}" in html
    assert "Finished" in html and "In progress" in html
    assert "Paused" in html
    assert "more follow-ups possible" in html


def test_home_shows_drafts_inline_and_old_urls_still_work(dash, agent_mock):
    agent_mock.get("/v1/drafts").respond(
        json={"data": [{"id": "drf_9", "task_id": "tsk_1", "sequence_number": 1, "subject": "Re: Demo", "body": "Hi"}]}
    )
    for url in ("/", "/tasks", "/drafts"):
        html = dash.c.get(url).text
        assert "Needs your approval" in html
        assert 'action="/drafts/drf_9/approve"' in html


def test_task_page_has_one_primary_next_step(dash, agent_mock):
    html = dash.c.get("/tasks/tsk_1").text
    assert "Next step" in html and "Run check now" in html
    assert html.count("btn btn-primary") == 1  # only the single next step; header "+ New task" uses btn-light


def test_draft_pending_task_page_shows_the_draft(dash, agent_mock):
    agent_mock.get("/v1/tasks/tsk_1").respond(json=task_json(status="draft_pending"))
    agent_mock.get("/v1/drafts").respond(
        json={"data": [{"id": "drf_9", "task_id": "tsk_1", "sequence_number": 1, "subject": "Re: Demo", "body": "Hi"}]}
    )
    html = dash.c.get("/tasks/tsk_1").text
    assert 'action="/drafts/drf_9/approve"' in html
    assert 'name="back" value="/tasks/tsk_1"' in html


def test_pagination_followed_on_refresh(dash, agent_mock):
    def pages(request):
        if request.url.params.get("cursor") == "p2":
            return httpx.Response(200, json={"data": [task_json("tsk_b")], "next_cursor": None})
        return httpx.Response(200, json={"data": [task_json("tsk_a")], "next_cursor": "p2"})

    agent_mock.get("/v1/tasks").mock(side_effect=pages)
    dash.post("/refresh", {"back": "/tasks"})
    ids = {c.agent_task_id for c in db.list_cards()}
    assert ids == {"tsk_a", "tsk_b"}


def test_missed_webhook_recovered_on_refresh(dash, agent_mock):
    agent_mock.get("/v1/tasks").respond(json={"data": [task_json(status="replied")], "next_cursor": None})
    dash.post("/refresh", {"back": "/tasks"})
    with db.session() as s:
        assert s.get(db.TaskCard, "tsk_1").status == "replied"


def test_agent_down_shows_banner_and_keeps_cache(dash, agent_mock):
    agent_mock.get("/v1/tasks").mock(side_effect=httpx.ConnectError("refused"))
    agent_mock.get("/v1/tasks/tsk_1").mock(side_effect=httpx.ConnectError("refused"))
    r = dash.post("/refresh", {"back": "/tasks"})
    assert "Agent unavailable" in r.text
    assert "Priya Shah" in r.text  # cached card still shown
    r = dash.c.get("/tasks/tsk_1")
    assert r.status_code == 200 and "Showing the cached card" in r.text


def test_agent_5xx_and_auth_errors_shown(dash, agent_mock):
    agent_mock.get("/v1/drafts").respond(503)
    assert "unreachable" in dash.c.get("/drafts").text
    agent_mock.get("/v1/users").respond(403, json={"error": {"code": "forbidden", "message": "not your users"}})
    r = dash.c.get("/team")
    assert "refused this request (403)" in r.text and "not your users" in r.text


def test_agent_unreachable_at_startup_does_not_crash(agent_mock):
    agent_mock.get("/v1/health").mock(side_effect=httpx.ConnectError("refused"))
    agent_mock.get("/v1/tasks").mock(side_effect=httpx.ConnectError("refused"))
    with TestClient(create_app(make_settings())) as c:
        from .conftest import Dash

        d = Dash(c)
        d.login()
        assert "Agent unavailable" in c.get("/").text


def test_live_mode_without_test_mode_explains_timing(agent_mock):
    agent_mock.get("/v1/health").respond(json={"status": "ok", "test_mode": False})
    run = agent_mock.post("/v1/tasks/tsk_1/run").respond(202, json={"task_id": "tsk_1", "accepted": True})
    agent_mock.get("/v1/tasks/tsk_1").respond(json=task_json())
    with TestClient(create_app(make_settings())) as c:
        from .conftest import Dash

        d = Dash(c)
        d.login()
        r = d.post("/demo-mode", {"back": "/"})
        assert "Live: demo timing disabled" in r.text
        assert "TEST_MODE is off" in r.text
        r = d.post("/tasks/tsk_1/run", {"idem": "run-live-key-01"})
        assert run.called and "normal business-day timing" in r.text


def test_test_live_mode_label(dash):
    assert "Test-live" in dash.c.get("/").text


def test_team_connect_redirects_only_to_https(dash, agent_mock):
    agent_mock.get("/v1/users/usr_1/connect").respond(
        json={"url": "https://accounts.google.com/o/oauth2?x", "expires_at": "2026-10-29T12:00:00Z"}
    )
    r = dash.post("/team/usr_1/connect", follow_redirects=False)
    assert r.headers["location"].startswith("https://accounts.google.com/")
    agent_mock.get("/v1/users/usr_1/connect").respond(
        json={"url": "javascript:alert(1)", "expires_at": "2026-10-29T12:00:00Z"}
    )
    r = dash.post("/team/usr_1/connect", follow_redirects=False)
    assert r.headers["location"] == "/team"


def test_thread_picker_falls_back_when_endpoint_missing(dash, agent_mock):
    agent_mock.get("/v1/users/usr_1/threads").respond(404, json={"error": {"code": "not_found", "message": "x"}})
    r = dash.c.get("/partials/threads", params={"owner_email": "sender@company.test", "client_email": "p@client.test"})
    assert "Paste a thread ID" in r.text


def test_repeated_cursor_does_not_loop_forever(dash, agent_mock):
    agent_mock.get("/v1/tasks").respond(json={"data": [task_json("tsk_a")], "next_cursor": "same"})
    r = dash.post("/refresh", {"back": "/tasks"})
    assert "repeated pagination cursor" in r.text


def test_paused_task_with_pending_draft_can_resume(dash, agent_mock):
    agent_mock.get("/v1/tasks/tsk_1").respond(json=task_json(status="draft_pending", paused=True))
    html = dash.c.get("/tasks/tsk_1").text
    assert 'action="/tasks/tsk_1/resume"' in html


def test_streamed_event_renders_plain_label(dash):
    from app.main import templates

    # The SSE stream renders this partial without render(), so labels must be a template global.
    row = db.WebhookEventRow(seq=1, event_id="e", event="followup.sent", payload="{}")
    html = templates.env.get_template("partials/event.html").render(e=row, mock=False)
    assert "Follow-up sent" in html


def test_empty_dashboard_invites_first_task(agent_mock):
    agent_mock.get("/v1/tasks").respond(json={"data": [], "next_cursor": None})
    with TestClient(create_app(make_settings())) as c:
        from .conftest import Dash

        Dash(c).login()
        html = c.get("/").text
        assert "Create your first task" in html
        assert "is-current" in html


def test_home_stat_tiles_count_drafts(dash, agent_mock):
    agent_mock.get("/v1/drafts").respond(
        json={"data": [{"id": "drf_9", "task_id": "tsk_1", "sequence_number": 1, "subject": "Re: Demo", "body": "Hi"}]}
    )
    html = dash.c.get("/").text
    assert 'data-count="1"' in html and "1 draft waiting for you" in html


def test_disconnected_gmail_shows_reconnect_banner(dash, agent_mock):
    agent_mock.get("/v1/users").respond(
        json={
            "data": [
                {
                    "id": "usr_1",
                    "email": "sender@company.test",
                    "name": "Sam Sender",
                    "gmail_connected": False,
                    "gmail_status": "disconnected",
                }
            ]
        }
    )
    html = dash.c.get("/").text
    assert "Gmail needs reconnecting" in html and 'action="/team/usr_1/connect"' in html


def test_revoked_gmail_error_is_explained(dash, agent_mock):
    agent_mock.get("/v1/users/usr_1/threads").respond(
        409, json={"error": {"code": "gmail_disconnected", "message": "Gmail access was revoked; reconnect"}}
    )
    r = dash.c.get("/partials/threads", params={"owner_email": "sender@company.test", "client_email": "p@client.test"})
    assert "Reconnect Gmail" in r.text and "Agent said" not in r.text


def test_never_connected_gmail_is_not_called_revoked(dash, agent_mock):
    agent_mock.get("/v1/users").respond(
        json={"data": [{"id": "usr_2", "email": "a@company.test", "name": "Alex", "gmail_status": "never_connected"}]}
    )
    assert "Gmail needs reconnecting" not in dash.c.get("/").text


def test_blank_client_name_still_renders(dash, agent_mock):
    agent_mock.get("/v1/tasks").respond(
        json={"data": [task_json(client={"name": "   ", "email": "x@client.test"})], "next_cursor": None}
    )
    dash.post("/refresh", {"back": "/"})
    assert dash.c.get("/").status_code == 200


def test_thread_picker_only_searches_the_clients_emails(dash, agent_mock):
    route = agent_mock.get("/v1/users/usr_1/threads").respond(
        json={"data": [{"thread_id": "t1", "subject": "Demo recap", "last_sender": "p@client.test"}]}
    )
    r = dash.c.get("/partials/threads", params={"owner_email": "sender@company.test"})
    assert not route.called and "Type the client's email" in r.text
    r = dash.c.get("/partials/threads", params={"owner_email": "sender@company.test", "client_email": "p@client.test"})
    assert route.calls[0].request.url.params["q"] == "(from:p@client.test OR to:p@client.test)"
    assert "Demo recap" in r.text and "Find it automatically" in r.text


def test_create_task_uses_picked_thread(dash, agent_mock):
    import json

    from .test_actions import CREATE_FORM

    route = agent_mock.post("/v1/tasks").respond(201, json=task_json("tsk_9"))
    dash.post("/tasks", CREATE_FORM | {"thread_pick": "t1", "idem": "create-key-thread1"}, follow_redirects=False)
    assert json.loads(route.calls[0].request.content)["gmail_thread_id"] == "t1"
