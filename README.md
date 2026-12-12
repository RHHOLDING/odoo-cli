# odoo-cli

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![GitHub release](https://img.shields.io/github/v/release/RHHOLDING/odoo-cli)](https://github.com/RHHOLDING/odoo-cli/releases)

Execute Python code against Odoo. Built for LLM agents.

**v2.1.0** - exec-only architecture. All Odoo operations through Python code.

```bash
pipx install git+https://github.com/RHHOLDING/odoo-cli.git
```

## The Idea

LLM agents write Python, this tool executes it against Odoo:

```bash
odoo-cli exec -c "
invoices = client.search_read('account.move', [['state', '=', 'posted']], ['amount_total'], limit=100)
result = {'count': len(invoices), 'total': sum(i['amount_total'] for i in invoices)}
" --json
```

```
✓ count=100, total=146,268.87
{"success": true, "result": {"count": 100, "total": 146268.87}}
```

Human-readable summary first, full JSON below.

## Quick Start

```bash
# 1. Setup profile
odoo-cli config add staging \
  --url https://your-instance.odoo.com \
  --db your-database \
  --username admin@example.com \
  --password secret

# 2. Execute code
odoo-cli exec -c "result = client.search_count('res.partner', [])" --json
```

## Python Execution

The `exec` command provides a pre-authenticated `client` object:

```python
client      # Authenticated OdooClient
json        # JSON module
datetime    # datetime, date, timedelta
pprint      # Pretty printer

# Set 'result' for structured output
result = {"key": "value"}
```

odoo-cli masks the active profile's secrets in the text it produces itself (errors, diagnostics, agent-info, profile display, relayed server and requests errors); exec does not mask or rewrite what your script prints or returns.

> **Note:** Use `client`, not `env`. This is JSON-RPC, not server-side Python.
> Code using `env['model']` or `self.env` will fail with a helpful error message.

### Client API

```python
# Query methods
client.search(model, domain, limit=None)           # Returns IDs
client.read(model, ids, fields=None)               # Returns records
client.search_read(model, domain, fields, limit)   # Combined (most efficient)
client.search_count(model, domain)                 # Returns count
client.fields_get(model)                           # Returns field definitions
client.get_models()                                # Returns all model names

# Write methods (a readonly profile runs only read methods, see below)
client.create(model, values)                       # Returns new ID
client.write(model, ids, values)                   # Returns True
client.unlink(model, ids)                          # Returns True

# Generic method call
client.execute(model, method, *args, **kwargs)     # Call any Odoo method
```

### Examples

```bash
# Count records
odoo-cli exec -c "result = client.search_count('res.partner', [])" --json

# Fetch records with fields
odoo-cli exec -c "result = client.search_read('res.partner', [], ['name', 'email'], limit=10)" --json

# Top customers by revenue
odoo-cli exec -c "
sales = client.search_read('sale.order', [['state', '=', 'sale']], ['partner_id', 'amount_total'])
by_partner = {}
for s in sales:
    name = s['partner_id'][1]
    by_partner[name] = by_partner.get(name, 0) + s['amount_total']
result = dict(sorted(by_partner.items(), key=lambda x: -x[1])[:5])
" --json

# Create a record
odoo-cli exec -c "result = client.create('res.partner', {'name': 'New Partner', 'email': 'new@example.com'})" --json

# Update a record
odoo-cli exec -c "client.write('res.partner', [123], {'name': 'Updated'}); result = {'updated': True}" --json

# Call workflow action
odoo-cli exec -c "result = client.execute('sale.order', 'action_confirm', [order_id])" --json
```

## Profiles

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
    readonly: true    # Only read methods run without --force
    protected: true   # Blocks CLI modifications
```

```bash
# Use specific profile
odoo-cli --profile production exec -c "result = client.search_count('res.partner', [])" --json

# Override readonly protection with global --force flag
odoo-cli --force --profile production exec -c "result = client.create('res.partner', {'name': 'Test'})" --json
```

**Heavy searches on production.** A readonly profile (or a `*production*` database) refuses two
whole-table scans before sending them: `queue.job` by `func_string` like/ilike without a
`date_created` window and a `model_name`/`method_name` filter, and `mail.message` by `body`
like/ilike without `res_id`. `--allow-heavy-query` (or `ODOO_CLI_ALLOW_HEAVY_QUERY=1`) runs one on
purpose, outside 05-10 UTC. odoo-cli does not retry: every call is sent once (since 2.3.0 the HTTP session ignores proxy environment variables (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY`), `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE` and `~/.netrc`; it also has no auth handler or response hook that could resend, and odoo-cli refuses a session that was given one), reads and login included (2.3.0). A failure that provably never left the machine (connection refused, name not resolved, connect timeout) is `RequestNotSent`, exit 1; every other failure after the request may have reached Odoo is `RequestMayHaveRun` (exit 4): it may have run, check the result before repeating it. A read timeout is not repeated either (`ServerStillRunningTimeout`). A truncated answer, a redirect (never followed) and a body that is not a JSON-RPC answer raise it too. `odoo-cli exec --json` reports it, and a read timeout, as `error_type: "may_have_run"` with its own exit code 4 (1 is an ordinary script failure), so a caller need not parse the message. Exit 1 from `exec` means the failing call did not run, but writes the script made before it stand: check before rerunning a script. A Ctrl-C while a request is on its way is reported the same way (`may_have_run`, exit 4). Library callers: `RequestMayHaveRun` is a `requests.exceptions.ConnectionError` on purpose, so code that catches `ConnectionError` keeps failing closed; catch `RequestMayHaveRun` (and `ServerStillRunningTimeout`) before `ConnectionError` and do not repeat the call without checking its result.

