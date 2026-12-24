# Hostable lava-mcp service (streamable-HTTP transport).
# Build:  docker build -t lava-mcp .
# Run:    docker run -p 8000:8000 \
#           -e LAVA_URL=https://lava.example.com -e LAVA_TOKEN=... \
#           -e LAVA_MCP_TRANSPORT=streamable-http -e LAVA_MCP_HOST=0.0.0.0 \
#           lava-mcp
FROM python:3.13-slim AS base

# git + ca-certificates: read_lava_docs mirrors the deployed LAVA source with git.
# tini: a proper init as PID 1 to reap zombies. git spawns helper processes
# (git-remote-https, pack/index) that can be orphaned onto PID 1; without an init
# reaping them, they accumulate as `git <defunct>` on every mirror poll.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates tini \
    && rm -rf /var/lib/apt/lists/*

# Build in a stage of its own: the version comes from git describe, which needs .git
# and the whole tree, neither of which belong in the final image.
FROM base AS build
COPY . /src
RUN pip wheel --no-cache-dir --no-deps --wheel-dir /dist /src

FROM base
WORKDIR /app
COPY --from=build /dist /dist
RUN pip install --no-cache-dir /dist/*.whl

# The commit this image was built from (set by CI on master pushes), so the server
# pins the interactive images and definitions its jobs use to the same commit.
ARG LAVA_MCP_BUILD_COMMIT=""
ENV LAVA_MCP_BUILD_COMMIT=$LAVA_MCP_BUILD_COMMIT

ENV LAVA_MCP_TRANSPORT=streamable-http \
    LAVA_MCP_HOST=0.0.0.0 \
    LAVA_MCP_PORT=8000
EXPOSE 8000

# tini as PID 1 forwards signals and reaps orphaned git helper processes.
ENTRYPOINT ["tini", "--", "lava-mcp"]
