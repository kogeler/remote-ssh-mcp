# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Minimal GitHub REST client and Actions helpers for the workflow adapters.

The job token arrives in ``GITHUB_TOKEN`` and is sent only to the GitHub API
and upload hosts over HTTPS. Redirects are never followed automatically: a
release-asset download follows exactly one HTTPS redirect without credentials.
The repository comes only from GitHub's ``GITHUB_REPOSITORY``; the job token
can act on no other repository, so a rename or a fork needs no code change.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import IO, Any

REPOSITORY_PATTERN = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?/[A-Za-z0-9._-]+"
)
API_ROOT = "https://api.github.com"
UPLOAD_ROOT = "https://uploads.github.com"
API_VERSION = "2022-11-28"
USER_AGENT = "remote-ssh-mcp-workflow"
JSON_MEDIA_TYPE = "application/vnd.github+json"
BINARY_MEDIA_TYPE = "application/octet-stream"
MAX_JSON_BYTES = 32 * 1024 * 1024
MAX_ASSET_BYTES = 512 * 1024 * 1024
MAX_PAGES = 100
PAGE_SIZE = 100
GET_ATTEMPTS = 3
TRANSIENT_STATUSES = frozenset({500, 502, 503, 504})
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
STABLE_VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
COMMIT_SHA = re.compile(r"[0-9a-f]{40}")
OUTPUT_NAME = re.compile(r"[a-z][a-z0-9_]*")


class WorkflowError(RuntimeError):
    """A workflow adapter refuses unexpected input or external state."""


@dataclass(frozen=True)
class Request:
    """One HTTPS request handed to a transport."""

    method: str
    url: str
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes | None = None
    limit: int = MAX_JSON_BYTES
    timeout: float = 60.0


@dataclass(frozen=True)
class Response:
    """A complete bounded response; header names are lowercase."""

    status: int
    headers: Mapping[str, str]
    body: bytes

    def header(self, name: str) -> str:
        """Return one header value or an empty string."""
        return self.headers.get(name.lower(), "")


Transport = Callable[[Request], Response]


def require_https(url: str) -> str:
    """Refuse every URL that is not absolute HTTPS."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise WorkflowError("refusing a non-HTTPS URL")
    return url


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Surface redirects as responses so credentials never follow them."""

    def redirect_request(self, *_arguments: object, **_keywords: object) -> None:
        return None


def _read_bounded(stream: IO[bytes], limit: int) -> bytes:
    data = stream.read(limit + 1)
    if len(data) > limit:
        raise WorkflowError("HTTP response exceeds its size limit")
    return data


def urllib_transport(request: Request) -> Response:
    """Send one request with urllib, returning HTTP errors as responses."""
    require_https(request.url)
    opener = urllib.request.build_opener(_NoRedirect)
    prepared = urllib.request.Request(
        request.url,
        data=request.body,
        method=request.method,
        headers=dict(request.headers),
    )
    try:
        with opener.open(prepared, timeout=request.timeout) as answer:  # nosec B310
            return Response(
                answer.status,
                {key.lower(): value for key, value in answer.headers.items()},
                _read_bounded(answer, request.limit),
            )
    except urllib.error.HTTPError as error:
        with error:
            headers = error.headers.items() if error.headers is not None else ()
            return Response(
                error.code,
                {key.lower(): value for key, value in headers},
                _read_bounded(error, request.limit),
            )


