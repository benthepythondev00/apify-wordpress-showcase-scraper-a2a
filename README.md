# WordPress Showcase Scraper A2A Agent

The WordPress Showcase Scraper A2A Agent is a self-hostable [Agent-to-Agent (A2A) protocol v1.0](https://a2a-protocol.org/latest/) server for the public [WordPress Showcase Scraper - Website Examples Apify Actor](https://apify.com/benthepythondev/wordpress-showcase-scraper). It serves an Agent Card at `/.well-known/agent-card.json`, an `agents.json` catalog at `/.well-known/agents.json` and a JSON-RPC 2.0 endpoint at `POST /a2a`. AI agents, research tools and web-design workflows use it to scrape WordPress Showcase, category or search pages and receive normalized showcased website rows or a deterministic summary of those rows.

The server runs the Apify Actor, waits for the run, reads the default dataset and returns each showcased website record as an A2A task artifact. The default `searchUrls` value is `["https://wordpress.org/showcase/"]` and the default `maxResults` value is `10` per input URL, matching the Actor input schema. Everything uses the Python standard library (Python 3.9 or newer) with no third-party dependencies.

## What is in this repository

| File | Purpose |
| --- | --- |
| `server.py` | A2A v1.0 HTTP server: `GET /.well-known/agent-card.json`, `GET /.well-known/agents.json`, `POST /a2a` (JSON-RPC 2.0), `GET /health`, `GET /`. |
| `agent-card.json` | Committed A2A v1.0 Agent Card for the WordPress Showcase Scraper agent. |
| `agents.json` | `agents.json` catalog entry (array format) with the agent's two capabilities and JSON Schemas. |
| `data/wordpress-showcase-scraper-actor.json` | Snapshot of the live Apify Store metadata used to build the card. |
| `scripts/generate_card.py` | Regenerates the card, catalog and snapshot from the public Apify Store API (`--write`, `--check`). |
| `tests/test_server.py` | Offline test suite: card schema, JSON-RPC methods, task lifecycle, cancellation, auth, summary calculations and a local mock of the Apify API. |
| `Dockerfile` | Container entry point for the server. |

## Quick start

```bash
git clone https://github.com/benthepythondev00/apify-wordpress-showcase-scraper-a2a.git
cd apify-wordpress-showcase-scraper-a2a
python3 -m unittest discover -s tests -v

export APIFY_TOKEN=<your Apify API token>
export A2A_PUBLIC_URL=https://your-agent-host.example
python3 server.py --host 127.0.0.1 --port 8787
```

`GET /health` returns `{"status": "healthy"}`. The Agent Card is served at `http://127.0.0.1:8787/.well-known/agent-card.json`.

Environment variables:

| Variable | Required | Purpose |
| --- | --- | --- |
| `APIFY_TOKEN` | yes for requests | Apify API token used to run `benthepythondev/wordpress-showcase-scraper`. |
| `A2A_PUBLIC_URL` | recommended | Public HTTPS origin baked into the served card and catalog URLs. |
| `A2A_BEARER_TOKEN` | when exposed publicly | When set, `POST /a2a` requires `Authorization: Bearer <token>` and the served card declares the bearer scheme. |
| `APIFY_BASE_URL` | no | Override the Apify API base (default `https://api.apify.com`). |
| `A2A_ACTOR_ID` | no | Override the Actor id (default `benthepythondev~wordpress-showcase-scraper`). |
| `A2A_RUN_TIMEOUT` | no | Seconds to wait for one Actor run (default `240`). |

The committed `agent-card.json` and `agents.json` use the RFC 2606 reserved host `https://apify-wordpress-showcase-scraper-a2a.example.com` as the deployment placeholder. The server replaces that origin at request time with `A2A_PUBLIC_URL` (or the request `Host` header), so the card served at `/.well-known/agent-card.json` always advertises the real endpoint. If you deploy the server at `https://agent.example.org`, set `A2A_PUBLIC_URL=https://agent.example.org` and the served interface URL becomes `https://agent.example.org/a2a`.

## Agent Card

The card at `GET /.well-known/agent-card.json` follows the A2A v1.0 AgentCard shape:

- `supportedInterfaces`: one JSON-RPC interface (`protocolBinding: "JSONRPC"`, `protocolVersion: "1.0"`) at `/a2a`.
- `provider`: `benthepythondev`, `https://apify.com/benthepythondev`.
- `documentationUrl`: the live product page on apify.com.
- `capabilities`: `streaming`, `pushNotifications` and `extendedAgentCard` are `false`.
- `skills`: `wpshowcase.search_sites` and `wpshowcase.site_summary`.
- Caching headers: `Cache-Control: public, max-age=3600` and an `ETag` (conditional `If-None-Match` returns 304).

The same server serves `GET /.well-known/agents.json`, an array-based multi-agent catalog entry with each capability's `input_schema` and `output_schema` (see the [agents.json spec](https://www.a2a-registry.org/resources/agents-json-spec)).

## Skills

Both skills map directly to the Apify Actor input:

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `searchUrls` | array of strings | no | 1 to 20 public page URLs with `http` or `https`; a bare hostname gets `https://` added. Default `["https://wordpress.org/showcase/"]`. Each entry is up to 500 characters. |
| `maxResults` | integer | no | 1 to 1000 showcased website rows per input URL. Default `10`. |

The Actor fetches each public page over HTTP without a browser, keeps links and entries that match its showcase filtering, and also reads JSON-LD and embedded structured data when a page exposes them. Pages that load extra items only after client-side scrolling or interaction may return fewer rows. The Actor is public and needs no login or API key; the A2A server needs an Apify API token to run it. The server sends `maxResults` explicitly on every run, so the requested cap matches the Actor input schema default of 10, and reads at most 5000 dataset rows per task.

### `wpshowcase.search_sites`

Returns the matching normalized showcased website rows, one default-dataset item per record. Rows use these fields:

- `source` and `kind`: actor identifiers (`wordpress-showcase-scraper` and `websites` by default)
- `index`: position within the input page result set
- `title`: showcase card title
- `url`: absolute showcased website URL
- `description`: public card text or snippet
- `company`: company, vendor or organization when the page exposes one
- `input_url`: page URL you supplied
- `source_url`: final page URL after redirects
- `raw`: structured JSON object when the page exposes JSON or JSON-LD

Fields that a page does not provide may be missing or empty. Output artifact: JSON with `skill`, `input`, `count`, `items` and the `runId`, `datasetId` and `source` (the apify.com product URL), plus a plain-text summary part.

### `wpshowcase.site_summary`

Runs the same request and computes findings from the returned rows only:

- `result_count` and `unique_urls`
- `by_kind`, `by_input_url` and `by_source_url`: row counts per exact value
- `domains`: domain entry count, unique domain count, sorted unique domain values and the ten most frequent domains with deterministic tie-breaking; hostnames are lowercased and a leading `www.` is removed
- `description_length`: present count, minimum, maximum, mean and median character lengths of non-empty descriptions
- `missing_fields`: core output fields (`title`, `url`, `description`, `company`, `kind`, `source`, `input_url`, `source_url`) with at least one null or empty value
- `first_result`: digest of the first returned row (`title`, `url`, `kind`, `source`, `input_url`, `source_url`)

No figure is estimated or invented. WordPress Showcase pages are public pages on https://wordpress.org/showcase/; verify current layout and listing details on WordPress.org before relying on them.

## JSON-RPC endpoint

Send JSON-RPC 2.0 requests to `POST /a2a` with the A2A `A2A-Version: 1.0` header. Methods implemented: `SendMessage`, `GetTask`, `ListTasks`, `CancelTask`. Unsupported capabilities return the A2A error codes: `-32004` for streaming and extended card requests, `-32003` for push notification configuration, `-32001` for unknown tasks, `-32002` for canceling a finished task, `-32009` for an unsupported `A2A-Version`.

Search example:

```bash
curl -s -X POST http://127.0.0.1:8787/a2a \
  -H 'Content-Type: application/json' \
  -H 'A2A-Version: 1.0' \
  -d '{
    "jsonrpc": "2.0",
    "id": 1,
    "method": "SendMessage",
    "params": {
      "message": {
        "messageId": "msg-1",
        "role": "ROLE_USER",
        "parts": [
          {"data": {"searchUrls": ["https://wordpress.org/showcase/"], "maxResults": 10}}
        ]
      }
    }
  }'
```

The response is `{"result": {"task": {...}}}` with `status.state` set to `TASK_STATE_COMPLETED` and the rows in `artifacts[0].parts[0].data`. A plain-text part also works: `"Scrape https://wordpress.org/showcase/ limit 25"` maps to `searchUrls: ["https://wordpress.org/showcase/"]`, `maxResults: 25`, `"List 5 WordPress Showcase websites"` maps to the default page with `maxResults: 5`, and `"Scrape wordpress.org/showcase/category/design/ limit 15"` maps to `searchUrls: ["https://wordpress.org/showcase/category/design/"]`, `maxResults: 15`. Add `configuration.returnImmediately: true` to return the task before the Actor finishes, then poll `GetTask` or call `CancelTask`.

Summary example: include `"skill": "wpshowcase.site_summary"` in the data part, or write a request such as `"Summarize the WordPress Showcase websites from https://wordpress.org/showcase/"` or `"Breakdown of domains for https://wordpress.org/showcase/ limit 5"`.

A task is kept in process memory (last 500 tasks) and is not persisted across restarts. Use `historyLength` and `includeArtifacts` on `GetTask` and `ListTasks` to control response size.

## Deploying

Run behind an HTTPS reverse proxy and set `A2A_PUBLIC_URL` to the public origin. Set `A2A_BEARER_TOKEN` whenever the endpoint is reachable from the public internet, because every successful request runs the paid Apify Actor on the server's Apify account.

```bash
docker build -t wordpress-showcase-a2a .
docker run --rm -p 8787:8787 \
  -e APIFY_TOKEN=<your Apify token> \
  -e A2A_PUBLIC_URL=https://your-agent-host.example \
  -e A2A_BEARER_TOKEN=<random token> \
  wordpress-showcase-a2a
```

## Registry discovery

- Agent Card: `https://<your-host>/.well-known/agent-card.json`
- Multi-agent catalog: `https://<your-host>/.well-known/agents.json`
- Public A2A registries can index the card URL once the server is reachable; the A2A protocol discovery guide lists well-known URI and registry mechanisms: https://a2a-protocol.org/latest/topics/agent-discovery/

## Keeping the card current

```bash
python3 scripts/generate_card.py --check   # compares live Apify Store metadata with the committed files
python3 scripts/generate_card.py --write   # refreshes data/wordpress-showcase-scraper-actor.json, agent-card.json and agents.json
```

The generator reads the public Apify Store API and needs no key. `--check` exits non-zero if the Actor title, description, version, icon, categories, pricing model or example input drifts from the committed snapshot.

## Pricing and terms

The WordPress Showcase Scraper Actor is pay-per-event on Apify; the live prices, plan discounts, limits and terms are on the product page: https://apify.com/benthepythondev/wordpress-showcase-scraper

The Actor extracts publicly available information from WordPress Showcase pages at https://wordpress.org/showcase/. WordPress is a trademark of the WordPress Foundation; this project is an independent wrapper and is not endorsed by Apify or the WordPress Foundation. The Actor page on apify.com is the authoritative source for pricing and terms.

## License

MIT. See `LICENSE`.
