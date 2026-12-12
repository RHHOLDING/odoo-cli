# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.3.1] - 2026-12-12

**Behaviour change: a URL with an `@` only in its path or query is no longer refused; a URL requests cannot prepare (a bad port, no host) is refused at construction.** Userinfo (`@` in the authority) stays refused.

### Fixed
- **Boundary: odoo-cli masks the active profile's secrets in the text it produces itself (errors, diagnostics, agent-info, profile display, relayed server and requests errors); exec does not mask or rewrite what your script prints or returns.**
- **One `display_url` and one `scrub` decide what of an address or a secret reaches output** (`odoo_cli/redact.py`). `display_url` shows scheme, host (IPv6 brackets kept), port and path only, never userinfo, query or fragment; a value without `//` is read as a host (`odoo.example:8069/path` stays, `user:pw@odoo.example/path` becomes `odoo.example/path`); `<invalid url>` when nothing can be shown. It is used by client errors, redirect errors, `agent-info` and `config list/show/current/delete/test`. `scrub` is a literal replacement of the secret pieces of the active configuration only: the password (any length, also inside a longer word), the address's userinfo and query, each as given, percent-encoded and percent-decoded, plus one generic rule (`user:password@` before a host becomes `***@`). It never parses URL grammar out of free text. It runs on build, transport, login and Odoo error messages and at the output boundaries (top-level handler, `exec` errors, `agent-info`, `config test`).
- `scrub` masks the configured query per parameter value (a server echo with reordered or missing parameters is still masked; values shorter than 4 characters are not masked on their own), matches percent escapes in either case (`%2f` = `%2F`), and its generic `user:password@host` rule takes every RFC 3986 userinfo character but applies only to an authority, never inside a path. A redirect's received `Location` is read as a URL reference (a relative target stays relative); only configured addresses are read host-first.
- The `exec` success summary line (`✓ ...`) carries kind and size only (`dict with 3 keys`, `12 records`, `text, 10 chars`), never a value of the script's output. A failing script's `--json` answer now carries its `stdout` too, and its plain stderr gets no added newline.
- A query value is masked after its name (`token=<redacted>`) whatever its length, whichever other parameters are present, and in every spelling of `+`, `%20`, `%2B` and a space; the displayed address (`agent-info`, `config list/show/current/delete/test`, the invalid-URL message) goes through the full scrubber, so a secret in its path is masked too; Click usage errors are scrubbed like every other message; the generic userinfo rule leaves `/a//team:billing@v2` alone; a received reference with a scheme (`urn:example:reference`) keeps it.
- **A redaction never changes an exit code or an error class**: `display_url` and `scrub` never raise (an unpaired surrogate in a password included); a failure yields a fixed safe text.
- A redirect's `Location` is no longer parsed by requests (odoo-cli never follows one), so a malformed one cannot raise an error that repeats it; every 3xx is `RequestMayHaveRun` (exit 4) with the target shown through `display_url`.
- `--json` `details` of an unexpected error is the scrubbed one-line message, no longer the chained traceback.
- A URL requests cannot prepare (a bad port, no host) is refused at construction with a fixed message that names the address through `display_url`; a bare `https://` gives the same ordinary invalid-URL error.
- `exec` signs in inside the one guarded region and allocates its capture buffers there, so a Ctrl-C at any step after the sign-in is `may_have_run` (exit 4).

## [2.3.0] - 2026-12-12

**Behaviour change: no automatic retry. Every call is sent once, reads and login included.** 2.2.0 sent a request again
after a `ConnectionError`, also after the request had left, so a write whose connection broke after it was sent could run
twice. A failure that provably never left the machine (connection refused, name not resolved, connect timeout, request not
built) now exits 1 (`RequestNotSent`); everything else after the send is `RequestMayHaveRun`, exit 4: it may have run, check
the result before repeating it. Read retry comes back in 2.4 with its own design. No flag turns this off.

### Added
- `odoo-cli --version` prints `odoo-cli <version>` (the version of the package the running process imported) and exits 0. It is eager: no profile, config file or network is read.

