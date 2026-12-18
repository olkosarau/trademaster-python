"""Ограничение частоты запросов и заголовки безопасности. Модуль не зависит от FastAPI, поэтому тестируется отдельно."""
import time
from collections import deque

# (методы, префикс пути, лимит, окно в секундах). Первое совпавшее правило считается строгим.
STRICT = (
    (("POST",), "/api/v1/auth/", 10, 60),
    (("POST", "PUT", "DELETE"), "/api/v1/me/", 10, 60),
    (("POST", "PUT", "DELETE"), "/api/v1/mentor/", 20, 60),
    (("POST", "PUT", "DELETE"), "/api/v1/admin/", 60, 60),
)
GENERAL = (600, 60)
CSP = "; ".join((
    "default-src 'self'",
    "script-src 'self' https://telegram.org",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data:",
    "connect-src 'self'",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'self'",
    "frame-ancestors 'self' https://telegram.org https://*.telegram.org",
))


def headers():
    return {
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": CSP,
    }


def client_ip(scope):
    """За Caddy настоящий адрес — последний элемент X-Forwarded-For (его дописывает прокси)."""
    for name, value in scope.get("headers", ()):
        if name == b"x-forwarded-for":
            last = value.decode("latin-1").split(",")[-1].strip()
            if last:
                return last
    client = scope.get("client")
    return client[0] if client else "unknown"


class Limiter:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.hits = {}

    def retry_after(self, key, limit, window):
        """0 — запрос разрешён и учтён; иначе число секунд до освобождения."""
        now = self.clock()
        queue = self.hits.setdefault(key, deque())
        while queue and queue[0] <= now - window:
            queue.popleft()
        if len(queue) >= limit:
            return max(1, int(queue[0] + window - now) + 1)
        queue.append(now)
        if len(self.hits) > 20000:
            self.hits = {k: v for k, v in self.hits.items() if v and v[-1] > now - 120}
        return 0

    def check(self, method, path, ip):
        if not path.startswith("/api/"):
            return 0
        for methods, prefix, limit, window in STRICT:
            if method in methods and path.startswith(prefix):
                wait = self.retry_after(("strict", prefix, ip), limit, window)
                if wait:
                    return wait
                break
        return self.retry_after(("all", ip), *GENERAL)