def send(
    transport: Transport,
    request: Request,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> Response:
    """Send a request, retrying only an idempotent GET after a transient failure."""
    attempts = GET_ATTEMPTS if request.method == "GET" else 1
    for attempt in range(1, attempts + 1):
        try:
            response = transport(request)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
            if attempt == attempts:
                raise WorkflowError(
                    f"{request.method} {_display(request.url)} failed: {error}"
                ) from None
        else:
            if response.status not in TRANSIENT_STATUSES or attempt == attempts:
                return response
        sleep(2.0 * attempt)
    raise AssertionError("unreachable")


def _display(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    return f"{parsed.hostname}{parsed.path}"


def _message(response: Response) -> str:
    try:
        payload = json.loads(response.body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return ""
    message = payload.get("message") if isinstance(payload, dict) else None
    return f": {message[:200]}" if isinstance(message, str) else ""


def decode_json(response: Response, *, source: str) -> Any:
    """Decode a JSON body or fail with the request source."""
    try:
        return json.loads(response.body)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise WorkflowError(f"{source} returned malformed JSON") from error


def public_json(
    url: str,
    *,
    transport: Transport = urllib_transport,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[int, Any]:
    """GET a public JSON document without credentials: (status, body or None)."""
    response = send(
        transport,
        Request(
            "GET",
            require_https(url),
            {"Accept": "application/json", "User-Agent": USER_AGENT},
        ),
        sleep=sleep,
    )
    if response.status != 200:
        return response.status, None
    return 200, decode_json(response, source=_display(url))


class GitHub:
    """Repository-bound GitHub REST client authenticated by the job token."""

    def __init__(
        self,
        repository: str,
        token: str,
        *,
        transport: Transport = urllib_transport,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if REPOSITORY_PATTERN.fullmatch(repository) is None or repository.endswith(
            ("/.", "/..")
        ):
            raise WorkflowError(f"invalid GITHUB_REPOSITORY {repository!r}")
        if not token:
            raise WorkflowError("GITHUB_TOKEN is required")
        owner, name = repository.split("/", 1)
        self.repository = repository
        self.prefix = (
            f"/repos/{urllib.parse.quote(owner, safe='')}"
            f"/{urllib.parse.quote(name, safe='')}"
        )
        self._token = token
        self._transport = transport
        self._sleep = sleep

    @classmethod
    def from_environment(
        cls,
        environ: Mapping[str, str] | None = None,
        **options: Any,
    ) -> GitHub:
        """Build the client from the Actions repository and job token."""
        environment = os.environ if environ is None else environ
        return cls(
            environment.get("GITHUB_REPOSITORY", ""),
            environment.get("GITHUB_TOKEN", ""),
            **options,
        )

    def path(self, suffix: str) -> str:
        """Return an API path below this repository."""
        return f"{self.prefix}{suffix}"

    def request(
        self,
        method: str,
        path: str,
        *,
        accept: str = JSON_MEDIA_TYPE,
        body: bytes | None = None,
        content_type: str | None = None,
        root: str = API_ROOT,
        limit: int = MAX_JSON_BYTES,
        timeout: float = 60.0,
    ) -> Response:
        """Send one authenticated request below an allowed GitHub root."""
        if root not in (API_ROOT, UPLOAD_ROOT) or not path.startswith("/"):
            raise WorkflowError("refusing a request outside the GitHub API")
        headers = {
            "Accept": accept,
            "Authorization": f"Bearer {self._token}",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": API_VERSION,
        }
        if content_type is not None:
            headers["Content-Type"] = content_type
        return send(
            self._transport,
            Request(method, root + path, headers, body, limit, timeout),
            sleep=self._sleep,
        )

    def json(
        self,
        method: str,
        path: str,
        *,
        payload: object = None,
        expected: Iterable[int] = (200,),
    ) -> Any:
        """Send JSON and require one of the expected statuses."""
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        response = self.request(
            method,
            path,
            body=body,
            content_type=None if body is None else "application/json",
        )
        if response.status not in tuple(expected):
            raise WorkflowError(
                f"GitHub {method} {path} returned HTTP {response.status}"
                f"{_message(response)}"
            )
        return decode_json(response, source=f"GitHub {method} {path}")

    def optional(self, path: str) -> Any | None:
        """GET a JSON resource, returning None when it does not exist."""
        response = self.request("GET", path)
        if response.status == 404:
            return None
        if response.status != 200:
            raise WorkflowError(
                f"GitHub GET {path} returned HTTP {response.status}{_message(response)}"
            )
        return decode_json(response, source=f"GitHub GET {path}")

    def paginate(self, path: str) -> list[dict[str, Any]]:
        """Collect every object of a paginated list."""
        separator = "&" if "?" in path else "?"
        items: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            batch = self.json(
                "GET", f"{path}{separator}per_page={PAGE_SIZE}&page={page}"
            )
            if not isinstance(batch, list) or not all(
                isinstance(item, dict) for item in batch
            ):
                raise WorkflowError(f"GitHub GET {path} did not return a list")
            items.extend(batch)
            if len(batch) < PAGE_SIZE:
                return items
        raise WorkflowError(f"GitHub GET {path} exceeds {MAX_PAGES} pages")

    def file(self, path: str, ref: str) -> str:
        """Read one UTF-8 repository file at an exact ref."""
        if not re.fullmatch(r"[A-Za-z0-9._/-]+", ref):
            raise WorkflowError("refusing an unexpected Git ref")
        quoted = urllib.parse.quote(path)
        document = self.json(
            "GET", self.path(f"/contents/{quoted}?ref={urllib.parse.quote(ref)}")
        )
        if (
            not isinstance(document, dict)
            or document.get("type") != "file"
            or document.get("encoding") != "base64"
            or not isinstance(document.get("content"), str)
        ):
            raise WorkflowError(f"{path} is not a base64-encoded repository file")
        try:
            return base64.b64decode(
                document["content"].replace("\n", ""), validate=True
            ).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as error:
            raise WorkflowError(f"{path} at {ref} is not UTF-8 text") from error

    def download_asset(self, asset_id: int) -> bytes:
        """Download one release asset, following its redirect without credentials."""
        response = self.request(
            "GET",
            self.path(f"/releases/assets/{int(asset_id)}"),
            accept=BINARY_MEDIA_TYPE,
            limit=MAX_ASSET_BYTES,
            timeout=300.0,
        )
        if response.status in REDIRECT_STATUSES:
            location = require_https(response.header("location"))
            response = send(
                self._transport,
                Request(
                    "GET",
                    location,
                    {"Accept": BINARY_MEDIA_TYPE, "User-Agent": USER_AGENT},
                    limit=MAX_ASSET_BYTES,
                    timeout=300.0,
                ),
                sleep=self._sleep,
            )
        if response.status != 200:
            raise WorkflowError(
                f"release asset {asset_id} download returned HTTP {response.status}"
            )
        return response.body

    def upload_asset(self, release_id: int, name: str, data: bytes) -> Any:
        """Upload one release asset and return GitHub's asset record."""
        query = urllib.parse.urlencode({"name": name})
        response = self.request(
            "POST",
            self.path(f"/releases/{int(release_id)}/assets?{query}"),
            body=data,
            content_type=BINARY_MEDIA_TYPE,
            root=UPLOAD_ROOT,
            timeout=300.0,
        )
        if response.status != 201:
            raise WorkflowError(
                f"release asset upload of {name} returned HTTP {response.status}"
                f"{_message(response)}"
            )
        return decode_json(response, source=f"upload of {name}")


def _escape(message: str) -> str:
    return message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def annotate(
    level: str,
    message: str,
    *,
    environ: Mapping[str, str] | None = None,
    stream: IO[str] | None = None,
) -> None:
    """Emit an Actions annotation, or plain text outside Actions."""
    environment = os.environ if environ is None else environ
    output = sys.stdout if stream is None else stream
    if environment.get("GITHUB_ACTIONS") == "true":
        print(f"::{level}::{_escape(message)}", file=output, flush=True)
    else:
        print(f"{level}: {message}", file=output, flush=True)


def write_outputs(
    values: Mapping[str, str],
    *,
    environ: Mapping[str, str] | None = None,
    stream: IO[str] | None = None,
) -> None:
    """Append step outputs; Actions requires the output file to exist."""
    environment = os.environ if environ is None else environ
    for name, value in values.items():
        if not OUTPUT_NAME.fullmatch(name) or "\n" in value or "\r" in value:
            raise WorkflowError(f"invalid step output {name!r}")
    lines = "".join(f"{name}={value}\n" for name, value in values.items())
    path = environment.get("GITHUB_OUTPUT", "")
    if path:
        with open(path, "a", encoding="utf-8") as output:
            output.write(lines)
    elif environment.get("GITHUB_ACTIONS") == "true":
        raise WorkflowError("GITHUB_OUTPUT is required inside GitHub Actions")
    else:
        (sys.stdout if stream is None else stream).write(lines)


def stable_version(value: str, *, source: str) -> str:
    """Return a canonical stable X.Y.Z version or fail."""
    normalized = value.strip()
    if STABLE_VERSION.fullmatch(normalized) is None:
        raise WorkflowError(f"{source} is not a stable X.Y.Z version")
    return normalized
