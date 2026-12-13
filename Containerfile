# The app, built from the same code and locked dependencies as `uv run detective-whiteboard`.
# Build: podman build -t detective-whiteboard .   Run with MongoDB: podman kube play deploy/pod.yaml
FROM docker.io/library/python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /usr/local/bin/uv
ENV UV_LINK_MODE=copy PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /opt/detective-whiteboard
# Dependencies first, so a code change does not reinstall them.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev
ENV PATH=/opt/detective-whiteboard/.venv/bin:$PATH
# .env and card_template.json are mounted here and found from the working folder.
WORKDIR /app
EXPOSE 8000
CMD ["detective-whiteboard", "--host", "0.0.0.0", "--no-browser", "--mongo-url", "mongodb://127.0.0.1:27017/?directConnection=true"]
