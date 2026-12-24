# ps5-screen-mcp

Captura screenshots ao vivo da tela de um PS5 desbloqueado (Home ou jogos) direto pelo encoder de hardware
(`libSceAvcap2`), sem abrir janelas na TV e sem gravar arquivos na galeria, e devolve a imagem em `ImageContent`
(Base64) para assistentes de IA: *"tire um print da tela atual do PS5 e confira se o FPS está em 60"*.

- [Começar](#começar) · [Descobrir o PIN](#descobrir-o-pin)
- [Usar com assistentes de IA](#usar-com-assistentes-de-ia): [Claude](#claude) · [ChatGPT e Codex](#chatgpt-e-codex) ·
  [Google Antigravity e Gemini CLI](#google-antigravity-e-gemini-cli) · [GitHub Copilot e VS Code](#github-copilot-e-vs-code) ·
  [Cursor e Grok Build](#cursor-e-grok-build) · [Devin (antigo Windsurf)](#devin-antigo-windsurf) · [Outros](#outros-clientes)
- [O que pedir](#o-que-pedir) · [Problemas comuns](#problemas-comuns)
- [Protocolo TCP](#protocolo-tcp) · [Limites](#limites) · [Compilar](#compilar) · [Roadmap](ROADMAP.md)

## Começar

Você precisa de um PS5 desbloqueado com um ELF loader aberto (porta 9021), na mesma rede do PC.

1. Baixe `ps5-shotd.elf` da [última release](https://github.com/renan-marcel/ps5-screen-mcp/releases/latest).
2. Envie-o ao PS5 pelo seu gerenciador de payloads (por exemplo, pelo [ps5launcher](https://github.com/renan-marcel/ps5launcher) ou `elfldr`).
3. O PS5 mostra uma notificação com o endereço (`<ip>:9095`) e o **PIN** de 6 dígitos.
4. Configure o servidor MCP no seu assistente com o IP e o PIN. Perdeu a notificação? Veja
   [como descobrir o PIN](#descobrir-o-pin).

**Para atualizar**, envie o `ps5-shotd.elf` novo do mesmo jeito: ele encerra a versão anterior e mantém o mesmo PIN.

## Descobrir o PIN

O PIN tem 6 números e protege as capturas (`CAPTURE`, `LATEST`) e o desligamento (`SHUTDOWN`). Ele é criado na
primeira vez que o `ps5-shotd` abre e continua o mesmo depois de reiniciar o PS5 ou atualizar o payload. Há duas formas
de vê-lo.

### Pela notificação na TV

Toda vez que o `ps5-shotd.elf` abre, o PS5 mostra o endereço e o PIN. Se você perdeu a notificação, envie o
`ps5-shotd.elf` de novo: ele substitui o que está aberto e mostra o mesmo PIN.

### Por FTP

O PIN fica no arquivo `/data/ps5-screen-mcp/pin.txt` do console. Com um servidor FTP aberto no PS5, como o `ftpsrv.elf`:

| Sistema | Comando |
|---|---|
| Windows (PowerShell) | `curl.exe -s ftp://IP_DO_PS5:2121/data/ps5-screen-mcp/pin.txt` |
| macOS e Linux | `curl -s ftp://IP_DO_PS5:2121/data/ps5-screen-mcp/pin.txt` |

A porta do `ftpsrv.elf` costuma ser a 2121; outros servidores podem usar outra. Se preferir um programa como o FileZilla,
conecte no IP do PS5 com essa porta, entre na pasta `/data/ps5-screen-mcp` e abra o `pin.txt`.

### Trocar o PIN

1. Por FTP, edite o `pin.txt` e deixe só 6 números, ou apague o arquivo para gerar um PIN novo.
2. Abra o `ps5-shotd.elf` de novo. A notificação mostra o PIN que está valendo.
3. Atualize o `PS5_SHOT_PIN` nos assistentes de IA já configurados.

> [!WARNING]
> Se o FTP do PS5 não pedir senha, qualquer aparelho da sua rede consegue ler o PIN. Não abra as portas do PS5 para a
> internet e esconda o PIN antes de publicar prints ou fotos da TV.

## Usar com assistentes de IA

O assistente conversa com o `ps5-shotd` por um servidor [MCP](https://modelcontextprotocol.io) que roda **no seu PC**:

    Assistente de IA  ──>  ps5-screenshot-mcp (PC)  ──rede de casa (:9095)──>  ps5-shotd.elf (PS5)

Por isso, funcionam os aplicativos e CLIs instalados no PC. As versões web (claude.ai, chatgpt.com, gemini.google.com)
rodam na nuvem e não alcançam o PS5.

### 1. Instalar o servidor MCP (uma vez)

Instale o [uv](https://docs.astral.sh/uv/getting-started/installation/), que também cuida do Python, e rode:

```shell
uv tool install https://github.com/renan-marcel/ps5-screen-mcp/releases/download/v0.3.0/ps5_screenshot_mcp-0.3.0-py3-none-any.whl
uv tool update-shell
```

*(Opcional — para ler arquivos HDR `.jxr` antigos da galeria via `ps5_get_latest_screenshot`, instale também o extra `[hdr]` com `imagecodecs`.)*

Feche e abra o terminal e o assistente, para que encontrem o comando `ps5-screenshot-mcp`.

### 2. Conectar o seu assistente

Troque `IP_DO_PS5` e `SEU_PIN` pelos valores da notificação ([como descobrir o PIN](#descobrir-o-pin)). O PS5 não precisa estar ligado para configurar.

| Cliente | Como configurar | Conferido |
|---|---|---|
| [Claude Code](#claude) | `claude mcp add` | Documentação |
| [Claude Desktop](#claude) | `claude_desktop_config.json` | Documentação |
| [Codex CLI](#chatgpt-e-codex) | `codex mcp add` | Documentação |
| [ChatGPT para computador e extensão do Codex](#chatgpt-e-codex) | A mesma do Codex CLI | Documentação |
| [Antigravity CLI](#google-antigravity-e-gemini-cli) | `agy mcp add` | Comando conferido |
| [Antigravity (aplicativo)](#google-antigravity-e-gemini-cli) | A mesma do Antigravity CLI | Documentação |
| [Gemini CLI](#google-antigravity-e-gemini-cli) | `gemini mcp add` | Documentação |
| [GitHub Copilot CLI](#github-copilot-e-vs-code) | `copilot mcp add` | Documentação |
| [VS Code](#github-copilot-e-vs-code) | A mesma do Copilot CLI | Documentação |
| [Cursor e Grok Build](#cursor-e-grok-build) | `~/.cursor/mcp.json` ou `grok mcp add` | Documentação |
| [Devin CLI e Desktop](#devin-antigo-windsurf) | `mcp_config.json` | Documentação |

> [!IMPORTANT]
> O PIN fica gravado sem criptografia na configuração do assistente, no seu usuário. Não o coloque em arquivos de
> projeto que vão para o Git, como `.mcp.json` ou `.cursor/mcp.json` dentro do repositório.

#### Claude

**Claude Code** ([documentação](https://code.claude.com/docs/en/mcp)):

```shell
claude mcp add --scope user ps5-screenshot -e PS5_HOST=IP_DO_PS5 -e PS5_SHOT_PIN=SEU_PIN -- ps5-screenshot-mcp
```

Confira com `claude mcp list` ou, dentro do Claude Code, com `/mcp`.

**Claude Desktop** ([documentação](https://modelcontextprotocol.io/docs/develop/connect-local-servers)): em
**Settings > Developer > Edit Config**, junte isto ao arquivo. Depois, feche o aplicativo por completo e abra de novo.

```json
{
  "mcpServers": {
    "ps5-screenshot": {
      "command": "ps5-screenshot-mcp",
      "env": { "PS5_HOST": "IP_DO_PS5", "PS5_SHOT_PIN": "SEU_PIN" }
    }
  }
}
```

#### ChatGPT e Codex

O Codex CLI, o aplicativo do ChatGPT para computador e a extensão do Codex para editores usam a mesma configuração
([documentação](https://learn.chatgpt.com/docs/extend/mcp)). Basta configurar uma vez:

```shell
codex mcp add ps5-screenshot --env PS5_HOST=IP_DO_PS5 --env PS5_SHOT_PIN=SEU_PIN -- ps5-screenshot-mcp
```

Ou edite `~/.codex/config.toml`:

```toml
[mcp_servers.ps5-screenshot]
command = "ps5-screenshot-mcp"
env = { PS5_HOST = "IP_DO_PS5", PS5_SHOT_PIN = "SEU_PIN" }
```

Confira com `codex mcp list` ou, dentro do Codex, com `/mcp`.

#### Google Antigravity e Gemini CLI

**Antigravity CLI e aplicativo** ([documentação](https://antigravity.google/docs/mcp)). As opções vêm antes do nome:

```shell
agy mcp add --env PS5_HOST=IP_DO_PS5 --env PS5_SHOT_PIN=SEU_PIN ps5-screenshot ps5-screenshot-mcp
```

Os dois leem `~/.gemini/config/mcp_config.json`, no mesmo formato JSON do Claude Desktop. Confira com `agy mcp list` ou `/mcp`.

**Gemini CLI** ([documentação](https://github.com/google-gemini/gemini-cli/blob/main/docs/tools/mcp-server.md)):

```shell
gemini mcp add -s user -e PS5_HOST=IP_DO_PS5 -e PS5_SHOT_PIN=SEU_PIN ps5-screenshot ps5-screenshot-mcp
```

#### GitHub Copilot e VS Code

**Copilot CLI** ([documentação](https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-mcp-servers)):

```shell
copilot mcp add ps5-screenshot --env PS5_HOST=IP_DO_PS5 --env PS5_SHOT_PIN=SEU_PIN ps5-screenshot-mcp
```

**VS Code** ([documentação](https://code.visualstudio.com/docs/agent-customization/mcp-servers)): com **Copilot**
selecionado em *Session Target*, o VS Code lê a mesma configuração em `~/.copilot/mcp-config.json`.

#### Cursor e Grok Build

O arquivo `~/.cursor/mcp.json`, na sua pasta de usuário, vale para os dois
([aplicativo](https://docs.grok.com/build/agents-window/mcp), [terminal](https://docs.grok.com/build/features/mcp-servers)):

```json
{
  "mcpServers": {
    "ps5-screenshot": {
      "type": "stdio",
      "command": "ps5-screenshot-mcp",
      "env": { "PS5_HOST": "IP_DO_PS5", "PS5_SHOT_PIN": "SEU_PIN" }
    }
  }
}
```

#### Devin (antigo Windsurf)

O Devin CLI e o Devin Desktop leem `%APPDATA%\devin\mcp_config.json` no Windows e `~/.config/devin/mcp_config.json` no
macOS e no Linux, no mesmo formato JSON do Claude Desktop
([documentação](https://docs.devin.ai/cli/extensibility/mcp/configuration)).

#### Outros clientes

Qualquer cliente que aceite servidores MCP locais (stdio) funciona com estes dados:

| Campo | Valor |
|---|---|
| Comando | `ps5-screenshot-mcp`, sem argumentos |
| `PS5_HOST` | IP do PS5 |
| `PS5_SHOT_PIN` | PIN da notificação |
| `PS5_SHOT_PORT` | Opcional; padrão `9095` |
| `PS5_ELFLDR_PORT` | Opcional; padrão `9021` |
| `PS5_PAYLOAD_PATH` | Opcional; caminho local para `ps5-shotd.elf` |
| `PS5_CLIPS_DIR` | Opcional; pasta local para clipes `.mp4` (padrão: `<tempdir>/ps5-screen-mcp-clips`) |
| `PS5_TARGETS` / `PS5_TARGETS_FILE` | Opcional (modo multi-console); JSON ou arquivo com múltiplos PS5s nomeados. Quando ausente, mantém 100% do modo clássico via `PS5_HOST` + `PS5_SHOT_PIN` |
| `PS5_DEFAULT_TARGET` | Opcional (apenas no modo multi-console); nome do console padrão quando `target` é omitido |

#### Múltiplos consoles (opcional)

Se você não definir `PS5_TARGETS` nem `PS5_TARGETS_FILE`, o servidor continua usando apenas `PS5_HOST` e `PS5_SHOT_PIN`
exatamente como antes. Para alternar entre dois ou mais PS5s usando o parâmetro opcional `target` nas ferramentas MCP,
crie um arquivo JSON (ex.: `ps5-targets.json`) e aponte `PS5_TARGETS_FILE`:

```json
{
  "default": "ps5-1360",
  "targets": {
    "ps5-403": { "host": "IP_PS5_403", "pin": "PIN_403" },
    "ps5-1360": { "host": "IP_PS5_1360", "pin": "PIN_1360" }
  }
}
```

### O que pedir

- "Tire um print do PS5 agora e me diga o que aparece na tela."
- "Dê zoom no contador de FPS no canto superior direito usando `crop={x:1600, y:20, w:300, h:100}`."
- "Capture uma rajada rápida (`ps5_take_burst`) de 1.5s em grade para verificar se há flicker na animação."
- "Capture a tela em 1920x1080 e salve em `evidencias/teste.jpg`."
- "Grave um clipe de 5 segundos do jogo e me mostre os frames em grade para ver se há flicker."
- "Comece a gravar a tela do PS5 enquanto eu reproduzo o bug, depois pare e inspecione entre 2.0s e 3.5s."
- "Mostre o último print salvo na galeria do PS5."
- "O `ps5-shotd` está rodando? Rode o diagnóstico `PROBE`."

| Ferramenta | O que faz | Precisa de PIN |
|---|---|---|
| `ps5_screenshot_status` | Consulta `PING` (versão, firmware, estado da gravação) e opcionalmente `PROBE` (perfil FW, `record_size`, `quiet`, Avcap2 / ResourceArbitrator) | Não |
| `ps5_take_screenshot` | Captura 1 keyframe H.264 1080p ao vivo via `libSceAvcap2`, com `crop` opcional (`{x,y,w,h}`), decodifica/redimensiona e retorna `ImageContent` + metadados | Sim |
| `ps5_take_burst` | Captura em rajada curta (`200..5000 ms`) via `BURST`, libera o recurso `180` na hora e devolve grade (`grid`) ou `frames` com timestamps `MM:SS.ss` e `crop` opcional | Sim |
| `ps5_get_latest_screenshot` | Retorna a captura mais recente já existente em `/user/av_contents/photo/` (PNG, JPG ou JXR), com `crop` opcional | Sim |
| `ps5_deploy_payload` | Envia `ps5-shotd.elf` ao `elfldr` (`:9021`) e confirma o boot com `PING` | Não |
| `ps5_start_recording` | Inicia gravação assíncrona em background (`1..120s`, 1080p H.264 -> `.mp4` local) e retorna imediatamente | Sim |
| `ps5_stop_recording` | Para a gravação ativa, libera o recurso `180`, finaliza o `.mp4` e devolve grade (`grid`), `frames` ou só metadados (`none`), com `crop` opcional | Sim |
| `ps5_cancel_recording` | Interrompe a gravação ativa, libera o recurso `180` e apaga os arquivos temporários | Sim |
| `ps5_recording_status` | Consulta estado (`idle`, `recording`, `stopping`, `finished_by_watchdog`), tempo decorrido e contagem de frames | Não |
| `ps5_record_clip` | Atalho atômico: grava um clipe de `duration_sec` segundos e devolve os frames ou grade com timestamps `MM:SS.ss` e `crop` opcional | Sim |
| `ps5_inspect_clip_range` | Extrai frames de um intervalo `[start_sec, end_sec]` de um `.mp4` local (com `crop` opcional) sem precisar conectar ao PS5 | Não |

### Problemas comuns

| Sintoma | O que fazer |
|---|---|
| O assistente não encontra `ps5-screenshot-mcp` | Rode `uv tool update-shell` e reinicie o assistente. Se continuar, use o caminho completo no campo `command` (`where.exe ps5-screenshot-mcp` no Windows ou `which ps5-screenshot-mcp`) |
| O PS5 não responde | Confira se `ps5-shotd.elf` está aberto e acessível na porta `9095`. O IP pode mudar: reserve-o no roteador |
| "PIN incorreto" | Confira [o PIN atual](#descobrir-o-pin). Cinco erros seguidos bloqueiam as ações por 30 segundos |
| Captura HDR `.jxr` no `LATEST` falha | Instale o extra `[hdr]` (`imagecodecs`) ou use `ps5_take_screenshot` (que captura em H.264 8-bit direto do encoder) |

Para atualizar o servidor MCP, repita o `uv tool install` com o endereço da release nova. Para remover:
`uv tool uninstall ps5-screenshot-mcp`.

## Protocolo TCP

Porta padrão `9095`, comandos ASCII terminados por `\n`. `PING` e `PROBE` são abertos; `CAPTURE`, `LATEST` e `SHUTDOWN`
exigem `AUTH <PIN>\n` antes na mesma conexão TCP.

| Comando | Resposta | Descrição |
|---|---|---|
| `PING\n` | `OK <versão> <fw>\n` | Healthcheck do daemon (sem PIN) |
| `PROBE\n` | `OK <detalhes>\n` | Diagnóstico de módulos `libSceAvcap2` / `libSceResourceArbitrator` (sem PIN) |
| `AUTH <pin>\n` | `OK AUTH\n` / `ERR 401 BAD_PIN\n` / `ERR 429 LOCKED\n` | Autentica a conexão TCP (5 erros bloqueiam por 30 s) |
| `CAPTURE <cleanup:0\|1> <timeout_ms> [res] [codec]\n` | `ShotHeader` (24 B) + `filename` + `data` (H.264/HEVC) | Captura 1 keyframe (`720p`/`1080p` no rec. `180`; `1440p`/`4k` no rec. `182`; `h264`/`hevc`) e libera o encoder |
| `BURST [duration_ms [max_frames [res [codec [audio:0\|1]]]]]\n` | `ShotHeader` (`data_len=0`) + `avcap2_burst.*` + `StreamFrameHeader` + EOS | Captura em rajada curta (`200..5000 ms`, áudio PCM opcional) e libera o recurso `180`/`182` ao encerrar |
| `STREAM [max_sec [res [codec [audio:0\|1]]]]\n` | `ShotHeader` (`data_len=0`) + `avcap2_stream.*` + frames `StreamFrameHeader` (16 B) | Transmite vídeo H.264/HEVC + áudio PCM opcional (`STREAM_FLAG_AUDIO`) até `STOP\n`, desconexão ou watchdog (`1..120s`) |
| `STOP\n` *(durante `STREAM`/`BURST`)* | `StreamFrameHeader` sentinela (`data_len=0`) | Encerra o stream limpo e libera imediatamente o recurso `180`/`182` |
| `LATEST\n` | `ShotHeader` (24 B) + `filename` + `data` | Envia o último arquivo de `/user/av_contents/photo/` |
| `SHUTDOWN\n` | `OK BYE\n` | Encerra o daemon de forma limpa |

### Modo silencioso (sem toast na TV)

Para suprimir a notificação de inicialização na TV ao abrir ou recarregar o `ps5-shotd.elf`, inicie o payload com
`--quiet` (ou `-q`) **ou** crie o arquivo marcador vazio `/data/ps5-screen-mcp/quiet` no PS5. O PIN continua salvo em
`/data/ps5-screen-mcp/pin.txt` e o comando `PROBE` informa `quiet=1`.

Cabeçalho binário `ShotHeader` (Little-Endian, packed, 24 bytes): `magic = 0x50533553 ("PS5S")`, `status`,
`format` (`1=PNG`, `2=JPG`, `3=JXR`, `4=H264`, `5=HEVC`), `filename_len` (`uint32`), `data_len` (`uint64`; `0` em `STREAM`/`BURST`).
Em `STREAM`/`BURST`, cada pacote é precedido por `StreamFrameHeader` (Little-Endian, packed, 16 bytes): `pts_us` (`uint64`),
`flags` (`uint32`: bit 0 = IDR, bit 1 = áudio PCM float32 stereo 48 kHz) e `data_len` (`uint32`; `0` = EOS limpo).

## Limites

- A captura via `libSceAvcap2` usa o recurso `180` (`scanin[2K]`, 1920x1080) e o libera imediatamente após o keyframe (~75–85 ms no PS5). Não pode rodar simultaneamente com uma sessão ativa do Remote Play ou PS VR.
- O tráfego TCP é sem criptografia: use apenas na rede local de casa.

## O que já foi testado

Em um PS5 real, firmware **13.60**: `PING`, `PROBE`, captura ao vivo 1080p via `libSceAvcap2` durante jogo Vulkan (`PPSA99042`) em ~76 ms no console / ~144 ms ponta a ponta sem qualquer popup na tela, capturas consecutivas com liberação confirmada do recurso `180`, e coleta via `LATEST` com decodificação de captura HDR 4K `.jxr`.

## Compilar

Precisa do Docker Desktop e de uma cópia do [ps5debug-NG](https://github.com/Pharaoh2k/ps5debug-NG) em `..\ps5debug-NG`
(outro caminho: `-SdkRepo`), de onde vem o SDK no commit indicado em `docker/sdk.ref`.

```powershell
.\build.ps1                       # testa e gera ps5-shotd.elf e dist\*.whl
.\build.ps1 -Ps5Host IP_DO_PS5    # também envia ao PS5 (porta 9021)
```

No GitHub, a Action **Build** faz o mesmo a cada push na `main` e em pull requests. Para publicar uma release, ajuste a
versão em `src/protocol.h` e em `mcp/pyproject.toml`, atualize o endereço do `.whl` neste arquivo e envie a tag igual (`v0.3.0`).

## Código

`src/` contém o payload em C (`main.c`, `pin.c`, `capture_backend.c`, `photo_watcher.c`), `tests/test_unit.c` os testes
unitários em C com AddressSanitizer/UBSan e `mcp/` o pacote Python do servidor MCP. Licença GPL-3.0-only (`LICENSE.txt`).
