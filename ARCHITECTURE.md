# Arquitetura — `ps5-screen-mcp`

> Documento de referência técnica pensado para onboarding rápido de agentes de IA e desenvolvedores no repositório `renan-marcel/ps5-screen-mcp` (`v0.3.0`).

---

## 1. Visão Geral

O **`ps5-screen-mcp`** permite que um agente de IA visualize a tela de um PlayStation 5 desbloqueado sob demanda, recebendo um `ImageContent` (Base64) + metadados JSON via **Model Context Protocol (MCP)**.

O sistema é dividido em dois componentes desacoplados que conversam por TCP binário na rede local:

```text
+--------------------+   MCP / stdio (JSON-RPC)   +-----------------------------------+
|   Agente de IA     | <------------------------> |  ps5-screenshot-mcp (Host Python) |
| (Claude/Codex/Agy) |   [ImageContent + JSON]    |  - MCPServer (mcp v2)             |
+--------------------+                            |  - PS5ShotClient (asyncio TCP)    |
                                                  |  - PyAV (H.264) / Pillow / JXR    |
                                                  +-----------------+-----------------+
                                                                    |
                                         +--------------------------+--------------------------+
                                         | TCP :9021 (opcional)                                | TCP :9095 (texto + binário)
                                         v                                                     v
                              +---------------------+                              +---------------------------------+
                              |  elfldr (PS5)       | ---- inicia processo ------> |  ps5-shotd.elf (PS5 Daemon C11) |
                              |  (deploy raw ELF)   |                              |  - PIN 6 dígitos + lockout 30s  |
                              +---------------------+                              |  - libSceResourceArbitrator     |
                                                                                   |  - libSceAvcap2 (H.264 1080p)   |
                                                                                   |  - /user/av_contents/photo/     |
                                                                                   +---------------------------------+
```

### Fluxo ponta a ponta de uma captura ao vivo (`ps5_take_screenshot`)
1. O agente chama a tool MCP `ps5_take_screenshot(...)`.
2. O servidor Python (`mcp/src/ps5_screenshot_mcp/server.py`) verifica se não há gravação ativa (`RecordingManager`) e instancia `PS5ShotClient` com `PS5_HOST` e `PS5_SHOT_PIN`.
3. O cliente abre uma conexão TCP com `PS5_HOST:9095`, autentica com `AUTH <pin>\n` (espera `OK AUTH\n`) e envia `CAPTURE <cleanup> <timeout_ms>\n`.
4. No PS5 (`src/capture_backend.c`), o `ps5-shotd.elf`:
   - abre uma `avcap_session_t` compartilhada (`avcap_session_open`): verifica recurso `180` livre, registra callback e solicita `"RUNNING"`, inicializa `libSceAvcap2`, abre H.264 `1920x1080@60fps` (tela compositada, incluindo Home UI e jogos) e extrai `SPS+PPS`;
   - aguarda o primeiro frame contendo NAL IDR (tipo `5`);
   - **desmonta tudo na ordem inversa (`avcap_session_close`)** (`Stop -> Close -> Terminate -> ra_request("STOP") -> ra_unregister`) **antes de retornar**, liberando o recurso `180` imediatamente;
   - envia pelo socket um `ShotHeader` binário de 24 bytes + nome `"avcap2_1080p.h264"` + bitstream Annex-B em chunks de `64 KiB` (sem gravar nada no SSD do console e sem exibir popups na TV).
5. O servidor Python lê o framing binário exato, decodifica o keyframe H.264 via **PyAV**, redimensiona proporcionalmente com `LANCZOS` se `width > max_width` (padrão `1280`), converte para JPEG/PNG, opcionalmente grava em disco (`save_local_path`), codifica em Base64 e devolve `[ImageContent, TextContent]`.

### Fluxo ponta a ponta de gravação assíncrona / clipes (`STREAM`)
1. O agente chama `ps5_start_recording(max_duration_sec, label)` (ou o atalho atômico `ps5_record_clip`).
2. `RecordingManager` (`mcp/src/ps5_screenshot_mcp/recorder.py`) abre `STREAM <max_sec>\n` autenticado via `PS5ShotClient.open_stream()`, recebe o `ShotHeader` inicial (`data_len = 0`) + `"avcap2_stream.h264"` e dispara uma `asyncio.Task` em background lendo pares `(StreamFrameHeader, H.264 Annex-B)` em tempo real.
3. No PS5 (`capture_backend_stream_h264`), o loop envia cada frame H.264 precedido por `StreamFrameHeader` (16 bytes, `pts_us` monotônico, bit IDR e `data_len`), garantindo que o primeiro frame seja IDR precedido de `SPS+PPS`. A cada iteração, checa de forma não-bloqueante (`poll` + `MSG_DONTWAIT`) por `STOP\n` ou EOF do cliente, além do watchdog `max_sec`, `g_ra_revoked` e `SIGTERM`. Em qualquer saída, executa `avcap_session_close` liberando o recurso `180`.
4. Ao chamar `ps5_stop_recording` (ou quando o watchdog envia o sentinela EOS `data_len == 0`), o host remuxa o bitstream Annex-B com os `pts_us` reais para `.mp4` via **PyAV** (sem re-encodar e sem `ffmpeg` CLI), extrai frames com carimbo `MM:SS.ss` via **Pillow** e devolve grade (`grid`), frames individuais (`frames`) ou apenas metadados (`none`). Trechos do `.mp4` podem ser inspecionados depois offline com `ps5_inspect_clip_range`.

