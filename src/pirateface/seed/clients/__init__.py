"""The user's torrent client: Transmission (RPC), qBittorrent (Web UI), or spill (Unix socket).

The implementations live in transmission.py, qbittorrent.py and spill.py; the shared refusal error,
tracker regexes and the help line in common.py. This module is the facade every caller imports.
"""

from pirateface.seed.clients.common import HELP, LoginRefused, RecheckStatus, is_pirateface
from pirateface.seed.clients.qbittorrent import QBittorrent
from pirateface.seed.clients.spill import Spill
from pirateface.seed.clients.transmission import Transmission

V2_CLIENTS = (QBittorrent, Spill)

__all__ = [
    "HELP",
    "V2_CLIENTS",
    "LoginRefused",
    "QBittorrent",
    "RecheckStatus",
    "Spill",
    "add",
    "is_pirateface",
    "running",
    "update_trackers",
    "v2_client",
    "v2_client_or_fail",
]


def v2_client():
    """The first running BitTorrent v2-capable client (qBittorrent or spill), or None."""
    return next((c for c in running() if isinstance(c, V2_CLIENTS)), None)


def _probe(client):
    """Return (instance, None), (None, LoginRefused), or (None, None) when unreachable."""
    try:
        return client(), None
    except LoginRefused as e:
        return None, e
    except Exception:  # not running, or remote access off
        return None, None


def v2_client_or_fail():
    """Connect to a running BitTorrent v2-capable client (qBittorrent or spill), or raise SeedError."""
    from pirateface.seed import user  # user imports this module

    refusal = None
    for cls in V2_CLIENTS:
        instance, error = _probe(cls)
        if instance is not None:
            return instance
        if error is not None:
            refusal = error
    if refusal is not None:
        raise user.SeedError(str(refusal)) from refusal
    raise user.SeedError(f"qBittorrent or spill is not reachable ({HELP})")


def running():
    """The clients that answer."""
    return [c for c in map(_connect, (Transmission, QBittorrent, Spill)) if c]


def _connect(client):
    """The client, or None if it isn't running. A client that refuses our login says so."""
    try:
        return client()
    except LoginRefused as e:
        print(f"    {e}")
        return None
    except Exception:  # not running, or remote access off
        return None


def add(data, save_dir, v1, prefer=None):
    """Add the torrent to the first client that answers, trying a running client of class prefer first.
    Returns what happened, or None if none could. A client that answered but refused names it and why."""
    errors = []
    for client in sorted(running(), key=lambda c: not (prefer and isinstance(c, prefer))):
        try:
            if client.has(v1):
                revive = getattr(client, "revive", None)
                if revive and revive(v1):
                    return f"Was stuck in {client.name}; rechecking it, then it seeds."
                return f"Already in {client.name}."
            client.add(data, save_dir)
            return f"Added to {client.name} with the files in {save_dir}. It checks them, then seeds."
        except Exception as e:
            errors.append(f"{client.name} refused it: {e}")
    if errors:
        from pirateface.seed import user  # user imports this module

        raise user.SeedError("; ".join(errors))
    return None


def update_trackers(mine):
    clients = running()
    if not clients:
        raise RuntimeError("no torrent client answered. " + HELP)
    for client in clients:
        added, current, skipped, extra = client.update_trackers(mine)
        print(f"    {client.name}: added to {added}, already had it {current}, not Pirate Face {skipped}.{extra}")