### Changed
- **The exception chain only labels a failure, it never decides a send.** A `ConnectionError` is `RequestNotSent` only when the
  explicit chain (`args`, `reason`, `__cause__`; never the implicit `__context__`) shows a never-sent marker
  (urllib3 `NewConnectionError`, `NameResolutionError`, `ConnectTimeoutError`, `requests.ConnectTimeout`) and no sent-side
  marker (protocol error, read timeout, bad or undecodable body, an `http.client` error), also none a connect failure was
  chained from, and no response is attached to it. A builtin socket error beneath a never-sent marker is the same refusal and
  is ignored; the chain is walked by path, so the same error reached beside a marker still counts.
- **The request is serialized once** (`allow_nan=False`, so a NaN in the params is `RequestNotSent`, exit 1) and sent as one
  prepared request through the session, so cookies a gateway sets are kept for the next call. An unusable url or a scheme
  without an adapter fails before sending (`RequestNotSent`). A request that is not a JSON object is refused before sending.
- **Once by construction: nothing in requests can send a request again, with the stock adapter odoo-cli mounts itself.**
  The session has no auth handler (a Digest handler resends after a 401) and no response hook; every request is built with
  `auth=None` and `hooks=None`. A session that was given an auth handler or a response hook is refused before sending
  (`RequestNotSent`, exit 1); the guard does not cover a caller who mounts an adapter configured to retry POSTs. An invalid
  timeout (negative, zero, NaN, not a number, or anything but a single number or exactly a `(connect, read)` pair) is refused
  before sending the same way. `_never_sent` looks for an HTTP response anywhere in the explicit exception chain (`args`,
  `reason`, `__cause__`; never the implicit `__context__`, where an earlier unrelated answer may sit): one answer means the
  request reached the server, exit 4.
- **Proxy and CA settings from the environment are ignored since 2.3.0** (`trust_env = False`): `HTTP_PROXY`, `HTTPS_PROXY`,
  `ALL_PROXY`, `NO_PROXY`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE` and `~/.netrc` are no longer read. odoo-cli 2.3.0 has no proxy and no CA-bundle setting; a host that needs either is not supported by 2.3.0 (`verify_ssl` only switches certificate checking on or off). There is no new option.
- **More answers are refused as "may have run".** An `error` member counts as an answer only when it is an object with an integer
  `code` and a string `message` (Odoo's error answers always carry both). A body that holds `NaN`, `Infinity` or `-Infinity` is
  not JSON (RFC 8259) and not an answer: a read of a float field that Odoo encodes as NaN now fails with `RequestMayHaveRun`
  instead of returning it. A body that ends before the `Content-Length` it declared is refused (urllib3 1.26 does not enforce
  the length unless asked to; urllib3 2 does).
- **A URL with userinfo (`https://user:password@host`) is refused (exit 1, `RequestNotSent`) before anything is sent.** The
  check is on the plain string, whatever the case of the scheme (`HTTPS://`), and refuses an `@` anywhere in the URL; a URL the
  parser rejects gets a fixed message without the URL. The message names the profile and never prints the URL. Move the credentials into the profile's username and password.
  Raw Odoo error messages stay in the output: they are the error the user needs, and with userinfo URLs refused they carry no
  credential.
- **A Ctrl-C after any request of the process was sent is `may_have_run` (exit 4) in `exec`**, the login and the decoding
  of an answer and the validation of the script included (one guarded region after the login); before the first send it is the ordinary interrupt. The rule is "a send happened in this process"
  (`request_was_sent()`), not a flag set per call, so a Ctrl-C caught by the script and a later one are both covered.
  `connect()` keeps `RequestNotSent` and `RequestMayHaveRun` as raised (it no longer turns `RequestNotSent` into a plain
  `ConnectionError`), so `exec --json` shows the right `error_type` and exit code for the login too.
- **The timeout check** refuses non-finite values, values above what a socket takes (`threading.TIMEOUT_MAX`) and huge integers
  (no `OverflowError`) before sending (exit 1). `agent-info` lists exit 4 and states that exit 1 also covers answered Odoo
  errors and rejected logins, exit 2 only an unknown profile, and exit 3 no longer lists answered Odoo errors.
