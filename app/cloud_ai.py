"""Session-only reverse SSH bridge. Never copy local provider credentials to an image."""
from collections import deque
from http.server import BaseHTTPRequestHandler
import hmac
import json
import re
import secrets
import threading
import time

from cloud_transport import CloudError

STATE = "/dev/shm/wwy-launcher-ai.json"


def configured(owner, vision=False):
    import diagnose_llm
    cfg = dict(owner.cfg)
    if vision and all(cfg.get("caption_api_"+k) for k in ("base_url", "model", "key")):
        return ("openai", cfg["caption_api_base_url"].strip().rstrip("/"),
                cfg["caption_api_model"].strip(), cfg["caption_api_key"].strip())
    return diagnose_llm.resolve(cfg)


def complete(owner, payload):
    """Only allow bounded text and inline images. No caller URLs, tools, keys or model selection."""
    import diagnose_llm
    messages = payload["messages"]
    if not isinstance(messages, list) or not 1 <= len(messages) <= 32:
        raise ValueError
    system, clean = [], []
    vision = False
    size = 0
    for msg in messages:
        role, content = msg["role"], msg["content"]
        if role not in ("user", "assistant", "system"):
            raise ValueError
        if isinstance(content, str):
            size += len(content)
            if role == "system":
                system.append(content)
                continue
        elif isinstance(content, list) and role == "user":
            parts = []
            for item in content:
                if item["type"] == "text" and isinstance(item["text"], str):
                    size += len(item["text"])
                    parts.append(dict(type="text", text=item["text"]))
                elif item["type"] == "image_url":
                    url = item["image_url"]["url"]
                    if not re.fullmatch(r"data:image/(png|jpeg|webp);base64,[A-Za-z0-9+/]+=*", url):
                        raise ValueError
                    vision = True
                    parts.append(dict(type="image_url", image_url=dict(url=url)))
                else:
                    raise ValueError
            content = parts
        else:
            raise ValueError
        clean.append(dict(role=role, content=content))
    if not clean or size > 48000:
        raise ValueError
    conf = configured(owner, vision)
    if not conf:
        raise ValueError
    if conf[0] == "anthropic" and vision:
        for msg in clean:
            if isinstance(msg["content"], list):
                for index, item in enumerate(msg["content"]):
                    if item["type"] == "image_url":
                        prefix, data = item["image_url"]["url"].split(",", 1)
                        msg["content"][index] = dict(type="image", source=dict(
                            type="base64", media_type=prefix[5:].split(";")[0], data=data))
    def post(url, headers, body, timeout):
        import requests
        r = requests.post(url, headers=headers, json=body, timeout=timeout, allow_redirects=False)
        return r.status_code, r.json(), ""
    chat = diagnose_llm.Chat(*conf, "\n".join(system), [], timeout=100, post=post)
    chat.messages = clean
    text, _ = chat.send(max_tokens=max(1, min(4096, int(payload.get("max_tokens", 1024)))))
    if not isinstance(text, str) or not text.strip():
        raise ValueError
    return {"choices": [{"message": {"role": "assistant", "content": text},
                         "finish_reason": "length" if chat.finish in ("length", "max_tokens") else "stop"}]}


class Relay:
    def __init__(self, client, owner, active):
        self.client, self.owner, self.active = client, owner, active
        self.nonce = secrets.token_urlsafe(32)
        self.lock = threading.Lock()
        self.jobs = threading.BoundedSemaphore(4)
        self.calls = deque()
        self.closed = False
        self.tr = client.get_transport()
        self.port = self.tr.request_port_forward("127.0.0.1", 0, handler=self.accept)
        try:
            path = STATE+"."+secrets.token_hex(10)
            with client.open_sftp() as s:
                with s.open(path, "wx") as f:
                    s.chmod(path, 0o600)
                    f.write(json.dumps(dict(port=self.port, nonce=self.nonce)).encode())
                s.posix_rename(path, STATE)
        except Exception:
            self.close()
            raise CloudError("无法建立临时 API 连接") from None

    def allowed(self, auth):
        if self.closed or not self.active() or not hmac.compare_digest(auth, "Bearer "+self.nonce):
            return False
        with self.lock:
            now = time.monotonic()
            while self.calls and self.calls[0] <= now-60:
                self.calls.popleft()
            if len(self.calls) >= 30:
                return False
            self.calls.append(now)
            return True

    def accept(self, channel, origin, server):
        if self.closed or origin[0] != "127.0.0.1" or not self.jobs.acquire(False):
            channel.close()
            return
        threading.Thread(target=self.serve, args=(channel, origin), daemon=True).start()

    def serve(self, channel, origin):
        relay = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                try:
                    n = int(self.headers.get("Content-Length", "0"))
                    if self.path != "/v1/chat/completions" or not 0 < n <= 8*1024*1024 or not relay.allowed(
                            self.headers.get("Authorization", "")):
                        self.send_error(403)
                        return
                    data = json.loads(self.rfile.read(n))
                    if relay.closed or not relay.active():
                        self.send_error(403)
                        return
                    result = complete(relay.owner, data)
                    if relay.closed or not relay.active():
                        self.send_error(403)
                        return
                    body = json.dumps(result, ensure_ascii=False).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except Exception:
                    self.send_error(502, "WWY local AI unavailable")
        try:
            channel.settimeout(12)
            Handler(channel, origin, None)
        except Exception:
            pass
        finally:
            self.jobs.release()
            channel.close()

    def close(self):
        self.closed = True
        if self.tr.is_active():
            try:
                self.tr.cancel_port_forward("127.0.0.1", self.port)
                with self.client.open_sftp() as s:
                    with s.open(STATE, "rb") as f:
                        same = json.loads(f.read(512)).get("nonce") == self.nonce
                    if same:
                        s.remove(STATE)
            except Exception:
                pass
