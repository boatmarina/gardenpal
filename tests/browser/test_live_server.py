"""The live test server's in-flight counter, which browser-test teardown waits on."""

from tests.browser.conftest import _InFlight


def _app(environ, start_response):
    start_response("200 OK", [("Content-Type", "text/plain")])
    return [b"hello", b" world"]


def test_request_counts_as_finished_once_its_body_is_sent_even_without_close():
    # werkzeug skips close() when the browser has already disconnected.
    counter = _InFlight(_app)
    body = counter({"PATH_INFO": "/auth/login"}, lambda *a: None)
    assert counter.count == 1 and counter.open == ["/auth/login"]
    assert b"".join(body) == b"hello world"
    assert counter.count == 0 and counter.open == []
    assert counter.wait_idle(timeout=0.1)


def test_close_after_sending_does_not_count_twice():
    counter = _InFlight(_app)
    body = counter({"PATH_INFO": "/"}, lambda *a: None)
    list(body)
    body.close()
    assert counter.count == 0


def test_close_without_sending_still_finishes():
    counter = _InFlight(_app)
    body = counter({"PATH_INFO": "/"}, lambda *a: None)
    body.close()
    assert counter.count == 0 and counter.open == []
