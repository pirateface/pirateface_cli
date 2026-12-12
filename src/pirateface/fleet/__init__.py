"""pf smart-seed: pledge a disk budget; the node auto-rotates the most-needed individual model files inside
a dedicated Smart Seeding directory. Modules: runner (the loop and the entry point), plan (the API's answer),
apply (what a plan asks the directory to do), store (the directory's manifest), download (the files
themselves), size (the --budget value), heartbeat (the liveness beat to the site)."""

from pirateface.fleet.runner import run

__all__ = ["run"]