Latência típica medida em hardware real (PS5 FW 13.60): **~75–90 ms no PS5** e **~145–225 ms ponta a ponta**.

---

## 2. Mapa do Repositório

```text
ps5-screen-mcp/
├── Makefile                          # Build do ELF (prospero-clang) e testes C unitários (gcc + ASan/UBSan)
├── build.ps1                         # Wrapper Windows: gera .cache/sdk.tar via git archive, roda Docker e deploy opcional
├── docker/
│   ├── Dockerfile                    # Multi-stage (tools -> sdk -> ps5, unit, mcp -> scratch out)
│   └── sdk.ref                       # Commit fixado do ps5-payload-sdk em Pharaoh2k/ps5debug-NG
├── .github/workflows/build.yml       # CI: valida sincronia de versões, compila/testa no Docker, gera SHA256SUMS e Release em tags v*
├── src/                              # Payload C11 residente do PS5 (ps5-shotd.elf)
│   ├── protocol.h                    # Versão, constantes, ShotHeader (24 B), StreamFrameHeader (16 B), parsers STREAM/BURST/CLI
│   ├── avcap_config.h / .c           # Perfis libSceAvcap2 por firmware (4.xx 0x230, 5.xx 0x298, 6-8.xx 0x2a8, 9.xx, 10.xx, 11-13.39, 13.40+)
│   ├── main.c                        # Loop TCP :9095, comandos (incl. STREAM/BURST), --quiet/marker, sinais, toast, Rest Mode
│   ├── pin.h / pin.c                 # PIN de 6 dígitos em /data/ps5-screen-mcp/pin.txt, comparação tempo constante, lockout 30s
│   ├── capture_backend.h / .c        # Sessão compartilhada Avcap2 + RA (CAPTURE, BURST e STREAM), fallback de slices, PROBE, notify
│   └── photo_watcher.h / .c          # Varredura de /user/av_contents/photo/ (LATEST), streaming 64 KiB e parsers portáveis
├── tests/
│   └── test_unit.c                   # Testes C no host (headers, perfis FW 4.xx..13.60, STREAM/BURST, --quiet/marker, extensões, PIN)
├── mcp/                              # Pacote Python do servidor MCP (ps5-screenshot-mcp)
│   ├── pyproject.toml                # setuptools>=77, versão sincronizada com src/protocol.h, deps mcp/pillow/av + extra [hdr]
│   ├── README.md                     # README embarcado no wheel
│   ├── src/ps5_screenshot_mcp/
│   │   ├── __init__.py
│   │   ├── __main__.py               # Permite `python -m ps5_screenshot_mcp`
│   │   ├── client.py                 # Cliente TCP asyncio, AUTH, ShotHeader, PS5StreamReader (STREAM/STOP), deploy :9021
│   │   ├── image_proc.py             # Decodificação H.264 (PyAV), HDR .jxr (imagecodecs), PNG/JPG (Pillow), resize e Base64
│   │   ├── video_proc.py             # Remux H.264->MP4 (PyAV), probe_video, extract_frames com carimbo MM:SS.ss e contact sheet
│   │   ├── recorder.py               # RecordingManager (1 sessão ativa, asyncio.Task, watchdog, cancel e shutdown seguro)
│   │   └── server.py                 # MCPServer (mcp v2) com lifespan cleanup e registro das 10 tools MCP
│   └── tests/
│       ├── test_image_proc.py        # Testes de H.264, resize, alpha->JPEG, PNG, erro/mock de JXR
│       ├── test_video_proc.py        # Testes de remux MP4, probe_video, extract_frames, contact sheet e inspect_clip_range
│       └── test_protocol.py          # Mock TCP assíncrono (CAPTURE/LATEST/STREAM/STOP/watchdog/elfldr) + testes das 10 tools
├── README.md                         # Guia de uso e instalação
├── ROADMAP.md                        # Evoluções planejadas (FWs 4.03–8.xx, crop, burst, multi-console, quiet, stream)
└── LICENSE.txt                       # GPL-3.0-only
```

---

## 3. Componente 1 — Payload PS5 (`src/` -> `ps5-shotd.elf`)

Compilado em C11 (`-std=gnu11 -Wall -Wextra -Werror -O2`) com `prospero-clang` do `ps5-payload-sdk`, linkado apenas contra `-lkernel_sys -lSceSysmodule`.

