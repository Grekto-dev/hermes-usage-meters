"""hermes-usage-meters — medidores de uso na barra de status do Hermes Desktop.

Este pacote não registra ferramentas nem hooks: a coleta fica em
``dashboard/plugin_api.py`` (rotas em ``/api/plugins/hermes-usage-meters/``) e a
interface em ``desktop/plugin.js``.
"""


def register(ctx) -> None:  # noqa: ARG001 - contrato do carregador de plugins
    return None
