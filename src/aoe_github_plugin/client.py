"""Thin typed wrapper over the GitHub REST API, on a synchronous httpx client.

Header-driven error classification is split out as a pure ``classify_status``
function so it is unit-testable without real HTTP, and the httpx transport can
be injected for the same reason. The worker is host-supervised and serial, so a
sync client is the right model (a 4-model design debate confirmed async buys
nothing here).
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from aoe_github_plugin.hosts import GitHubHost
from aoe_github_plugin.errors import ApiError
from aoe_github_plugin.errors import GitHubError
from aoe_github_plugin.errors import NetworkError
from aoe_github_plugin.errors import NotFoundError
from aoe_github_plugin.errors import RateLimitedError
from aoe_github_plugin.errors import UnauthorizedError
from aoe_github_plugin.errors import InsufficientScopeError

DEFAULT_USER_AGENT = "agent-of-empires-github-plugin"
DEFAULT_TIMEOUT = 10.0


def _body_message(body: str) -> str:
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return ""
    if isinstance(data, dict) and isinstance(data.get("message"), str):
        return data["message"]
    return ""


def classify_status(status: int, headers: Any, body: str, host: GitHubHost | None = None) -> GitHubError:
    """Map a non-2xx GitHub response to a typed error.

    ``headers`` is anything with a case-insensitive ``.get(name)`` (an
    ``httpx.Headers`` in production); ``body`` is the response text.
    """
    if status == 401:
        return UnauthorizedError(host)
    if status in (403, 429):
        remaining = headers.get("X-RateLimit-Remaining")
        if status == 429 or remaining == "0" or "rate limit" in body.lower():
            return RateLimitedError(host)
        # A 403 that is not rate limiting is a missing OAuth scope. GitHub
        # echoes the scopes the token would need in this header when relevant.
        accepted = headers.get("X-Accepted-OAuth-Scopes") or "repo"
        return InsufficientScopeError(accepted.strip() or "repo", host)
    if status == 404:
        return NotFoundError(_body_message(body) or "resource")
    return ApiError(status, _body_message(body) or body[:200])


class GitHubClient:
    """A short-lived GitHub REST client. Use as a context manager so the
    underlying connection pool is closed.

    ``token`` is optional: ``None`` issues unauthenticated public requests
    (lower rate limit), matching the fail-soft posture of #1667. ``transport``
    is an injection seam for tests (an ``httpx.MockTransport``).
    """

    def __init__(
        self,
        token: str | None = None,
        host: GitHubHost | None = None,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout: float = DEFAULT_TIMEOUT,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.host = host or GitHubHost.dotcom()
        self.authenticated = bool(token)
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": user_agent,
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.Client(
            base_url=self.host.rest_base,
            follow_redirects=False,
            headers=headers,
            timeout=timeout,
            transport=transport,
        )

    def shares_credentials_with(self, other: GitHubClient) -> bool:
        """Whether two live clients use the same token at the same API origin.

        Used only to share rate-limit observations, never to merge data caches.
        No token, token hash or credential identity leaves this comparison.
        """
        return (
            self.authenticated
            and other.authenticated
            and self.host.rest_base == other.host.rest_base
            and self._client.headers["Authorization"] == other._client.headers["Authorization"]
        )

    def __enter__(self) -> GitHubClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _check_origin(self, path: str) -> None:
        url = self._client.base_url.join(path)
        base = self._client.base_url
        if (url.scheme, url.host, url.port) != (base.scheme, base.host, base.port) or url.userinfo:
            raise ApiError(400, "Request URL is outside this GitHub host's API origin")

    def get_json(self, path: str, params: dict[str, str] | None = None, *, api_version: str | None = None) -> Any:
        """GET ``path`` (relative to the API base, or an absolute URL), return
        parsed JSON. ``api_version`` overrides the client default for endpoints
        that require a newer version. Raises a typed ``GitHubError`` on failure.
        """
        headers = {"X-GitHub-Api-Version": api_version} if api_version else None
        try:
            self._check_origin(path)
            resp = self._client.get(path, params=params, headers=headers)
        except httpx.RequestError as exc:
            raise NetworkError(exc) from exc
        if not resp.is_success:
            raise classify_status(resp.status_code, resp.headers, resp.text, self.host)
        try:
            return resp.json()
        except ValueError as exc:
            raise ApiError(200, f"could not decode response: {exc}") from exc

    def post_graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        """POST a GraphQL query to the host's absolute ``graphql_url`` and return the parsed envelope
        (``{"data": ..., "errors": ...}``). Raises a typed ``GitHubError`` on a
        transport/HTTP failure (4xx/5xx, including the 401 a missing/invalid
        token yields). Partial GraphQL errors (a 200 carrying both ``data`` and
        ``errors``) are NOT raised here: the caller decides per field, so one
        unresolvable sub-resource never blanks the whole PR.
        """
        try:
            resp = self._client.post(self.host.graphql_url, json={"query": query, "variables": variables})
        except httpx.RequestError as exc:
            raise NetworkError(exc) from exc
        if not resp.is_success:
            raise classify_status(resp.status_code, resp.headers, resp.text, self.host)
        try:
            data = resp.json()
        except ValueError as exc:
            raise ApiError(200, f"could not decode response: {exc}") from exc
        if not isinstance(data, dict):
            raise ApiError(200, "unexpected GraphQL response shape")
        return data

    def get_json_conditional(
        self,
        path: str,
        params: dict[str, str] | None = None,
        etag: str | None = None,
    ) -> tuple[int, str | None, Any]:
        """Conditional GET for cache-friendly polling. Returns
        ``(status, etag, json)``: a ``304`` (the resource is unchanged) yields
        ``(304, etag, None)`` and does NOT count against GitHub's primary rate
        limit; a ``200`` yields ``(200, <new etag>, <parsed json>)``. Raises a
        typed ``GitHubError`` on any real failure (4xx/5xx other than 304).

        ``params`` is passed to httpx so query values (e.g. a branch with ``/``)
        are encoded correctly, not string-interpolated.
        """
        headers = {"If-None-Match": etag} if etag else None
        try:
            self._check_origin(path)
            resp = self._client.get(path, params=params, headers=headers)
        except httpx.RequestError as exc:
            raise NetworkError(exc) from exc
        if resp.status_code == 304:
            return 304, etag, None
        if not resp.is_success:
            raise classify_status(resp.status_code, resp.headers, resp.text, self.host)
        try:
            return 200, resp.headers.get("ETag"), resp.json()
        except ValueError as exc:
            raise ApiError(200, f"could not decode response: {exc}") from exc
