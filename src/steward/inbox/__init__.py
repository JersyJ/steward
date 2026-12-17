"""The Steward inbox web app, served from the homelab: Steward Watch items with buttons, on desktop and phone.

The laptop worker owns the truth. Every few seconds it sends the full list of open items and the results of
finished actions to `/api/sync`, and takes back the button presses waiting for it. The app stores only that
copy, in SQLite, and forgets an item as soon as the worker stops sending it.
"""
