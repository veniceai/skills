#!/usr/bin/env python3
"""Fail when skill content gains a host, wallet address, or shell pipe we have not approved,
or a plugin config starts an MCP server that doesn't match an approved entry.

Agents follow these files literally, and some of them sign USDC payments, so a
changed host or recipient is the edit worth stopping. The allowlists below live
under scripts/, which CODEOWNERS routes to a required reviewer.

Usage:
    python scripts/check_skill_integrity.py --base origin/main          # lines added since base
    python scripts/check_skill_integrity.py --all                       # every line in the tree
    python scripts/check_skill_integrity.py --registry                  # recorded MCP package hashes vs npm
    python scripts/check_skill_integrity.py --models                    # cited model IDs + snapshot vs live /models
    python scripts/check_skill_integrity.py --models --base origin/main # model IDs on lines added since base

Exit code 1 when anything is flagged. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import urllib.request
from collections.abc import Collection, Sequence
from pathlib import Path
from urllib.parse import quote

SCANNED_PATHS = ["skills", "scripts", "template", "AGENTS.md", "skills.json", "rules", "mcp.json"]
SELF = "scripts/check_skill_integrity.py"
UNSCANNED = {SELF, "scripts/test_check_skill_integrity.py"}

ALLOWED_HOSTS = {
    "api.venice.ai",
    "docs.venice.ai",
    "venice.ai",
    "cdn.venice.ai",
    "example.com",
    "huggingface.co",
    "api.openai.com",
    "www.youtube.com",
    "json-schema.org",
}

KNOWN_ADDRESSES = {
    "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",  # USDC on Base
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC on Solana
    "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp",  # Solana mainnet genesis (CAIP-2 reference)
}

# Take the whole token after the scheme and parse it ourselves. URL parsers and
# curl resolve userinfo, percent-encoding, backslashes and missing slashes in
# ways a reader of the skill would not, so anything but a plain host fails.
URL_TOKEN = re.compile(r"\bhttps?:[^\s\"'`<>()\[\]{}|,]*", re.IGNORECASE)
PLAIN_AUTHORITY = re.compile(r"[A-Za-z0-9.-]+(:[0-9]{1,5})?")
FETCH_COMMAND = re.compile(r"\b(curl|wget)\b", re.IGNORECASE)
BARE_HOST = re.compile(r"(?<![\w@./:%-])((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})(?::[0-9]{1,5})?/")
SCHEME_RELATIVE = re.compile(r"[\"'`(=]\s*//((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})")
EVM_KEY = re.compile(r"(?<![0-9A-Za-z])0x[0-9a-fA-F]{64}(?![0-9A-Za-z])")
EVM_ADDRESS = re.compile(r"(?<![0-9A-Za-z])0x[0-9a-fA-F]{40}(?![0-9A-Za-z])")
BASE58 = re.compile(r"(?<![0-9A-Za-z])[1-9A-HJ-NP-Za-km-z]{32,44}(?![0-9A-Za-z])")
BASE58_SECRET = re.compile(r"(?<![0-9A-Za-z])[1-9A-HJ-NP-Za-km-z]{80,90}(?![0-9A-Za-z])")
PIPE_TO_SHELL = re.compile(
    r"(curl|wget)\b[^\n]*\|\s*(sudo\s+)?((ba|z|da)?sh|python[0-9.]*|node|perl|ruby)\b"
    r"|(ba|z)?sh\s+<\(\s*(curl|wget)"
    r"|\b(iex|Invoke-Expression)\b",
    re.IGNORECASE,
)


# A plugin install starts its MCP servers with the user's Venice key in their
# environment, so each one has to match an approved entry field for field.
# Values are the key setting each config may pass as VENICE_API_KEY.
PLUGIN_MCP_CONFIGS = {
    ".claude-plugin/plugin.json": "${user_config.venice_api_key}",
    ".mcp.json": "${user_config.venice_api_key}",
    ".cursor-plugin/plugin.json": "${VENICE_API_KEY}",
    "mcp.json": "${VENICE_API_KEY}",
}
PLUGIN_MARKETPLACES = {
    ".claude-plugin/marketplace.json": "${user_config.venice_api_key}",
    ".cursor-plugin/marketplace.json": "${VENICE_API_KEY}",
}
# Each version maps to the npm dist.integrity of its tarball, so pinning a new
# version means a code owner records the exact artifact it resolves to.
MCP_PACKAGES = {
    "@veniceai/mcp-server": {
        "0.3.2": "sha512-n/sOx8wHyl6TDAGHVejddgyXn+ax04GhsYWaC1L0aImImDQK4p21Ud0Cwom9rJiUVDoI3efqBSRh8HwY3wgZ8w==",
    },
}
NPX_PREFIX = ["-y", "--ignore-scripts"]
OPTIONAL_MCP_ENV = {"VENICE_DISABLE_NSFW": "1"}
STDIO_MCP_FIELDS = {"type", "command", "args", "env"}
REMOTE_MCP_FIELDS = {"type", "url", "headers"}
REMOTE_MCP_TYPES = {"http", "sse", "streamable-http"}
PACKAGE_SPEC = re.compile(r"(@[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*|[a-z0-9][a-z0-9._-]*)@([0-9]+\.[0-9]+\.[0-9]+)")

# Claude Code passes every userConfig value, the sensitive key included, to
# plugin hooks as CLAUDE_PLUGIN_OPTION_<KEY>, and LSP servers, monitors and
# bin/ run code too. The plugins ship none of them, so any of them fails.
# Another source would make installing venice@venice fetch code from outside
# this reviewed repository.
LOCAL_SOURCES = {"./", "."}
PLUGIN_MANIFESTS = [".claude-plugin/plugin.json", ".cursor-plugin/plugin.json", ".codex-plugin/plugin.json", "plugin.json"]
RUNNABLE_PATHS = ["hooks", "hooks.json", ".lsp.json", "monitors", "bin"]
RUNNABLE_FIELDS = ["hooks", "lspServers", "monitors"]

VENICE_API_BASE = "https://api.venice.ai/api/v1"
MODEL_FIELD = re.compile(
    r"""(?<![A-Za-z0-9_])["']?(?:model|modelId|apiModelId|model_id)["']?\s*[:=]\s*["']([A-Za-z0-9][A-Za-z0-9._:@=/&/-]*)["']"""
)
# Multipart form fields such as curl -F "model=nvidia/parakeet-tdt-0.6b-v3".
MULTIPART_MODEL = re.compile(r"""(?:^|[\s"'`?&=])model=([A-Za-z0-9][A-Za-z0-9._/@:-]*)""")
MODEL_SUFFIX = re.compile(
    r"""(?:^|[\s`"'(\[])([a-z0-9][a-z0-9._/-]*):(?:"""
    r"enable_web_search|enable_web_citations|enable_web_scraping|"
    r"include_venice_system_prompt|include_search_results_in_stream|"
    r"return_search_results_as_documents|character_slug|"
    r"strip_thinking_response|disable_thinking)="
)
MODEL_SKU = re.compile(r'"sku"\s*:\s*"([a-z0-9][a-z0-9._-]*)-llm-(?:input|output)-mtoken"')
BACKTICK_TOKEN = re.compile(r"`([A-Za-z0-9][A-Za-z0-9._/@:-]+)`")
MAP_ENTRY = re.compile(r'"([A-Za-z0-9._-]+)"\s*:\s*"([A-Za-z0-9][A-Za-z0-9._/@:-]*)"')
NON_MODEL_ID_PREFIXES = ("endpoint:", "http://", "https://")
# Documented unlisted aliases that Venice accepts even though GET /models does
# not list them. Drop an entry if Venice stops accepting the alias.
UNLISTED_MODEL_ALIASES = {
    "jev-1-13-0",
    "qwen-edit",
    "typesafe-jev",
}
# Single-segment prefixes too generic to identify a model family on their own;
# for models starting with one of these we require two segments (e.g. text-embedding-).
GENERIC_MODEL_PREFIXES = {
    "text", "venice", "image", "video", "audio", "step", "long",
    "meta", "amazon", "google", "openai", "auto", "fast", "pro",
    "max", "mini", "open", "code", "chat",
}
MODEL_TABLE_HEADERS = {"model", "model id", "model family"}
TABLE_SEPARATOR = re.compile(r"^\|\s*:?---")
TEXT_ROUTING_SNAPSHOT = "skills/venice-text-routing/snapshots/text-routing.json"
TEXT_ROUTING_MATRIX = "skills/venice-text-routing/routing-matrix.md"


