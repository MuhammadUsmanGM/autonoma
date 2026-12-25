"""Exercise the installed npm command and dashboard on Linux with a local model."""

import errno
import fcntl
import json
import os
import pty
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import termios
import threading
import time
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"
API_KEY = "npm-smoke-test-key"
MODEL = "npm-smoke-model"
PROBE = "Reply with OK."
PROMPT = "Say hello from the dashboard."
REPLY = "Hello from the mock model."


class MockModelHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        if self.headers.get("Authorization") != f"Bearer {API_KEY}":
            self.send_error(401)
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if request["model"] != MODEL:
            self.send_error(400, "Unexpected model")
            return
        prompt = request["messages"][-1]["content"]
        content = {PROBE: "OK", PROMPT: REPLY}.get(prompt)
        if content is None:
            self.send_error(400, "Unexpected prompt")
            return
        body = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def expect_terminal(terminal, output, text):
    deadline = time.monotonic() + 20
    while text not in output:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([terminal], [], [], remaining)[0]:
            raise TimeoutError(f"Terminal did not display {text.decode()!r}")
        try:
            chunk = os.read(terminal, 65536)
        except OSError as exc:
            if exc.errno != errno.EIO:  # Linux PTYs report EIO when the child exits.
                raise
            chunk = b""
        if not chunk:
            raise RuntimeError(f"Autonoma exited before displaying {text.decode()!r}")
        output.extend(chunk)


def fetch_dashboard(port, path, payload=None):
    with closing(HTTPConnection(HOST, port, timeout=5)) as connection:
        if payload is None:
            connection.request("GET", path)
        else:
            connection.request(
                "POST", path, json.dumps(payload), {"Content-Type": "application/json"}
            )
        response = connection.getresponse()
        body = response.read()
        assert response.status == 200, f"{path} returned {response.status}: {body[:500]!r}"
        return response.getheader("Content-Type", ""), body


def verify_dashboard(port):
    deadline = time.monotonic() + 20
    while True:
        try:
            _, html = fetch_dashboard(port, "/")
            break
        except ConnectionRefusedError:
            if time.monotonic() >= deadline:
                raise TimeoutError("Dashboard did not start") from None
            time.sleep(0.1)

    script = re.search(rb'<script[^>]+src="(/assets/[^" ]+\.js)"', html)
    assert script, "The installed dashboard HTML has no JavaScript bundle"
    content_type, _ = fetch_dashboard(port, script[1].decode())
    assert "javascript" in content_type, f"Expected a JavaScript bundle, got {content_type!r}"

    _, body = fetch_dashboard(port, "/api/dashboard/chat", {"message": PROMPT})
    result = json.loads(body)
    assert result.get("response") == REPLY and result.get("session_id"), result
    print(f"Dashboard reply: {result['response']}", flush=True)


def run_installed_app(prefix, package, directory, home, model_port, dashboard_port):
    terminal, slave = pty.openpty()
    output = bytearray()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        app = subprocess.Popen(
            [prefix / "bin" / "autonoma"],
            cwd=directory,
            env={"HOME": str(home), "PATH": os.environ["PATH"], "TERM": "xterm-256color"},
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
        )
    except BaseException:
        os.close(terminal)
        raise
    finally:
        os.close(slave)

    try:
        expect_terminal(terminal, output, b"AI provider")
        os.write(terminal, b"\x1b[F\r")  # End selects the last option, Custom provider.
        expect_terminal(terminal, output, b"Name shown in Autonoma")
        fields = ["Mock provider", API_KEY, f"http://{HOST}:{model_port}/v1", MODEL]
        # Let Textual process each value and focus change before sending the next one.
        for value, key in zip(fields, (b"\t", b"\t", b"\t", b"\r"), strict=True):
            os.write(terminal, value.encode())
            time.sleep(0.15)
            os.write(terminal, key)
            time.sleep(0.15)
        expect_terminal(terminal, output, b"Setup complete")
        os.write(terminal, b"\r")
        verify_dashboard(dashboard_port)
        os.write(terminal, b"\x03")
        expect_terminal(terminal, output, b"Goodbye.")
        assert app.wait(timeout=10) == 0, "Autonoma failed to exit cleanly"
    except Exception:
        plain = re.sub(rb"\x1b\[[0-?]*[ -/]*[@-~]", b"", output)
        print(plain[-2500:].decode(errors="replace"), file=sys.stderr)
        log = package / ".session" / "autonoma.log"
        if log.is_file():
            print("\n".join(log.read_text().splitlines()[-20:]), file=sys.stderr)
        raise
    finally:
        os.close(terminal)
        if app.poll() is None:
            os.killpg(app.pid, signal.SIGKILL)
            app.wait()


def main():
    with TemporaryDirectory(prefix="autonoma-npm-smoke-") as temp:
        directory = Path(temp)
        home = directory / "home"
        home.mkdir()
        prefix = directory / "npm prefix"
        packed = subprocess.check_output(
            ["npm", "pack", "--json", "--pack-destination", directory], cwd=ROOT, timeout=240
        )
        tarball = directory / json.loads(packed)[0]["filename"]
        subprocess.run(
            ["npm", "install", "--global", "--prefix", prefix, "--foreground-scripts", tarball],
            cwd=directory,
            env=os.environ | {
                "HOME": str(home),
                "AUTONOMA_FORCE_POSTINSTALL": "1",
                "AUTONOMA_SKIP_POSTINSTALL": "0",
                "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            },
            check=True,
            timeout=240,
        )
        package = (prefix / "bin" / "autonoma").resolve().parents[1]
        # Assert postinstall actually worked before the launcher can repair it.
        subprocess.run(
            [package / ".venv" / "bin" / "python", "-I", "-c", "import autonoma.main, autonoma.tui"],
            cwd=directory,
            check=True,
            timeout=15,
        )
        assert not (package / ".env").exists(), "The installed package already has an .env"

        with ThreadingHTTPServer((HOST, 0), MockModelHandler) as model:
            with socket.socket() as listener:
                listener.bind((HOST, 0))
                dashboard_port = listener.getsockname()[1]
            (package / "autonoma.yaml").write_text(
                f"gateway:\n  port: 0\n  http_port: {dashboard_port}\n", encoding="utf-8"
            )
            thread = threading.Thread(target=model.serve_forever, daemon=True)
            thread.start()
            try:
                run_installed_app(prefix, package, directory, home, model.server_port, dashboard_port)
            finally:
                model.shutdown()
                thread.join()


if __name__ == "__main__":
    main()
