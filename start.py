"""Install and run Debot on Windows, macOS, or Linux."""

import argparse
import errno
from hashlib import sha256
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener
import webbrowser


ROOT = Path(__file__).resolve().parent
FRONTEND = ROOT / "frontend"
VENV = ROOT / ".venv"
REQUIREMENTS = ROOT / "backend" / "requirements.txt"
VITE = FRONTEND / "node_modules" / "vite" / "bin" / "vite.js"
WINDOWS = os.name == "nt"
LOCAL_HTTP = build_opener(ProxyHandler({}))


def say(message):
    print(f"[debot] {message}", flush=True)


def node_tools():
    node = shutil.which("node")
    npm = shutil.which("npm.cmd" if WINDOWS else "npm")
    if not node or not npm:
        raise RuntimeError("Install Node.js with npm, then open a new terminal and try again.")
    version_text = subprocess.check_output([node, "--version"], text=True).strip()
    match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", version_text)
    version = tuple(map(int, match.groups())) if match else ()
    if not ((20, 19, 0) <= version < (21, 0, 0) or version >= (22, 12, 0)):
        raise RuntimeError(f"Vite needs Node 22.12+ or 20.19+. Found {version_text}.")
    return node, npm, version_text


def check(command, *, cwd=ROOT, quiet=False):
    return subprocess.run(command, cwd=cwd, check=not quiet,
                          stdout=subprocess.DEVNULL if quiet else None,
                          stderr=subprocess.DEVNULL if quiet else None).returncode == 0