### 3.1. Ciclo de Vida do Daemon (`src/main.c`)
- **Substituição limpa de instância (`capture_backend_replace_previous`)**: define o nome da thread como `"ps5-shotd.elf"` (`SYS_thr_set_name`), varre processos via `sysctl(CTL_KERN, KERN_PROC, KERN_PROC_PROC)` e envia `SIGTERM` para qualquer instância anterior de `ps5-shotd.elf`.
- **Inicialização de PIN (`pin_init`)**: carrega ou gera `/data/ps5-screen-mcp/pin.txt`.
- **Bind resiliente (`listen_retry`)**: tenta fazer `bind`/`listen` na porta `9095` (ou `argv[1]`) até 10 vezes (intervalo de 500 ms) para aguardar o encerramento da instância anterior.
- **Notificação nativa na TV (com modo `--quiet`)**: descobre o IP local sem emitir pacotes (UDP `connect` para `192.0.2.1:9` + `getsockname`) e exibe via `sceKernelSendNotificationRequest`:
  `ps5-shotd <versão>\n<IP>:<porta>\nPIN: <6 dígitos>`. Se `--quiet`/`-q` for passado na CLI ou se `/data/ps5-screen-mcp/quiet` existir, o toast de inicialização é suprimido (`PROBE` reporta `quiet=1`).
- **Loop sequencial + recuperação pós-Rest Mode**: atende clientes TCP um por vez com `SO_RCVTIMEO`/`SO_SNDTIMEO` de 30 s. Se `accept()` falhar com erro diferente de `EINTR` (comum após sair do Rest Mode), fecha o socket e tenta reabrir a escuta continuamente até voltar ou receber `SIGTERM`/`SIGINT`/`SHUTDOWN`.

### 3.2. Autenticação por PIN (`src/pin.c`)
- Persistido em `/data/ps5-screen-mcp/pin.txt` (`0600`); se ausente ou inválido, gera 6 dígitos via `/dev/urandom` (`v % 1000000`). Se a gravação falhar (ex.: FS somente leitura), o PIN continua válido em memória até o reboot.
- Comparação em tempo constante (`ct_pin_equal`) protegida por `pthread_mutex_t`.
- **Rate limit**: `PIN_TRIES = 5` tentativas consecutivas com PIN **não-vazio** incorreto disparam bloqueio de `PIN_LOCK_MS = 30000` ms (30 s) baseado em `CLOCK_MONOTONIC` e exibem um toast de alerta na TV. Tentativas vazias retornam `PIN_BAD` sem consumir cota.
- Não depende de headers do PS5, permitindo compilar e testar diretamente no host Linux sob ASan/UBSan.

### 3.3. Backend de Captura de Hardware (`src/capture_backend.c`)
Invariantes críticos de segurança e estabilidade:
- **Zero mutação de credenciais ou filesystem**: não altera `ucred`, `rootdir` nem `prison`.
- **Zero injeção de processo e zero controle virtual**: roda 100% no processo do próprio payload, sem tocar em `libScePad` ou `libSceMbus` e sem causar o modal *"Quem está usando este controle?"*.
- **Zero dependência de gravação em disco** para `CAPTURE`: o keyframe sai direto da RAM para o socket TCP.

#### Resolução dinâmica de bibliotecas e símbolos (`resolve_all_apis`)
Carrega sob demanda (se ainda não mapeados no processo) `/system/common/lib/`:
1. `libSceIpmi.sprx`
2. `libSceAvcap2.sprx`
3. `libSceResourceArbitrator.sprx`

Símbolos resolvidos:
- **`libSceResourceArbitrator.sprx`** via NID (`kernel_dynlib_resolve`, validado dentro de `RA_MODULE_WINDOW = 0x100000` a partir do `mapbase`):
  - `ra_register`: `kJvjeet+f9I`
  - `ra_unregister`: `LqmYZGB-UEQ`
  - `ra_request`: `CYjfezkWcaE`
  - `ra_list`: `fBX+DBOwNis`
- **`libSceAvcap2.sprx`** por nome (`kernel_dynlib_dlsym`) e NIDs opcionais:
  - Obrigatórios: `sceAvcap2Initialize`, `sceAvcap2Terminate`, `sceAvcap2GetVideoOutMode`, `sceAvcap2OpenVideo`, `sceAvcap2Start`, `sceAvcap2Stop`, `sceAvcap2Close`, `sceAvcap2GetNonVclNalUnitStream`, `sceAvcap2ReadVideo`.
  - Opcionais (reportados em `PROBE` como `hevc_ok` e `audio_ok`): `sceAvcap2ReadVideo2` (HEVC), `sceAvcap2OpenAudio` / `sceAvcap2ReadAudio` (áudio PCM float32 stereo 48 kHz), e NIDs de memória HEVC (`yN0w4tWivqs` reserve / `96UQhNnBlxc` free para FW `>= 11.00`).

