"""Run via SSH stdin on the Linux host, only in a dedicated non-multiplexed session."""
import http.client
import os
import signal
import sys
import time
from pathlib import Path


def check(port):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
    try:
        conn.request("GET", "/health", headers={"Connection": "close"})
        with conn.getresponse():
            return True  # Even HTTP errors prove the transport is working.
    except TimeoutError:
        return False
    except (OSError, http.client.HTTPException):
        # A prompt refusal/reset can mean the local app is restarting.
        return True
    finally:
        conn.close()


def monitor(port, parent):
    misses = 0
    while os.getppid() == parent:
        started = time.monotonic()
        misses = 0 if check(port) else misses + 1
        if misses >= 3:
            # Closing stdout alone can leave a half-open TCP session listening.
            # Never find processes by port or signal the system SSH daemon.
            proc = Path("/proc") / str(parent)
            if (parent > 1 and os.environ.get("SSH_CONNECTION")
                    and proc.stat().st_uid == os.getuid()
                    and (proc / "comm").read_text().strip() in ("sshd", "sshd-session")
                    and os.getppid() == parent):
                os.kill(parent, signal.SIGTERM)
            return
        time.sleep(max(0, 10 - (time.monotonic() - started)))


if __name__ == "__main__":
    monitor(int(sys.argv[1]), os.getppid())