def fingerprint(*paths, key):
    digest = sha256(key.encode())
    for path in paths:
        digest.update(b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


def current(stamp, value):
    return stamp.is_file() and stamp.read_text(encoding="ascii") == value


def setup(npm, node_version, with_deps):
    python = VENV / ("Scripts/python.exe" if WINDOWS else "bin/python")
    if not python.is_file():
        if (VENV / "pyvenv.cfg").exists():
            raise RuntimeError("The existing .venv is missing its Python. Rename .venv and run setup again.")
        say("Creating .venv")
        check([sys.executable, "-m", "venv", str(VENV)])
    if not check([str(python), "--version"], quiet=True):
        raise RuntimeError("The existing .venv cannot start. Rename .venv and run setup again.")

    python_stamp = VENV / ".debot-requirements"
    requirements = fingerprint(REQUIREMENTS, key="pip")
    imports = [str(python), "-c", "import fastapi, uvicorn, pydantic, playwright"]
    if not current(python_stamp, requirements) or not check(imports, quiet=True):
        say("Installing Python dependencies")
        check([str(python), "-m", "pip", "install", "-r", str(REQUIREMENTS)])
        python_stamp.write_text(requirements, encoding="ascii")

    browser_check = (
        "from pathlib import Path\n"
        "from playwright.sync_api import sync_playwright\n"
        "with sync_playwright() as p:\n"
        "    raise SystemExit(not Path(p.firefox.executable_path).is_file())"
    )
    if with_deps or not check([str(python), "-c", browser_check], quiet=True):
        say("Installing Playwright Firefox" + (" and Linux system libraries" if with_deps else ""))
        options = ["--with-deps"] if with_deps else []
        check([str(python), "-m", "playwright", "install", *options, "firefox"])

    node_stamp = FRONTEND / "node_modules" / ".debot-lock"
    packages = fingerprint(FRONTEND / "package.json", FRONTEND / "package-lock.json",
                           key=f"{sys.platform}:{node_version}")
    if not VITE.is_file() or not current(node_stamp, packages):
        say("Installing frontend dependencies")
        check([npm, "ci", "--include=dev", "--no-audit", "--no-fund"], cwd=FRONTEND)
        node_stamp.write_text(packages, encoding="ascii")
    return python


def free_port(host, requested):
    family, kind, protocol, _, address = socket.getaddrinfo(host, requested, type=socket.SOCK_STREAM)[0]
    with socket.socket(family, kind, protocol) as probe:
        if WINDOWS:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            probe.bind(address)
        except OSError as exc:
            if exc.errno not in {errno.EADDRINUSE, errno.EACCES} and getattr(exc, "winerror", None) not in {10013, 10048}:
                raise
            probe.bind((address[0], 0, *address[2:]))
        return probe.getsockname()[1]


def local_url(host, port):
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    return f"http://{f'[{host}]' if ':' in host else host}:{port}"


def launch(command, *, cwd=ROOT, env=None):
    group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS else {"start_new_session": True}
    return subprocess.Popen(command, cwd=cwd, env=env, **group)


def require_running(services):
    for name, process in services:
        if (code := process.poll()) is not None:
            raise RuntimeError(f"{name} exited with code {code}. Check the server output above.")


def wait_for(url, services, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        require_running(services)
        try:
            with LOCAL_HTTP.open(url, timeout=1):
                require_running(services)
                return
        except (URLError, TimeoutError):
            time.sleep(.2)
    raise RuntimeError(f"Timed out waiting for {url}. Check the server output above.")


def stop(services):
    for _, process in reversed(services):
        try:
            if WINDOWS:
                if process.poll() is None:
                    process.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                os.killpg(process.pid, signal.SIGTERM)
        except OSError:
            pass
    for _, process in reversed(services):
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            if WINDOWS:
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                if process.poll() is None:
                    process.kill()
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.wait()


def serve(python, node, no_open):
    services = []
    api_path = "/api/search/retailers"
    try:
        backend_host = os.getenv("DEBOT_BACKEND_HOST", "127.0.0.1")
        backend_port = free_port(backend_host, int(os.getenv("DEBOT_BACKEND_PORT", "8000")))
        backend_url = local_url(backend_host, backend_port)
        say(f"Starting backend at {backend_url}")
        services.append(("Backend", launch([
            str(python), "-m", "uvicorn", "main:app", "--app-dir", str(ROOT / "backend"),
            "--host", backend_host, "--port", str(backend_port),
        ])))
        wait_for(backend_url + api_path, services)

        frontend_host = os.getenv("DEBOT_FRONTEND_HOST", "127.0.0.1")
        frontend_port = free_port(frontend_host, int(os.getenv("DEBOT_FRONTEND_PORT", "5173")))
        app_url = local_url(frontend_host, frontend_port)
        say(f"Starting frontend at {app_url}")
        services.append(("Frontend", launch([
            node, str(VITE), "--host", frontend_host, "--port", str(frontend_port), "--strictPort",
        ], cwd=FRONTEND, env={**os.environ, "DEBOT_BACKEND_URL": backend_url})))
        wait_for(app_url, services)
        wait_for(app_url + api_path, services)
        say(f"Ready: {app_url} (Ctrl+C to stop both servers)")
        if not no_open:
            try:
                if not webbrowser.open(app_url):
                    say("Open the URL above in your browser.")
            except (OSError, webbrowser.Error):
                say("Open the URL above in your browser.")
        while True:
            require_running(services)
            time.sleep(.25)
    finally:
        stop(services)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--setup-only", action="store_true", help="install dependencies without starting Debot")
    parser.add_argument("--with-deps", action="store_true", help="also install Playwright system libraries on Linux")
    parser.add_argument("--no-open", action="store_true", help="do not open a browser tab")
    args = parser.parse_args()
    if sys.version_info < (3, 12):
        parser.error("use Python 3.12 or newer (3.13 recommended)")
    if args.with_deps and not sys.platform.startswith("linux"):
        parser.error("--with-deps is only needed on Linux")
    try:
        node, npm, node_version = node_tools()
        python = setup(npm, node_version, args.with_deps)
        if args.setup_only:
            say("Setup complete. Run this launcher again without --setup-only to start Debot.")
        else:
            serve(python, node, args.no_open or os.getenv("DEBOT_NO_OPEN") == "1")
    except KeyboardInterrupt:
        say("Stopped.")
        return 130
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"[debot] {exc}", file=sys.stderr)
        return 1
    return 0


def terminate(_signum, _frame):
    raise SystemExit(143)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, terminate)
    sys.exit(main())
