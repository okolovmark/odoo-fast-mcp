# odoo-fast-mcp

A Model Context Protocol (MCP) server for Odoo 16+ using OdooRPC. This server enables AI assistants to interact with Odoo ERP systems through a standardized interface.

## Features 🚀

- **Full CRUD Operations**: Create, Read, Update, Delete records in any Odoo model
- **Connection Management**: Connect to multiple databases, auto-connect from config
- **Model Introspection**: Discover models and field definitions
- **Method Execution**: Call any Odoo model method (workflow actions, custom methods)
- **Report Generation**: Generate and download Odoo reports (PDF)
- **File uploads**: Attach a local file to a record without the bytes passing through the model
- **MCP Resources**: Access connection status and model info as MCP resources
- **Multi-user mode**: OAuth sign-in with each caller's own Odoo login, one session per person

## Usage 📚

If you downloaded this repo, you can configure your MCP client (e.g., VSCode) to use the server by adding the following configuration:

```json
"odoo": {
    "type": "stdio",
    "command": "uvx",
    "args": [
        "--from",
        ".",
        "odoo-fast-mcp"
    ],
    "envFile": "${workspaceFolder}/.env"
},
```

in other project you can use it like this:

```json
"odoo": {
    "type": "stdio",
    "command": "uvx",
    "args": [
        "--from",
        "git+https://github.com/okolovmark/odoo-fast-mcp",
        "odoo-fast-mcp"
    ],
    "envFile": "${workspaceFolder}/.env"
},
```

## Available Tools 🛠️

### Connection Tools

| Tool                    | Description                                     |
| ----------------------- | ----------------------------------------------- |
| `connect`               | Connect and authenticate to an Odoo server      |
| `disconnect`            | Disconnect from the current session             |
| `list_databases`        | List available databases on an Odoo server      |
| `get_server_version`    | Get the version of the connected Odoo server    |
| `get_connection_status` | Who you act as: user, timezone, language, companies |

### Read Operations

| Tool           | Description                                                 |
| -------------- | ----------------------------------------------------------- |
| `search`       | Search for record IDs matching a domain filter              |
| `read`         | Read specific records by their IDs                          |
| `search_read`  | Search and read records in a single operation (recommended) |
| `search_count` | Count records matching a domain                             |
| `name_search`  | Search records by name with fuzzy matching                  |
| `read_group`   | Count and aggregate records per group, without fetching them |

Every read tool takes an optional `context` of two keys: `{"active_test": false}`
includes archived records without rewriting the domain, and
`{"allowed_company_ids": [3, 1]}` reads in those of your companies, the first
being the one company-dependent fields are read for. Odoo refuses a company you
are not in. Any other key is refused; writes keep refusing both.

`read_group` keeps its arguments and its answer on every version. From Odoo 19
it calls `formatted_read_group`, since Odoo 20's `read_group` takes other
arguments: a bare field takes its own aggregator, `field:function` stays as it
is, and each row comes back under the field's name with its `__count` and
`__domain`, as before.

### Write Operations

| Tool           | Description                                 |
| -------------- | ------------------------------------------- |
| `create`       | Create a new record in a model              |
| `write`        | Update existing records (destructive); `updates` for different values per record, Odoo 19+ |
| `unlink`       | Delete records (destructive)                |
| `message_post` | Log an internal note in a record's chatter  |

### Quiet writes

`create`, `write` and `message_post` take an optional `context`, limited to the
keys that keep a call out of the chatter: `mail_create_nolog`,
`mail_create_nosubscribe`, `mail_auto_subscribe_no_notify`, `mail_notrack`,
`tracking_disable`, plus `lang` and `tz`. Any other key is refused before the
call reaches Odoo.

The point is the approval prompt. Clients ask per tool, and `execute` runs any
method on any model, so a client rightly asks every time. Without a context on
the plain tools, a write that only needed to stay quiet had to go through
`execute` and was confirmed like an `unlink`. Keys that change what a call does,
such as `default_*` or `active_test`, still go through `execute`.

`write` sets the same `values` on every record in `ids`, or, with `updates`
(`[{"id": 42, "values": {...}}, ...]`), different values per record in one
transaction: every record is written or none. That goes through Odoo's
`web_save_multi`, so it needs Odoo 19 or later and is refused before.

