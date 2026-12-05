"""Typed answers and the exceptions the client raises."""

import enum
from dataclasses import dataclass


class Status(enum.Enum):
    """What the site said about a repo. FOUND carries the site's entry; the other three are answers with no
    entry. All four are kept as one typed value, never as a dict/enum union the caller has to discriminate."""

    FOUND = "found"
    NOT_LISTED = "not listed"  # a 404
    LICENSE_REQUIRED = "licence terms to accept first"  # the site's own JSON 401/403
    UNUSABLE = "an answer this client cannot use"  # any other 4xx, or JSON that isn't an entry


@dataclass(frozen=True)
class SiteAnswer:
    """One lookup's typed result: `status` discriminates, `entry` is the site's entry only when `status` is
    Status.FOUND. Any other combination is not constructed."""

    status: Status
    entry: dict | None = None

    @property
    def found(self):
        return self.status is Status.FOUND

    @property
    def not_listed(self):
        return self.status is Status.NOT_LISTED

    @property
    def license_required(self):
        return self.status is Status.LICENSE_REQUIRED

    @property
    def unusable(self):
        return self.status is Status.UNUSABLE


class Unreachable(Exception):
    """pirateface.co didn't answer: distinct from "this repo isn't listed"."""


class Unreadable(Exception):
    """The site answered, and the answer could not be read. Not an outage: it is never kept as an answer
    and never marks the client down. Distinct from Unreachable on purpose, because _site_answer treats
    every Unreachable as a dead site."""
