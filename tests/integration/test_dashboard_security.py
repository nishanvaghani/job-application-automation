"""Finding 1: other websites must not be able to drive the dashboard."""
import http.client

import pytest

JOB = "https://jobs.lever.co/acme/123"


@pytest.mark.parametrize("path,body", [
    ("/api/retry", {"urls": [JOB], "submit": "submit"}),
    ("/api/apply", {"keys": ["x"]}),
    ("/api/learned", {"action": "delete", "match": "x"}),
    ("/api/needs-you", {"action": "unguess", "key": "x"}),
    ("/api/records", {"kind": "visa", "action": "add", "fields": {"a": 1}}),
])
@pytest.mark.parametrize("headers", [
    {"Origin": "https://evil.example"},
    {"Origin": "null"},
    {"Origin": "https://evil.example", "Content-Type": "text/plain"},
    {"Content-Type": "text/plain"},
    {"Sec-Fetch-Site": "cross-site"},
    {"Host": "evil.example"},
])
def test_foreign_post_is_refused_and_changes_nothing(dash, path, body, headers):
    code, _ = dash.call(path, body, headers)
    assert code == 403
    assert dash.engine.status == {} and dash.engine.visa.list() == []


def test_origin_on_another_local_port_is_refused(dash):
    assert dash.call("/api/retry", {"urls": [JOB]}, {"Origin": "http://127.0.0.1:1"})[0] == 403


def test_bodyless_foreign_post_is_refused(dash):
    assert dash.call("/api/reality/refresh", None, {"Origin": "https://evil.example"}, "POST")[0] == 403


def test_reads_with_a_rebound_host_are_refused(dash):
    for path in ("/", "/api/learned", "/api/status"):
        assert dash.call(path, headers={"Host": "evil.example"})[0] == 403


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_the_dashboard_page_itself_still_works(dash, host):
    h = {"Host": f"{host}:{dash.port}", "Origin": f"http://{host}:{dash.port}",
         "Sec-Fetch-Site": "same-origin"}
    assert dash.call("/", headers={"Host": h["Host"]})[0] == 200
    assert dash.call("/api/retry", {"urls": [JOB], "submit": "dry"}, h) == (200, {"queued": 1})
    assert dash.call("/api/reality/refresh", None, h, "POST")[0] == 200


def test_restart_script_style_post_still_works(dash):
    assert dash.call("/api/retry", {"urls": [JOB]}) == (200, {"queued": 1})


def test_extension_still_works_from_its_own_origin(dash):
    h = {"Origin": "chrome-extension://abcdef", "Sec-Fetch-Site": "none", "X-Ext-Token": "test-token"}
    code, out = dash.call("/api/ext/answer_batch",
                          {"company": "Acme", "fields": [{"question": "Email", "field_type": "text"}]}, h)
    assert code == 200 and out["results"][0]["answer"] == "alex@example.com"
    h["X-Ext-Token"] = "wrong"
    assert dash.call("/api/ext/answer_batch", {"fields": []}, h)[0] == 401


def test_bad_content_length_does_not_kill_the_server(dash):
    c = http.client.HTTPConnection("127.0.0.1", dash.port, timeout=5)
    c.putrequest("POST", "/api/retry")
    c.putheader("Content-Type", "application/json")
    c.putheader("Content-Length", "abc")
    c.endheaders()
    assert c.getresponse().status == 400
    assert dash.call("/api/ext/ping")[0] == 200