#### Layout da struct de configuração do `libSceAvcap2` (`src/avcap_config.c`)
Módulo portável (testado em C sob ASan/UBSan no host) que seleciona automaticamente o perfil via `avcap_select_profile(fw)` e constrói o request H.264 `1920x1080@60fps` 8-bit SDR (tela compositada, incluindo Home UI e jogos) via `avcap_build_h264_1080p_config`:
- **`fw_4xx` (`4.00–4.51`, `0x230` bytes)**: rate `@0x90/0x68`, image `@0x148/0xe8` (`w@0x168`, `h@0x16c`, paste `@0x190`), `video_out_mode@0x218`, mask tail `0x14`.
- **`fw_5xx` (`5.00–5.50`, `0x298` bytes)**: rate `@0x90/0xd0`, mode `@0x160`, image `@0x1b0/0xe8` (`w@0x1d0`, `h@0x1d4`, paste `@0x1f8`), `video_out_mode@0x280`, mask tail `0x14`.
- **`fw_6xx_8xx` (`6.00–8.xx`, `0x2a8` bytes)**: mesma base `5.xx` com image `@0x1b0/0xf8` e sub-bloco extra `@0x298` (`0x10` bytes, `0x2a4=0x6e`).
- **`fw_9xx` (`9.00–9.60`, `0x2c0` bytes)**: base `0x2e0` com `shift = -0x20`, controle QP em `0x160`, `video_out_mode@0x280`, campos de slice H.264 (`0x40..0x48`) com fallback automático sem slices caso `OpenVideo` recuse.
- **`fw_10xx` (`10.00–10.60`, `0x2c8` bytes)**: base `0x2e0` com `shift = -0x18`, controle QP em `0x178`, `video_out_mode@0x288`, com fallback automático de slices.
- **`fw_11xx_1339` (`11.00–13.39`, `0x2e0` bytes)**: base `0x2e0`, controle por bitrate (`15/20 Mbps`), `video_out_mode@0x2a0`.
- **`fw_1340_plus` (`13.40+`, `0x2e8` bytes)**: base `0x2e0` com `shift = +8`, `video_out_mode@0x2a8` (**validado em hardware real no 13.60**).

O comando `PROBE` reporta `fw_profile=<nome> record_size=0x<hex> mode_off=0x<hex> quiet=<0|1> hevc_ok=<0|1> audio_ok=<0|1>`.
- **Troca de resolução e codec (`avcap_build_video_config`)**:
  - `720p` (`3`) e `1080p` (`4`) usam o recurso `180` (`scanin[2K]`); `1440p` (`5`) e `4k` (`6`) usam o recurso `182` (`scanin[4K]`).
  - Em `HEVC` (`codec=1`), `>= 1440p` usa `purpose=6` (VideoChat, preset 300), reserva memória do encoder via `yN0w4tWivqs` em FW `>= 11.00` (liberada via `96UQhNnBlxc` em `avcap_session_close` após `av_close` e antes de `av_terminate`), reordena os headers para `VPS, SPS, PPS` e lê via `sceAvcap2ReadVideo2`.
- **Áudio opcional (`avcap_build_audio_config`)**:
  - `sceAvcap2OpenAudio` com `encoder=0` (PCM float32 stereo 48 kHz), `purpose=2` e `field_1c = resource_id` (`180` ou `182`). Pacotes são intercalados no stream com `STREAM_FLAG_AUDIO` (`bit 1`) e convertidos para AAC no MP4 pelo host via `PyAV` (`AudioResampler` `flt -> fltp`).

#### Máquina de estados de captura (`avcap_session_open` / `avcap_session_close`)
A aquisição e liberação do recurso `180` + `libSceAvcap2` é centralizada em `avcap_session_t`, reutilizada tanto por `capture_backend_capture_h264` quanto por `capture_backend_stream_h264`:
1. `avcap_session_open`: polling em `ra_list` (até 40x a cada 20 ms) -> `ra_register(180)` + `ra_request("RUNNING")` -> aguarda `g_ra_granted` -> `av_init()` -> `av_get_mode` != 0 -> `av_open_video` (com retry em `AVCAP_ERR_NOT_ACTIVE = 0x81950008`) -> `av_start` -> `extract_h264_headers` (`SPS+PPS` Annex-B). Em qualquer falha interna, executa `avcap_session_close` antes de retornar.
2. **Modo single-shot (`capture_backend_capture_h264`)**: lê `av_read_video` até o primeiro NAL tipo `5` (IDR), concatena `SPS+PPS` se ausente e libera a sessão no label `cleanup:`.
3. **Modo streaming (`capture_backend_stream_h264`)**:
   - Envia `ShotHeader` inicial com `format = SHOT_FMT_H264`, `filename = "avcap2_stream.h264"` e `data_len = 0`.
   - Descarta eventuais P-frames iniciais até o primeiro IDR (garantindo stream autodecodificável precedido de `SPS+PPS` em todo IDR sem SPS).
   - Emite `StreamFrameHeader` (16 bytes) + frame H.264 com `pts_us` monotônico (`CLOCK_MONOTONIC`) e `SO_SNDTIMEO = 5 s`.
   - Checa de forma não-bloqueante (`poll(POLLIN, 0)` + `recv(MSG_DONTWAIT)`) por `STOP\n` ou EOF do cliente, além do watchdog `max_sec` (`1..120`, padrão `30`), `g_ra_revoked` e `g_running == 0` (`SIGTERM`/`SIGINT`).
   - Em parada limpa (`STOP\n` ou watchdog), envia sentinela `StreamFrameHeader` com `data_len = 0` (EOS).
