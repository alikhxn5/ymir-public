#!/usr/bin/env python3
"""route_eval.py — offline quality read on the local routing model.

Replays REAL past user messages from `data/memory.db` through
`LocalBrain.route` against the live plugin catalog and prints, per message,
which intent the local model picked and how long it took — then a summary:
intent distribution, the `chat` fallback rate, and p50/p95 latency.

  IN THE DEFAULT (memory.db replay) MODE THERE IS NO GROUND TRUTH.

Nothing in the database records which intent Ymir actually chose for a given
message, so the replay mode cannot compute an accuracy score and does not
pretend to. It is an **eyeball tool and a latency measurement**. What it can
tell you, and what it is for:

  * Latency — is a local route actually sub-second on this hardware?
  * The `chat` fallback rate — the headline signal. A 49-intent catalog is a
    hard discrimination problem for a 7B model; if it dumps most messages into
    `chat`, it cannot discriminate the catalog and shadow mode will just
    confirm that slowly.
  * A read of the rows by a human, which is the only real quality signal
    available before shadow mode collects live traffic.

This runs entirely offline against a stopped daemon, which is the situation as
of 2026-07-28 (the Mac Studio, Ymir's live home, is unreachable). It needs
Ollama running locally; with Ollama absent it says so and exits, rather than
producing a stack trace or a wall of `None`.

`--claude N` routes the first N messages through the REAL Claude router for a
side-by-side. It is OFF by default (`0`) and prints the estimated cost first,
because N messages means N x 60-90s of the owner's Max quota.

  --golden: THE ANSWER KEY (fractal routing spec, 2026-07-28)

`--golden [PATH]` switches to the hand-labeled golden set — ~118 realistic
messages each labeled with the intent they SHOULD route to. The tracked
default lives at `tests/fixtures/golden_routes.jsonl` (the spec drafted
`data/golden_routes.jsonl`, but `data/` is gitignored state; the golden set is
synthetic, hand-written text — no real message ever enters it — so it is
tracked as a test fixture instead). Golden mode:

  * validates the answer key against the LIVE catalog and family table
    (label plumbing: every label must be a real intent in exactly one family)
    and reports on the grouped (fractal) prompt construction — all offline,
    zero model calls;
  * scores predictions when it has them: `--predictions FILE` scores a saved
    run offline (exact-match accuracy + per-family confusion summary); with
    Ollama up the local model is scored live for free; `--claude N` reuses
    the existing typed-confirmation cost gate.

On a machine without Ollama, `--golden` alone is a pure validation pass —
live accuracy runs happen on the Studio.

Usage:
    .venv/bin/python scripts/route_eval.py --limit 50
    .venv/bin/python scripts/route_eval.py --model llama3.1:8b --limit 20
    .venv/bin/python scripts/route_eval.py --limit 20 --claude 5     # spends quota
    .venv/bin/python scripts/route_eval.py --golden                  # answer key
    .venv/bin/python scripts/route_eval.py --golden --predictions run.jsonl
    .venv/bin/python scripts/route_eval.py --golden --claude 40      # spends quota
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ymir import families  # noqa: E402
from ymir.config import DATA, LocalCfg  # noqa: E402
from ymir.local import LocalBrain  # noqa: E402
from ymir.plugins.base import discover  # noqa: E402

DEFAULT_DB = DATA / "memory.db"
GOLDEN_DEFAULT = ROOT / "tests" / "fixtures" / "golden_routes.jsonl"


# ----------------------------------------------------------------- data in

def load_messages(db_path, limit: int) -> list[str]:
    """Newest-first user messages, whitespace-stripped, empties skipped.

    The column is `content`, not `text`. A missing or unreadable database
    returns `[]` with a clear message — this is a diagnostic tool and must not
    blow up on a fresh checkout that has never run the daemon.
    """
    db_path = Path(db_path)
    if not db_path.exists():
        print(f"No message database at {db_path} — nothing to replay.")
        return []
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error as e:
        print(f"Could not open {db_path}: {e}")
        return []
    try:
        rows = con.execute(
            "SELECT content FROM messages WHERE role='user' AND content != ''"
            " ORDER BY ts DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    except sqlite3.Error as e:
        print(f"Could not read messages from {db_path}: {e}")
        return []
    finally:
        con.close()
    return [str(r[0]).strip() for r in rows if str(r[0] or "").strip()]


# ------------------------------------------------------------------ summary

def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    i = min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))
    return float(s[i])


def summarize_runs(runs: list[tuple[str, str | None, float]]) -> dict:
    """Reduce `(message, intent | None, ms)` rows to the summary numbers.

    `intent is None` means the local model gave no answer at all (unreachable,
    timeout, garbage) — counted separately from a `chat` fallback, because the
    two mean very different things.
    """
    n = len(runs)
    intents = [i for _, i, _ in runs if i]
    failed = sum(1 for _, i, _ in runs if not i)
    dist = Counter(intents)
    lat = [ms for _, i, ms in runs if i]
    return {
        "n": n,
        "failed": failed,
        "distribution": dist.most_common(),
        "chat_rate": (dist.get("chat", 0) / n) if n else 0.0,
        "p50_ms": _pct(lat, 0.50),
        "p95_ms": _pct(lat, 0.95),
    }


# ------------------------------------------------------------------- golden

class GoldenError(ValueError):
    """The golden file itself is unusable — says which line and why."""


def load_golden(path) -> list[dict]:
    """Load + structurally validate the golden answer key (jsonl).

    Each line must be a JSON object `{"text": ..., "intent": ...}` with both
    values non-empty strings, and no two lines may label the same text (a
    duplicate would let one message silently count twice). Raises
    `GoldenError` naming the offending line — a half-broken answer key must
    never quietly score against half the set.
    """
    path = Path(path)
    if not path.exists():
        raise GoldenError(f"no golden file at {path}")
    rows: list[dict] = []
    seen: dict[str, int] = {}
    with open(path, encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, start=1):
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError as e:
                raise GoldenError(f"{path.name}:{lineno}: not JSON ({e.msg})") from None
            if not isinstance(obj, dict):
                raise GoldenError(f"{path.name}:{lineno}: not a JSON object")
            text = obj.get("text")
            intent = obj.get("intent")
            if not isinstance(text, str) or not text.strip():
                raise GoldenError(f"{path.name}:{lineno}: missing/empty \"text\"")
            if not isinstance(intent, str) or not intent.strip():
                raise GoldenError(f"{path.name}:{lineno}: missing/empty \"intent\"")
            text = text.strip()
            if text in seen:
                raise GoldenError(
                    f"{path.name}:{lineno}: duplicate text (first at line {seen[text]})")
            seen[text] = lineno
            rows.append({"text": text, "intent": intent.strip()})
    if not rows:
        raise GoldenError(f"{path.name}: empty — an answer key with no answers")
    return rows


def validate_golden(rows: list[dict], catalog: list[dict]) -> list[str]:
    """Label plumbing: every golden label must be routable and family-assigned.

    Returns human-readable problem strings (empty == valid):
      * a label that is not a live catalog intent (and not `chat`) can never
        be answered by the router — the key is stale or typo'd;
      * a label in no family means the grouped prompt would bury it under
        `misc` — fix `ymir/families.py`, not the answer key.
    """
    problems: list[str] = []
    live = {c.get("intent") for c in catalog} | {families.CHAT_INTENT}
    for r in rows:
        label = r["intent"]
        if label not in live:
            problems.append(
                f"label {label!r} is not a live intent (message: {r['text'][:50]!r})")
        elif label != families.CHAT_INTENT and families.family_of(label) is None:
            problems.append(
                f"label {label!r} is in no family — add it to ymir/families.py")
    return problems


def load_predictions(path) -> dict[str, str]:
    """A saved run: jsonl of `{"text": ..., "intent": ...}` → {text: intent}.

    This is how a live run on the Studio comes home for offline scoring —
    same shape as the golden file, joined on the exact message text.
    """
    path = Path(path)
    if not path.exists():
        raise GoldenError(f"no predictions file at {path}")
    preds: dict[str, str] = {}
    with open(path, encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, start=1):
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError as e:
                raise GoldenError(f"{path.name}:{lineno}: not JSON ({e.msg})") from None
            if not isinstance(obj, dict) or not isinstance(obj.get("text"), str):
                raise GoldenError(f"{path.name}:{lineno}: not a {{text, intent}} object")
            intent = obj.get("intent")
            preds[obj["text"].strip()] = (
                intent.strip() if isinstance(intent, str) else "")
    return preds


def family_label(intent: str) -> str:
    """The family an intent scores under. `chat` is its own bucket (the root
    fallback), and an unassigned intent lands visibly in `misc` rather than
    disappearing from the confusion summary."""
    if intent == families.CHAT_INTENT:
        return families.CHAT_INTENT
    return families.family_of(intent) or families.MISC_FAMILY


def score_golden(rows: list[tuple[str, str, str | None]]) -> dict:
    """Exact-match accuracy + per-family confusion, from (text, gold, predicted).

    `predicted is None`/empty means the router gave no answer — counted as
    `missing`, excluded from the accuracy denominator (a dead router is a
    different failure from a wrong one; both are printed). Pure math, no IO,
    no model calls — the piece the unit tests pin down.
    """
    n = len(rows)
    scored = [(g, p) for _, g, p in rows if p]
    missing = n - len(scored)
    correct = sum(1 for g, p in scored if g == p)
    per_family: dict[str, list[int]] = {}
    fam_conf: Counter = Counter()
    intent_conf: Counter = Counter()
    for g, p in scored:
        gf, pf = family_label(g), family_label(p)
        bucket = per_family.setdefault(gf, [0, 0])
        bucket[0] += 1
        if g == p:
            bucket[1] += 1
        else:
            intent_conf[(g, p)] += 1
            if gf != pf:
                fam_conf[(gf, pf)] += 1
    return {
        "n": n,
        "scored": len(scored),
        "missing": missing,
        "correct": correct,
        "accuracy": (correct / len(scored)) if scored else 0.0,
        "per_family": sorted(
            (fam, c[0], c[1]) for fam, c in per_family.items()),
        "family_confusions": fam_conf.most_common(),
        "intent_confusions": intent_conf.most_common(),
    }


def print_score(s: dict, title: str) -> None:
    print("\n" + "=" * 92)
    print(f"{title}: {s['correct']}/{s['scored']} exact matches"
          f" = {s['accuracy'] * 100:.1f}% accuracy"
          + (f"   ({s['missing']} unanswered)" if s["missing"] else ""))
    print("\nPer family (gold family: correct/scored):")
    for fam, total, ok in s["per_family"]:
        print(f"  {fam:<12} {ok}/{total}")
    if s["family_confusions"]:
        print("\nCross-family confusion (gold family -> predicted family):")
        for (gf, pf), count in s["family_confusions"]:
            print(f"  {count:>3}x  {gf} -> {pf}")
    else:
        print("\nNo cross-family confusion.")
    if s["intent_confusions"]:
        print("\nTop confused intent pairs (gold -> predicted):")
        for (g, p), count in s["intent_confusions"][:10]:
            print(f"  {count:>3}x  {g} -> {p}")


# ---------------------------------------------------------------------- CLI

def _positive_int(v: str) -> int:
    try:
        n = int(v)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{v!r} is not an integer") from None
    if n < 0:
        raise argparse.ArgumentTypeError("must be 0 or a positive integer")
    return n


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="route_eval.py",
        description="Offline quality read on the local routing model. "
                    "No ground truth — this is an eyeball tool, not a score.",
    )
    p.add_argument("--db", default=str(DEFAULT_DB), help="memory.db path")
    p.add_argument("--limit", type=_positive_int, default=50,
                   help="how many recent user messages to replay (default 50)")
    p.add_argument("--model", default=LocalCfg.model, help="Ollama model tag")
    p.add_argument("--base-url", default=LocalCfg.base_url, help="Ollama base URL")
    p.add_argument("--timeout", type=float, default=LocalCfg.timeout_s,
                   help="per-call timeout in seconds")
    p.add_argument("--claude", type=_positive_int, default=0,
                   help="ALSO route the first N messages through the real Claude"
                        " router for a side-by-side. Spends Max quota"
                        " (~60-90s each). Default 0 = never.")
    p.add_argument("--golden", nargs="?", const=str(GOLDEN_DEFAULT), default=None,
                   metavar="PATH",
                   help="score against the hand-labeled answer key instead of"
                        " replaying memory.db (default key:"
                        " tests/fixtures/golden_routes.jsonl). Validation and"
                        " --predictions scoring are fully offline.")
    p.add_argument("--predictions", default=None, metavar="FILE",
                   help="with --golden: score a SAVED run (jsonl of"
                        ' {"text", "intent"}) offline — no model calls at all.')
    return p


_UNREACHABLE = """
Ollama is not reachable at {url}.

    brew install ollama
    ollama serve &
    ollama pull {model}

