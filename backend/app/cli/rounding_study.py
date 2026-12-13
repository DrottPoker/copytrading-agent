"""Run a paired minimum-order paper study."""

from app.cli.paired_study import main
from app.services.paired_study import ROUNDING

if __name__ == "__main__":
    main(ROUNDING)