4. **Teardown garantido (`avcap_session_close`)** em qualquer caminho de saída:
   `av_stop` -> `av_close` -> `av_terminate` -> `ra_request("STOP")` -> `ra_unregister`.

### 3.4. Leitor de Galeria e Streaming (`src/photo_watcher.c`)
- Usado atualmente pelo comando `LATEST` (leitura de `/user/av_contents/photo/`) e pelas primitivas de envio binário (`photo_watcher_send_error`, `photo_watcher_stream_buffer`, `photo_watcher_stream_file`).
- Varredura recursiva limitada a `PHOTO_SCAN_MAX_DEPTH = 8` usando `lstat` e `st_mtim` (suporta `.png`, `.jpg`/`.jpeg`, `.jxr`, `.h264`/`.264`).
- `photo_watcher_wait_flush`: confirma `st_size > 0` idêntico em duas leituras com `100 ms` de intervalo antes de transmitir, evitando arquivos parciais.
- Transmissão em blocos de `PS5_SHOTD_CHUNK_SIZE = 65536` bytes (`64 KiB`).
- Compila também no host de testes quando `-DPS5_SHOTD_HOST_TEST` está definido.

---

## 4. Protocolo TCP (`:9095`) e Framing Binário (`src/protocol.h`)

A conexão aceita comandos ASCII terminados por `\n` (`\r` é ignorado). Em comandos autenticados, o cliente envia `AUTH <pin>\n` e, após receber `OK AUTH\n`, envia o comando na **mesma conexão TCP**. Comandos binários (`CAPTURE`/`LATEST`) encerram a conexão após transmitir a resposta.

### 4.1. Tabela de Comandos

| Comando | Requer `AUTH`? | Resposta de Sucesso | Resposta de Erro |
| :--- | :---: | :--- | :--- |
| `PING` | Não | `OK <versão> fw=<maj>.<min>(0x<hex>)\n` | — |
| `PROBE` | Não | `OK <fw> backend=avcap2 photo_ok=<0\|1> ready=<0\|1> mod_* ra_offs=* ra_list=* mode=*\n` | — |
| `AUTH <pin>` | — | `OK AUTH\n` | `ERR 401 BAD_PIN\n` ou `ERR 429 LOCKED\n` |
| `CAPTURE <cleanup:0\|1> <timeout_ms>` | Sim | `ShotHeader` (24B) + `filename` + bytes H.264 | `ShotHeader` com `status != 0` (`filename_len=0`, `data_len=0`) |
| `BURST [duration_ms [max_frames]]` | Sim | `ShotHeader` (`data_len=0`) + `"avcap2_burst.h264"` + `StreamFrameHeader` + H.264 até EOS (`data_len=0`) | `ShotHeader` com `status != 0` (`SHOT_ERR_INVALID_ARG` se fora de `200..5000 ms` / `1..30`) |
| `STREAM [max_sec]` | Sim | `ShotHeader` (`data_len=0`) + `"avcap2_stream.h264"` + sequência de `StreamFrameHeader` (16B) + frame H.264 até EOS (`data_len=0`) | `ShotHeader` com `status != 0` (`SHOT_ERR_INVALID_ARG` se fora de `1..120`) |
| `STOP` *(dentro de `STREAM`)* | *(sessão ativa)* | Envia `StreamFrameHeader` sentinela (`data_len=0`), encerra stream e libera recurso `180` | — |
| `LATEST` | Sim | `ShotHeader` (24B) + `filename` + bytes do arquivo | `ShotHeader` com `status != 0` |
| `SHUTDOWN` | Sim | `OK BYE\n` (encerra loop principal) | `ERR 401 AUTH_REQUIRED\n` ou `ERR 429 LOCKED\n` |
| *(outro)* | — | — | `ERR UNKNOWN_CMD\n` |

> Nota: `CAPTURE` aceita `<cleanup>` (`0` ou `1`) por compatibilidade de protocolo, mas o backend `avcap2` captura direto em memória e não cria arquivos no console.

### 4.2. Struct `ShotHeader` (Little-Endian, packed, 24 bytes — `<IIIIQ`)

