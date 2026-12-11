#!/usr/bin/env python3
"""Read-only listener and TLS gate; do not modify unrelated firewall or sites."""
import ipaddress
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

ENV = Path("/etc/irangate/webpanel.env")


def settings(path=ENV):
    values = {}
    for line in path.read_text().splitlines():
        key, sep, value = line.partition("=")
        if sep and key in {"WEBPANEL_PORT", "PANEL_DOMAIN", "SUBSCRIPTION_PORT", "SUBSCRIPTION_SCHEME", "SUBSCRIPTION_PUBLIC_HOST"}:
            values[key] = value.strip().strip('"').strip("'")
    return values


def port(value):
    if not value.isascii() or not value.isdecimal() or not 1 <= int(value) <= 65535:
        raise ValueError("invalid web port")
    return int(value)


def domain(value):
    if not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]{0,251}[a-zA-Z0-9])?", value) or "." not in value or ".." in value:
        raise ValueError("invalid HTTPS host")
    return value


def listeners(output):
    for line in output.splitlines():
        fields = line.split(None, 5)
        if len(fields) < 5 or fields[0] != "LISTEN":
            raise ValueError("unexpected ss output")
        address, p = fields[3].rsplit(":", 1)
        address = address.strip("[]").split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(address)
            local = ip.is_loopback or (ip.version == 6 and ip.ipv4_mapped is not None and ip.ipv4_mapped.is_loopback)
        except ValueError:
            if address != "*":
                raise
            local = False
        yield int(p), local, fields[5] if len(fields) > 5 else ""


def check_listeners(output, panel, sub, tls, legacy_backend=False):
    rows = list(listeners(output))
    if not any(p == panel and (local or legacy_backend) for p, local, _ in rows):
        raise ValueError("panel backend is not listening on loopback")
    for p, local, owner in rows:
        if local:
            continue
        if p == panel:
            if legacy_backend and re.search(r'"(?:irangate-webpan(?:el)?|webpanel)"', owner):
                continue
            raise ValueError("public panel backend listener on TCP " + str(p))
        if not tls and (p in {80, 443, sub} or re.search(r'"(?:nginx|apache2|httpd|caddy|haproxy|traefik)"', owner)):
            raise ValueError("local-only mode has a public web listener on TCP " + str(p))


def run(*args):
    return subprocess.check_output(args, text=True, timeout=25).strip()


def probe(host, p, path, https, runner=run):
    scheme = "https" if https else "http"
    # Never send credentials, never follow redirects, verify TLS with system CA.
    return runner("curl", "--noproxy", "*", "--silent", "--show-error",
                  "--max-time", "15", "--resolve", f"{host}:{p}:127.0.0.1",
                  "--output", "/dev/null", "--write-out", "%{http_code} %{redirect_url}",
                  f"{scheme}://{host}:{p}{path}").split(maxsplit=1)


def redirect_ok(result, host, path):
    if len(result) != 2 or result[0] not in {"301", "302", "307", "308"}:
        return False
    url = urlsplit(result[1])
    return url.scheme == "https" and url.hostname == host.lower() and url.port in (None, 443) and url.path == path and not url.username and not url.password


def check(config, runner=run, legacy_backend=False):
    panel = port(config.get("WEBPANEL_PORT", ""))
    sub = port(config.get("SUBSCRIPTION_PORT", ""))
    host = config.get("PANEL_DOMAIN", "")
    check_listeners(runner("ss", "-H", "-ltnp"), panel, sub, bool(host), legacy_backend)
    if not host:
        print("LEGACY_WEB_LISTENER_CHECK_PASS (external firewall proof required)" if legacy_backend else "WEB_ACCESS_LOCAL_ONLY_PASS (local listener check; external reachability not tested)")
        return
    host = domain(host)
    if config.get("SUBSCRIPTION_SCHEME") != "https":
        raise ValueError("HTTPS required for subscription tokens; migrate URLs explicitly before upgrade")
    subhost = domain(config.get("SUBSCRIPTION_PUBLIC_HOST") or host)
    if sub == 80:
        raise ValueError("subscription TLS cannot share the cleartext redirect port")
    for path in ("/", "/api/health", "/sub/surena-invalid-probe"):
        if not redirect_ok(probe(host, 80, path, False, runner), host, path):
            raise ValueError("HTTP must redirect to HTTPS for " + path)
    if probe(host, 443, "/api/health", True, runner)[0] != "200":
        raise ValueError("trusted panel HTTPS health check failed")
    # Invalid synthetic token, no actual subscription secrets.
    result = probe(subhost, sub, "/sub/surena-invalid-probe", True, runner)
    if not result or result[0] not in {"400", "401", "403", "404", "410"}:
        raise ValueError("trusted HTTPS subscription rejection check failed")
    print("LEGACY_TLS_PROXY_CHECK_PASS (external firewall proof required)" if legacy_backend else "WEB_ACCESS_TLS_PASS (local proxy check; external reachability not tested)")


if __name__ == "__main__":
    try:
        config = settings()
        # Nginx reload may finish just before old worker sockets close.
        for attempt in range(4):
            try:
                if sys.argv[1:] not in ([], ["--legacy-backend"]):
                    raise ValueError("invalid access check arguments")
                check(config, legacy_backend=bool(sys.argv[1:]))
                break
            except (ValueError, subprocess.SubprocessError, OSError):
                if attempt == 3:
                    raise
                time.sleep(1)
    except Exception as exc:
        # Do not print command output, configuration, or credentials.
        if isinstance(exc, ValueError):
            print("WEB_ACCESS_FAIL: " + str(exc), file=sys.stderr)
        else:
            print("WEB_ACCESS_FAIL: listener or HTTPS probe could not complete", file=sys.stderr)
        sys.exit(1)