- **A redirect is never followed, on any request, and is `RequestMayHaveRun`** (login included; exit 4): JSON-RPC needs none, and
  following a 307/308 would send the body (a login's credentials, a write) again to another address. A malformed `Location`
  is the same error.
- **Whatever cannot be read after the send may have run.** A broken or undecodable body, an error while the response is built,
  a body that is not JSON, nested deeper than the decoder reads, or not a valid answer to this request raises
  `RequestMayHaveRun`. A valid answer is HTTP 200 with a JSON object holding `"jsonrpc": "2.0"`, the request's `id` (same
  type: `true` is not `1`) and exactly one of `result` (any value, `null` included) or `error` as an object. A body that looks
  like an answer on another status (a 502 with `result`), the wrong id, `"error": null` and `result` together with `error`
  are not answers. Login goes through the same check.
- **A read timeout is `ServerStillRunningTimeout`, also for the login** (exit 4): the server keeps running the call and holds
  a worker until it finishes.
- **`odoo-cli exec --json` reports `RequestMayHaveRun` and `ServerStillRunningTimeout` as `error_type: "may_have_run"`
  with exit code 4** (until now `execution`, exit 1, like any script failure). The answer is wrapped as before:
  `{"success": true, "data": {"success": false, "error_type": "may_have_run", ...}}`. Exit codes of `exec`: 0 success; 1
  script failure, a request that provably never left (`RequestNotSent`), and a connection failure or rejected credentials
  before the script runs (`connection`); 2 an unknown profile (`profile_not_found`, before any connection); 3 an operation
  refused (e.g. `env` used in a script); 4 may have run (a login that was sent included).

### Removed
- The automatic retry of 2.2.0 (3 attempts, 2 s apart) and with it the read allowlist that an interim 2.3.0 design used.

## [2.2.0] - 2026-11-18

Production showed waits of a minute and more for warehouse users (barcode app) while each request
took 1-3 s on the server: its eight HTTP workers were held by our own long searches. Both changes
change behaviour on purpose.

### Changed
- **A read timeout is no longer retried.** The request reached the server, which keeps running it
  and holds a worker until it finishes. With the production timeout of 120 s, a 140-180 s search was
  sent three times, two minutes apart, so the same work ran three times and up to two copies at
  once (pg_slow_queries, 17./18.11.2026). It now fails at once with `ServerStillRunningTimeout`,
  which says so; also when requests reports the timeout as a `ConnectionError` while reading the
  body. A connection error (including a connect timeout, which never reached the server) is still
  retried.
- **Known whole-table scans are refused on production** (a readonly profile or a database named
  `*production*`) before they are sent, with `HeavyQueryRefused`:
  - `queue.job` searched by `func_string` (like/ilike) without a `date_created` window (`>=` a date
    in the last 31 days) and a `model_name` or `method_name` filter (`=` or `in`);
  - `mail.message` searched by `body` (like/ilike) without `res_id` (`=` or `in`).
  Every branch of the domain (`|`, `!` resolved) must carry the restriction; a branch pinned to
  record ids (`id` `=`/`in`) passes. Checked for `search`, `search_read`, `search_count`,
  `search_fetch`, `read_group`, `web_search_read`, `web_read_group` and `name_search`, over
  `execute_kw` and `execute`; a text search inside an `any`/`not any` sub-domain is refused.
  Run one deliberately with the global flag `--allow-heavy-query` or `ODOO_CLI_ALLOW_HEAVY_QUERY=1`,
  outside 05-10 UTC.

## [2.1.0] - 2026-10-23

Two safety fixes. Both change behaviour on purpose.

### Changed
- **A readonly profile runs only read methods.** Without `--force`, every model method outside a
  read allowlist (`read`, `search`, `search_read`, `search_count`, `fields_get`, `name_get`,
  `name_search`, `read_group`, `check_access_rights`, ... -- see the README) is
  refused before it is sent. Before, only `create`, `write`, `unlink` and `copy` were blocked, so a
  module's own method that writes ran on a readonly profile. A custom method that only reads now
  needs `--force`; the error message says so. `default_get` is not on the list (a default may draw a
  sequence number). The check sits on the one request path, so a hand-built `object` payload is held
  to it too.
- **An unknown profile stops the run with exit code 2** (`error_type: profile_not_found`). Before,
  `--profile NAME` or `ODOO_PROFILE=NAME` for a profile that does not exist silently fell back to a
  `.env` or the default profile and ran against another database. `--profile ""` counts as a name.
  `config` and `context` still run (they never connect); the client is not built from a second
  configuration load, so `--profile` wins over `ODOO_PROFILE`.

