"""
EDNS Ollama LLM client.

Local Ollama instance already running on this host for other Xflow projects --
no API key, no external network dependency. Same shape as those projects'
OllamaClient (complete() returning plain text, "" on any failure) so callers
always have a safe, deterministic template fallback to use instead.

Uses stdlib urllib rather than `requests` -- this container doesn't have the
`requests` package installed and pulling in a new dependency for one client
isn't worth a rebuild.
"""
import json
import logging
import os
import urllib.error
import urllib.request

logger = logging.getLogger("edns_agents.ollama")

OLLAMA_BASE_URL = os.environ.get("OLLAMA_BASE_URL", "http://192.168.1.111:11434")
# No GPU on this host -- llama3.2 (3B) cold-loads in ~15s vs. much longer for the 8B/32B
# models available here. keep_alive below keeps it resident so only the first call after
# an idle period pays that cost; everything after is sub-second.
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.2:latest")
OLLAMA_TIMEOUT = int(os.environ.get("OLLAMA_TIMEOUT", "20"))
OLLAMA_KEEP_ALIVE = os.environ.get("OLLAMA_KEEP_ALIVE", "30m")


class OllamaClient:
    def __init__(self, base_url=None, model=None):
        self._base_url = (base_url or OLLAMA_BASE_URL).rstrip("/")
        self._model = model or OLLAMA_MODEL

    def complete(self, system, user, max_tokens=600, temperature=0.2, model=None):
        payload = {
            "model": model or self._model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "format": "json",
            "keep_alive": OLLAMA_KEEP_ALIVE,
            "options": {"temperature": temperature, "num_predict": max_tokens},
        }
        req = urllib.request.Request(
            f"{self._base_url}/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=OLLAMA_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return data.get("message", {}).get("content", "")
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError, OSError):
            logger.exception("ollama completion failed, model=%s", model or self._model)
            return ""

    def is_available(self):
        try:
            with urllib.request.urlopen(f"{self._base_url}/api/tags", timeout=3) as resp:
                return resp.status == 200
        except Exception:
            return False


_client = None


def get_ollama_client():
    global _client
    if _client is None:
        _client = OllamaClient()
    return _client
