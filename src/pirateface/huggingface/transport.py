"""huggingface_hub HTTP transport that answers in Hugging Face's place: for repos only Pirate Face has, and for
any repo Pirate Face lists while Hugging Face does not answer."""

import contextvars
import re
import sys
import urllib.parse
from dataclasses import dataclass

from pirateface import ui
from pirateface.client import api
from pirateface.huggingface import responses
from pirateface.index import mirror

# Hugging Face API paths answered for repos only Pirate Face has (pirateface/ is answered by Pirate Face first).
INFO = re.compile(r"/api/models/([\w.-]+/[\w.-]+)(?:/revision/([^/]+))?")
TREE = re.compile(r"/api/models/([\w.-]+/[\w.-]+)/tree/([^/]+)(?:/(.+))?")
RESOLVE = re.compile(r"/([\w.-]+/[\w.-]+)/resolve/([^/]+)/(.+)")
PF_NAMESPACE = "pirateface"
HUB = "https://huggingface.co"
# (repo_id, path) -> the listing that file's metadata came from, so the hook checks the bytes against it.
ANSWERED = {}


@dataclass
class Download:
    repo_id: str
    # None until we see the actual HEAD. A custom transport may bypass us, and cached Xet trees skip HEAD.
    authenticated: bool | None


DOWNLOAD = contextvars.ContextVar("pirateface_download", default=None)


def authenticated(headers):
    return any(str(name).lower() in ("authorization", "cookie") for name in headers or ())


def report_unreadable(repo_id, next_step):
    """The site answered and its answer could not be read. Say so once per repo, naming what answers instead,
    because each caller falls back somewhere different."""
    if ui.once(("listing unreadable", repo_id)):
        ui.note("hf", f"{repo_id}  Pirate Face's listing could not be read; {next_step}")


def listing(repo_id):
    """The site's listing for the repo, or the cached index's while the site is down or its answer cannot be
    read; None if neither has it."""
    try:
        return api.listed(repo_id)
    except (api.Unreachable, api.Unreadable) as e:
        if isinstance(e, api.Unreadable):
            report_unreadable(repo_id, "trying the cached index")
        return mirror.listing(repo_id)


def install():
    """Answer for repos only Pirate Face has, in huggingface_hub's HTTP client."""
    try:
        from huggingface_hub.utils import _http

        _wrap(_http)
    except (ImportError, AttributeError) as e:
        print(f"[pirateface] Pirate Face transport disabled: {e}", file=sys.stderr, flush=True)


def _requests_in(raw_path, namespace):
    """Yield (pattern, answer, repo_id, other captures) for each Hugging Face API path the request matches."""
    for pattern, answer in (
        (TREE, responses.tree),
        (INFO, responses.info),
        (RESOLVE, responses.resolve),
    ):
        m = pattern.fullmatch(raw_path)
        if not m or (namespace is not None and m[1].split("/")[0].lower() != namespace):
            continue
        # Match on the raw path so a / inside a revision (refs/pr/1 arrives as refs%2Fpr%2F1) stays
        # one segment, then unquote the captures.
        yield pattern, answer, urllib.parse.unquote(m[1]), [urllib.parse.unquote(g) if g else g for g in m.groups()[1:]]


def _look_up(find, repo):
    """What find has for the repo; None when the site is down or its answer cannot be read."""
    try:
        return find(repo)
    except api.Unreachable:
        return None
    except api.Unreadable:
        # The site answered and we could not read it: say so once, then ask Hugging Face.
        report_unreadable(repo, "asking Hugging Face")
        return None


def _note_stand_in(repo, found):
    """Say once per repo that Pirate Face answers because Hugging Face did not."""
    if ui.once(("hf did not answer", repo)):
        ui.note(
            "hf",
            f"{repo}  Hugging Face did not answer: commit {found['commit'][:12]} and its files from {found['trust']}",
        )