### Removed
- `odoo_cli/client_xmlrpc_backup.py`, an unused copy of the old XML-RPC client that ignored `readonly`.

## [2.0.1] - 2025-03-04

### Fixed
- **Clean `--help` output** - Deprecated v1.x commands no longer clutter the help listing; only the 4 active v2.0 commands are shown (`exec`, `config`, `context`, `agent-info`)
- **Password shell escaping** - Passwords with special characters (e.g. `!`, `#`) are no longer mangled by shell escaping; `--password` is now securely prompted when omitted from a terminal, while automation/LLM usage via explicit `--password` flag remains unchanged

## [2.0.0] - exec-only Architecture

### Breaking Changes
- **exec-only architecture** - All Odoo operations now go through the `exec` command
- **Removed 17 helper commands** - `search`, `read`, `create`, `update`, `delete`, `create-bulk`, `update-bulk`, `aggregate`, `search-count`, `name-get`, `name-search`, `get-models`, `get-fields`, `execute`, `search-employee`, `search-holidays`, `shell`
- Deprecated commands return helpful migration guidance instead of "No such command" errors

### Why This Change
- **LLM agents write Python** - They don't need specialized CLI commands
- **One interface to learn** - `exec` with the `client` object handles everything
- **More flexible** - Complex operations, loops, conditionals all work naturally
- **Easier maintenance** - 4 commands instead of 20+

### Migration Guide

| Old Command | New (exec) Equivalent |
|-------------|----------------------|
| `odoo-cli search res.partner '[]'` | `odoo-cli exec -c "result = client.search_read('res.partner', [])"` |
| `odoo-cli read res.partner 1` | `odoo-cli exec -c "result = client.read('res.partner', [1])"` |
| `odoo-cli create res.partner name=Test` | `odoo-cli exec -c "result = client.create('res.partner', {'name': 'Test'})"` |
| `odoo-cli search-count res.partner '[]'` | `odoo-cli exec -c "result = client.search_count('res.partner', [])"` |
| `odoo-cli get-fields res.partner` | `odoo-cli exec -c "result = client.fields_get('res.partner')"` |
| `odoo-cli get-models` | `odoo-cli exec -c "result = client.get_models()"` |

### Commands in v2.0

```
exec            Execute Python code (PRIMARY - all Odoo operations)
config          Manage connection profiles (alias: profiles)
context         Project business context
agent-info      Complete API reference for LLM agents
```

### Added
- **Deprecation handlers** - Old commands return structured JSON with migration instructions
- **Enhanced agent-info** - Complete client API reference, patterns, domain syntax
- **Updated --llm-help** - Focused on exec patterns

### Error-Driven Learning
When an agent uses a deprecated command:
```json
{
  "success": false,
  "error": "Command 'search' is deprecated in v2.0",
  "error_type": "deprecated_command",
  "migration": {
    "old_command": "odoo-cli search res.partner '[]' --json",
    "new_command": "odoo-cli exec -c \"result = client.search_read('res.partner', [])\" --json"
  }
}
```

## [1.7.5] - Pre-execution Validation for `env` Usage

### Added
- **`exec` command now validates code before execution**
  - Detects Odoo server-side `env` patterns that won't work via JSON-RPC
  - Shows helpful error with conversion suggestions BEFORE NameError occurs
  - LLM-friendly JSON output with `error_type: "env_not_available"`

