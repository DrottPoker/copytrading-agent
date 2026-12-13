"""Run a paired retained-source paper study."""

from app.cli.paired_study import main
from app.services.paired_study import RETAINED

if __name__ == "__main__":
    main(RETAINED)
