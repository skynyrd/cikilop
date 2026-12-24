[![CI](https://github.com/skynyrd/cikilop/actions/workflows/ci.yml/badge.svg)](https://github.com/skynyrd/cikilop/actions/workflows/ci.yml)

```
      _ _    _ _
  ___(_) | _(_) | ___  _ __
 / __| | |/ / | |/ _ \| '_ \
| (__| |   <| | | (_) | |_) |
 \___|_|_|\_\_|_|\___/| .__/
                      |_|
```

Cikilop is a simple and easy to use data migration tool for MongoDB that encourages you to write your migration scripts in Python.
All you need is docker (or Python 3.11+).

### Why it's the tool you are looking for?

1. You need to manage your migrations commit by commit in your CI pipeline. A commit can have more than one new migration: they are applied in order, and reverted together in reverse order.
2. You simply want to revert your migrations from the CLI.
3. Your project is written in Python, or you are more comfortable with PyMongo than with plain mongo scripts.
4. You don't want to depend on anything except docker.
5. You just liked its name <3

### Quick start

Prepare your migration scripts, prepare your config, run cikilop. That's it. In an empty folder:

```bash
# cikilop: the docker image and a small wrapper script
docker build -t skynyrd/cikilop:2 https://github.com/skynyrd/cikilop.git
curl -fsSLO https://raw.githubusercontent.com/skynyrd/cikilop/master/ciki.sh && chmod +x ciki.sh

# a MongoDB to play with
docker network create ciki
docker run -d --name ciki-mongo --network ciki mongo:9.0

# a migration script
mkdir migrations
cat > migrations/01-first.py <<'EOF'
def success(client):
    col = client["exampledb"]["examplecol"]
    col.insert_one({"_id": 1})


def fail(client):
    col = client["exampledb"]["examplecol"]
    col.delete_one({"_id": 1})
EOF

# a config
cat > config.json <<'EOF'
{
  "local": {
    "mongo_uri": "mongodb://ciki-mongo:27017",
    "migrations_db_name": "migrations_db",
    "migrations_coll_name": "migration_list"
  }
}
EOF

# apply it, look at it, undo it
./ciki.sh -e local -c config.json -m migrations -n ciki
./ciki.sh -e local -c config.json -m migrations -n ciki status
./ciki.sh -e local -c config.json -m migrations -n ciki revert

# clean up
docker rm -f -v ciki-mongo && docker network rm ciki
```

Build the image yourself, as above: 2.0 is not on Docker Hub yet, and the `skynyrd/cikilop:latest` you find there is an old 1.x.

[![asciicast](https://asciinema.org/a/wU68w7hAWfl44YbYcTj6rL8P7.png)](https://asciinema.org/a/wU68w7hAWfl44YbYcTj6rL8P7)

_(recorded with 1.x, the idea is the same)_

### Migration scripts

A script has two functions: `success` applies the change, `fail` undoes it. Both get a `client`, a regular `pymongo.MongoClient`.

```py
from ._helpers import users


def success(client):
    users(client).update_many({}, {"$rename": {"mail": "email"}})
    users(client).create_index("email")


def fail(client):
    users(client).drop_index("email_1")
    users(client).update_many({}, {"$rename": {"email": "mail"}})
```

* The file name is a number, a dash and anything you like: `01-first.py`, `02-v1.2-rename-mail.py`, `20261224-index.py`.
* Files run in the order of their numbers, then of their names, and are reverted in the reverse order. A new file runs even if its number is lower than those already applied.
* The name is what cikilop remembers. Do not rename a file that is already applied.
* Helpers go into files that start with `_`. Any other `.py` file without a number is an error, because it would never run. The `_helpers.py` of the example:

```py
def users(client):
    return client["exampledb"]["users"]
```

### Configuration

The config file has one entry for each environment:

```json
{
  "local": {
    "mongo_uri": "mongodb://username:pass@127.0.0.1:27017",
    "migrations_db_name": "migrations_db",
    "migrations_coll_name": "migration_list"
  }
}
```

`migrations_db_name` and `migrations_coll_name` are for cikilop itself: it keeps its records in that collection.
Special characters in the username or password must be percent-encoded (`p@ss` is `p%40ss`).

To keep the password out of the file, set the environment variable `CIKILOP_MONGO_URI`. It replaces `mongo_uri`, which may then be missing.

### Commands

| | |
|---|---|
| `cikilop` or `cikilop migrate` | applies the new files. What one run applies is a batch |
| `cikilop revert` or `cikilop --revert` | undoes the last batch, in reverse order |
| `cikilop status` | shows what is applied, what is pending and what a revert would undo. Changes nothing |

| option | environment variable | default |
|---|---|---|
| `-c`, `--config` | `CIKILOP_CONFIG` | `config.json` |
| `-m`, `--migrations` | `CIKILOP_MIGRATIONS` | `migrations` |
| `-e`, `--env` | `CIKILOP_ENV` or `env` | `local` |

The exit code is 0 when everything went well or there was nothing to do, 1 for an error and 2 for a wrong command line.

__With the wrapper script__ (`./ciki.sh -h` shows its options). What follows the options goes to cikilop:

```bash
./ciki.sh -e local -c config.json -m migrations
./ciki.sh -e local -c config.json -m migrations -r true    # revert
./ciki.sh -e local -c config.json -m migrations status
```

__With docker.__ The paths must be absolute:

```bash
docker run --rm -e env=local \
  -v "$(pwd)/config.json:/app/src/config/config.json" \
  -v "$(pwd)/migrations:/app/src/migrations" \
  skynyrd/cikilop:2 status
```

__Without docker__, with [pipx](https://pipx.pypa.io) or `uv tool install`:

```bash
pipx install git+https://github.com/skynyrd/cikilop
cikilop -e local -c config.json -m migrations status
```

__MongoDB on the same machine:__ inside a container `127.0.0.1` is the container itself. On Linux add `-n host` to ciki.sh (`--network host` to `docker run`). With Docker Desktop write `host.docker.internal` instead of `127.0.0.1` in `mongo_uri`. If MongoDB runs in a container, give the docker network of that container and use its name as the host, as in the quick start.

### When something fails

Every file is recorded right after it succeeded. If a file fails, cikilop stops there, prints the traceback and exits with 1. The files before it stay applied, the failed one is not recorded, the ones after it did not run. Ctrl-C and `docker stop` count as a failure of the running file. Now you can

* fix the file and run cikilop again: it continues with the failed file, or
* revert: it undoes the files this run did apply and never touches an earlier batch, even if the run applied nothing.

What a revert does __not__ do:

* It does not clean up after the failed file. Whatever `success` did before it failed is still there, and its `fail` is not called. Write scripts that can run twice (`update_one` with `upsert=True` instead of `insert_one`), or use a transaction.
* It does not skip anything. If a file of the batch is not in the folder any more, nothing is reverted and you get an error. So revert with the version of the code that has the files, before you go back to the old one.
* It does not stop at the batch you had in mind: every call undoes one more batch.

If `fail` itself fails, cikilop stops too. Run the revert again and it continues with that file.

Two runs cannot apply files at the same time: the second one stops at once with exit code 1. If a run was killed, its lock expires within a minute.

__Transactions__ make a script all or nothing. They need a replica set:

```py
def success(client):
    accounts = client["exampledb"]["accounts"]
    with client.start_session() as session, session.start_transaction():
        accounts.update_one({"_id": "a"}, {"$inc": {"balance": -10}}, session=session)
        accounts.update_one({"_id": "b"}, {"$inc": {"balance": 10}}, session=session)
```

### In your CI pipeline

Run cikilop before you deploy the new version of your code. For example with GitHub Actions:

```yaml
- run: pipx install git+https://github.com/skynyrd/cikilop
- run: cikilop -e production -c config.json -m migrations
  env:
    CIKILOP_MONGO_URI: ${{ secrets.MONGO_URI }}
```

To pin the version, add `@` and a commit to the address: `git+https://github.com/skynyrd/cikilop@COMMIT`.

__Be careful with an automatic `--revert`.__ It always undoes the last batch, whichever deploy that came from. If a deploy had no new migrations and a later step fails, `--revert` undoes the migrations of the __previous__ deploy. The same happens if cikilop could not even start, because MongoDB was not reachable or another run was in progress. Revert only if this deploy did apply something: cikilop prints every file it applies. Send the output to a file and search there, because `cikilop | grep -q ...` closes the pipe and stops cikilop half way. If in doubt, let the pipeline fail, look at `status` and decide yourself.

### Supported versions

MongoDB 4.4 to 9.0, Python 3.11 to 3.15, PyMongo 4.18 or newer.

### Upgrading from 1.x

Your scripts, your config, the records in MongoDB, the `docker run` command and the options of `ciki.sh` stay the same. There is nothing to convert, with one exception: the image on Docker Hub is from May 2018, one month before the config became one file for all environments. If you have one file per environment, like `config.local.json`, put the content of each file under the name of its environment in one `config.json`, as shown in [Configuration](#configuration), and mount that as `/app/src/config/config.json`.

Take the new `ciki.sh`, or write `skynyrd/cikilop:2` instead of `skynyrd/cikilop` in your `docker run` command, and do not run 1.x and 2.0 at the same time.

Some things are stricter now:

* A wrong config or an unknown environment is an error with exit code 1. 1.x said so but exited with 0.
* All new files are checked before the first one runs. A missing `success` or `fail` is an error.
* `--revert` stops if a file is missing. 1.x skipped it silently.
* An empty migrations folder is an error once files were applied.
* The MongoDB user must also be allowed to remove documents in the collection of cikilop. The role `readWrite` is enough.

Scripts now run with PyMongo 4, which has removed some old methods. Files that are already applied are not even loaded, so you only need to change the ones you still want to run or revert:

| PyMongo 3 | PyMongo 4 |
|---|---|
| `col.insert(...)` | `col.insert_one(...)`, `col.insert_many(...)` |
| `col.save(doc)` | `col.replace_one({"_id": doc["_id"]}, doc, upsert=True)` |
| `col.update(...)` | `col.update_one(...)`, `col.update_many(...)` |
| `col.remove(...)` | `col.delete_one(...)`, `col.delete_many(...)` |
| `col.find_and_modify(...)` | `col.find_one_and_update(...)` |
| `col.ensure_index(...)` | `col.create_index(...)` |
| `col.count()`, `col.find(...).count()` | `col.count_documents({...})` |
| `db.collection_names()` | `db.list_collection_names()` |
| `client.database_names()` | `client.list_database_names()` |

To talk to a single member of a replica set, for example through a tunnel, add `directConnection=true` to `mongo_uri`: `mongodb://127.0.0.1:27017/?directConnection=true`. PyMongo 4 otherwise looks for all the members.

If your scripts use `uuid.UUID` values, add `uuidRepresentation=pythonLegacy`. That is how PyMongo 3 stored them, and PyMongo 4 wants to be told.

### Development

```bash
docker compose run --rm tests                      # all you need is docker
MONGO_VERSION=4.4 docker compose run --rm tests    # with another MongoDB
docker compose down
```

Or on your machine:

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install --upgrade pip
pip install -e . --group dev
docker compose up -d --wait mongo
export CIKILOP_TEST_MONGO_URI=mongodb://127.0.0.1:27117
pytest -n auto
ruff check && ruff format --check && mypy
```

The tests of the docker image and of `ciki.sh` also need `docker build -t cikilop:dev .` and `CIKILOP_TEST_IMAGE=cikilop:dev`.

To release, set the version in `pyproject.toml`, push, wait for a green CI, then push a tag with the same version: `git tag v2.0.0 && git push origin v2.0.0`. GitHub Actions builds the image and pushes it to Docker Hub. It needs the repository secrets `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN`.

### Version History

`1.1 => 2.0`

* Works with the MongoDB, PyMongo and Python versions of today. 1.x does not work with MongoDB 5.1 and newer.
* Fix: Files are recorded one by one, so a failed run can be continued or reverted. 1.x forgot what a failed run had applied, and `--revert` then undid the batch before it.
* Fix: Errors exit with 1, names with dots work, files with the same number have a fixed order, `ciki.sh` works with spaces and relative paths.
* Feature: `status`, a lock against two runs at the same time, `CIKILOP_MONGO_URI`.

`1.0.1 => 1.1`

* Feature: Multiple mongo db support by allowing user to access mongo client object.
* Feature: Users can store migration records in distinct database. (It was restricted to the database script will run on)

### License

* GNU GPL v3