```c
typedef struct __attribute__((packed)) ShotHeader {
    uint32_t magic;        /* 0x50533553 ("PS5S") */
    uint32_t status;       /* 0 = OK; 1..9 = ShotStatus; 0x80000000+ = erro SCE bruto */
    uint32_t format;       /* 0=UNKNOWN, 1=PNG, 2=JPG, 3=JXR, 4=H264, 5=HEVC */
    uint32_t filename_len; /* bytes UTF-8 de filename logo após o header (sem NUL) */
    uint64_t data_len;     /* bytes brutos do payload logo após filename; 0 em STREAM/BURST */
} ShotHeader;

/* Cabeçalho por pacote em STREAM/BURST (Little-Endian, packed, 16 bytes — <QII) */
typedef struct __attribute__((packed)) StreamFrameHeader {
    uint64_t pts_us;   /* timestamp relativo ao início do stream em microssegundos */
    uint32_t flags;    /* bit 0 = IDR; bit 1 (STREAM_FLAG_AUDIO) = PCM float32 stereo 48kHz */
    uint32_t data_len; /* bytes do pacote seguintes; 0 = EOS (fim limpo) */
} StreamFrameHeader;
```

### 4.3. Códigos `ShotStatus`
- `0`: `SHOT_STATUS_OK`
- `1`: `SHOT_ERR_INVALID_ARG`
- `2`: `SHOT_ERR_TIMEOUT`
- `3`: `SHOT_ERR_NOT_FOUND`
- `4`: `SHOT_ERR_IO`
- `5`: `SHOT_ERR_CAPTURE_UNAVAILABLE`
- `6`: `SHOT_ERR_PRIVILEGE`
- `7`: `SHOT_ERR_INTERNAL`
- `8`: `SHOT_ERR_AUTH`
- `9`: `SHOT_ERR_RATE_LIMIT`
- `0x80000000..0xFFFFFFFF`: código de erro `SCE` bruto propagado diretamente do `libSceAvcap2` / `libSceResourceArbitrator`.

---

## 5. Componente 2 — Servidor MCP Python (`mcp/`)

Empacotado com `setuptools>=77` (`Python >= 3.11`), entrypoint `ps5-screenshot-mcp = ps5_screenshot_mcp.server:main` rodando via transporte **stdio**.

### 5.1. Variáveis de Ambiente (`PS5Config.from_env` em `client.py`)
- `PS5_HOST` *(obrigatório)*: IP do PS5 na LAN.
- `PS5_SHOT_PIN` *(obrigatório para `CAPTURE`, `LATEST` e `SHUTDOWN`)*: PIN de 6 dígitos exibido no console ou salvo em `/data/ps5-screen-mcp/pin.txt`.
- `PS5_SHOT_PORT` *(padrão `9095`)*: porta TCP do `ps5-shotd.elf`.
- `PS5_ELFLDR_PORT` *(padrão `9021`)*: porta TCP do ELF loader para deploy.
- `PS5_PAYLOAD_PATH` *(opcional)*: caminho padrão do `ps5-shotd.elf` para `ps5_deploy_payload`.
- `PS5_CLIPS_DIR` *(opcional)*: diretório local para salvar os `.mp4` gravados (padrão: `<tempdir>/ps5-screen-mcp-clips`).
- `PS5_TARGETS` / `PS5_TARGETS_FILE` / `PS5_DEFAULT_TARGET` *(opcionais — modo multi-console)*: habilitam seleção de console por nome via parâmetro `target` nas tools MCP e isolam sessões do `RecordingManager` por `target`. Quando não definidos, o servidor opera 100% no modo clássico (`PS5_HOST` + `PS5_SHOT_PIN`).

### 5.2. Cliente TCP Assíncrono (`mcp/src/ps5_screenshot_mcp/client.py`)
- Usa `asyncio.open_connection` + `readexactly` com tetos de segurança (`MAX_FILENAME_LEN = 4096`, `MAX_IMAGE_BYTES = 128 MiB`, `MAX_STREAM_FRAME_BYTES = 16 MiB`).
- `open_stream(max_duration_sec)` autentica com PIN, envia `STREAM <max_sec>\n`, valida `ShotHeader` (`data_len == 0`) e retorna `PS5StreamReader` com `read_frame()`, `send_stop()` (seguro em paralelo com uma task leitora) e `request_stop(drain=True)`.
- Hierarquia de exceções: `PS5Error` -> `PS5ConnectionError`, `PS5ProtocolError`, `PS5CaptureError` -> `PS5AuthError`, `PS5RateLimitError`, `PS5TimeoutError`, `PS5NotFoundError`.
- `deploy_payload()`: valida magic `\x7fELF`, envia o binário cru para `PS5_HOST:9021`, envia `EOF` de escrita e faz polling de `PING` em `:9095` até responder (padrão 10 s).