`message_post` posts what the *Log note* button posts: a note authored by the
signed-in user, mentioning nobody. Messages to followers, mentions and anything
else `message_post` accepts go through `execute`.

### Metadata Tools

| Tool               | Description                                    |
| ------------------ | ---------------------------------------------- |
| `get_model_fields` | Field definitions for a model; `help` only when asked |
| `list_models`      | List all available models in the Odoo instance |

### Advanced Tools

| Tool         | Description                             |
| ------------ | --------------------------------------- |
| `execute`    | Execute any method on an Odoo model (destructive) |
| `get_report` | Generate and save an Odoo report as PDF |

### Files

| Tool              | Description                                                        |
| ----------------- | ------------------------------------------------------------------ |
| `begin_upload`    | Attach a local file to a record without base64 ([how](#attaching-files)) |
| `read_attachment` | Read a file on a record: its text, or the image itself             |

`read_attachment(attachment_id)` turns a file into what a model can use:

- a text file up to 1 MB: its text, up to 100,000 characters
- a PDF or Office file: the text Odoo extracted from it, which Odoo keeps only
  with its `attachment_indexation` module installed
- a PNG, JPEG, GIF or WebP image up to 256 KB: the image, as an image block.
  Its type is read from the bytes, since a model API refuses an image declared
  as another type
- anything else, or larger: `download_url`, for a person signed in to Odoo

The content is fetched only when it is returned. A record's files:
`search_read` on `ir.attachment` with `[["res_model", "=", model], ["res_id", "=", id]]`.

### Binary fields

`read` and `search_read` without `fields` read every field, and a binary would
come back as base64: twenty partners measured 273 KB, 154 KB of it avatars and
images. Without `fields` each binary comes back as its size instead, such as
`"2.43 Kb"` (Odoo 16 to 19, through the `bin_size` context) or
`{"size": 2489, "filename": "avatar_128"}` (Odoo 20, which ignores `bin_size`;
the content is dropped after the read). A binary named in `fields` still comes
back whole.

### Dates and times

Odoo stores and returns datetimes in UTC with no zone, and the server's
instructions say so. `get_connection_status` gives the zone to show them in
(`tz`), the language, and the active and allowed companies. These come from a
tool rather than the instructions: the instructions go out before the server
knows who signed in, and are the same for everyone.

### Record links

`read`, `search_read` and `create` add `_url` to every record: its form view in
the Odoo web client, built from the connection's host, port and protocol. The
agent gets the fields, the person gets a link they can open to check the record
for themselves. Pass `with_url=false` to leave it out of bulk pulls.

### Odoo 20

Odoo 20 dropped `datas` from `ir.attachment`: `begin_upload` stores the file
through `raw` there, and `read_attachment` reads it back from `raw`. Both pick
the field from the server's version.

### JSON-2 on Odoo 19 and later

Odoo 19 deprecated `/jsonrpc`, which OdooRPC speaks, and Odoo 20 writes a
warning of several lines into its log for every call to it; it is due to be
removed in Odoo 22. On Odoo 19 and later the server first tries the password
as an API key over JSON-2 (`POST /json/2/<model>/<method>`). If Odoo takes it,
the whole session runs there: no login over `/jsonrpc` and no warning per call.
A real password is refused by JSON-2 and the session logs in over `/jsonrpc`
as before, so nothing breaks; put an API key (scope `rpc`, created under
Preferences → Account Security) in place of the password to move over.
`get_connection_status` names the `transport` in use. Odoo 16 to 18 stay on
`/jsonrpc`.

JSON-2 takes named arguments only. Calls the server makes itself name theirs;
an `execute` whose positional arguments cannot be named (beyond a leading list
of record ids) goes over `/jsonrpc` with the same key, and only that call is
logged.

## Configuration ⚙️

Create a `.env` file with your Odoo connection details:

```bash
# Copy the example file
cp .env.example .env

# Edit with your settings
ODOO_URL=http://localhost:8069
ODOO_DATABASE=your_database
ODOO_USERNAME=admin
ODOO_PASSWORD=admin
ODOO_TIMEOUT=30
```

The server will auto-connect using these credentials on startup.

You can also set these as environment variables directly without a `.env` file.

## Domain Syntax 📝

Odoo domains are lists of conditions used for filtering records:

```python
# Basic syntax
[["field", "operator", "value"]]

# Common operators
=, !=, >, >=, <, <=, like, ilike, in, not in

# Combine conditions (implicit AND)
[["active", "=", true], ["name", "ilike", "john"]]

# Explicit operators
["&", ["field1", "=", "value1"], ["field2", "=", "value2"]]  # AND
["|", ["field1", "=", "value1"], ["field2", "=", "value2"]]  # OR
["!", ["field", "=", "value"]]  # NOT
```

## MCP Resources 📦

The server also exposes these MCP resources:

- `odoo://status` - Current connection status
- `odoo://models` - List of all available models
- `odoo://model/{model_name}/fields` - Field definitions for a specific model

---

## Creating a virtual environment with `uv` 🔧

### Quick steps

1. Create the virtual environment in the project root (seed `pip`, `setuptools`, `wheel`):

    ```bash
    uv venv .venv --seed
    # or to select a Python version:
    uv venv -p python3.11 .venv
    ```

2. Activate the venv:

    ```bash
    source .venv/bin/activate
    ```

3. Install project dependencies into the active environment:

    ```bash
    uv sync --active
    ```

## Installing the App 📦

Once the virtual environment is set up and activated:

1. **Install the app and its dependencies:**

    ```bash
    uv sync
    ```

    This installs the `odoo-fast-mcp` package in editable mode along with runtime dependencies (`OdooRPC`, `fastmcp`).

2. **For development (includes linting and type checking tools):**

    ```bash
    uv sync --extra dev
    ```

    This adds `ruff` (linter/formatter) and `ty` (type checker) to the environment.

## Running the Server 🏃

### Stdio Transport (default)

```bash
# Run with .env file in current directory
odoo-fast-mcp

# Run with custom .env file path
odoo-fast-mcp --env /path/to/.env

# Run with debug logging
odoo-fast-mcp --debug

# Or run directly
python -m odoo_fast_mcp.server
```

### HTTP Transport (Streamable HTTP)

HTTP transport turns the MCP server into a web service accessible via URL. This is required for MCP Apps, remote deployments, and multi-client setups.

```bash
# Start HTTP server on default port 8000
odoo-fast-mcp --transport http

# Custom host and port
odoo-fast-mcp --transport http --host 127.0.0.1 --port 3001

# With debug logging
odoo-fast-mcp --transport http --port 3001 --debug
```

The server will be available at `http://<host>:<port>/mcp`.

`/` is a status page: how long the server has been up, whether Odoo answers its
`/web/health`, the deployed build and the URL to connect with. `/healthz` gives
the same as JSON for monitors, 200 when Odoo answers and 503 when it does not.
Neither needs a sign-in, and Odoo is probed at most once every 30 seconds
however many callers ask.

You can also configure transport via environment variables in your `.env` file:

```bash
MCP_TRANSPORT=http
MCP_HOST=0.0.0.0
MCP_PORT=8000
```

> **Note:** CLI arguments take precedence over environment variables, which take precedence over defaults.

### SSE Transport (legacy)

```bash
odoo-fast-mcp --transport sse --port 8000
```

### Connecting from MCP clients (HTTP mode)

When using HTTP transport, configure your MCP client to connect via URL instead of stdio:

```json
"odoo": {
    "type": "http",
    "url": "http://localhost:8000/mcp"
}
```

## Multi-user mode (OAuth) 🔐

By default the server holds one Odoo session, from the credentials in its
environment — right for stdio, where the process belongs to one person. A server
reachable by a team needs the opposite: every caller reaching Odoo **as
themselves**, so that a record written through the MCP is attributed to the
person who asked for it and not to a shared account.

Odoo offers no impersonation over RPC, so each person signs in once with their
own Odoo login and an **API key**, which is verified against Odoo, encrypted and
kept. From then on the server opens a separate Odoo session per identity,
reconnecting silently when one expires and dropping sessions that go idle.

The server acts as an OAuth 2.1 authorization server whose identity provider is
Odoo itself. It serves discovery metadata, accepts dynamic client registration
and enforces PKCE, so an MCP client can connect with no configuration beyond the
URL.

```bash
MCP_AUTH=odoo
MCP_BASE_URL=https://mcp.example.com        # exactly as clients reach it
MCP_CREDENTIAL_KEY=<Fernet key>             # encrypts stored Odoo API keys
MCP_STATE_DB=/var/lib/odoo-mcp/state.db     # credentials, clients, tokens

ODOO_URL=https://odoo.example.com
ODOO_DATABASE=mydb
# ODOO_USERNAME / ODOO_PASSWORD deliberately unset — see below
```

Generate the encryption key once and keep it safe:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Then run the server as usual with `--transport http`. Notes worth knowing:

- **`MCP_BASE_URL` must equal the public URL exactly.** It is published in the
  OAuth metadata and used to build the sign-in redirect; a mismatch fails in ways
  that are hard to read.
- **The startup auto-connect is skipped** while `MCP_AUTH=odoo` is set. A shared
  server should hold no Odoo session that is not somebody's own, so leave
  `ODOO_USERNAME` / `ODOO_PASSWORD` unset.
- **Back up `MCP_CREDENTIAL_KEY` and the state database.** Lose the key and every
  stored API key becomes undecryptable; lose the database and everyone signs in
  again and re-adds the server.
- **Behind a reverse proxy**, turn buffering off and raise the read timeout —
  streamable HTTP holds a response open and streams events down it. And do not
  send a `form-action` CSP: it governs the whole redirect chain after a form
  submission, so it silently blocks the last hop of sign-in, back to the client's
  callback. Allow a 20 MB body on `/upload/` (nginx: `client_max_body_size`),
  and keep the small default everywhere else.

### Attaching files

A tool call carries JSON, so without help a file reaches Odoo only as base64
the model types out: costly, and one wrong character corrupts it. In this mode
the server adds `begin_upload(model, res_id, filename, mimetype=None)`. It
checks that the caller may attach to the record, then returns a one-time link
and the command that uses it:

```bash
curl -sS --fail-with-body --data-binary @FILE 'https://mcp.example.com/upload/<ticket>'
```

The bytes go from the shell straight to the server, which stores them as an
`ir.attachment` on the record, as the person the link was issued to. A link
serves one file, expires after 10 minutes, is burnt by its first request and
takes up to 20 MB. Images are stored as sent, not shrunk the way Odoo shrinks
uploads over 1920 px, so the `checksum` in the answer equals `sha1sum FILE`. To
show files in the chatter, post a note with `message_post` and their
`attachment_ids`. `read_attachment` reads a file back.

The caller needs a shell that can reach the server, as Claude Code has.

**Over stdio** the server runs on your own machine, logged in from its
environment, and offers the same `begin_upload` with the same answer. It has
no HTTP server of its own, so the first link asked for opens a listener on
`127.0.0.1`, on a port the system picks, and the command reads:

```bash
curl -sS --fail-with-body --data-binary @FILE 'http://127.0.0.1:<port>/upload/<ticket>'
```

The same limits hold: one file per link, 10 minutes, 20 MB, the attachment
stored by the session that asked. A link is refused with a 409 if `connect` has
moved the server to another database since it was issued, since the same
record id there is another record. The shell must reach the machine's own
loopback, which a sandbox with its own network namespace does not. A server
started with `--transport http` and no sign-in offers no `begin_upload`: it may
not be on the caller's machine.

### Adding it to Claude on the web

In claude.ai, **Settings → Connectors → Add custom connector**, with the URL
`https://mcp.example.com/mcp`. Leave the OAuth client fields empty — the server
registers clients dynamically. On Team and Enterprise plans only an Owner can add
a connector for the organization; each person then presses **Connect** and signs
in with their own Odoo login and API key. An Odoo API key is created under
**Preferences → Account Security**, and can be revoked there at any time.

Claude connects from Anthropic's cloud, so the server must be reachable over the
public internet (or have those addresses allowed through the firewall).

## Known Limitations ⚠️

### Report Download (get_report)

Due to CSRF protection in Odoo 16+, the `get_report` tool cannot download reports directly. When called, it will:

1. Verify the report exists in Odoo
2. Return report metadata (name, report_name, model)
3. Raise a `NotImplementedError` with guidance

**Workarounds:**

- Use the Odoo web interface to download reports manually
- Set up scheduled actions in Odoo to generate and store reports as attachments
- Use the `search_read` tool on `ir.attachment` to retrieve stored report attachments

---

If you want a different workflow (e.g., using system site-packages or custom prompt), run `uv help venv` for more options.
