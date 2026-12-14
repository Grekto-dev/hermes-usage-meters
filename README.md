# hermes-usage-meters

Medidores de limite de uso do plano na barra de status do Hermes Desktop: **Anthropic**, **OpenAI** (Codex) e **Google** (Antigravity).

Cada medidor é um anel de progresso com a janela de 5 horas. O tooltip mostra o percentual e quando redefine; o clique abre o painel com todas as janelas (5 h, semanal, por modelo), cada uma com sua barra.

## De onde vêm os dados

| Provedor | Fonte | Credencial |
|---|---|---|
| Anthropic | `agent.account_usage.fetch_account_usage("anthropic")` (o mesmo caminho de `/usage` e `hermes usage`) | a conta OAuth que o usuário já conectou no Hermes |
| OpenAI | `fetch_account_usage("openai-codex")` | o login do Codex já feito no Hermes |
| Google | `agy -p "/usage" --output-format json` (CLI oficial, modo headless) | o login do próprio `agy` |

O plugin nunca lê, copia nem registra token ou cookie: a resolução de credenciais é do Hermes (Anthropic/OpenAI) e do `agy` (Google). Para o Google ele segue as regras da Google para uso do Antigravity em outras ferramentas: só o CLI headless `-p`, sem API interna, sem alterar o binário, sem pool de contas. O `/usage` do `agy` não abre conversa nem gasta tokens.

Um medidor some sozinho quando o provedor não está conectado (ou o `agy` não está instalado).

## Frequência

Anthropic e OpenAI: no máximo uma consulta a cada 90 s. Google: a cada 5 min (o `agy` sobe um processo, ~7 s). A interface lê um cache em memória e atualiza em segundo plano; o botão de atualizar respeita um intervalo mínimo de 15 s. Nada é gravado em disco.

## Instalar

```bash
ln -s ~/hermes-usage-meters ~/.hermes/plugins/hermes-usage-meters
hermes plugins enable hermes-usage-meters
```

No app: Hermes Market → Plugins → ⋯ → **Reload local plugins**, e ligue **Usage meters** (a metade desktop é opt-in).

## Testes

```bash
HERMES_HOME=$HOME/.hermes ~/.hermes/tools/python-3.14.9*/bin/python3 -I tests/test_plugin_api.py
HERMES_HOME=$HOME/.hermes ~/.hermes/tools/python-3.14.9*/bin/python3 -I tests/live_backend.py   # usa suas contas de verdade
```

## Licença

GPL-3.0-or-later.