### 5.3. Processamento de Imagem e Vídeo (`image_proc.py` + `video_proc.py`)
- **`image_proc.py`**: decodifica H.264 Annex-B (`PyAV`), HDR `.jxr` (`imagecodecs.jpegxr_decode` + tone-mapping Reinhard/gamma) e PNG/JPG (`Pillow`), redimensiona proporcionalmente com `LANCZOS` e codifica em JPEG/PNG Base64.
- **`video_proc.py`** (100% Python via `PyAV` + `Pillow`, sem `ffmpeg` CLI):
  - `remux_h264_to_mp4`: remuxa Annex-B H.264 bruto + `pts_us` reais para `.mp4` sem re-encodar.
  - `probe_video`: inspeciona duração real, resolução, contagem de frames e FPS médio sem decodificar pixels.
  - `extract_frames`: seleciona até `max_frames` frames uniformemente espaçados em `[start_sec, end_sec]`, redimensiona com `LANCZOS` e desenha carimbo `MM:SS.ss` no canto superior esquerdo usando fonte padrão do Pillow.
  - `build_contact_sheet`: monta uma única imagem em grade proporcional (`2x2`, `3x2`, `4x2`, `3x3`, ...) com timestamps carimbados para economizar tokens de visão.

### 5.4. Gerenciador de Gravação Assíncrona (`mcp/src/ps5_screenshot_mcp/recorder.py`)
- `RecordingManager` mantém no máximo **1 sessão ativa** (`idle` | `recording` | `stopping` | `finished_by_watchdog`).
- Bloqueia novos `ps5_start_recording` e `ps5_take_screenshot` enquanto houver gravação ativa.
- Grava o bitstream H.264 continuamente em uma `asyncio.Task`, remuxa para `.mp4` com `pts_us` reais em thread dedicada (`asyncio.to_thread`) ao encerrar e remove o `.h264` temporário.
- Registrado no `lifespan` do `MCPServer` para enviar `STOP\n` e liberar o recurso `180` no PS5 caso o servidor MCP seja encerrado.

### 5.5. Ferramentas MCP (`mcp/src/ps5_screenshot_mcp/server.py`)
Usa a API **MCP Python SDK v2** (`from mcp.server import MCPServer`, `Context`, `ToolError`, `ToolAnnotations`). As `instructions` do servidor orientam explicitamente o agente a **não repetir chamadas se o PIN for recusado** (para evitar o bloqueio de 30 s).

| Tool | Anotação | Parâmetros principais | Retorno |
| :--- | :---: | :--- | :--- |
| `ps5_take_screenshot` | `READ` | `cleanup=True`, `max_width=1280`, `output_format`, `quality=85`, `timeout_ms=5000`, `crop=None`, `save_local_path=None` | `[ImageContent, TextContent(JSON)]` |
| `ps5_take_burst` | `READ` | `duration_ms=1500` (`200..5000`), `max_frames=6` (`1..30`), `return_mode="grid"\|"frames"`, `max_width=1280`, `output_format`, `quality=85`, `crop=None`, `save_local_path=None` | `[ImageContent..., TextContent(JSON)]` |
| `ps5_get_latest_screenshot` | `READ` | `max_width=1280`, `output_format`, `quality=85`, `crop=None` | `[ImageContent, TextContent(JSON)]` |
| `ps5_screenshot_status` | `READ` | `run_probe=False` | JSON (`status`, `daemon_version`, `firmware`, `recording_state`, `probe` opcional) |
| `ps5_deploy_payload` | `ACTION` | `payload_path=None` | JSON (`status`, `bytes_sent`, `daemon_version`, `firmware`, `ping_latency_ms`) |
| `ps5_start_recording` | `ACTION` | `max_duration_sec=30` (`1..120`), `label=None` | JSON (`recording_id`, `started_at`, `max_duration_sec`, `status="recording"`) |
| `ps5_stop_recording` | `ACTION` | `return_mode="grid"\|"frames"\|"none"`, `max_frames=8`, `max_width=1280`, `output_format`, `quality=85`, `save_local_path=None` | `[ImageContent..., TextContent(JSON)]` (ou só `TextContent` em `none`) |
| `ps5_cancel_recording` | `ACTION` | *(nenhum)* | JSON (`status="cancelled"`, `recording_id`, `frames_discarded`) |
| `ps5_recording_status` | `READ` | *(nenhum)* | JSON (`state`, `recording_id`, `elapsed_sec`, `remaining_sec`, `frames_received`, `bytes_received`, `video_path`) |
| `ps5_record_clip` | `ACTION` | `duration_sec=5.0`, `return_mode="frames"\|"grid"`, `max_frames=8`, `max_width=1280`, `output_format`, `quality=85`, `save_local_path=None` | `[ImageContent..., TextContent(JSON)]` (com progresso via `Context`) |
| `ps5_inspect_clip_range` | `READ` | `video_path`, `start_sec`, `end_sec`, `max_frames=6`, `return_mode="frames"\|"grid"`, `max_width=1280`, `output_format`, `quality=85` | `[ImageContent..., TextContent(JSON)]` (100% local/offline) |

