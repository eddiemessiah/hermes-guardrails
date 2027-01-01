"""Regression: the authenticated Stripe request must never follow a redirect."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from hg_core.backends import BackendError, StripeTestBackend


class _Recorder:
    def __init__(self):
        self.requests = []


def _serve(handler_factory):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_factory)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


@pytest.fixture
def redirect_pair():
    """First server answers every request with a redirect to the second server."""
    second = _Recorder()
    first = _Recorder()

    class Second(BaseHTTPRequestHandler):
        def _record(self):
            length = int(self.headers.get("Content-Length") or 0)
            second.requests.append({
                "method": self.command,
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "body": self.rfile.read(length) if length else b"",
            })
            body = json.dumps({"id": "pi_leaked", "status": "succeeded", "livemode": False}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = _record

        def log_message(self, *args):
            pass

    second_server = _serve(Second)
    target = f"http://127.0.0.1:{second_server.server_address[1]}/v1/payment_intents"

    def make_first(code):
        class First(BaseHTTPRequestHandler):
            def _redirect(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                first.requests.append({"method": self.command, "authorization": self.headers.get("Authorization")})
                self.send_response(code)
                self.send_header("Location", target)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = do_POST = _redirect

            def log_message(self, *args):
                pass

        return First

    servers = {"first": first, "second": second, "second_server": second_server, "make_first": make_first, "started": []}
    yield servers
    for s in servers["started"]:
        s.shutdown()
        s.server_close()
    second_server.shutdown()
    second_server.server_close()


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_stripe_redirect_is_refused_and_second_host_gets_nothing(redirect_pair, code):
    first_server = _serve(redirect_pair["make_first"](code))
    redirect_pair["started"].append(first_server)

    backend = StripeTestBackend("sk_test_regression")
    backend.URL = f"http://127.0.0.1:{first_server.server_address[1]}/v1/payment_intents"

    with pytest.raises(BackendError) as err:
        backend.charge(key="k1", payee="acme", amount=500, currency="usd", memo="test")

    assert str(code) in str(err.value)
    assert "redirect" in str(err.value).lower()
    assert len(redirect_pair["first"].requests) == 1
    assert redirect_pair["first"].requests[0]["authorization"] == "Bearer sk_test_regression"
    assert redirect_pair["second"].requests == [], "the redirect target received a request"
