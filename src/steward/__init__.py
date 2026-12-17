"""Steward inbox: Steward Watch items on desktop and phone, with actions run by Copilot CLI or Claude Code.

The laptop side runs each action as a headless agent run. A run can read mail, Teams, calendar and
ServiceNow and, in draft mode, save mail and Teams drafts. It can never send: the send tools are not
loaded into the run at all, and `steward probe` checks that from the CLI's own output. A work run for an
@ai request is the owner's normal Claude Code setup in auto mode, with the send tools and risky commands
denied.
"""