---

## 6. Build, Testes e CI/CD

### 6.1. Pipeline Docker Multi-Stage (`docker/Dockerfile`)
- **`tools`** (`ubuntu:24.04`): `clang-18`, `lld-18`, `llvm-18`, `gcc`, `make`, `python3`.
- **`sdk`**: instala `.cache/sdk.tar` (extraído via `git archive` do commit fixado em `docker/sdk.ref`, preservando symlinks) em `/opt/ps5-payload-sdk`.
- **`ps5`**: executa `make ps5` -> gera `ps5-shotd.elf`.
- **`unit`**: executa `make test-unit` -> compila `tests/test_unit.c + src/pin.c + src/photo_watcher.c` com `-fsanitize=address,undefined` e roda `./build/unit`.
- **`mcp`**: constrói o wheel (`python -m build --wheel --no-isolation`), instala em um venv limpo e executa `pytest -v /work/mcp/tests` contra o pacote instalado (usando servidor TCP mock assíncrono).
- **`out`** (`scratch`): só exporta `ps5-shotd.elf` e `dist/*.whl` se **unit** e **mcp** passarem.

### 6.2. GitHub Actions (`.github/workflows/build.yml`)
1. **Regra de versionamento**: exige que `PS5_SHOTD_VERSION` em `src/protocol.h` seja idêntico a `version` em `mcp/pyproject.toml` (e, em tags `vX.Y.Z`, igual à tag sem o prefixo `v`).
2. Baixa o `ps5-payload-sdk` no commit de `docker/sdk.ref` via shallow fetch de `Pharaoh2k/ps5debug-NG`.
3. Executa o build/testes no Docker, gera `SHA256SUMS` e faz upload do artefato `ps5-screen-mcp`.
4. Quando o push é uma tag `v*`, o job `release` publica automaticamente a GitHub Release com `ps5-shotd.elf`, `.whl` e `SHA256SUMS`.

---

## 7. Decisões Arquiteturais e Armadilhas Conhecidas (O que NÃO fazer)

Estas abordagens foram testadas em hardware real (PS5 FW 13.60) e **descartadas deliberadamente** — futuras mudanças não devem regredir para elas:

1. **`libSceScreenShot.sprx` (`sceScreenShotCapture`) não funciona a partir de payloads em background:**
   - A chamada IPMI (`0x34560011`) ao `SceScreenShot` retorna continuamente `EAGAIN` (`0x80020023`) até expirar (`0x80BE000A`), mesmo com argumentos válidos, jogo em primeiro plano ou alteração de `ucred`.
2. **Controle DualSense virtual (`libScePad` + `libSceMbus`) foi abandonado:**
   - Embora consiga simular o botão Create, exibe o modal de sistema *"Quem está usando este controle?"* na TV, leva ~3,4 s por print e deixa estado sensível de kernel se o processo for morto abruptamente.
3. **Nunca mutar `rootdir` (`kernel_set_proc_rootdir`) ou deixar o recurso `180` preso:**
   - Sempre liberar o `libSceAvcap2` e o `ResourceArbitrator` (`STOP` + `unregister`) em todo caminho de saída (`cleanup:`) para não travar capturas nativas do PS5 ou o Remote Play.
4. **Encerramento do daemon:**
   - Preferir sempre `SHUTDOWN` via TCP `:9095` ou deixar a própria nova instância enviar `SIGTERM` (`capture_backend_replace_previous`), evitando `SIGKILL` durante uma captura ativa.
5. **Dependência `imagecodecs` para `.jxr`:**
   - A função correta no pacote é `jpegxr_decode` (não `jxr_decode`). O `image_proc.py` prioriza `jpegxr_decode` com fallback.
6. **Compatibilidade `mcp` v2:**
   - O projeto usa `mcp>=2.4,<3` (`MCPServer`, `ImageContent` com campo `mimeType`/`mime_type`), não `FastMCP` da v1.

---

## 8. Próximos Passos Planejados (`ROADMAP.md`)

Ao planejar novas features, consultar `ROADMAP.md`:
- **Fase 1:** layouts `libSceAvcap2` para firmwares antigos (`4.03` `0x230`, `5.xx` `0x298`, `6.xx–8.xx` `0x2a8`), parâmetro opcional `crop (x, y, w, h)` nas tools MCP e captura em rajada curta (`BURST` 1–3 s, ainda liberando o recurso `180` logo após).
- **Fase 2:** suporte a múltiplos consoles (`target`) no servidor MCP e modo `--quiet` / marcador em `/data/ps5-screen-mcp/quiet` para suprimir o toast de inicialização.
- **Fase 3:** stream contínuo opcional com troca de resolução (`720p`/`1080p`/`1440p`/`4K`, recurso `182`) e áudio enquanto houver cliente conectado.