**Readonly means read-only.** On a `readonly: true` profile every model method outside a read
allowlist is refused unless `--force` is given: `read`, `search`, `search_read`, `search_count`,
`search_fetch`, `fields_get`, `name_get`, `name_search`, `read_group`, `web_read`,
`web_search_read`, `web_read_group`, `exists`, `get_metadata`,
`check_access_rights`, `check_access_rule`, `has_access`, `get_views`, `fields_view_get`,
`load_views`, `xmlid_to_res_id`, `check_object_reference`, `context_get`. A module's own method
(`action_*`, `button_*`, custom methods) is refused even if it only reads -- pass `--force`
deliberately for it.

**An unknown profile stops the run.** `--profile NAME` or `ODOO_PROFILE=NAME` for a profile that is
not defined exits with code 2 (`error_type: profile_not_found`) before anything connects; it never
falls back to a `.env` or the default profile. `config` and `context` still run, so the profile
can be added.

### Profile Management

```bash
odoo-cli config list                    # List all profiles
odoo-cli config add NAME --url ...      # Add new profile
odoo-cli config edit NAME --readonly    # Set profile to readonly
odoo-cli config delete NAME -y          # Delete profile
odoo-cli config test NAME               # Test connection
```

## For LLM Agents

```bash
# Complete API reference and bootstrap
odoo-cli agent-info

# LLM-optimized help (JSON format)
odoo-cli --llm-help
```

The `agent-info` command provides structured JSON with:
- Connection status and active profile
- Complete client API reference
- Common code patterns
- Domain syntax reference
- Error handling guide

## Commands (v2.0)

```
exec            Execute Python code (PRIMARY - all Odoo operations)
config          Manage connection profiles (alias: profiles)
context         Project business context
agent-info      Complete API reference for LLM agents

# Global flags (before command):
--force         Override readonly profile protection
--profile NAME  Use specific profile
--json          Output JSON format
--version       Print `odoo-cli <version>` and exit (reads no profile, config or network)
```

## JSON Output

```bash
# Per-command flag
odoo-cli exec -c "..." --json

# Environment variable (recommended for automation)
export ODOO_CLI_JSON=1
odoo-cli exec -c "..."  # Automatic JSON output
```

---

[Changelog](CHANGELOG.md) | Maintainer: [@actec-andre](https://github.com/actec-andre)
