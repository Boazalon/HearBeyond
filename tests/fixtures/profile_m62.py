"""Profile the production validator using the same fictional inputs on either Git revision."""

import argparse
import cProfile
import hashlib
import json
import platform
import pstats
from pathlib import Path

from services.analysis_worker.evidence import validate_analysis
from services.session_api.contracts import SpeakerRoles, Transcript

FIXTURE = Path(__file__).with_name("m62_analysis.json")


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iterations", type=int, default=500)
    parser.add_argument("--rounds", type=int, default=7)
    parser.add_argument("--output", type=Path, required=True, help="Path for the exact output JSON")
    args = parser.parse_args()
    if args.iterations < 1 or args.rounds < 1:
        parser.error("iterations and rounds must be positive")

    saved = FIXTURE.read_bytes()
    fixture = json.loads(saved)
    candidate = fixture["candidate"]
    transcript = Transcript.model_validate(fixture["transcript"])
    roles = SpeakerRoles.model_validate(fixture["roles"])

    def run_validator():
        return validate_analysis(candidate, transcript, roles)

    for _ in range(20):
        run_validator()
    reference = run_validator().model_dump_json().encode()
    args.output.write_bytes(reference)

    code = validate_analysis.__code__
    target = (code.co_filename, code.co_firstlineno, code.co_name)
    print(f"Python {platform.python_version()} on {platform.system()} {platform.machine()}")
    print(f"Target {target[0]}:{target[1]} ({target[2]})")
    print(
        f"{len(saved)} input bytes, {len(transcript.turns)} turns, "
        f"{len(candidate['findings'])} finding candidates, "
        f"{len(candidate['follow_up_questions'])} question candidates"
    )
    print(f"Input SHA256  {sha256(saved)}")
    print(f"Output SHA256 {sha256(reference)}")
    print("round,calls,primitive_calls,internal_ms,cumulative_ms,profile_calls,profile_total_ms")
    measurements = []
    for round_number in range(1, args.rounds + 1):
        with cProfile.Profile() as profiler:
            for _ in range(args.iterations):
                result = run_validator()
        if result.model_dump_json().encode() != reference:
            raise SystemExit(f"Output changed in round {round_number}")
        stats = pstats.Stats(profiler)
        primitive, calls, internal, cumulative, _callers = stats.stats[target]
        measurements.append((cumulative, stats))
        print(
            f"{round_number},{calls},{primitive},{internal * 1_000:.6f},"
            f"{cumulative * 1_000:.6f},{stats.total_calls},{stats.total_tt * 1_000:.6f}"
        )

    median_index = len(measurements) // 2
    _, selected = sorted(measurements, key=lambda row: row[0])[median_index]
    print("\ncProfile table for the middle round by validator cumulative time")
    selected.strip_dirs().sort_stats("cumulative").print_stats(16)


if __name__ == "__main__":
    main()
