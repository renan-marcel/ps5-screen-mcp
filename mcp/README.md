# ps5-screenshot-mcp

Servidor MCP que permite a um assistente de IA ver a tela de um PS5 desbloqueado através do
[ps5-screen-mcp](https://github.com/renan-marcel/ps5-screen-mcp): captura keyframes H.264 direto do encoder de hardware
(`libSceAvcap2`) sem abrir nenhuma janela na TV e devolve a imagem em `ImageContent` (Base64).

Precisa do `ps5-shotd.elf` aberto no PS5 e de Python 3.11+. Instale o `.whl` da release com `uv tool install` ou `pipx install`.

| Campo | Valor |
|---|---|
| Comando | `ps5-screenshot-mcp`, sem argumentos (stdio) |
| `PS5_HOST` | IP do PS5 |
| `PS5_SHOT_PIN` | PIN de 6 dígitos mostrado na notificação do PS5 |
| `PS5_SHOT_PORT` | Opcional; padrão `9095` |
| `PS5_ELFLDR_PORT` | Opcional; padrão `9021` |
| `PS5_PAYLOAD_PATH` | Opcional; caminho local para `ps5-shotd.elf` |

O passo a passo para Claude, ChatGPT e Codex, Antigravity, Gemini CLI, GitHub Copilot, VS Code, Cursor e Devin, a lista
de ferramentas e a solução de problemas estão no
[README principal](https://github.com/renan-marcel/ps5-screen-mcp#usar-com-assistentes-de-ia).
