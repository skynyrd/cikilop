FROM python:3.14-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

FROM base AS build
COPY pyproject.toml .
RUN python -c "import tomllib; print(*tomllib.load(open('pyproject.toml', 'rb'))['project']['dependencies'], sep='\n')" > requirements.txt \
    && pip install --prefix=/install -r requirements.txt
COPY README.md LICENSE ./
COPY src src
RUN pip install --prefix=/install --no-deps .

FROM base AS test
COPY pyproject.toml .
RUN pip install --group dev
COPY --from=build /install /usr/local
COPY tests tests
ENTRYPOINT ["pytest", "-n", "auto"]

FROM base
COPY --from=build /install /usr/local
ENV CIKILOP_CONFIG=/app/src/config/config.json CIKILOP_MIGRATIONS=/app/src/migrations
# Runs as root: a config file with a password is often mode 0600 and owned by a user of the host,
# so any other user could not read it. `docker run --user` works too.
ENTRYPOINT ["cikilop"]
