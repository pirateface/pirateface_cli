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


def decide(plan, held, budget_bytes, fleet_dir, protected=(), reserve=0, incomplete=()):
    """The fetch jobs and evictions this plan needs, in plan order (the plan's priority order).

        `held` is the manifest's entries with files that are gone already pruned. Bytes occupied by held
        files count against the budget. Files are packed one at a time, the way the plan packs them: a file
        is fetched only while the total stays within budget_bytes, evicting named held files first when the
        space is not there. A file too big for the budget is skipped without evicting anything for it. The plan's evict array is
    the set of eligible candidates, not a resolved drop list: only the least-priority candidates needed
    to free the space are dropped, most-wanted held files never. `protected` infohashes are never evicted.
    `incomplete`: (infohash, path) of the unfinished downloads known to miss bytes. Only these may go without the plan
    naming them, once they stalled or no longer fit.
    `reserve` bytes stay free for models built here: a download that would use them is dropped from the decision,
    together with its evictions, so a reserve can never cause an eviction."""
    decision = Decision()
    # Partials are on disk but unusable: the plan must still ask the worker to fetch them.
    held_keys = {(entry.infohash, entry.path) for entry in held if not entry.partial}
    occupied = used = store.occupied_bytes(fleet_dir, held)  # used: without the downloads that the reserve drops
    named = {(entry.infohash, entry.path) for entry in store.evictable(held, plan.evict)}
    evict_pool = [
        entry
        for entry in held
        if entry.infohash not in protected
        and (entry.infohash, entry.path) in (incomplete if entry.full_bytes else named)
        and (entry.stalled or not entry.full_bytes)
    ]
    # The plan's evict list is a set of candidates, not a drop list: order it least priority first
    # (superseded files the plan no longer lists, then the last-ranked models), so the minimum needed
    # is dropped and the most-wanted held files survive.
    ranks = {}
    for rank, model in enumerate(plan.models):
        ranks[model.infohash] = rank
        ranks[model.repo_id] = rank
    evict_pool.sort(key=lambda entry: ranks.get(entry.infohash, ranks.get(entry.repo_id, len(ranks))), reverse=True)
    for rank, model in enumerate(plan.models):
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
            need -= min(need, sum(store.disk_bytes(fleet_dir, entry) for entry in mine))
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
                room -= store.disk_bytes(fleet_dir, entry)
            if room + need > budget_bytes:
                left = max(budget_bytes - occupied, 0)
                decision.skipped.append(
                    (model.repo_id, file.path, f"needs {need} bytes and only {left} are left in the budget")
                )
                # It cannot be finished: what it has on disk may go for other files, and goes now when over the budget.
                spare = [
                    entry
                    for entry in mine
                    if entry not in evict_pool
                    and (entry.infohash, entry.path) in incomplete
                    and entry.infohash not in protected
                ]
                if spare and occupied > budget_bytes:
                    decision.evictions.extend(spare)
                    freed = sum(store.disk_bytes(fleet_dir, entry) for entry in spare)
                    occupied, used = occupied - freed, used - freed
                else:
                    evict_pool = spare + evict_pool
                continue
            if evicting or mine:
                spoken_for = {id(entry) for entry in evicting} | {id(entry) for entry in mine}
                evict_pool = [entry for entry in evict_pool if id(entry) not in spoken_for]
            growth = room + need - occupied
            occupied += growth
            if used + growth > min(budget_bytes, max(budget_bytes - reserve, used)):
                decision.skipped.append((model.repo_id, file.path, "the space left is held for models built here"))
                continue
            decision.evictions.extend(evicting)
            used += growth
            fitting.append(file)
        if fitting:
            decision.jobs.append(FetchJob(model, tuple(fitting)))
    return decision
