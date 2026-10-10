"""Step 5 - Run the web app: the chat UI (frontend/) and its API (edgar_rag/api.py).

Usage:
    start_app.bat                       # double-click: everything below, from any folder or a fresh cmd
    python serve.py                     # http://127.0.0.1:8000, opened in the browser when ready
    python serve.py --port 8080
    python serve.py --no-browser        # don't open the browser
    python serve.py --reload            # restart when Python files change (development)
If the app is already running on that port, serve.py just opens the browser and exits.

The frontend is built once with Node.js:
    cd frontend
    npm install
    npm run build                       # writes frontend/dist, served by this script
For frontend development run `npm run dev` in frontend/ as well and open http://localhost:5173;
it forwards /api requests to this server on port 8000.

Chat sessions are stored in data/app/sessions.sqlite. Hybrid mode needs GROQ_API_KEY (as query.py does);
facts mode answers without it.
"""

import argparse
import threading
import time
import urllib.request
import webbrowser

import uvicorn


def app_running(url):
    try:
        with urllib.request.urlopen(f"{url}/api/health", timeout=1) as response:
            return response.status == 200
    except OSError:
        return False


def open_when_ready(url, timeout=60):
    """Open the browser once the server answers (it takes a few seconds to import)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if app_running(url):
            webbrowser.open(url)
            return
        time.sleep(0.5)


def main():
    parser = argparse.ArgumentParser(description="Run the EDGAR RAG web app.")
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on (default 127.0.0.1, this machine only)")
    parser.add_argument("--port", type=int, default=8000, help="port (default 8000)")
    parser.add_argument("--no-browser", action="store_true", help="don't open the app in the browser")
    parser.add_argument("--reload", action="store_true", help="restart on Python code changes")
    args = parser.parse_args()

    url = f"http://{'127.0.0.1' if args.host in ('0.0.0.0', '::') else args.host}:{args.port}"
    if app_running(url):
        print(f"The app is already running at {url}")
        if not args.no_browser:
            webbrowser.open(url)
        return
    print(f"Starting the app at {url} (close this window or press Ctrl+C to stop it)")
    if not args.no_browser:
        threading.Thread(target=open_when_ready, args=(url,), daemon=True).start()
    uvicorn.run("edgar_rag.api:app", host=args.host, port=args.port, reload=args.reload)


if __name__ == "__main__":
    main()
