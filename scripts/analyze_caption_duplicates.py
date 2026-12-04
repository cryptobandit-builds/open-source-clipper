#!/usr/bin/env python3
"""Read-only duplicate audit for YouTube JSON3 caption downloads."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import unicodedata
from collections import defaultdict
from itertools import combinations
from pathlib import Path

WORD_RE = re.compile(r"[a-z0-9]+(?:'[a-z0-9]+)?")
NON_SPEECH_RE = re.compile(r"\[[^\]]+\]")


def caption_words(path: Path) -> list[str]:
    doc = json.loads(path.read_text(encoding="utf-8"))
    text_parts: list[str] = []
    for event in doc.get("events", []):
        for segment in event.get("segs", []):
            text = segment.get("utf8", "")
            if text and text != "\n":
                text_parts.append(text)
    text = html.unescape(" ".join(text_parts))
    text = unicodedata.normalize("NFKC", text).lower().replace("’", "'")
    text = NON_SPEECH_RE.sub(" ", text)
    return WORD_RE.findall(text)


def shingles(words: list[str], size: int = 5) -> set[tuple[str, ...]]:
    return set(zip(*(words[offset:] for offset in range(size))))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("caption_dir", type=Path)
    parser.add_argument("--threshold", type=float, default=0.70)
    args = parser.parse_args()

    selected: dict[str, Path] = {}
    for path in sorted(args.caption_dir.glob("*.json3")):
        video_id = path.name.split(".", 1)[0]
        if video_id not in selected or ".en-orig." in path.name:
            selected[video_id] = path

    words_by_id = {video_id: caption_words(path) for video_id, path in selected.items()}
    shingles_by_id = {video_id: shingles(words) for video_id, words in words_by_id.items()}
    hash_groups: dict[str, list[str]] = defaultdict(list)
    for video_id, words in words_by_id.items():
        digest = hashlib.sha256(" ".join(words).encode("utf-8")).hexdigest()
        hash_groups[digest].append(video_id)

    parent = {video_id: video_id for video_id in selected}

    def find(item: str) -> str:
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item

    def union(left: str, right: str) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    matches: list[tuple[float, float, str, str, int, int]] = []
    for left, right in combinations(sorted(selected), 2):
        left_set, right_set = shingles_by_id[left], shingles_by_id[right]
        if not left_set or not right_set:
            continue
        intersection = len(left_set & right_set)
        jaccard = intersection / len(left_set | right_set)
        containment = intersection / min(len(left_set), len(right_set))
        if jaccard >= args.threshold:
            matches.append(
                (
                    jaccard,
                    containment,
                    left,
                    right,
                    len(words_by_id[left]),
                    len(words_by_id[right]),
                )
            )
            union(left, right)

    clusters: dict[str, list[str]] = defaultdict(list)
    for video_id in sorted(selected):
        clusters[find(video_id)].append(video_id)

    print(f"caption_ids\t{len(selected)}")
    print(f"exact_hash_duplicate_groups\t{sum(len(v) > 1 for v in hash_groups.values())}")
    print(f"similarity_threshold\t{args.threshold:.3f}")
    print(f"duplicate_clusters\t{sum(len(v) > 1 for v in clusters.values())}")
    print(f"unique_clusters\t{len(clusters)}")
    print("\nMATCHES")
    for jaccard, containment, left, right, left_words, right_words in sorted(matches, reverse=True):
        print(
            f"{left}\t{right}\tjaccard={jaccard:.6f}\tcontainment={containment:.6f}"
            f"\twords={left_words},{right_words}"
        )
    print("\nCLUSTERS")
    for members in sorted(clusters.values(), key=lambda value: (-len(value), value)):
        if len(members) > 1:
            lengths = ",".join(str(len(words_by_id[video_id])) for video_id in members)
            print(f"{','.join(members)}\tword_counts={lengths}")


if __name__ == "__main__":
    main()
