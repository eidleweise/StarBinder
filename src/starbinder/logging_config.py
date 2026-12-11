from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path


def get_log_directory() -> Path:
    return Path(__file__).resolve().parents[2] / "logs"


def configure_logging(log_directory: Path | None = None) -> Path:
    directory = (log_directory or get_log_directory()).resolve()
    log_path = directory / "starbinder.log"
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    for existing in root_logger.handlers:
        if isinstance(existing, RotatingFileHandler) and Path(existing.baseFilename).resolve() == log_path:
            return directory

    for existing in list(root_logger.handlers):
        if isinstance(existing, RotatingFileHandler) and Path(existing.baseFilename).name == "starbinder.log":
            root_logger.removeHandler(existing)
            existing.close()

    try:
        directory.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            log_path,
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
    except OSError as exc:
        raise RuntimeError(f"Could not initialize StarBinder logs in '{directory}': {exc}") from exc

    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    handler.setLevel(logging.INFO)
    root_logger.addHandler(handler)

    logger = logging.getLogger("starbinder")
    logger.info("Logging to %s", directory / "starbinder.log")
    return directory
