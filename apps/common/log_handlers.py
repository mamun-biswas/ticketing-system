"""Log file handler that several processes can share safely (Phase 4, Dec 2026).

`logging.handlers.RotatingFileHandler` renames the full log file (app.log -> app.log.1) when it reaches its size.
On Windows a file that another process has open cannot be renamed: with the server and the job runner (or a second
server process) writing the same file, every rotation attempt failed and the log line that triggered it was dropped -
in a simulation about 95 % of all lines were lost once the file was full. This handler never drops a line: when the
rename fails it keeps writing to the current file and tries again after RETRY_SECONDS. Separate files per long-running
process (`LOG_FILE_TAG`, settings) avoid the clash altogether; this handler is the safety net when files are shared.

No other behaviour changes: same file names, size limit, number of old files and format as before.
"""
import logging.handlers
import time


class ProcessSafeRotatingFileHandler(logging.handlers.RotatingFileHandler):
    RETRY_SECONDS = 60

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._retry_after = 0.0

    def shouldRollover(self, record):
        if time.monotonic() < self._retry_after:
            return False  # a recent rotation failed: keep writing, try again later
        return super().shouldRollover(record)

    def doRollover(self):
        try:
            super().doRollover()
        except OSError:
            # Another process holds the file (Windows) or the folder is not writable: keep logging to the same file.
            self._retry_after = time.monotonic() + self.RETRY_SECONDS
            if self.stream is None:
                self.stream = self._open()
