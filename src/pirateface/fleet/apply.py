"""What one plan asks the Smart Seeding directory to do: which models' missing files to fetch, and which held
files to evict. Pure decisions -- no disk, no network -- so the budget and eviction rules are testable
without a swarm. Eviction happens only when higher-priority files need the space, and only for the
held files the plan's evict list names."""

from dataclasses import dataclass, field

from pirateface.fleet import store
from pirateface.fleet.plan import PlanFile, PlanModel


@dataclass(frozen=True)
class FetchJob:
    """One model's files the Smart Seeding directory does not hold yet."""

    model: PlanModel
    files: tuple[PlanFile, ...]


@dataclass
class Decision:
    jobs: list = field(default_factory=list)
    evictions: list = field(default_factory=list)
    skipped: list = field(default_factory=list)  # (repo_id, path or None, reason) files not fetched this cycle


class Stalls:
    """Fetch attempts per model that ended without progress. After `after` in a row a model is parked until
    `seconds` later; decide() passes over parked models, so their missing files reserve no budget while
    models that do arrive use it. Held files of a parked model stay held and counted. When the park ends
    the model gets one attempt; another failure without progress parks it again. Pure: the caller
    supplies the clock."""

    def __init__(self, after, seconds):
        self.after = after
        self.seconds = seconds
        self._count = {}
        self._until = {}

    def record(self, infohash, progressed, now):
        """One finished attempt. Returns the time the model is parked until when this attempt parks it."""
        if progressed:
            self._count.pop(infohash, None)
            self._until.pop(infohash, None)
            return None
        count = self._count.get(infohash, 0) + 1
        self._count[infohash] = count
        if self.after > 0 and count >= self.after:
            self._count[infohash] = self.after - 1  # one more failure after the park re-parks it
            self._until[infohash] = now + self.seconds
            return self._until[infohash]
        return None

    def parked(self, now):
        """{infohash: parked until} for every model still parked at `now`."""
        return {infohash: until for infohash, until in self._until.items() if until > now}


def decide(plan, held, budget_bytes, fleet_dir, parked=None):
    """The fetch jobs and evictions this plan needs, in plan order (the plan's priority order).

        `held` is the manifest's entries with files that are gone already pruned. Bytes occupied by held
        files count against the budget. Files are packed one at a time, the way the plan packs them: a file
        is fetched only while the total stays within budget_bytes, evicting named held files first when the
        space is not there. A file too big for the budget is skipped without evicting anything for it. The plan's evict array is
    the set of eligible candidates, not a resolved drop list: only the least-priority candidates needed
    to free the space are dropped, most-wanted held files never.

    `parked` (infohash -> until, from Stalls.parked) names models whose recent fetches made no progress: their
    missing files are neither fetched nor counted against the budget this cycle; what they hold is kept."""
    decision = Decision()
    parked = parked or {}
    # Partials are on disk but unusable: the plan must still ask the worker to fetch them.
    held_keys = {(entry.infohash, entry.path) for entry in held if not entry.partial}
    occupied = store.occupied_bytes(fleet_dir, held)
    evict_pool = list(store.evictable(held, plan.evict))
    # A parked model's files are kept whole: parking must not throw away what it already fetched.
    evict_pool = [entry for entry in evict_pool if entry.infohash not in parked]
    # The plan's evict list is a set of candidates, not a drop list: order it least priority first
    # (superseded files the plan no longer lists, then the last-ranked models), so the minimum needed
    # is dropped and the most-wanted held files survive.
    ranks = {}
    for rank, model in enumerate(plan.models):
        ranks[model.infohash] = rank
        ranks[model.repo_id] = rank
    evict_pool.sort(key=lambda entry: ranks.get(entry.infohash, ranks.get(entry.repo_id, len(ranks))), reverse=True)
    for rank, model in enumerate(plan.models):
        if model.infohash in parked:
            missing = [file for file in model.files if (model.infohash, file.path) not in held_keys]
            if missing:
                decision.skipped.append(
                    (model.repo_id, None, f"parked: its last fetches added nothing; {len(missing)} files wait")
                )
            continue
        fitting = []
        for file in model.files:
            if (model.infohash, file.path) in held_keys:
                continue
            need = file.size_bytes
            # A partial of this very file is not free for another one: its bytes are re-checked by
            # the fetch (download.py), so it is never evicted here, and only the bytes it does not
            # yet hold count against the budget. The partial is taken from held, not the eviction
            # pool: the plan's evict list rarely names a partial, and the credit must apply anyway.
            # It is credited with the bytes on disk now -- the same live measure occupied_bytes uses
            # for partials -- so the credit and the occupancy cannot disagree.
            mine = [
                entry for entry in held if entry.partial and (entry.infohash, entry.path) == (model.infohash, file.path)
            ]
            carried = 0
            for entry in mine:
                try:
                    carried += store.allocated_bytes(store.file_path(fleet_dir, entry))
                except OSError:
                    carried += entry.size_bytes
            need -= min(need, carried)
            # Evict only when the file fits after the evictions: a file too big for the budget is
            # skipped without taking anything held down with it.
            evicting = []
            room = occupied
            for entry in evict_pool:
                if room + need <= budget_bytes:
                    break
                if entry in mine:
                    continue
                # Complete files at this priority or higher must remain seeded.
                if not entry.partial and ranks.get(entry.infohash, ranks.get(entry.repo_id, len(ranks))) <= rank:
                    continue
                evicting.append(entry)
                room -= entry.size_bytes
            if room + need > budget_bytes:
                left = max(budget_bytes - occupied, 0)
                decision.skipped.append(
                    (model.repo_id, file.path, f"needs {need} bytes and only {left} are left in the budget")
                )
                continue
            if evicting or mine:
                spoken_for = {id(entry) for entry in evicting} | {id(entry) for entry in mine}
                evict_pool = [entry for entry in evict_pool if id(entry) not in spoken_for]
            decision.evictions.extend(evicting)
            occupied = room + need
            fitting.append(file)
        if fitting:
            decision.jobs.append(FetchJob(model, tuple(fitting)))
    return decision