def _wrap(http):
    import httpx2
    from huggingface_hub import constants

    def hub_read(request):
        return (
            request.method in ("GET", "HEAD")
            and request.url.scheme == "https"
            and request.url.host == "huggingface.co"
            and request.url.port is None
        )

    def remember_response(response):
        # httpx2 copies extensions to the next request even when it drops Authorization or Cookie.
        # Response hooks also see redirects through mounts that bypass our transport.
        request = response.request
        signed = authenticated(request.headers)
        if response.has_redirect_location and (signed or not hub_read(request)):
            request.extensions["pirateface_skip"] = True
        download = DOWNLOAD.get()
        if download is None:
            return
        if signed:
            download.authenticated = True
        elif (
            download.authenticated is None
            and request.method == "HEAD"
            and hub_read(request)
            and not request.extensions.get("pirateface_skip")
            and request.url.path.startswith(f"/{download.repo_id}/resolve/")
        ):
            download.authenticated = False

    class Transport(httpx2.BaseTransport):
        def __init__(self, inner):
            self.inner = inner

        def handle_request(self, request):
            # Missing or unreachable is indistinguishable from private on a signed-in or custom Hub.
            # Anonymous requests are answered for any repo; signed-in ones only for the pirateface namespace.
            download = DOWNLOAD.get()
            signed = authenticated(request.headers)
            if signed and download is not None:
                download.authenticated = True  # a credential may come from the HTTP client itself
            if (
                not hub_read(request)
                or request.extensions.get("pirateface_skip")
                or constants.ENDPOINT != HUB
                or constants.HF_HUB_OFFLINE
            ):
                return self.inner.handle_request(request)
            # httpx2's .path is already decoded. Keep escapes until after matching the path segments.
            raw_path = request.url.raw_path.partition(b"?")[0].decode("ascii")
            # A custom transport may still sign the request. Only preempt the stock transport.
            if type(self.inner) is httpx2.HTTPTransport and (
                answered := self._answer(request, raw_path, api.pf_only, PF_NAMESPACE)
            ):
                return answered
            if signed or (download is not None and download.authenticated):
                return self.inner.handle_request(request)
            try:
                response = self.inner.handle_request(request)
            except httpx2.TransportError:
                # No answer at all (DNS, refused, timeout, proxy): Pirate Face answers for what it lists.
                if answered := self._answer(request, raw_path, listing):
                    return answered
                raise
            # Hugging Face says "repository not found" as a 401 or 404 RepositoryNotFound:
            # an answer, so only a repo only Pirate Face has is answered. A 5xx or 408 is no answer at all.
            missing = response.status_code == 401 or response.headers.get("X-Error-Code") == "RepositoryNotFound"
            down = response.status_code == 408 or response.status_code >= 500
            find = listing if down else api.pf_only if missing else None
            if find and (answered := self._answer(request, raw_path, find)):
                response.close()
                return answered
            return response

        def _answer(self, request, raw_path, find, namespace=None):
            if namespace != PF_NAMESPACE and authenticated(request.headers):
                # Credentials added by the inner transport; the pirateface namespace still answers.
                return None
            for pattern, answer, repo, rest in _requests_in(raw_path, namespace):
                found = _look_up(find, repo)
                if not found:
                    continue
                if find is listing:
                    _note_stand_in(repo, found)
                status, headers, body = answer(found, request.method, *rest)
                if pattern is RESOLVE and status < 400:
                    ANSWERED[(repo, rest[1])] = found
                if body is None:
                    return httpx2.Response(status, headers=headers, request=request)
                return httpx2.Response(status, headers=headers, json=body, request=request)
            return None

        def close(self):
            self.inner.close()

    make = http._GLOBAL_CLIENT_FACTORY

    def factory():
        client = make()
        client.event_hooks["response"].append(remember_response)
        client._transport = Transport(client._transport)
        if hasattr(client, "_mounts"):
            client._mounts = {p: (None if t is None else Transport(t)) for p, t in client._mounts.items()}
        return client

    http.set_client_factory(factory)
