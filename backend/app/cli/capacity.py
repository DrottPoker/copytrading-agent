"""Run one aggregate, offline order book capacity comparison."""

import argparse
from decimal import Decimal
from pathlib import Path

from app.services.capacity_replay import Tape, compare
from app.services.decision_history import canonical


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--cap-usd", type=Decimal)
    args = parser.parse_args()
    try:
        tape = Tape.model_validate_json(args.file.read_bytes())
        report = compare(tape, args.cap_usd)
    except (ValueError, ArithmeticError, OSError) as exc:
        # Keep rejected private input out of the terminal.
        parser.error(
            f"Cannot replay this tape ({type(exc).__name__}). Check the input and size cap."
        )
    print(canonical(report))


if __name__ == "__main__":
    main()