### Detected Patterns
| Server-side (won't work) | JSON-RPC equivalent |
|--------------------------|---------------------|
| `env['model']` | `client.search_read('model', ...)` |
| `env.ref('xml_id')` | `client.execute('ir.model.data', 'xmlid_to_res_id', ...)` |
| `self.env` | `client` |
| `env.user` | `client.execute('res.users', 'read', [uid], ...)` |

### Why
- LLM agents sometimes confuse Odoo's server-side `env` with `client`
- Clear error messages help agents self-correct immediately
- Prevents cryptic `NameError: name 'env' is not defined`

### Example Error Output (JSON)
```json
{
  "success": false,
  "error": "'env' is not available in odoo-cli...",
  "error_type": "env_not_available",
  "detected_patterns": [{"pattern": "env['model']", "replacement": "client.search_read(...)"}],
  "hint": "Replace env.* calls with equivalent client.* methods."
}
```

## [1.7.4] - Complete --llm-help for Profiles

### Fixed
- **`--llm-help` now shows all profile commands** - The real bug!
  - Added: `delete`, `edit`, `rename`, `test`, `current`, `set-default`
  - Added `automation` section explaining `-y/--force` flags
  - LLM agents now know about `odoo-cli profiles delete NAME -y`

### Why
- LLM agents couldn't find `--force` because it wasn't in `--llm-help`
- Complete documentation is better than adding aliases

## [1.7.3] - LLM-friendly Profile Delete

### Changed
- **`profiles delete` command** - Added `--yes/-y` alias for `--force/-f`
  - LLM agents can now use: `odoo-cli profiles delete PROFILE -y`
  - Skips interactive confirmation prompt
  - Better documentation in help text

### Why
- `--yes/-y` is a more conventional flag name for automation
- (Note: `--force/-f` already existed but wasn't documented in `--llm-help`)

## [1.6.3] - Quick Wins & Cleanup

### Added
- **Command aliases** - Shorter commands for common operations
  - `odoo-cli models` → alias for `get-models`
  - `odoo-cli fields MODEL` → alias for `get-fields`
- **Human-readable summary** - JSON output now shows summary first
  - `✓ count=100, total=146,268.87` before JSON
  - Visible in collapsed terminal output

### Changed
- **`--llm-help` rewritten** - Focused on `exec` as primary command
  - Patterns for common operations
  - Profile documentation
  - Simplified error reference
- **Documentation cleanup** - Removed outdated files
  - Deleted: install.sh, update.sh, uninstall.sh (use `pipx` instead)
  - Deleted: docs/ folder, CODEX.md, GEMINI.md
  - Added: AGENTS.md (comprehensive agent guide)

### Installation
```bash
pipx install git+https://github.com/RHHOLDING/odoo-cli.git
pipx install --force ...  # to update
pipx uninstall odoo-cli   # to remove
```

## [1.6.2] - Python Execution Command

### Added
- **`exec` command** - Execute Python code with pre-authenticated Odoo client
  - Inline code: `odoo-cli exec -c "print(client.search_count('res.partner', []))"`
  - Script files: `odoo-cli exec script.py --json`
  - Pre-loaded `client`, `json`, `datetime`, `pprint` in namespace
  - Set `result` variable for structured JSON output
  - Captures stdout/stderr for complete output

### Changed
- **New primary interface** - `exec` is now the recommended way for LLM agents
- README rewritten to focus on Python execution
- Helper commands (search, create, etc.) remain as fallback

### Philosophy
- LLM agents excel at writing code
- One command (`exec`) replaces learning 20+ commands
- Agent writes logic, CLI handles authentication
- Complex calculations return ready-to-use results

### Example
```python
# avg_price.py
products = client.search_read('product.product', [['sale_ok', '=', True]], ['list_price'])
avg = sum(p['list_price'] for p in products) / len(products)
result = {"average_price": round(avg, 2), "count": len(products)}
```
```bash
odoo-cli exec avg_price.py --json
# {"success": true, "result": {"average_price": 149.99, "count": 234}}
```

## [1.6.1] - Profile Protection & Safety Confirmations

### Added
- **Protected Profiles** - Prevent accidental modifications to critical profiles
  - `protected: true` in profile config makes it unmodifiable via CLI
  - Protected profiles cannot be edited, deleted, or renamed via CLI
  - Must edit `~/.config/odoo-cli/config.yaml` directly to change protected profiles
  - Hint message guides users to manual editing when blocked

- **Readonly Removal Confirmation** - Extra safety when enabling write access
  - Removing `readonly` from a profile requires explicit confirmation
  - Interactive prompt: "Type 'profile-name' to confirm"
  - `--confirm` flag for non-interactive/scripted usage
  - JSON mode returns `requires_confirmation: true` for automation

### Changed
- `profiles list` now shows `[protected]` marker
- `profiles show` displays protected status
- All profile modification commands check protected status first

### Safety
- Double protection for production profiles: `readonly` + `protected`
- Agents cannot accidentally modify critical profiles without explicit action
- Clear error messages with hints for manual configuration

### Example Protected Production Profile
```yaml
profiles:
  production:
    url: https://production.odoo.com
    db: prod-db
    username: admin@example.com
    password: secret
    readonly: true    # Blocks write operations
    protected: true   # Blocks CLI modifications
```

## [1.6.0] - Environment Profiles & Global Installation

### Added
- **Environment Profiles** - Quick switching between Odoo environments
  - YAML-based profile configuration (`~/.config/odoo-cli/config.yaml`)
  - `--profile` flag for all commands: `odoo-cli --profile production search ...`
  - `ODOO_PROFILE` environment variable support
  - Default profile selection (first profile or marked with `default: true`)

- **Profile Management Commands** - Full CRUD for profiles
  - `profiles list` - Show all profiles with active/default markers
  - `profiles show <name>` - Display profile details (password masked)
  - `profiles add <name>` - Create new profile with all connection options
  - `profiles edit <name>` - Update existing profile fields
  - `profiles delete <name>` - Remove profile (with confirmation)
  - `profiles rename <old> <new>` - Rename profile
  - `profiles set-default <name>` - Set default profile
  - `profiles test <name>` - Test connectivity
  - `profiles current` - Show active profile

- **Readonly Mode** - Safe production access
  - `--readonly` flag when creating profiles: blocks `create`, `write`, `unlink`, `copy`
  - `--readonly/--no-readonly` for editing existing profiles
  - Clear error messages when write operations are blocked
  - Perfect for safely inspecting production data

- **Global Installation** - Works from any directory
  - XDG Base Directory support (`~/.config/odoo-cli/`)
  - Parent directory search for `.env` files (like Git finds `.git/`)
  - `ODOO_CONFIG` environment variable for explicit config path
  - `pipx install` recommended for global CLI access

### Changed
- Config discovery searches multiple locations automatically
- Profile config takes precedence over `.env` files when `--profile` is set

### New Files
- `odoo_cli/models/profile.py` - Profile dataclass and ProfileManager
- `odoo_cli/commands/profiles.py` - Profile management CLI commands

### Dependencies
- Added `pyyaml>=6.0.0` for YAML profile configuration

### Example Profile Configuration
```yaml
# ~/.config/odoo-cli/config.yaml
profiles:
  staging:
    url: https://staging.odoo.com
    db: staging-db
    username: admin@example.com
    password: secret
    default: true
  production:
    url: https://production.odoo.com
    db: prod-db
    username: admin@example.com
    password: secret
    readonly: true  # Safe for inspection
```

## [1.5.1] - Flexible Context File Paths (Patch)

### Added
- **Flexible context file path resolution** - Context files can now be located anywhere
  - `--context-file PATH` flag for explicit path (all context commands)
  - `ODOO_CONTEXT_FILE` environment variable support (recommended for automation)
  - Parent directory search (like Git's `.git/` lookup) - up to 5 levels
  - Resolution priority: flag > env var > parent search > default location
- **Better documentation** - Comprehensive guide for context file configuration options

### Fixed
- Context files in parent/sibling directories now discoverable from CLI
- Agents can work from subdirectories without symlinks or config files

### Documentation
- README.md: Added "File Location" section with 4 configuration options
- README.md: Added "Configuration Methods Comparison" table
- CLAUDE.md: Added "Context File Configuration (v1.5.1+)" section
- Updated all context command docstrings with resolution order

## [1.5.0] - Project Context Layer for LLM Agents

### Added
- **Business context feature** - Help LLM agents understand your Odoo setup
  - `context show` - Display project-specific business metadata
  - `context guide --task` - Get task-specific guidance (4 predefined tasks)
  - `context validate` - Validate context files (normal and strict modes)
- **`.odoo-context.json` support** - Manually-maintained context file for LLM integration
  - Defines companies, warehouses, workflows, critical modules, business rules
  - `.odoo-context.json5.example` template with comprehensive inline documentation
  - Automatically gitignored to prevent credential exposure
- **JSON Schema validation** - `odoo_cli/schemas/context_schema.json` for strict mode validation
- **Security scanning** - Automatic detection of literal "password"/"token" strings in context files

### LLM Integration
- LLM agents can query business context without analyzing Odoo API
- Task mappings: create-sales-order, manage-inventory, purchase-approval, production-workflow
- All context commands support `--json` for LLM-friendly output
- Clear error messages and validation suggestions for misconfigured files

### New Files
- `odoo_cli/context.py` - ContextManager class
- `odoo_cli/commands/context.py` - Context CLI commands
- `.odoo-context.json5.example` - Template with examples and security guidance
- `odoo_cli/schemas/context_schema.json` - JSON Schema for validation

### Documentation
- README.md updated with "Business Context for LLM Agents" section
- Comprehensive example context file with Azure Interior demo data
- Security best practices guide for context files
- Decision trees in `--llm-help` for context command usage

## [1.4.1] - 2025-11-21

### Added
- **ODOO_CLI_JSON environment variable** - Enable JSON output by default for LLM-friendly automation
  - Set `export ODOO_CLI_JSON=1` once to get JSON output for all commands
  - Added to `.env.example` as recommended configuration for LLMs
- **Command-level --json flag** - `--json` can now be placed at end of command (more intuitive)
  - Both work: `odoo-cli --json search ...` AND `odoo-cli search ... --json`
  - Command-level flag takes precedence over global flag

### Changed
- Updated `search` command with command-level `--json` option
- Priority order: Command `--json` > `ODOO_CLI_JSON` env > Global `--json` > Default (Rich output)

### LLM Integration
- **3 ways to get JSON output:**
  1. `odoo-cli search res.partner '[]' --json` (command-level, most intuitive)
  2. `export ODOO_CLI_JSON=1` (set once, affects all commands)
  3. `odoo-cli --json search res.partner '[]'` (global flag, original method)

## [1.4.0] - 2025-11-21

### Added
- **search-count command** - Count records without data transfer (~90% faster for large datasets)
- **name-get command** - Convert IDs to display names (2x faster than read() for name-only queries)
- **name-search command** - Fuzzy name search for autocomplete/selection lists (single API call vs search + read)
- **get-fields --attributes flag** - Filter field metadata to reduce payload by 90-95%

### Changed
- All new commands support `--json` flag for LLM integration
- All new commands support `--context` flag for multi-company/translation operations

### Performance
- search-count: ~90% faster than search + count for large datasets
- name-get: 2x faster than read() when only names needed
- name-search: Single API call vs search + read pattern
- fields_get attributes: 90-95% payload reduction for large models

## [1.3.0] - 2025-11-21

### Added
- **Context management** - `--context` flag for all commands
  - Multi-company operations: `--context allowed_company_ids=[1,2,3]`
  - Translations: `--context lang=de_DE`
  - Archived records: `--context active_test=false`
  - Timezone handling: `--context tz=Europe/Berlin`
- Context parser utility with automatic type inference
- Lazy validation for context keys
- Debug logging for user-provided context

### Changed
- Updated all 10 CLI commands with `--context` support:
  - read, create, update, delete, execute
  - aggregate, create-bulk, update-bulk
  - search-employee, search-holidays

## [1.2.0] - 2025-11-21

### Added
- **update command** - Update single/multiple records with field=value syntax
- **delete command** - Delete records with safety confirmation (--force to skip)
- **create-bulk command** - Bulk create from JSON file with progress bar
- **update-bulk command** - Bulk update with field grouping optimization
- **aggregate command** - SUM/AVG/COUNT with optional GROUP BY

### Changed
- Field grouping optimization for update-bulk (reduces API calls)
- Automatic batching for large datasets (1000 records default)
- Progress bars with real-time feedback

### Testing
- 140+ unit tests passing (100% success rate)
  - 41 tests for field parser
  - 28 tests for CREATE command
  - 24 tests for UPDATE command
  - 22 tests for DELETE command
  - 17 tests for CREATE-BULK
  - 17 tests for UPDATE-BULK
  - 23 tests for AGGREGATE command

## [1.1.0] - 2025-11-21

### Added
- **create command** - User-friendly record creation with field=value syntax
  - No JSON required! Use intuitive `--fields key=value` syntax
  - Automatic type inference (int, float, bool, string, list)
  - Field validation with helpful error messages
  - Returns created record ID for immediate use

### Added (Utilities)
- Field Parser Utility (`field_parser.py`)
  - `parse_field_values()` - Parse field=value syntax with auto type detection
  - `validate_fields()` - Pre-flight validation against Odoo field definitions
  - Helpful suggestions when field names are similar but incorrect

### Testing
- 69 unit tests passing (100% success rate)
  - 41 tests for field parser (99% coverage)
  - 28 tests for CREATE command (comprehensive scenarios)
- Real Odoo instance validation

## [1.0.0] - 2025-11-20

### Changed
- **BREAKING**: Complete migration from XML-RPC to JSON-RPC protocol
- Single `/jsonrpc` endpoint (replaced `/xmlrpc/2/common` and `/xmlrpc/2/object`)
- Migrated from legacy `xmlrpc.client` to modern `requests` library

### Added
- Connection pooling - Persistent HTTP sessions with automatic connection reuse
- Automatic retry logic - Transient network failures retried automatically (2s delay, max 3 retries)
- Response caching - Model definitions cached for 24 hours in `~/.odoo-cli/cache/`
- Modern HTTP library with better error handling

### Removed
- XML-RPC protocol support (use v0.1.0 if specifically needed)
- `RedirectTransport` class (XML-RPC specific)
- Legacy protocol detection logic

### Performance
- Response time: 500ms (XML-RPC) → 285ms (JSON-RPC) - **43% improvement**
- Throughput: 100 req/s (XML-RPC) → 175 req/s (JSON-RPC) - **75% improvement**
- Cache hit: <100ms for cached model definitions
- Payload size: JSON is more compact than XML

### Testing
- 31 unit tests passing (100%)
- 94% coverage for cache module
- 59% coverage for client module
- Integration tests against real Odoo v16 instance
- Multi-version compatibility verified (v14-17)

### Compatibility
- Odoo versions: 14.0, 15.0, 16.0, 17.0
- Python: 3.10+
- Platforms: macOS, Linux, Windows
- All CLI commands work exactly the same (no configuration changes needed)

## [0.1.0] - 2025-11-15

### Added
- Initial CLI implementation with XML-RPC protocol
- 8 core commands:
  - execute, search, read
  - get-models, get-fields
  - search-employee, search-holidays
  - shell (interactive Python REPL)
- LLM-optimized JSON output mode
- Environment-based configuration
- Rich terminal output formatting
- Cross-platform support (macOS, Linux, Windows)
- Secure credential management via environment variables

### Features
- Command-line interface for Odoo operations
- Direct model interaction via XML-RPC
- JSON output mode for automation
- Beautiful terminal tables with Rich library
- Interactive Python shell with pre-loaded Odoo client

---

## Links

- [Repository](https://github.com/RHHOLDING/odoo-cli)
- [Releases](https://github.com/RHHOLDING/odoo-cli/releases)
- [Issues](https://github.com/RHHOLDING/odoo-cli/issues)
- [Contributing](CONTRIBUTING.md)
- [Security](SECURITY.md)

[2.0.0]: https://github.com/RHHOLDING/odoo-cli/compare/v1.7.5...v2.0.0
[1.7.5]: https://github.com/RHHOLDING/odoo-cli/compare/v1.7.4...v1.7.5
[1.7.4]: https://github.com/RHHOLDING/odoo-cli/compare/v1.7.3...v1.7.4
[1.7.3]: https://github.com/RHHOLDING/odoo-cli/compare/v1.6.3...v1.7.3
[1.6.3]: https://github.com/RHHOLDING/odoo-cli/compare/v1.6.2...v1.6.3
[1.6.2]: https://github.com/RHHOLDING/odoo-cli/compare/v1.6.1...v1.6.2
[1.6.1]: https://github.com/RHHOLDING/odoo-cli/compare/v1.6.0...v1.6.1
[1.6.0]: https://github.com/RHHOLDING/odoo-cli/compare/v1.5.1...v1.6.0
[1.5.1]: https://github.com/RHHOLDING/odoo-cli/compare/v1.5.0...v1.5.1
[1.5.0]: https://github.com/RHHOLDING/odoo-cli/compare/v1.4.1...v1.5.0
[1.4.1]: https://github.com/RHHOLDING/odoo-cli/compare/v1.4.0...v1.4.1
[1.4.0]: https://github.com/RHHOLDING/odoo-cli/compare/v1.3.0...v1.4.0
[1.3.0]: https://github.com/RHHOLDING/odoo-cli/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/RHHOLDING/odoo-cli/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/RHHOLDING/odoo-cli/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/RHHOLDING/odoo-cli/compare/v0.1.0...v1.0.0
[0.1.0]: https://github.com/RHHOLDING/odoo-cli/releases/tag/v0.1.0
