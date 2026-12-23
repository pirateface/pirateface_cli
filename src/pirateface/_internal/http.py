"""Shared HTTP plumbing for every outbound request: the User-Agent pf sends, and the one way to open a request.

Redirect policy is the one distinction between the four stacks: the Pirate Face API never follows a redirect
(an answer means one request against the host it named, so a credential is never carried to another host),
while Hugging Face follows redirects to a CDN but strips the Authorization header when the redirect crosses
hosts. Callers pick a policy explicitly; the opener is shared."""

import functools
import json
import urllib.parse
import urllib.request
from importlib.metadata import version as _pkg_version

from pirateface._internal import hanging

# policy names: how a redirect is handled.
NO_REDIRECTS = "none"
SAME_HOST_AUTH = "same-host-auth"
SAME_HOST = "same-host"
AVOID_HANGING = "avoid-hanging"


class NoRedirects(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: an answer means one request against the host it named. Returning None is what
    hands the 3xx back to the caller, so a credential on a request is not carried to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class SameHostAuth(urllib.request.HTTPRedirectHandler):
    """Follow redirects, but send the bearer token only to the host it was meant for: LFS files redirect to a
    CDN on another host, which needs no token."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new and urllib.parse.urlsplit(new.full_url)[:2] != urllib.parse.urlsplit(req.full_url)[:2]:
            new.remove_header("Authorization")
        return new


class OtherHost(Exception):
    """A redirect to another host, for the caller to request without the token."""

    def __init__(self, url):
        super().__init__("redirected to another host")
        self.url = url


class SameHost(SameHostAuth):
    """Follow redirects on the same host, and raise OtherHost for one that leaves it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new and urllib.parse.urlsplit(new.full_url)[:2] != urllib.parse.urlsplit(req.full_url)[:2]:
            fp.close()
            raise OtherHost(new.full_url)
        return new


_OPENERS = {
    NO_REDIRECTS: urllib.request.build_opener(NoRedirects()),
    SAME_HOST_AUTH: urllib.request.build_opener(SameHostAuth()),
}


@functools.cache
def _work_opener(policy):
    """Built on first use: only pf work needs these, and each one loads the CA certificates."""
    if policy == SAME_HOST:
        return urllib.request.build_opener(SameHost())
    return urllib.request.build_opener(SameHostAuth(), hanging.Handler())


def open(prepared_request, timeout, policy):
    """Open a prepared Request with the policy's opener. policy is one of the names above."""
    opener = _OPENERS.get(policy) or _work_opener(policy)
    return opener.open(prepared_request, timeout=timeout)


def open_request(url, timeout, *, headers=None, policy, method=None, data=None):
    """Open a request for url with the given policy and timeout. Raises whatever the opener raises."""
    return open(request(url, headers=headers, data=data, method=method), timeout=timeout, policy=policy)


def request_json(url, timeout, *, headers=None, policy, parse=json.loads, method=None, data=None):
    """(HTTP status, parse(body)) of url. Raises whatever the opener raises."""
    with open_request(url, timeout, headers=headers, policy=policy, method=method, data=data) as r:
        return r.status, parse(r.read())


def version():
    """The installed version of pirateface. Shared by the User-Agent and the site's answer checks."""
    return _pkg_version("pirateface")


def user_agent():
    """The User-Agent every outbound request carries: pirateface/<version>."""
    return f"pirateface/{version()}"


def request(url, headers=None, data=None, method=None):
    """A Request for url carrying the User-Agent, with the given extra headers/data/method."""
    return urllib.request.Request(
        url,
        data=data,
        headers={"User-Agent": user_agent(), **(headers or {})},
        method=method,
    )


def retryable_status(status):
    """A status worth asking again after a pause: a timeout, rate limiting, a 3xx this client cannot turn
    into an answer, or a server error."""
    return status in (408, 425, 429) or 300 <= status < 400 or status >= 500