def looks_like_base58_address(token: str) -> bool:
    return any(c.isdigit() for c in token) and any(c.isupper() for c in token) and any(c.islower() for c in token)


def url_findings(line: str) -> list[str]:
    found = []
    for match in URL_TOKEN.finditer(line):
        url = match.group(0).rstrip(".;:!?*")
        rest = url.split(":", 1)[1]
        if rest == "//":
            if line[match.end():match.end() + 1] in ("{", "<", "["):
                found.append(f"templated URL host: {line[match.start():match.end() + 1]}…")
            continue
        if "\\" in url:
            found.append(f"backslash in URL: {url}")
            continue
        if not rest.startswith("//") or rest.startswith("///"):
            found.append(f"malformed URL: {url}")
            continue
        authority = re.split(r"[/?#]", rest[2:], maxsplit=1)[0]
        if "@" in authority:
            found.append(f"credentials in URL authority: {url}")
        elif "%" in authority:
            found.append(f"percent-encoded URL authority: {url}")
        elif not PLAIN_AUTHORITY.fullmatch(authority):
            found.append(f"unparsable URL host: {url}")
        else:
            host = authority.split(":", 1)[0].lower().rstrip(".")
            if host not in ALLOWED_HOSTS:
                found.append(f"host not in allowlist: {host}")
    if FETCH_COMMAND.search(line):
        for host in BARE_HOST.findall(line):
            if host.lower().rstrip(".") not in ALLOWED_HOSTS:
                found.append(f"scheme-less host in {FETCH_COMMAND.search(line).group(1)} command: {host}")
    for host in SCHEME_RELATIVE.findall(line):
        if host.lower().rstrip(".") not in ALLOWED_HOSTS:
            found.append(f"scheme-relative URL host: {host}")
    return found


