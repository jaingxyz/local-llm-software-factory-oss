"""garvis-memory: dashboard-only plugin (see dashboard/manifest.json).

Registers nothing with the agent; the dashboard host discovers the tab from
dashboard/manifest.json and mounts dashboard/plugin_api.py at /api/plugins/garvis-memory/.
"""


def register(ctx):  # noqa: ARG001 - no tools, hooks or commands
    return None
