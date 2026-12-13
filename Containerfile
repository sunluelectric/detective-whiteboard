# The app's image. How to build, push and run it: README.md, Container setup.

FROM docker.io/library/python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /usr/local/bin/uv
ENV UV_NO_CACHE=1
WORKDIR /opt/detective-whiteboard
# The dependencies first, so a change to the code does not reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY README.md ./
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

FROM docker.io/library/python:3.12-slim
COPY --from=build /opt/detective-whiteboard/.venv /opt/detective-whiteboard/.venv
ENV PATH=/opt/detective-whiteboard/.venv/bin:$PATH PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
# The app reads card_template.json, and .env when it is mounted, from the working folder.
WORKDIR /app
COPY card_template.json ./
EXPOSE 8000
CMD ["detective-whiteboard", "--host", "0.0.0.0", "--no-browser", "--mongo-url", "mongodb://127.0.0.1:27017/?directConnection=true"]
