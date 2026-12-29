"""Real Chromium and local HTTP responses. No request leaves the test machine."""
import threading
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from mcp_server import check as sc

pytest.importorskip("playwright.sync_api")


@pytest.fixture
def checkout_server(monkeypatch):
    routes, hits, connections = {}, [], []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            status, value = routes.get(self.path, (404, "unexpected request"))
            self.send_response(status)
            if 300 <= status < 400:
                self.send_header("Location", value)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(value.encode())

        def do_POST(self):
            hits.append("POST " + self.path)
            self.send_error(405)

    # Model public HTTPS hosts at the DNS and socket boundaries only. Even a
    # request for the forbidden host would reach this server and leave evidence.
    resolve = sc.socket.getaddrinfo

    def dns(host, *args, **kwargs):
        if host == "127.0.0.1":
            return resolve(host, *args, **kwargs)
        ip = "93.184.216.34" if host in {"shop.example", "provider.example"} else "127.0.0.1"
        return [(None, None, None, "", (ip, 443))]

    def connect(host, ip, timeout):
        connections.append((host, ip))
        return HTTPConnection("127.0.0.1", server.server_port, timeout=timeout)

    monkeypatch.setattr(sc.socket, "getaddrinfo", dns)
    monkeypatch.setattr(sc, "_checkout_connection", connect)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield routes, hits, connections, server.server_port
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.parametrize("destination", [
    "https://internal.example/forbidden", "http://127.0.0.1:{port}/forbidden",
])
def test_browser_blocks_real_redirect_before_request(checkout_server, destination):
    routes, hits, connections, port = checkout_server
    routes["/start"] = (302, "/next")
    routes["/next"] = (307, destination.format(port=port))
    routes["/forbidden"] = (200, "Checkout <div data-cart-item>Red mug</div>")
    status, detail = sc._verify_checkout("https://shop.example/start", "Red mug")
    assert hits == ["/start", "/next"]
    assert connections == [("shop.example", "93.184.216.34")] * 2
    assert status == "skip"
    assert "unsafe destination" in detail


@pytest.mark.parametrize(("item", "expected"), [
    ("Red mug", "ok"), ("Other product", "fail"), ("", "skip"),
])
def test_browser_public_redirect_and_shopify_cart_rows(checkout_server, item, expected):
    routes, hits, connections, _ = checkout_server
    routes["/start"] = (303, "https://provider.example/checkout")
    routes["/checkout"] = (200, f"""
        <section aria-label="Recommendations"><div role="row">Red mug</div></section>
        <section aria-label="Shopping cart">
          <div role="table">
            <div hidden role="row">Red mug</div>
            <div role="row">{item}</div>
          </div>
        </section>
        <script>fetch('/write', {{method: 'POST'}})</script>
    """)
    status, detail = sc._verify_checkout("https://shop.example/start", "Red mug")
    assert hits == ["/start", "/checkout"]
    assert connections == [("shop.example", "93.184.216.34"), ("provider.example", "93.184.216.34")]
    assert status == expected, detail


def test_browser_blocks_redirect_on_subresource(checkout_server):
    routes, hits, _, _ = checkout_server
    routes["/start"] = (200, 'Checkout <div data-cart-item>Red mug</div><script src="/script"></script>')
    routes["/script"] = (301, "https://internal.example/forbidden")
    status, detail = sc._verify_checkout("https://shop.example/start", "Red mug")
    assert hits == ["/start", "/script"]
    assert status == "skip"
    assert "unsafe destination" in detail