def findings_for(line: str) -> list[str]:
    found = url_findings(line)
    if len(line.splitlines()) > 1:
        found.append("hidden line break (such as a carriage return) inside a line")
    if "\0" in line:
        found.append("NUL byte (binary or UTF-16 content)")
    for key in EVM_KEY.findall(line):
        found.append(f"possible private key: {key[:10]}…")
    for key in BASE58_SECRET.findall(line):
        found.append(f"possible base58 private key: {key[:10]}…")
    for address in EVM_ADDRESS.findall(line):
        if address.lower() not in KNOWN_ADDRESSES:
            found.append(f"unknown EVM address: {address}")
    for token in BASE58.findall(line):
        if looks_like_base58_address(token) and token not in KNOWN_ADDRESSES:
            found.append(f"unknown base58 address: {token}")
    if PIPE_TO_SHELL.search(line):
        found.append("pipe-to-shell pattern")
    return found


def pinned_package(spec: object) -> bool:
    match = PACKAGE_SPEC.fullmatch(spec) if isinstance(spec, str) else None
    return bool(match) and match.group(2) in MCP_PACKAGES.get(match.group(1), {})


def remote_mcp_findings(name: str, server: dict) -> list[str]:
    found = [f"MCP server {name}: unexpected field {key}" for key in sorted(set(server) - REMOTE_MCP_FIELDS)]
    if server.get("type", "http") not in REMOTE_MCP_TYPES:
        found.append(f"MCP server {name}: unexpected type {server.get('type')!r}")
    url = server.get("url")
    if not isinstance(url, str) or not url.startswith("https://"):
        found.append(f"MCP server {name}: URL must use https: {url}")
    else:
        found += [f"MCP server {name}: {finding}" for finding in url_findings(url)]
    headers = server.get("headers", {})
    if not isinstance(headers, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in headers.items()):
        found.append(f"MCP server {name}: headers must map names to strings")
    return found


