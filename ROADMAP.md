# Roadmap — ps5-screen-mcp

Este documento reúne as próximas evoluções planejadas para o `ps5-shotd.elf` e para o servidor MCP
`ps5-screenshot-mcp`, priorizadas pelo impacto no fluxo diário de desenvolvimento e testes automatizados no PS5.

Princípio central mantido em todas as entregas: **liberar o recurso do `ResourceArbitrator` imediatamente após o uso**
e evitar janelas/popups desnecessários na TV.

---

## Fase 1 — Alta prioridade

### 1. Suporte amplo a firmwares mais antigos no `libSceAvcap2` *(Implementado — aguardando validação da comunidade em hardware antigo)*
- **Implementado:**
  - Módulo dedicado [src/avcap_config.c](src/avcap_config.c) com layouts por faixa de firmware e testes unitários em [tests/test_unit.c](tests/test_unit.c):
    - **4.00–4.51** (`fw_4xx`, `0x230` bytes — `video_out_mode` em `0x218`)
    - **5.00–5.50** (`fw_5xx`, `0x298` bytes — `video_out_mode` em `0x280`)
    - **6.00–8.xx** (`fw_6xx_8xx`, `0x2a8` bytes — `video_out_mode` em `0x280` + tail `0x298`)
    - **9.xx** (`fw_9xx`, `0x2c0` bytes) e **10.xx** (`fw_10xx`, `0x2c8` bytes) com controle por QP e fallback automático de slices H.264
    - **11.00–13.39** (`fw_11xx_1339`, `0x2e0` bytes) e **13.40+** (`fw_1340_plus`, `0x2e8` bytes — validado no **13.60**)
  - Comando `PROBE` exibe `fw_profile`, `record_size`, `mode_off` e `quiet`.
- **Pendente:** validação em hardware real nos firmwares **4.03**, **5.xx**, **6.xx–8.xx**, **9.xx** e **10.xx** com apoio da comunidade.

### 2. Recorte opcional (`crop`) nas ferramentas MCP *(Implementado)*
- **Implementado:**
  - Parâmetro opcional `crop: {x, y, w, h}` em pixels no frame original adicionado em `ps5_take_screenshot`, `ps5_get_latest_screenshot`, `ps5_take_burst`, `ps5_stop_recording`, `ps5_record_clip` e `ps5_inspect_clip_range` ([image_proc.py](mcp/src/ps5_screenshot_mcp/image_proc.py), [video_proc.py](mcp/src/ps5_screenshot_mcp/video_proc.py), [server.py](mcp/src/ps5_screenshot_mcp/server.py)).
  - Aplicado antes do redimensionamento (`max_width`), com validação de limites e metadados `crop` no `TextContent`.

### 3. Captura em rajada curta (*burst* / mini-clipe de 1–3 s) *(Implementado)*
- **Implementado:**
  - Comando TCP autenticado `BURST [duration_ms [max_frames]]` (`200..5000 ms`, `1..30` frames) e ferramenta MCP `ps5_take_burst`, além das ferramentas de gravação assíncrona (`ps5_start_recording` / `ps5_stop_recording` / `ps5_record_clip` / `ps5_inspect_clip_range`).
  - Adquire o recurso `180`, transmite os frames H.264 durante a janela configurada, emite EOS e **libera o recurso `180` imediatamente ao encerrar**.
  - Devolve grade (`grid`) ou `frames` individuais com timestamps `MM:SS.ss` e caminho do `.mp4` local.

---

## Fase 2 — Ergonomia de laboratório e múltiplos consoles

### 4. Múltiplos consoles no servidor MCP *(Implementado — opcional e parametrizado)*
- **Implementado:**
  - Ativado apenas quando `PS5_TARGETS` (JSON) ou `PS5_TARGETS_FILE` (arquivo JSON, com suporte a `"default"` e `PS5_DEFAULT_TARGET`) está configurado ([client.py](mcp/src/ps5_screenshot_mcp/client.py), [recorder.py](mcp/src/ps5_screenshot_mcp/recorder.py), [server.py](mcp/src/ps5_screenshot_mcp/server.py)).
  - Adiciona parâmetro opcional `target` em todas as tools MCP que falam com o console, com sessões de gravação isoladas por `target`.
  - Quando não ativado, mantém 100% do comportamento clássico via `PS5_HOST` + `PS5_SHOT_PIN`.

### 5. Opção para suprimir o toast de inicialização na TV *(Implementado)*
- **Implementado:**
  - Suporte à flag `--quiet` / `-q` na CLI e ao arquivo marcador `/data/ps5-screen-mcp/quiet` para suprimir `sceKernelSendNotificationRequest` ao iniciar ou recarregar o `ps5-shotd.elf`.
  - Estado reportado em `PROBE` (`quiet=0|1`); o PIN continua acessível em `/data/ps5-screen-mcp/pin.txt`.

---

## Fase 3 — Recursos avançados (sob demanda)

### 6. Stream ao vivo opcional, troca de resolução e áudio *(Implementado)*
- **Implementado:**
  - Troca de resolução (`720p`, `1080p` no recurso `180`; `1440p`, `4k` no recurso `182`) e codec (`h264`, `hevc` com `sceAvcap2ReadVideo2`, `purpose=6` acima de 1080p e reserva/liberação de memória HEVC `yN0w4tWivqs`/`96UQhNnBlxc` em FW `>= 11.00`).
  - Áudio opcional (`audio=True` -> `sceAvcap2OpenAudio` PCM float32 stereo 48 kHz intercalado via `STREAM_FLAG_AUDIO` e codificado para AAC no MP4 via PyAV) em `STREAM` e `BURST`, mantendo liberação automática e imediata do `ResourceArbitrator` na desconexão ou parada.

---

## Como contribuir ou testar em outros firmwares

Se você tiver acesso a consoles em firmwares ainda não validados (`4.03`, `5.xx`, `6.xx–8.xx`, `9.xx`, `10.xx`,
`11.xx–12.xx`), abrir uma Issue com a saída do comando `PROBE` já ajuda diretamente a validar os offsets do
`libSceResourceArbitrator` e os layouts do `libSceAvcap2`.
