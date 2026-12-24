"""HTTP calls from the UI: Supabase Auth (anon key, the user's own login) and the FastAPI agent endpoints.

The UI never talks to the database: every search, review and export goes through FastAPI with the user's token,
so FastAPI's checks (ownership, approval before links and export, guardrails) always apply.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import httpx

TIMEOUT = 30


class ApiError(RuntimeError):
    def __init__(self, status: int, detail: str) -> None:
        self.status, self.detail = status, detail
        super().__init__(f"{status}: {detail}")


def _detail(r: httpx.Response) -> str:
    try:
        body = r.json()
    except ValueError:
        return r.reason_phrase or "request failed"
    if isinstance(body, dict):
        d = body.get("detail") or body.get("error_description") or body.get("msg") or body.get("message")
        if isinstance(d, list):
            return "; ".join(str(x.get("msg", x)) if isinstance(x, dict) else str(x) for x in d)
        return str(d or r.reason_phrase)
    return str(body)


# ---------------------------------------------------------------- auth (Supabase GoTrue REST, anon key)


@dataclass
class Session:
    access_token: str
    refresh_token: str
    expires_at: float
    email: str

    def expired(self, margin: float = 60) -> bool:
        return time.time() > self.expires_at - margin


def _session(body: dict[str, Any]) -> Session:
    return Session(body["access_token"], body["refresh_token"], time.time() + float(body.get("expires_in", 3600)),
                   (body.get("user") or {}).get("email", ""))


def _auth(cfg: dict[str, str], path: str, payload: dict[str, Any], http: httpx.Client | None = None) -> dict:
    client = http or httpx.Client(timeout=TIMEOUT)
    try:
        r = client.post(f"{cfg['SUPABASE_URL'].rstrip('/')}/auth/v1/{path}", json=payload,
                        headers={"apikey": cfg["SUPABASE_ANON_KEY"]})
    finally:
        if http is None:
            client.close()
    if r.status_code >= 400:
        raise ApiError(r.status_code, _detail(r))
    return r.json()


def sign_in(cfg: dict[str, str], email: str, password: str, http: httpx.Client | None = None) -> Session:
    return _session(_auth(cfg, "token?grant_type=password", {"email": email, "password": password}, http))


def refresh(cfg: dict[str, str], s: Session, http: httpx.Client | None = None) -> Session:
    new = _session(_auth(cfg, "token?grant_type=refresh_token", {"refresh_token": s.refresh_token}, http))
    new.email = new.email or s.email
    return new


def sign_up(cfg: dict[str, str], email: str, password: str, http: httpx.Client | None = None) -> str:
    body = _auth(cfg, "signup", {"email": email, "password": password}, http)
    if body.get("access_token"):
        return "Account created. You can sign in now."
    return "Account created. Check your email to confirm it, then sign in."


# ---------------------------------------------------------------- agent API (FastAPI)


class Api:
    def __init__(self, base_url: str, token: str, http: httpx.Client | None = None) -> None:
        self.base, self.token = base_url.rstrip("/"), token
        self.http = http or httpx.Client(timeout=TIMEOUT)

    def _call(self, method: str, path: str, **kw: Any) -> httpx.Response:
        try:
            r = self.http.request(method, f"{self.base}{path}", headers={"Authorization": f"Bearer {self.token}"},
                                  **kw)
        except httpx.HTTPError as e:
            raise ApiError(0, f"cannot reach the agent API ({type(e).__name__}); is FastAPI running?") from None
        if r.status_code >= 400:
            raise ApiError(r.status_code, _detail(r))
        return r

    def health(self) -> bool:
        try:
            return self.http.get(f"{self.base}/health").json().get("ok") is True
        except (httpx.HTTPError, ValueError):
            return False

    def start_search(self, query: str, duty_pct: float | None = None) -> str:
        body: dict[str, Any] = {"query": query}
        if duty_pct:
            body["import_duty_pct"] = duty_pct
        return self._call("POST", "/search", json=body).json()["search_id"]

    def start_bom(self, bom: tuple[str, bytes], quotes: list[tuple[str, bytes]], deadline: str | None = None,
                  duty_pct: float | None = None, quote_currency: str | None = None,
                  quotes_authorized: bool = False) -> dict[str, Any]:
        files = [("file", (bom[0], bom[1]))] + [("quotes", (n, b)) for n, b in quotes]
        data: dict[str, Any] = {"quotes_authorized": str(quotes_authorized).lower()}
        if deadline:
            data["deadline"] = deadline
        if duty_pct:
            data["import_duty_pct"] = str(duty_pct)
        if quote_currency:
            data["quote_currency"] = quote_currency
        return self._call("POST", "/search/bom", files=files, data=data).json()

    def get_search(self, sid: str) -> dict[str, Any]:
        return self._call("GET", f"/search/{sid}").json()

    def list_searches(self) -> list[dict[str, Any]]:
        return self._call("GET", "/searches").json()

    def review(self, sid: str, action: str, selections: dict[int, str] | None = None) -> dict[str, Any]:
        body = {"action": action, "selections": {str(k): v for k, v in (selections or {}).items()}}
        return self._call("POST", f"/review/{sid}", json=body).json()

    def export(self, sid: str, fmt: str) -> bytes:
        return self._call("GET", f"/search/{sid}/export", params={"format": fmt}).content
