"""Report server failures as issues on a GitHub or Forgejo tracker.

Off by default; switched on and configured in the admin panel, with the
token supplied by the operator through the environment. See
``reporter`` for the flow, ``scrub`` for what never leaves the server,
and ``fingerprint`` for how repeats are recognised.
"""

from conda_server.issue_report.reporter import report_exception

__all__ = ["report_exception"]