Then re-run this script. Nothing else in Ymir needs Ollama — the daemon
routes exactly as it always has with `local.enabled` false (the default).
"""


async def _run(args) -> int:
    if args.golden:
        return await _run_golden(args)
    msgs = load_messages(args.db, args.limit)
    if not msgs:
        return 1

    catalog = [e for p in discover() for e in p.catalog_entries()]
    cfg = LocalCfg(enabled=True, mode="primary", model=args.model,
                   base_url=args.base_url, timeout_s=args.timeout)
    lb = LocalBrain(cfg)
    try:
        health = await lb.health()
        if not health.get("ok"):
            print(_UNREACHABLE.format(url=args.base_url, model=args.model).strip())
            print(f"\n(detail: {health.get('detail', '')})")
            return 2

        print(f"Catalog: {len(catalog)} intents   model: {args.model}")
        print(f"Replaying {len(msgs)} real user messages. No ground truth — "
              "read the rows.\n")
        print(f"{'message':<62} {'intent':<20} {'ms':>7}")
        print("-" * 92)

        runs: list[tuple[str, str | None, float]] = []
        for m in msgs:
            t0 = time.monotonic()
            out = await lb.route(m, [], catalog, None)
            ms = (time.monotonic() - t0) * 1000.0
            intent = out.get("intent") if isinstance(out, dict) else None
            runs.append((m, intent, ms))
            short = m.replace("\n", " ")[:60]
            print(f"{short:<62} {(intent or '(no answer)'):<20} {ms:>7.0f}")

        s = summarize_runs(runs)
        print("\n" + "=" * 92)
        print(f"Messages:      {s['n']}   no answer: {s['failed']}")
        print(f"chat fallback: {s['chat_rate'] * 100:.1f}%"
              "   <- the headline signal; high means it can't discriminate")
        print(f"Latency:       p50 {s['p50_ms']:.0f} ms   p95 {s['p95_ms']:.0f} ms")
        print("\nIntent distribution:")
        for intent, count in s["distribution"]:
            print(f"  {count:>4}x  {intent}")

        if args.claude:
            rc = await _claude_side_by_side(args, msgs, runs, catalog)
            if rc:
                return rc
        else:
            print("\n(--claude 0: no Claude call was made. Pass --claude N for a"
                  " side-by-side, at ~60-90s of Max quota each.)")
        return 0
    finally:
        await lb.close()


async def _run_golden(args) -> int:
    """--golden: validate the answer key, then score whatever router we can.

    The validation + prompt-construction report and `--predictions` scoring
    are strictly offline (zero model calls). The local leg needs Ollama; the
    Claude leg keeps the typed-confirmation cost gate. Order matters: a stale
    answer key must fail loudly BEFORE anything spends time or quota on it.
    """
    try:
        rows = load_golden(args.golden)
    except GoldenError as e:
        print(f"Golden file rejected: {e}")
        return 1

    catalog = [e for p in discover() for e in p.catalog_entries()]
    problems = validate_golden(rows, catalog)
    if problems:
        print(f"Golden labels do not match the live catalog ({len(problems)}):")
        for p in problems:
            print(f"  - {p}")
        return 1

    # Prompt construction (label plumbing's other half): the same grouped
    # rendering the routers will see, built from the live catalog. If the
    # family table has degraded to the flat fallback, say so here — a scoring
    # run against the wrong prompt shape would measure the wrong thing.
    lines = families.render_catalog(catalog)
    grouped = bool(families.catalog_hint(lines))
    n_families = sum(1 for ln in lines.splitlines() if ln.startswith("■ "))
    fams = Counter(family_label(r["intent"]) for r in rows)
    print(f"Golden set: {len(rows)} labeled messages from {args.golden}")
    print("Per-family coverage: "
          + "  ".join(f"{f}:{c}" for f, c in sorted(fams.items())))
    print(f"Catalog: {len(catalog)} intents; routing prompt is "
          + (f"GROUPED into {n_families} families + misc/chat" if grouped
             else "FLAT (family table fell back — fix ymir/families.py)"))

    if args.predictions:
        try:
            preds = load_predictions(args.predictions)
        except GoldenError as e:
            print(f"Predictions file rejected: {e}")
            return 1
        triples = [(r["text"], r["intent"], preds.get(r["text"]) or None)
                   for r in rows]
        print_score(score_golden(triples),
                    f"Saved run {Path(args.predictions).name} vs golden")
        return 0

    cfg = LocalCfg(enabled=True, mode="primary", model=args.model,
                   base_url=args.base_url, timeout_s=args.timeout)
    lb = LocalBrain(cfg)
    try:
        health = await lb.health()
        if not health.get("ok"):
            print("\nOllama not reachable — offline validation PASSED, nothing"
                  " scored. To get accuracy numbers:")
            print("  * on the Studio:   route_eval.py --golden        (local model)")
            print("  *                  route_eval.py --golden --claude N  (quota)")
            print("  * anywhere:        route_eval.py --golden --predictions run.jsonl")
            return 0

        print(f"\nScoring local model {args.model} on {len(rows)} golden"
              " messages...\n")
        print(f"{'message':<50} {'gold':<18} {'local':<18}")
        print("-" * 92)
        triples: list[tuple[str, str, str | None]] = []
        for r in rows:
            out = await lb.route(r["text"], [], catalog, None)
            got = out.get("intent") if isinstance(out, dict) else None
            triples.append((r["text"], r["intent"], got))
            mark = "" if got == r["intent"] else "   <-- MISS"
            print(f"{r['text'][:48]:<50} {r['intent']:<18}"
                  f" {(got or '(none)'):<18}{mark}")
        print_score(score_golden(triples), f"Local model {args.model} vs golden")
    finally:
        await lb.close()

    if args.claude:
        return await _claude_golden(args, rows, catalog)
    print("\n(--claude 0: no Claude call was made. Pass --claude N to score the"
          " real router on the first N golden messages, at ~60-90s each.)")
    return 0


async def _claude_golden(args, rows: list[dict], catalog: list[dict]) -> int:
    """Score the REAL Claude router on the first N golden messages.

    Same cost gate as the side-by-side: print what it costs, require a typed
    'yes'. This is the flat-vs-fractal measurement leg from the spec — run it
    on the Studio, overnight.
    """
    n = min(args.claude, len(rows))
    print("\n" + "=" * 92)
    print(f"--claude {args.claude}: this will make {n} REAL `claude -p` calls.")
    print(f"Each takes ~60-90s and spends Max quota — roughly "
          f"{n * 60 // 60}-{n * 90 // 60} minutes of wall time.")
    try:
        if input("Type 'yes' to spend it: ").strip().lower() != "yes":
            print("Skipped.")
            return 0
    except (EOFError, KeyboardInterrupt):
        print("\nSkipped.")
        return 0

    import dataclasses

    from ymir.brain import Brain
    from ymir.config import load as load_cfg
    # `local` forced off: this leg must be Claude and nothing else.
    cfg = dataclasses.replace(load_cfg(), local=LocalCfg(enabled=False))
    brain = Brain(cfg)
    try:
        print(f"\n{'message':<50} {'gold':<18} {'claude':<18}")
        print("-" * 92)
        triples: list[tuple[str, str, str | None]] = []
        for r in rows[:n]:
            try:
                out = await brain.route(r["text"], [], catalog, None)
                got = out.get("intent")
            except Exception as e:  # noqa: BLE001
                got = None
                print(f"  (route failed: {type(e).__name__})")
            triples.append((r["text"], r["intent"], got))
            mark = "" if got == r["intent"] else "   <-- MISS"
            print(f"{r['text'][:48]:<50} {r['intent']:<18}"
                  f" {(got or '(none)'):<18}{mark}")
        print_score(score_golden(triples), f"Claude router vs golden (first {n})")
    finally:
        await brain.close()
    return 0


async def _claude_side_by_side(args, msgs, runs, catalog) -> int:
    """Opt-in. Prints the cost and requires a typed confirmation first."""
    n = min(args.claude, len(msgs))
    print("\n" + "=" * 92)
    print(f"--claude {args.claude}: this will make {n} REAL `claude -p` calls.")
    print(f"Each takes ~60-90s and spends Max quota — roughly "
          f"{n * 60 // 60}-{n * 90 // 60} minutes of wall time.")
    try:
        if input("Type 'yes' to spend it: ").strip().lower() != "yes":
            print("Skipped.")
            return 0
    except (EOFError, KeyboardInterrupt):
        print("\nSkipped.")
        return 0

    from ymir.brain import Brain
    from ymir.config import load as load_cfg
    # `local` forced off: this leg must be Claude and nothing else, or the
    # side-by-side compares the local model against itself.
    import dataclasses
    cfg = dataclasses.replace(load_cfg(), local=LocalCfg(enabled=False))
    brain = Brain(cfg)
    try:
        print(f"\n{'message':<50} {'claude':<20} {'local':<20}")
        print("-" * 92)
        for (m, local_intent, _ms) in runs[:n]:
            try:
                out = await brain.route(m, [], catalog, None)
                claude_intent = out.get("intent", "?")
            except Exception as e:  # noqa: BLE001
                claude_intent = f"(failed: {type(e).__name__})"
            mark = "" if claude_intent == local_intent else "   <-- DISAGREE"
            print(f"{m.replace(chr(10), ' ')[:48]:<50} {claude_intent:<20}"
                  f" {(local_intent or '(none)'):<20}{mark}")
    finally:
        await brain.close()
    return 0


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt:
        print("\nInterrupted.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