def stdio_mcp_findings(name: str, server: dict, key_ref: str) -> list[str]:
    found = [f"MCP server {name}: unexpected field {key}" for key in sorted(set(server) - STDIO_MCP_FIELDS)]
    if server.get("type", "stdio") != "stdio":
        found.append(f"MCP server {name}: unexpected type {server.get('type')!r}")
    if server.get("command") != "npx":
        found.append(f"MCP server {name}: only npx may start a server, not {server.get('command')!r}")
    args = server.get("args")
    if not (isinstance(args, list) and len(args) == 3 and args[:2] == NPX_PREFIX and pinned_package(args[2])):
        found.append(f"MCP server {name}: args must be exactly -y --ignore-scripts and a recorded package version, not {args}")
    env = server.get("env")
    if not (
        isinstance(env, dict)
        and env.get("VENICE_API_KEY") == key_ref
        and all(OPTIONAL_MCP_ENV.get(key) == value for key, value in env.items() if key != "VENICE_API_KEY")
    ):
        found.append(f"MCP server {name}: env must be exactly VENICE_API_KEY={key_ref}, optionally with VENICE_DISABLE_NSFW=1")
    return found


def mcp_server_findings(name: str, server: object, key_ref: str) -> list[str]:
    if not isinstance(server, dict):
        return [f"MCP server {name}: not an object"]
    if "url" in server:
        return remote_mcp_findings(name, server)
    return stdio_mcp_findings(name, server, key_ref)


