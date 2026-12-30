from __future__ import annotations

import logging
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path


class FlushingRotatingFileHandler(RotatingFileHandler):
    """Rotating log file that flushes every record immediately."""

    def emit(self, record: logging.LogRecord) -> None:
        super().emit(record)
        try:
            self.flush()
        except Exception:
            pass


def flush_log_handlers(logger: logging.Logger | None = None) -> None:
    """Force-flush all handlers so guard logs survive a hard Windows freeze."""
    handlers: list[logging.Handler] = []
    for owner in (logging.getLogger(), logger):
        if owner is None:
            continue
        for handler in list(owner.handlers):
            if handler not in handlers:
                handlers.append(handler)
    for handler in handlers:
        try:
            handler.flush()
        except Exception:
            pass


def log_mpv_event(
    logger: logging.Logger,
    action: str,
    *,
    role: str,
    wid: object = "-",
    vo: object = "-",
    hwdec: object = "-",
    **fields: object,
) -> None:
    """Write a timestamped mpv guard record and flush it to disk immediately."""
    now = time.time()
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)) + f".{int(now * 1000) % 1000:03d}"
    parts = [
        f"mpv_guard ts={stamp}",
        f"role={role}",
        f"op={action}",
        f"wid={wid if wid not in (None, '') else '-'}",
        f"vo={vo if vo not in (None, '') else '-'}",
        f"hwdec={hwdec if hwdec not in (None, '') else '-'}",
    ]
    for key, value in fields.items():
        if value is not None:
            parts.append(f"{key}={value}")
    try:
        logger.info(" ".join(parts))
    finally:
        flush_log_handlers(logger)


def setup_logging(data_dir: Path) -> None:
    log_file = data_dir / "logs" / "app.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = FlushingRotatingFileHandler(log_file, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)
