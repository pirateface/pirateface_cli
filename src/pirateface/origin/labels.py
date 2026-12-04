"""Origin label rendering for pf origin: one line per (source, repo_or_tag)."""

SOURCE_LABELS = {"hf": "HF", "modelscope": "ModelScope", "ollama": "Ollama", "lab": "Lab"}
SOURCE_ORDER = ("hf", "modelscope", "ollama", "lab")


def origin_label(rows):
    """One origin line per (source, repo_or_tag): e.g. 'HF Qwen/Qwen3-8B + ModelScope Qwen/Qwen3-8B'."""
    seen = set()
    labeled = []
    for source in SOURCE_ORDER:
        for row in rows:
            if str(row.get("source") or "").lower() != source:
                continue
            repo = row.get("repo_or_tag")
            if not isinstance(repo, str) or not repo:
                continue
            if (source, repo) not in seen:
                seen.add((source, repo))
                labeled.append(f"{SOURCE_LABELS[source]} {repo}")
    return " + ".join(labeled) if labeled else "No origin match"
