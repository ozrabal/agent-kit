# An image for runner.type container: Claude Code, python3 and git (what agent-kit needs in the container), plus
# whatever the project's gates need (the sandbox's gates need only python3).
FROM node:22-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && npm install -g @anthropic-ai/claude-code \
    && git config --system --add safe.directory '*'