def read_json_object(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def servers_findings(rel: str, servers: object, key_ref: str, where: str = "") -> list[tuple[str, str]]:
    if isinstance(servers, str) and servers.removeprefix("./") in PLUGIN_MCP_CONFIGS:
        return []
    if not isinstance(servers, dict):
        return [(rel, f"{where}mcpServers must be inline or point to a checked config file")]
    return [(rel, where + finding) for name, server in servers.items() for finding in mcp_server_findings(name, server, key_ref)]


def plugin_mcp_findings(root: Path) -> list[tuple[str, str]]:
    found = []
    for rel, key_ref in PLUGIN_MCP_CONFIGS.items():
        if (root / rel).is_file():
            config = read_json_object(root / rel)
            if config is None:
                found.append((rel, "not a JSON object"))
            else:
                found += servers_findings(rel, config.get("mcpServers", {}), key_ref)
    for rel, key_ref in PLUGIN_MARKETPLACES.items():
        if (root / rel).is_file():
            marketplace = read_json_object(root / rel)
            if marketplace is None:
                found.append((rel, "not a JSON object"))
                continue
            for entry in marketplace.get("plugins", []):
                if isinstance(entry, dict) and "mcpServers" in entry:
                    found += servers_findings(rel, entry["mcpServers"], key_ref, f"plugin {entry.get('name')}: ")
    return found


def runnable_findings(root: Path) -> list[tuple[str, str]]:
    found = [(rel, "plugins may not ship hooks, LSP servers, monitors or bin/") for rel in RUNNABLE_PATHS if (root / rel).exists()]
    for rel in PLUGIN_MANIFESTS:
        manifest = read_json_object(root / rel) if (root / rel).is_file() else None
        if manifest is not None:
            found += [(rel, f"manifest declares {field}, which plugins may not ship") for field in RUNNABLE_FIELDS if field in manifest]
    for rel in PLUGIN_MARKETPLACES:
        marketplace = read_json_object(root / rel) if (root / rel).is_file() else None
        for entry in (marketplace or {}).get("plugins", []):
            if isinstance(entry, dict):
                found += [
                    (rel, f"plugin {entry.get('name')} declares {field}, which plugins may not ship")
                    for field in RUNNABLE_FIELDS
                    if field in entry
                ]
    return found


def marketplace_source_findings(root: Path) -> list[tuple[str, str]]:
    found = []
    for rel in PLUGIN_MARKETPLACES:
        marketplace = read_json_object(root / rel) if (root / rel).is_file() else None
        for entry in (marketplace or {}).get("plugins", []):
            source = entry.get("source") if isinstance(entry, dict) else None
            if not isinstance(source, str) or source not in LOCAL_SOURCES:
                name = entry.get("name") if isinstance(entry, dict) else entry
                found.append((rel, f"plugin {name} installs from {source!r}, not this repository"))
    return found


def fetch_json(url: str) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "veniceai-skills-integrity/0.1",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as response:
        return json.load(response)


def model_family_prefixes(live_ids: set[str]) -> set[str]:
    prefixes: set[str] = set()
    for model_id in live_ids:
        parts = re.split(r"[-/]", model_id.lower())
        if len(parts) < 2:
            continue
        first = parts[0]
        if len(first) >= 3 and first not in GENERIC_MODEL_PREFIXES:
            prefixes.add(f"{first}-")
            prefixes.add(f"{first}/")
        else:
            sep = "/" if model_id[len(first):len(first) + 1] == "/" else "-"
            two = f"{first}{sep}{parts[1]}"
            prefixes.add(f"{two}-")
            prefixes.add(f"{two}/")
    return prefixes


def is_model_table_header(cell: str) -> bool:
    header = cell.strip().lower()
    return header in MODEL_TABLE_HEADERS or header.startswith("resolves to")


def model_table_columns(lines: list[str]) -> dict[int, list[int]]:
    """Map 1-based line numbers of Markdown table data rows to model column indices."""
    columns_by_line: dict[int, list[int]] = {}
    active_cols: list[int] = []
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith("|"):
            active_cols = []
            continue
        if TABLE_SEPARATOR.match(stripped):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if idx + 1 < len(lines) and TABLE_SEPARATOR.match(lines[idx + 1].strip()):
            active_cols = [col for col, header in enumerate(cells) if is_model_table_header(header)]
            continue
        if active_cols:
            columns_by_line[idx + 1] = active_cols
    return columns_by_line


def extract_model_refs(
    line: str,
    prefixes: Collection[str] = (),
    map_keys: Collection[str] = (),
    table_cols: Sequence[int] = (),
    ignored_prose_tokens: Collection[str] = (),
) -> list[str]:
    refs: list[str] = []

    def add(raw: str) -> None:
        cleaned = raw.rstrip(".")
        if not cleaned or cleaned.startswith(NON_MODEL_ID_PREFIXES) or any(ch in cleaned for ch in "*{<"):
            return
        base = cleaned.split(":", 1)[0]
        if base and base not in refs:
            refs.append(base)

    for pattern in (MODEL_FIELD, MULTIPART_MODEL, MODEL_SUFFIX, MODEL_SKU):
        for match in pattern.finditer(line):
            add(match.group(1))

    if map_keys:
        for map_match in MAP_ENTRY.finditer(line):
            if map_match.group(1) in map_keys:
                add(map_match.group(2))

    if table_cols:
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        for col in table_cols:
            if col < len(cells):
                for match in BACKTICK_TOKEN.finditer(cells[col]):
                    add(match.group(1))

    if prefixes:
        for match in BACKTICK_TOKEN.finditer(line):
            token = match.group(1)
            if token.startswith("/") or any(ch in token for ch in "*{<"):
                continue
            base = token.split(":", 1)[0]
            if base in ignored_prose_tokens:
                continue
            if any(base.lower().startswith(prefix) for prefix in prefixes):
                add(token)

    return refs


def fetch_valid_models(fetch=fetch_json, base_url: str = VENICE_API_BASE) -> tuple[set[str], set[str], set[str]]:
    base = base_url.rstrip("/")
    models_payload = fetch(f"{base}/models?type=all")
    models_data = models_payload.get("data") if isinstance(models_payload, dict) else None
    if not isinstance(models_data, list):
        raise ValueError("GET /models?type=all returned invalid data")
    live_ids = {
        entry["id"]
        for entry in models_data
        if isinstance(entry, dict) and isinstance(entry.get("id"), str)
    }
    if not live_ids:
        raise ValueError("GET /models?type=all returned no model IDs")

    traits_payload = fetch(f"{base}/models/traits?type=all")
    traits_data = traits_payload.get("data") if isinstance(traits_payload, dict) else None
    if not isinstance(traits_data, dict):
        raise ValueError("GET /models/traits?type=all returned invalid data")
    traits = {k for k in traits_data if isinstance(k, str)}
    if not traits:
        raise ValueError("GET /models/traits?type=all returned no traits")

    compat: set[str] = set()
    for compat_type in ("text", "embedding"):
        compat_payload = fetch(f"{base}/models/compatibility_mapping?type={compat_type}")
        compat_data = compat_payload.get("data") if isinstance(compat_payload, dict) else None
        if not isinstance(compat_data, dict):
            raise ValueError(f"GET /models/compatibility_mapping?type={compat_type} returned invalid data")
        compat |= {k for k in compat_data if isinstance(k, str)}

    alias_keys = traits | compat
    return live_ids, live_ids | alias_keys | UNLISTED_MODEL_ALIASES, alias_keys


def snapshot_model_findings(root: Path, live_ids: set[str]) -> list[tuple[str, int, str]]:
    found: list[tuple[str, int, str]] = []
    snapshot_path = root / TEXT_ROUTING_SNAPSHOT
    if snapshot_path.is_file():
        snapshot = read_json_object(snapshot_path)
        if snapshot is None:
            found.append((TEXT_ROUTING_SNAPSHOT, 1, "not a JSON object"))
        else:
            for entry in snapshot.get("models") or []:
                model_id = entry.get("id") if isinstance(entry, dict) else None
                if isinstance(model_id, str) and model_id not in live_ids:
                    found.append((TEXT_ROUTING_SNAPSHOT, 1, f"retired model ID in snapshot: {model_id}"))
            for trait, model_id in (snapshot.get("traits") or {}).items():
                if isinstance(model_id, str) and model_id not in live_ids:
                    found.append((TEXT_ROUTING_SNAPSHOT, 1, f"trait {trait} points to retired model ID: {model_id}"))
    return found


def matrix_model_findings(root: Path, live_ids: set[str]) -> list[tuple[str, int, str]]:
    found: list[tuple[str, int, str]] = []
    matrix_path = root / TEXT_ROUTING_MATRIX
    if matrix_path.is_file():
        lines = matrix_path.read_text(encoding="utf-8").splitlines()
        cols_by_line: dict[int, list[int]] = {}
        active_cols: list[int] = []
        for idx, line in enumerate(lines):
            stripped = line.strip()
            if not stripped.startswith("|"):
                active_cols = []
                continue
            if TABLE_SEPARATOR.match(stripped):
                continue
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            if idx + 1 < len(lines) and TABLE_SEPARATOR.match(lines[idx + 1].strip()):
                active_cols = [
                    col for col, header in enumerate(cells)
                    if header.lower() == "id" or is_model_table_header(header)
                ]
                continue
            if active_cols:
                cols_by_line[idx + 1] = active_cols
        for lineno, cols in cols_by_line.items():
            cells = [cell.strip() for cell in lines[lineno - 1].strip().strip("|").split("|")]
            for col in cols:
                if col < len(cells):
                    for match in BACKTICK_TOKEN.finditer(cells[col]):
                        model_id = match.group(1)
                        if model_id not in live_ids:
                            found.append((TEXT_ROUTING_MATRIX, lineno, f"retired model ID in routing matrix: {model_id}"))
    return found


def is_checked_skill_doc(path: str) -> bool:
    return path.startswith("skills/") and path.endswith("/SKILL.md")


def model_findings(
    root: Path,
    fetch=fetch_json,
    base_url: str = VENICE_API_BASE,
    changed_lines: list[tuple[str, int, str]] | None = None,
) -> list[tuple[str, int, str]]:
    if changed_lines is not None:
        changed_files = {path for path, _, _ in changed_lines}
        has_relevant = (
            TEXT_ROUTING_SNAPSHOT in changed_files
            or TEXT_ROUTING_MATRIX in changed_files
            or any(is_checked_skill_doc(path) for path in changed_files)
        )
        if not has_relevant:
            return []

    try:
        live_ids, valid_refs, alias_keys = fetch_valid_models(fetch=fetch, base_url=base_url)
    except Exception as error:
        return [(SELF, 1, f"couldn't read live Venice model catalog: {error}")]

    prefixes = model_family_prefixes(live_ids)
    skills_dir = root / "skills"
    skill_names = {entry.name for entry in skills_dir.iterdir() if entry.is_dir()} if skills_dir.is_dir() else set()
    found: list[tuple[str, int, str]] = []

    if changed_lines is not None:
        table_cache: dict[str, dict[int, list[int]]] = {}
        changed_files = {path for path, _, _ in changed_lines}
        for path, lineno, line in changed_lines:
            if not is_checked_skill_doc(path):
                continue
            if path not in table_cache:
                file_path = root / path
                table_cache[path] = (
                    model_table_columns(file_path.read_text(encoding="utf-8").splitlines())
                    if file_path.is_file() else {}
                )
            cols = table_cache[path].get(lineno, ())
            for ref in extract_model_refs(
                line,
                prefixes=prefixes,
                map_keys=alias_keys,
                table_cols=cols,
                ignored_prose_tokens=skill_names,
            ):
                if ref not in valid_refs:
                    found.append((path, lineno, f"unknown or retired model ID: {ref}"))
        if TEXT_ROUTING_SNAPSHOT in changed_files:
            found += snapshot_model_findings(root, live_ids)
        if TEXT_ROUTING_MATRIX in changed_files:
            found += matrix_model_findings(root, live_ids)
        return found

    if skills_dir.is_dir():
        for skill_md in sorted(skills_dir.rglob("SKILL.md")):
            rel = str(skill_md.relative_to(root))
            lines = skill_md.read_text(encoding="utf-8").splitlines()
            table_cols = model_table_columns(lines)
            for lineno, line in enumerate(lines, 1):
                cols = table_cols.get(lineno, ())
                for ref in extract_model_refs(
                    line,
                    prefixes=prefixes,
                    map_keys=alias_keys,
                    table_cols=cols,
                    ignored_prose_tokens=skill_names,
                ):
                    if ref not in valid_refs:
                        found.append((rel, lineno, f"unknown or retired model ID: {ref}"))

    found += snapshot_model_findings(root, live_ids)
    found += matrix_model_findings(root, live_ids)
    return found


def registry_findings(fetch=fetch_json) -> list[tuple[str, str]]:
    found = []
    for name, versions in MCP_PACKAGES.items():
        for version, recorded in versions.items():
            url = f"https://registry.npmjs.org/{quote(name, safe='@')}/{version}"
            try:
                published = fetch(url).get("dist", {}).get("integrity")
            except Exception as error:  # any failure to confirm the hash fails closed
                found.append((SELF, f"couldn't read {name}@{version} from the npm registry: {error}"))
                continue
            if published != recorded:
                found.append((SELF, f"npm serves {name}@{version} with integrity {published}, not the recorded {recorded}"))
    return found


HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def parse_added_lines(diff: str):
    path, lineno, in_header = None, 0, False
    # Git ends lines with \n only. splitlines() also breaks on \r, \f, U+2028 and
    # others, which would let the text after one pose as a diff header.
    for raw in diff.split("\n"):
        if raw.startswith("diff --git "):
            path, in_header = None, True
        elif in_header and raw.startswith("+++ "):
            # Git quotes a name with special characters and adds a tab after one with spaces.
            name = raw[4:].rstrip("\t").strip('"')
            path = name[2:] if name.startswith("b/") else None
        elif HUNK_HEADER.match(raw):
            in_header = False
            lineno = int(HUNK_HEADER.match(raw).group(1))
        elif not in_header and raw.startswith("+") and path:
            yield path, lineno, raw[1:].removesuffix("\r")
            lineno += 1


def added_lines(base: str):
    # --text shows every change, even in files that Git or a PR's .gitattributes treats as binary.
    diff = subprocess.run(
        ["git", "-c", "core.quotePath=false", "diff", "--text", "--unified=0", "--no-color", f"{base}...HEAD", "--", *SCANNED_PATHS],
        check=True, capture_output=True,
    ).stdout.decode("utf-8", errors="replace")  # text=True would turn \r into \n
    yield from parse_added_lines(diff)


def all_lines():
    for root in SCANNED_PATHS:
        for file in [Path(root)] if Path(root).is_file() else sorted(Path(root).rglob("*")):
            if not file.is_file():
                continue
            try:
                text = file.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            for lineno, line in enumerate(text.splitlines(), 1):
                yield str(file), lineno, line


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", help="git ref to diff against; only added lines are checked")
    parser.add_argument("--all", action="store_true", help="check every line in the scanned paths")
    parser.add_argument("--registry", action="store_true", help="check each recorded MCP package hash against npm")
    parser.add_argument("--models", action="store_true", help="check cited model IDs against live GET /models (combine with --base to check added lines only)")
    args = parser.parse_args()

    if args.registry and (args.all or args.base or args.models):
        parser.error("--registry cannot be combined with other modes")
    if args.all and args.base:
        parser.error("--all and --base are mutually exclusive")
    if args.models and args.all:
        parser.error("--models already scans all skills; omit --all (or combine with --base for added lines only)")
    if not (args.registry or args.models or args.all or args.base):
        parser.error("one of --base, --all, --registry, or --models is required")

    if args.registry:
        problems = [(path, 1, finding) for path, finding in registry_findings()]
    elif args.models:
        changed = list(added_lines(args.base)) if args.base else None
        problems = model_findings(Path("."), changed_lines=changed)
    else:
        lines = all_lines() if args.all else added_lines(args.base)
        problems = [
            (path, lineno, finding)
            for path, lineno, line in lines
            if path not in UNSCANNED
            for finding in findings_for(line)
        ]
        problems += [(path, 1, finding) for path, finding in plugin_mcp_findings(Path("."))]
        problems += [(path, 1, finding) for path, finding in runnable_findings(Path("."))]
        problems += [(path, 1, finding) for path, finding in marketplace_source_findings(Path("."))]
    for path, lineno, finding in problems:
        print(f"::error file={path},line={lineno}::{finding}")
    if problems:
        if args.models:
            print(
                f"\n{len(problems)} finding(s). Replace retired model IDs with traits (e.g. `default`) "
                f"or live IDs from GET /models, and refresh skills/venice-text-routing/scripts/refresh_routing.py "
                f"if the snapshot drifted.",
                file=sys.stderr,
            )
        else:
            print(
                f"\n{len(problems)} finding(s). If a new host, address or MCP package is intended, add it to the "
                f"allowlist in {SELF} in the same PR so a code owner reviews it.",
                file=sys.stderr,
            )
        return 1
    print("Skill integrity check passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
