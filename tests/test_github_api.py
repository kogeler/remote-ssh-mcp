# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""The workflow adapters' GitHub client, without the network."""

from __future__ import annotations

import base64
import io
import json
import urllib.error
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar, Self

import pytest

from tests.workflow_scripts import load_script

github_api = load_script("github_api")
REPOSITORY = "kogeler/remote-ssh-mcp"


class Transport:
    """Answers requests in order and records them."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.requests: list[Any] = []

    def __call__(self, request: Any) -> Any:
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def response(status: int, body: object = b"", **headers: str) -> Any:
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    return github_api.Response(status, {k.lower(): v for k, v in headers.items()}, data)


def client(transport: Transport, sleeps: list[float] | None = None) -> Any:
    record = [] if sleeps is None else sleeps
    return github_api.GitHub(
        REPOSITORY, "token-value", transport=transport, sleep=record.append
    )


@pytest.mark.parametrize(
    "repository",
    ["", "owner", "owner/", "/name", "owner/name/x", "owner/..", "-owner/name", "o?/n"],
)
def test_client_refuses_malformed_repositories(repository: str) -> None:
    with pytest.raises(github_api.WorkflowError, match="invalid GITHUB_REPOSITORY"):
        github_api.GitHub(repository, "token")
    with pytest.raises(github_api.WorkflowError, match="invalid GITHUB_REPOSITORY"):
        github_api.GitHub.from_environment(
            {"GITHUB_REPOSITORY": repository, "GITHUB_TOKEN": "token"}
        )


def test_client_uses_the_repository_github_reports() -> None:
    with pytest.raises(github_api.WorkflowError, match="GITHUB_TOKEN"):
        github_api.GitHub(REPOSITORY, "")
    for repository in (REPOSITORY, "someone/renamed.repo_1"):
        built = github_api.GitHub.from_environment(
            {"GITHUB_REPOSITORY": repository, "GITHUB_TOKEN": "token"}
        )
        assert built.path("/releases") == f"/repos/{repository}/releases"


def test_requests_carry_the_token_only_to_github_api_hosts() -> None:
    transport = Transport(response(200, {"ok": True}))
    github = client(transport)

    assert github.json("GET", github.path("/releases/latest")) == {"ok": True}
    request = transport.requests[0]
    assert request.url == f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
    assert request.headers["Authorization"] == "Bearer token-value"
    assert request.headers["X-GitHub-Api-Version"] == github_api.API_VERSION
    with pytest.raises(github_api.WorkflowError, match="outside the GitHub API"):
        github.request("GET", "/x", root="https://example.com")
    with pytest.raises(github_api.WorkflowError, match="outside the GitHub API"):
        github.request("GET", "https://api.github.com/x")


def test_asset_download_follows_one_https_redirect_without_credentials() -> None:
    transport = Transport(
        response(302, location="https://objects.example/asset?signature=1"),
        response(200, b"asset bytes"),
    )

    assert client(transport).download_asset(7) == b"asset bytes"
    first, second = transport.requests
    assert first.url.endswith(f"/repos/{REPOSITORY}/releases/assets/7")
    assert first.headers["Accept"] == "application/octet-stream"
    assert "Authorization" not in second.headers
    assert second.url == "https://objects.example/asset?signature=1"

    insecure = Transport(response(302, location="http://objects.example/asset"))
    with pytest.raises(github_api.WorkflowError, match="non-HTTPS"):
        client(insecure).download_asset(7)
    missing = Transport(response(404))
    with pytest.raises(github_api.WorkflowError, match="HTTP 404"):
        client(missing).download_asset(7)


def test_get_retries_transient_failures_but_writes_never_retry() -> None:
    sleeps: list[float] = []
    transport = Transport(
        urllib.error.URLError("reset"), response(503), response(200, [])
    )
    assert client(transport, sleeps).json("GET", "/repos/x") == []
    assert sleeps == [2.0, 4.0]

    exhausted = Transport(*(urllib.error.URLError("down") for _ in range(3)))
    with pytest.raises(github_api.WorkflowError, match="failed"):
        client(exhausted).json("GET", "/repos/x")

    write = Transport(response(502, {"message": "bad gateway"}))
    with pytest.raises(github_api.WorkflowError, match="HTTP 502: bad gateway"):
        client(write).json("PATCH", "/repos/x", payload={"body": "b"})
    assert len(write.requests) == 1


def test_pagination_collects_every_page_and_requires_lists() -> None:
    first = [{"id": index} for index in range(100)]
    transport = Transport(response(200, first), response(200, [{"id": 100}]))

    assert len(client(transport).paginate("/repos/x/releases")) == 101
    assert transport.requests[1].url.endswith("?per_page=100&page=2")
    with pytest.raises(github_api.WorkflowError, match="did not return a list"):
        client(Transport(response(200, {"id": 1}))).paginate("/repos/x")


def test_optional_and_file_reads() -> None:
    encoded = base64.b64encode(b"1.2.3\n").decode()
    transport = Transport(
        response(404),
        response(
            200,
            {
                "type": "file",
                "encoding": "base64",
                "content": encoded[:4] + "\n" + encoded[4:],
            },
        ),
        response(200, [{"type": "file"}]),
        response(500),
        response(500),
        response(500),
    )
    github = client(transport)

    assert github.optional("/repos/x/releases/tags/1.2.3") is None
    assert github.file(".version", "a" * 40) == "1.2.3\n"
    assert transport.requests[1].url.endswith(f"/contents/.version?ref={'a' * 40}")
    with pytest.raises(github_api.WorkflowError, match="not a base64-encoded"):
        github.file(".version", "main")
    with pytest.raises(github_api.WorkflowError, match="HTTP 500"):
        github.optional("/repos/x")
    with pytest.raises(github_api.WorkflowError, match="unexpected Git ref"):
        github.file(".version", "main; rm -rf /")


def test_upload_requires_created_and_uses_the_upload_host() -> None:
    transport = Transport(response(201, {"name": "a b"}), response(422))
    github = client(transport)

    assert github.upload_asset(9, "a b", b"data") == {"name": "a b"}
    request = transport.requests[0]
    assert request.url == (
        f"https://uploads.github.com/repos/{REPOSITORY}/releases/9/assets?name=a+b"
    )
    assert request.headers["Content-Type"] == "application/octet-stream"
    assert request.body == b"data"
    with pytest.raises(github_api.WorkflowError, match="HTTP 422"):
        github.upload_asset(9, "a", b"data")


def test_public_json_sends_no_credentials() -> None:
    transport = Transport(response(200, {"info": {}}), response(404))

    assert github_api.public_json(
        "https://pypi.org/pypi/x/json", transport=transport
    ) == (
        200,
        {"info": {}},
    )
    assert "Authorization" not in transport.requests[0].headers
    assert github_api.public_json("https://pypi.org/x", transport=transport) == (
        404,
        None,
    )
    with pytest.raises(github_api.WorkflowError, match="non-HTTPS"):
        github_api.public_json("http://pypi.org/x", transport=transport)


def test_urllib_transport_surfaces_redirects_and_bounds_bodies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Answer(io.BytesIO):
        status = 200
        headers: ClassVar[dict[str, str]] = {"Content-Type": "application/json"}

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_arguments: object) -> None:
            self.close()

    opened: list[Any] = []

    class Opener:
        def __init__(self, body: Callable[[], Any]) -> None:
            self.body = body

        def open(self, request: Any, timeout: float) -> Any:
            opened.append((request, timeout))
            return self.body()

    monkeypatch.setattr(
        github_api.urllib.request,
        "build_opener",
        lambda *_handlers: Opener(lambda: Answer(b'{"a": 1}')),
    )
    answer = github_api.urllib_transport(
        github_api.Request("GET", "https://api.github.com/x", {"A": "b"}, limit=8)
    )
    assert answer.status == 200 and answer.body == b'{"a": 1}'
    assert answer.headers["content-type"] == "application/json"

    def redirect() -> Any:
        raise urllib.error.HTTPError(
            "https://api.github.com/x",
            302,
            "Found",
            {"Location": "https://o/x"},
            io.BytesIO(b""),  # type: ignore[arg-type]
        )

    monkeypatch.setattr(
        github_api.urllib.request, "build_opener", lambda *_handlers: Opener(redirect)
    )
    redirected = github_api.urllib_transport(
        github_api.Request("GET", "https://api.github.com/x")
    )
    assert redirected.status == 302 and redirected.header("Location") == "https://o/x"

    monkeypatch.setattr(
        github_api.urllib.request,
        "build_opener",
        lambda *_handlers: Opener(lambda: Answer(b"x" * 9)),
    )
    with pytest.raises(github_api.WorkflowError, match="size limit"):
        github_api.urllib_transport(
            github_api.Request("GET", "https://api.github.com/x", limit=8)
        )
    with pytest.raises(github_api.WorkflowError, match="non-HTTPS"):
        github_api.urllib_transport(github_api.Request("GET", "file:///etc/passwd"))
    assert github_api._NoRedirect().redirect_request() is None


def test_outputs_and_annotations(tmp_path: Path) -> None:
    output = tmp_path / "output"
    github_api.write_outputs(
        {"release_required": "true", "version": "1.2.3"},
        environ={"GITHUB_OUTPUT": str(output)},
    )
    assert output.read_text() == "release_required=true\nversion=1.2.3\n"
    with pytest.raises(github_api.WorkflowError, match="invalid step output"):
        github_api.write_outputs({"x": "a\nb"}, environ={"GITHUB_OUTPUT": str(output)})
    with pytest.raises(github_api.WorkflowError, match="GITHUB_OUTPUT is required"):
        github_api.write_outputs({"x": "1"}, environ={"GITHUB_ACTIONS": "true"})
    printed = io.StringIO()
    github_api.write_outputs({"x": "1"}, environ={}, stream=printed)
    assert printed.getvalue() == "x=1\n"

    stream = io.StringIO()
    github_api.annotate(
        "error", "50%\nnext", environ={"GITHUB_ACTIONS": "true"}, stream=stream
    )
    github_api.annotate("notice", "plain", environ={}, stream=stream)
    assert stream.getvalue() == "::error::50%25%0Anext\nnotice: plain\n"
    assert github_api.stable_version(" 1.2.3\n", source="x") == "1.2.3"
    with pytest.raises(github_api.WorkflowError, match="stable X.Y.Z"):
        github_api.stable_version("v1.2.3", source="x")
