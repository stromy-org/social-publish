"""The canonical `social-publish` command (ORG-PLAN-652 C5b).

The operator CLI is one program. It lives in `linkedin_publish.cli`, where the
LinkedIn commands grew first, and is installed under two names: `social-publish`
(canonical) and `linkedin-publish` (compatibility alias). Both entry points
resolve to the same click group, so a runbook written for either name runs the
same code.
"""

from linkedin_publish.cli import main

__all__ = ["main"]
