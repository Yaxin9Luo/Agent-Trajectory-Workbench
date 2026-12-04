# Usage: PYTHONPATH=src:. python tests/bench/bench_search.py [--dir DIR] [--samples 2500] [--other 2500] [--images 12 --image-kb 500] [--profile]
"""Time full-text search (`WorkbenchService.search_steps`) on an index shaped like the
large Slides collections: one multi-sample chat JSONL of ~2,500 samples with ~40 steps
each, tool results of 1–3 KB that mostly contain the query word, plus a second
collection of the same shape so a collection filter has something to exclude.

The index is built once under --dir (reused when it exists); each query is run a few
times and the median is printed. --profile prints a cProfile of one search per query.
--images N --image-kb K gives each sample of the first collection N screenshots of K KB of
base64, stored the way the Slides SFT export stores them (a tool message whose content is
a JSON string of content parts), which makes each sample several MB.
"""

from __future__ import annotations

import argparse
import base64
import cProfile
import json
import os
import pstats
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path

from trajectory_workbench.service import WorkbenchService
from trajectory_workbench.store import Store


class NoJev:
    def available(self) -> bool:
        return False


WORDS = (
    "slide deck layout overflow heading chart grid column font render viewport browser page "
    "title bullet image caption margin padding contrast colour theme section summary table"
).split()


def filler(rng: random.Random, size: int) -> str:
    out: list[str] = []
    length = 0
    while length < size:
        word = rng.choice(WORDS)
        out.append(word)
        length += len(word) + 1
    return " ".join(out)


def sample(rng: random.Random, sample_id: str, steps: int, images: int = 0, image_kb: int = 0) -> dict:
    """A chat sample with `steps` assistant tool calls, most of them screenshots taken
    with playwright, and their 1–3 KB results; one big Write of the deck."""
    messages: list[dict] = [
        {"role": "system", "content": "You are Claude Code."},
        {"role": "user", "content": f"Build a 9 slide deck about {rng.choice(WORDS)} and check it with screenshots."},
    ]
    for index in range(steps):
        call_id = f"call_{index}"
        if index == 3:
            call = {"name": "Write", "arguments": {"file_path": "/workspace/output/slides.html", "content": "<section>" + filler(rng, 20_000) + "</section>"}}
            result = "File created successfully at: /workspace/output/slides.html"
        else:
            command = f"npx playwright screenshot --viewport-size=1920,1080 slides.html shot_{index}.png" if rng.random() < 0.8 else f"grep -n {rng.choice(WORDS)} slides.html"
            call = {"name": "Bash", "arguments": {"command": command}}
            body = filler(rng, rng.randint(1000, 3000))
            if rng.random() < 0.8:
                cut = rng.randint(0, len(body))
                body = body[:cut] + " playwright screenshot saved " + body[cut:]
            result = body
            if images and index % max(1, steps // images) == 1:
                data = base64.b64encode(os.urandom(image_kb * 768)).decode()
                result = json.dumps([{"type": "text", "text": body},
                                     {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}])
        messages.append({
            "role": "assistant", "content": "" if index % 3 else filler(rng, 200),
            "reasoning_content": filler(rng, 300),
            "tool_calls": [{"id": call_id, "type": "function", "function": {"name": call["name"], "arguments": call["arguments"]}}],
        })
        messages.append({"role": "tool", "tool_call_id": call_id, "content": result})
    messages.append({"role": "assistant", "content": "Deck written and checked."})
    return {"id": sample_id, "source": "moh-slides", "synthetic_model": "kimi-test",
            "tag": {"code_agent": "moh-slides", "context_segment": "1"}, "messages": messages}


def write_source(path: Path, prefix: str, count: int, seed: int, images: int = 0, image_kb: int = 0) -> None:
    rng = random.Random(seed)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for index in range(count):
            steps = rng.randint(30, 50)
            handle.write(json.dumps(sample(rng, f"{prefix}-{index:05d}_k3_attempt_01", steps, images, image_kb)) + "\n")


def build(base: Path, samples: int, other: int, images: int = 0, image_kb: int = 0) -> WorkbenchService:
    db = base / "index.db"
    fresh = not db.exists()
    service = WorkbenchService(Store(db), analyzer=NoJev(), reviewer="bench")
    if fresh:
        for name, count, seed, pictures in (("Slides", samples, 1, images), ("Other", other, 2, 0)):
            if not count:
                continue
            source = base / name / "dialog.jsonl"
            started = time.perf_counter()
            write_source(source, name.lower(), count, seed, pictures, image_kb)
            service.import_path(str(source), name)
            print(f"built {name}: {count} samples in {time.perf_counter() - started:.1f} s", file=sys.stderr)
    return service


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dir", type=Path, default=Path(tempfile.gettempdir()) / "trajectory-workbench-bench")
    parser.add_argument("--samples", type=int, default=2500)
    parser.add_argument("--other", type=int, default=2500)
    parser.add_argument("--images", type=int, default=0, help="screenshots per sample in the first collection")
    parser.add_argument("--image-kb", type=int, default=500, help="base64 size of each screenshot")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--profile", action="store_true")
    args = parser.parse_args()
    service = build(args.dir.expanduser().resolve(), args.samples, args.other, args.images, args.image_kb)
    try:
        cases = [("playwright", "Slides"), ("screenshot", None), ("slides", None)]
        for query, collection in cases:
            times = []
            for _ in range(args.repeat):
                service._cache.clear()
                started = time.perf_counter()
                result = service.search_steps(query, collection)
                times.append(time.perf_counter() - started)
            print(f"q={query!r} collection={collection!r}: median {statistics.median(times):.3f} s "
                  f"(runs {', '.join(f'{t:.3f}' for t in times)}); {result['hits']} hits in {len(result['results'])} trajectories")
            if args.profile:
                profiler = cProfile.Profile()
                profiler.enable()
                service.search_steps(query, collection)
                profiler.disable()
                pstats.Stats(profiler).sort_stats("cumulative").print_stats(18)
    finally:
        service.store.close()


if __name__ == "__main__":
    main()
