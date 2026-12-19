"""Logging off the event loop: the loop only renders the message and enqueues;
file writes, tracebacks, redaction and the console run on a listener thread."""
from __future__ import annotations

import atexit
import logging
import logging.handlers
import queue


class LoopQueueHandler(logging.handlers.QueueHandler):
    def prepare(self, record):
        if record.args:
            record.msg, record.args = record.getMessage(), None
        return record

    def enqueue(self, record):
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            pass  # a log flood never blocks the loop


def off_loop(logger=None, handlers=None):
    """Move `handlers` (default: all current non-queue handlers of `logger`) to a listener thread."""
    logger = logger or logging.getLogger()
    targets = list(handlers) if handlers is not None else \
        [h for h in logger.handlers if not isinstance(h, logging.handlers.QueueHandler)]
    if not targets:
        return None
    q = queue.Queue(maxsize=20000)
    listener = logging.handlers.QueueListener(q, *targets, respect_handler_level=True)
    for h in targets:
        logger.removeHandler(h)
    logger.addHandler(LoopQueueHandler(q))
    listener.start()
    atexit.register(listener.stop)
    return listener
