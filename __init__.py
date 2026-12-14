"""usage-meters: plan usage meters in the Hermes Desktop status bar.

This package registers no tools or hooks. Collection lives in
``dashboard/plugin_api.py`` (routes under ``/api/plugins/usage-meters/``) and the UI in
``desktop/plugin.js``.
"""


def register(ctx) -> None:  # noqa: ARG001 - plugin loader contract
    return None
