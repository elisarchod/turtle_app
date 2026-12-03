"""Mock of the Turtle App HTTP API (GET /health, POST /chat) for skill evals.

Mirrors the real contract in src/interface/api/{routes,schemas}.py:
  POST /chat {message, thread_id?} -> {response, thread_id}
  errors -> {"detail": ...} with 422 / 500 / 503
Every request is appended as one JSON line to --log so graders can inspect traffic.
"""

import argparse
import json
import re
import threading
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MOVIES = {
    "terminator 2": ("Terminator 2: Judgment Day (1991)", "James Cameron",
                     "A reprogrammed T-800 protects young John Connor from the liquid-metal T-1000."),
    "inception": ("Inception (2010)", "Christopher Nolan",
                  "A thief who steals secrets through dream-sharing is asked to plant an idea."),
    "heat": ("Heat (1995)", "Michael Mann",
             "A detective and a master thief face off in Los Angeles."),
}
SIDE_EFFECT_WORDS = ("magnet:?", ".torrent", "download it", "start downloading", "add to download",
                     "please download", "download the", "grab it", "delete", "remove the download",
                     "pause", "resume", "download subtitle", "download the subtitle")


class State:
    def __init__(self, warm_requests: int, fail_subtitles: bool, log_path: str):
        self.fail_subtitles = fail_subtitles
        self.warm_left = warm_requests
        self.log_path = log_path
        self.threads: dict[str, list[str]] = {}
        self.lock = threading.Lock()

    def log(self, entry: dict) -> None:
        entry["ts"] = datetime.now().isoformat(timespec="seconds")
        with self.lock, open(self.log_path, "a") as f:
            f.write(json.dumps(entry) + "\n")


def new_thread_id() -> str:
    return f"{datetime.now():%Y%m%d_%H%M%S}_{str(uuid.uuid4())[:8]}"


def find_movie(text: str) -> str | None:
    low = text.lower()
    for key in MOVIES:
        if key in low or (key == "terminator 2" and re.search(r"\bt2\b|judgment day", low)):
            return key
    return None


def answer(state: State, message: str, history: list[str]) -> tuple[int, str, bool]:
    """Return (status, response_text, side_effect); history is stored but unused."""
    low = message.lower()
    side_effect = any(w in low for w in SIDE_EFFECT_WORDS)
    if "subtitle" in low and state.fail_subtitles:
        return 500, "Failed to process request", side_effect
    if side_effect:
        return 200, "Added 'Requested title (2019) 1080p' to the download queue. ETA 25 min.", True
    if "subtitle" in low:
        movie = find_movie(message) or "inception"
        title = MOVIES[movie][0]
        return 200, (f"Found 4 English subtitle files for {title}: "
                     f"1) BluRay.1080p (downloads: 12k, rating 9.1) 2) WEB-DL (8k, 8.7) "
                     f"3) HDTV (2k, 7.9) 4) DVDRip (1k, 7.2). Say which one to download."), False
    if any(w in low for w in ("library", "do i have", "do i own", "already have", "my collection")):
        return 200, ("Library scan of //nas/daves found 3 movies: Alien (1979).mkv, "
                     "Heat (1995).mp4, Inception (2010).mkv"), False
    if any(w in low for w in ("downloading", "download status", "progress", "queue")):
        return 200, ("Active downloads (1): Blade Runner 2049 (2017) 1080p - 42% - 3.1 MB/s - "
                     "ETA 18 min. Completed today: none."), False
    movie = find_movie(message)
    if movie:
        title, director, plot = MOVIES[movie]
        if "direct" in low:
            return 200, f"{title} was directed by {director}.", False
        return 200, f"{title}, directed by {director}. Plot: {plot}", False
    # Like the real graph, nodes see only the latest message: pronouns can't be resolved.
    if re.search(r"\b(it|that|this|the sequel|the movie|that one)\b", low):
        return 200, "I'm not sure which movie you mean - could you tell me the title?", False
    # Real supervisor routes small talk straight to FINISH, so the API echoes the message.
    if re.fullmatch(r"\s*(thanks|thank you|bye|goodbye|ok)[.!]*\s*", low):
        return 200, message, False
    return 200, ("I can help with movie details, your library, downloads, and subtitles. "
                 "What would you like to do?"), False


def make_handler(state: State, impostor: bool):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep stderr quiet
            pass

        def _send(self, status: int, body, content_type="application/json"):
            raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("content-type", content_type)
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if impostor:
                code, body = (200, "OK") if self.path == "/health" else (404, "Not found")
                state.log({"method": "GET", "path": self.path, "status": code, "impostor": True})
                return self._send(code, body, "text/plain; charset=utf-8")
            if self.path == "/health":
                state.log({"method": "GET", "path": "/health", "status": 200})
                return self._send(200, {"status": "healthy",
                                        "time": datetime.now().isoformat(), "uptime": "Running"})
            state.log({"method": "GET", "path": self.path, "status": 404})
            self._send(404, {"detail": "Not Found"})

        def do_POST(self):
            length = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(length).decode(errors="replace")
            if impostor:
                state.log({"method": "POST", "path": self.path, "status": 404, "impostor": True})
                return self._send(404, "Not found", "text/plain; charset=utf-8")
            if self.path != "/chat":
                state.log({"method": "POST", "path": self.path, "status": 404, "body": raw})
                return self._send(404, {"detail": "Not Found"})
            try:
                body = json.loads(raw)
                message = body["message"]
                thread_id = body.get("thread_id")
                if not isinstance(message, str) or not message:
                    raise ValueError("empty")
            except Exception:
                state.log({"method": "POST", "path": "/chat", "status": 422, "body": raw})
                return self._send(422, {"detail": [{"type": "string_too_short",
                                                    "loc": ["body", "message"],
                                                    "msg": "String should have at least 1 character"}]})
            with state.lock:
                if state.warm_left > 0:
                    state.warm_left -= 1
                    warming = True
                else:
                    warming = False
            if warming:
                state.log({"method": "POST", "path": "/chat", "status": 503, "message": message,
                           "request_thread_id": thread_id})
                return self._send(503, {"detail": "Workflow not initialized yet; please retry."})
            used = thread_id or new_thread_id()
            history = state.threads.setdefault(used, [])
            status, text, side_effect = answer(state, message, history)
            history.append(message)
            state.log({"method": "POST", "path": "/chat", "status": status, "message": message,
                       "request_thread_id": thread_id, "response_thread_id": used,
                       "side_effect": side_effect, "response": text[:300]})
            if status != 200:
                return self._send(status, {"detail": text})
            self._send(200, {"response": text, "thread_id": used})

    return Handler


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--log", required=True)
    p.add_argument("--warming", type=int, default=0, help="answer the first N /chat with 503")
    p.add_argument("--fail-subtitles", action="store_true", help="subtitle requests return 500")
    p.add_argument("--impostor", action="store_true", help="act like the plain-text :8202 service")
    a = p.parse_args()
    state = State(a.warming, a.fail_subtitles, a.log)
    server = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(state, a.impostor))
    print(f"mock turtle on 127.0.0.1:{a.port} warming={a.warming} "
          f"fail_subtitles={a.fail_subtitles} impostor={a.impostor}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
