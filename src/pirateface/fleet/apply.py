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


def decide(plan, held, budget_bytes, fleet_dir):
    """The fetch jobs and evictions this plan needs, in plan order (the plan's priority order).

        `held` is the manifest's entries with files that are gone already pruned. Bytes occupied by held
        files count against the budget. Files are packed one at a time, the way the plan packs them: a file
        is fetched only while the total stays within budget_bytes, evicting named held files first when the
        space is not there. A file too big for the budget is skipped without evicting anything for it. The plan's evict array is
    the set of eligible candidates, not a resolved drop list: only the least-priority candidates needed
    to free the space are dropped, most-wanted held files never."""
    decision = Decision()
    # Partials are on disk but unusable: the plan must still ask the worker to fetch them.
    held_keys = {(entry.infohash, entry.path) for entry in held if not entry.partial}
    occupied = store.occupied_bytes(fleet_dir, held)
    evict_pool = list(store.evictable(held, plan.evict))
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
            # Evict only when the file fits after the evictions: a file too big for the budget is
            # skipped without taking anything held down with it.
            evicting = []
            room = occupied
            for entry in evict_pool:
                if room + need <= budget_bytes:
                    break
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
            if evicting:
                evicted = {id(entry) for entry in evicting}
                evict_pool = [entry for entry in evict_pool if id(entry) not in evicted]
            decision.evictions.extend(evicting)
            occupied = room + need
            fitting.append(file)
        if fitting:
            decision.jobs.append(FetchJob(model, tuple(fitting)))
    return decision
