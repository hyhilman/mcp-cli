# mcp-cli with the AWS tools: AWS CLI v2, mcp-proxy-for-aws and mcp-proxy (to serve the AWS MCP over HTTP),
# and aws-obs (an mcp-cli tool script). Built by .github/workflows/aws-image.yml as ghcr.io/hyhilman/mcp-cli-aws,
# version in images/aws/VERSION. Login state lives in /home/mcp-cli/.aws/sso (mount a volume there).
ARG MCP_CLI_VERSION=0.2.1
FROM ghcr.io/hyhilman/mcp-cli:${MCP_CLI_VERSION}

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl unzip ca-certificates python3 \
    && arch="$(uname -m)" \
    && curl -fsSL "https://awscli.amazonaws.com/awscli-exe-linux-${arch}.zip" -o /tmp/aws.zip \
    && unzip -q /tmp/aws.zip -d /tmp \
    && /tmp/aws/install \
    && rm -rf /tmp/aws /tmp/aws.zip /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
ENV UV_TOOL_DIR=/opt/uv-tools UV_TOOL_BIN_DIR=/usr/local/bin
RUN uv tool install mcp-proxy-for-aws==1.7.0 && uv tool install mcp-proxy==0.14.0

COPY aws-obs.py /usr/local/bin/aws-obs
RUN chmod 0755 /usr/local/bin/aws-obs

USER mcp-cli
RUN mkdir -p /home/mcp-cli/.aws/sso/cache
