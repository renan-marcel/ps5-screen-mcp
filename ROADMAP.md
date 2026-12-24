# Roadmap — ps5-screen-mcp

Este documento reúne as próximas evoluções planejadas para o `ps5-shotd.elf` e para o servidor MCP
`ps5-screenshot-mcp`, priorizadas pelo impacto no fluxo diário de desenvolvimento e testes automatizados no PS5.

Princípio central mantido em todas as entregas: **liberar o recurso do `ResourceArbitrator` imediatamente após o uso**
e evitar janelas/popups desnecessários na TV.

---

## Fase 1 — Alta prioridade (próxima release)

### 1. Suporte amplo a firmwares mais antigos no `libSceAvcap2`
- **Contexto atual:** `avcap_record_shift()` em [src/capture_backend.c](src/capture_backend.c) assume `0x2e0` como
  struct base (cobrindo `11.00–13.39`, `13.40–13.60` com `0x2e8` e ajustes parciais para `9.60`/`10.x`).
- **Planejado:**
  - Adicionar layouts dedicados por faixa de firmware:
    - **4.03** (`0x230` bytes — struct legada com `video_out_mode` em `0x218` e controle por QP)
    - **5.xx** (`0x298` bytes)
    - **6.xx–8.xx** (`0x2a8` bytes)
    - Revisão e validação em hardware real de **9.xx** e **10.xx** (campos de QP e slices H.264)
  - Exibir no comando `PROBE` o perfil de firmware e o tamanho da struct selecionados (`fw_profile`, `record_size`)
    para facilitar diagnóstico sem risco.
  - Validação em hardware real (incluindo testes no **4.03** com apoio da comunidade).

### 2. Recorte opcional (`crop`) nas ferramentas MCP
- **Planejado:**
  - Adicionar parâmetro opcional `crop` (`x`, `y`, `w`, `h` em pixels no frame original) em `ps5_take_screenshot` e
    `ps5_get_latest_screenshot` ([mcp/src/ps5_screenshot_mcp/image_proc.py](mcp/src/ps5_screenshot_mcp/image_proc.py) e
    [server.py](mcp/src/ps5_screenshot_mcp/server.py)).
  - Aplicar o recorte antes do redimensionamento (`max_width`), com validação de limites e metadados de região
    recortada no `TextContent`.
  - **Benefício:** permite dar zoom em contadores de FPS, textos pequenos ou regiões específicas da HUD com máxima
    nitidez e menos tokens enviados ao modelo de visão.

### 3. Captura em rajada curta (*burst* / mini-clipe de 1–3 s)
- **Planejado:**
  - Novo comando TCP (ex.: `BURST <duration_ms> <max_frames>`) e ferramenta MCP dedicada (ex.: `ps5_take_burst`).
  - Adquire o recurso `180`, captura múltiplos frames H.264 durante uma janela curta (1 a 3 segundos) e **libera o
    recurso `180` imediatamente ao encerrar**.
  - No host, decodifica os frames amostrados (retornando múltiplos `ImageContent` ou uma imagem em grade/contato
    configurável) para inspecionar animações, transições de tela, *flicker* ou *tearing*.

---

## Fase 2 — Ergonomia de laboratório e múltiplos consoles

### 4. Múltiplos consoles no servidor MCP
- **Planejado:**
  - Permitir configurar vários PS5s nomeados (ex.: `ps5-403`, `ps5-1360`) por arquivo de configuração ou variável de
    ambiente, adicionando um parâmetro opcional `target` em todas as ferramentas MCP.
  - Mantém total retrocompatibilidade com `PS5_HOST` + `PS5_SHOT_PIN` quando houver apenas um console configurado.

### 5. Opção para suprimir o toast de inicialização na TV
- **Planejado:**
  - Suportar flag em linha de comando (`--quiet`) e/ou arquivo marcador em `/data/ps5-screen-mcp/quiet` para pular a
    notificação `sceKernelSendNotificationRequest` ao iniciar ou recarregar o `ps5-shotd.elf`.
  - Útil em pipelines contínuos de teste em que o payload é reiniciado com frequência sem querer sobrepor o toast na
    tela (o PIN continua acessível em `/data/ps5-screen-mcp/pin.txt`).

---

## Fase 3 — Recursos avançados (sob demanda)

### 6. Stream ao vivo opcional, troca de resolução e áudio
- **Planejado:**
  - Permitir alternar resolução de captura (`720p`, `1080p` no recurso `180`; `1440p` / `4K` no recurso `182`, com
    suporte a HEVC onde disponível no firmware).
  - Modo opcional de stream contínuo (vídeo H.264 + áudio opcional via `sceAvcap2OpenAudio`) ativo **somente enquanto
    houver cliente conectado**, garantindo liberação automática e imediata do `ResourceArbitrator` na desconexão.

---

## Como contribuir ou testar em outros firmwares

Se você tiver acesso a consoles em firmwares ainda não validados (`4.03`, `5.xx`, `6.xx–8.xx`, `9.xx`, `10.xx`,
`11.xx–12.xx`), abrir uma Issue com a saída do comando `PROBE` já ajuda diretamente a validar os offsets do
`libSceResourceArbitrator` e os layouts do `libSceAvcap2`.
