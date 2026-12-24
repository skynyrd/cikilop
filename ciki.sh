#!/usr/bin/env bash
# Runs cikilop with docker. Has to work with the bash 3.2 of macOS.
set -eu

usage() {
    cat <<EOF
Usage: $0 -e ENVIRONMENT -c CONFIG_FILE -m MIGRATIONS_FOLDER [-r true|false] [-n DOCKER_NETWORK] [cikilop arguments...]

  -e  environment, a key of the config file
  -c  path to the config file
  -m  path to the folder with the migration files
  -r  true: revert the last batch instead of migrating
  -n  docker network to use; "host" reaches a MongoDB on this (Linux) machine
  -h  show this help

CIKILOP_MONGO_URI, when set, replaces the mongo_uri of the config file.
CIKILOP_IMAGE is the docker image to use, skynyrd/cikilop:2 by default.
EOF
}

fail() {
    echo "Error: $1" >&2
    exit "${2:-1}"
}

usage_error() {
    usage >&2
    fail "$1" 2
}

absolute() {
    case $1 in
        /*) printf '%s\n' "$1" ;;
        *) printf '%s\n' "$PWD/$1" ;;
    esac
}

environment='' config='' migrations='' revert=false network=''
while getopts ':e:c:m:r:n:h' option; do
    case $option in
        e) environment=$OPTARG ;;
        c) config=$OPTARG ;;
        m) migrations=$OPTARG ;;
        r) revert=$(printf '%s' "$OPTARG" | tr '[:upper:]' '[:lower:]') ;;
        n) network=$OPTARG ;;
        h) usage; exit 0 ;;
        :) usage_error "-$OPTARG needs a value" ;;
        *)
            # A long option such as --revert is the first argument for cikilop.
            [ "$OPTARG" = - ] && break
            usage_error "unknown option -$OPTARG"
            ;;
    esac
done
shift $((OPTIND - 1))

[ -n "$environment" ] || usage_error "-e is missing"
[ -n "$config" ] || usage_error "-c is missing"
[ -n "$migrations" ] || usage_error "-m is missing"
case $revert in
    true) set -- --revert "$@" ;;
    false) ;;
    *) usage_error "-r must be true or false" ;;
esac

config=$(absolute "$config")
migrations=$(absolute "$migrations")
[ -f "$config" ] || fail "config file not found: $config"
[ -d "$migrations" ] || fail "migrations folder not found: $migrations"

# --mount takes CSV: the quotes allow a comma in a path. Unlike -v it also allows a colon.
options=(
    --rm
    -e "CIKILOP_ENV=$environment"
    --mount "type=bind,\"source=$config\",target=/app/src/config/config.json,readonly"
    --mount "type=bind,\"source=$migrations\",target=/app/src/migrations"
)
if [ -t 1 ]; then options+=(-t); fi
if [ -n "$network" ]; then options+=(--network "$network"); fi
# Only the name: the value would be visible in the process list.
if [ -n "${CIKILOP_MONGO_URI:-}" ]; then options+=(-e CIKILOP_MONGO_URI); fi

exec docker run "${options[@]}" "${CIKILOP_IMAGE:-skynyrd/cikilop:2}" "$@"
