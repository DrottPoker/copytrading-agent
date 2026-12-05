import logging

# These log one INFO line per HTTP request, thousands an hour in a worker, and
# bury the application's own lines. Their warnings and errors still show.
NOISY_LOGGERS = ("httpx", "httpcore")


def configure_logging(level: str = "info") -> None:
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    for name in NOISY_LOGGERS:
        logging.getLogger(name).setLevel(max(numeric_level, logging.WARNING))
