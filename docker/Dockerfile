# Compila e testa o ps5-screen-mcp. Use o build.ps1, que gera antes o .cache/sdk.tar
# (com "git archive", para preservar os symlinks do SDK).
FROM ubuntu:24.04 AS tools
RUN apt-get update && apt-get install -y --no-install-recommends \
      bash clang-18 lld-18 llvm-18 gcc libc6-dev make python3 && rm -rf /var/lib/apt/lists/*
WORKDIR /work

FROM tools AS sdk
ADD .cache/sdk.tar /src/sdk
RUN make -C /src/sdk DESTDIR=/opt/ps5-payload-sdk -j"$(nproc)" install && rm -rf /src/sdk
ENV PS5_PAYLOAD_SDK=/opt/ps5-payload-sdk

FROM sdk AS ps5
COPY Makefile ./
COPY src ./src
RUN make ps5

FROM tools AS unit
COPY Makefile ./
COPY src ./src
COPY tests ./tests
RUN make test-unit && touch /unit.ok

# Servidor MCP: gera o wheel, instala e testa o pacote instalado (com mock TCP).
FROM tools AS mcp
RUN apt-get update && apt-get install -y --no-install-recommends python3-venv && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv /venv && /venv/bin/pip install -q --no-cache-dir \
      "mcp>=2.4,<3" "pillow>=10.0.0" "av>=13.0.0" \
      "pytest>=8.0.0" "pytest-asyncio>=0.24.0" "build>=1.2" "setuptools>=77"
COPY mcp ./mcp
RUN /venv/bin/python -m build --wheel --no-isolation --outdir /dist mcp \
 && /venv/bin/pip install -q --no-cache-dir /dist/*.whl
RUN cd /tmp && /venv/bin/pytest -v /work/mcp/tests && touch /mcp.ok

# Só entrega os arquivos se todos os testes passarem.
FROM scratch AS out
COPY --from=unit /unit.ok /build/unit.ok
COPY --from=mcp /mcp.ok /build/mcp.ok
COPY --from=ps5 /work/ps5-shotd.elf /ps5-shotd.elf
COPY --from=mcp /dist /dist
