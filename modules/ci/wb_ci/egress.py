"""The egress proxy of a sandboxed check run (ci.sandbox-run): the only way out of the run's internal network.

It serves HTTPS through CONNECT and plain HTTP by absolute URL, to the hosts it is given and no others: an entry is a
host name, or ``.example.org`` for that domain and every name under it. A name it allows is resolved here, and refused
unless every address it resolves to is public, so neither the machine's own services nor the local network can be
reached by a name that points at them; the connection goes to the address that was checked, never to a second lookup.
Every decision is one JSON line on stdout, which ci.sandbox-run reads back to name the hosts a run was refused.

Standard library only: it runs from Workbench's release, read-only, as nobody, in a container of its own.

    python3 egress.py --port 3128 --hosts repo.maven.apache.org,.gradle.org
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import socket
import sys
from typing import Awaitable, Callable

HEAD_LIMIT = 64 * 1024  # a request head larger than this is refused
HEAD_SECONDS = 30  # how long a client has to send its request head
IDLE_SECONDS = 300  # a tunnel with no bytes either way for this long is closed
CHUNK = 64 * 1024
READY = "egress: listening"

Resolver = Callable[[str, int], Awaitable[list[str]]]


def normal_host(host: str) -> str:
    return host.strip().rstrip(".").lower()


def host_allowed(host: str, hosts: list[str]) -> bool:
    """Whether ``host`` is named by ``hosts``: exactly, or under an entry that begins with a dot."""
    name = normal_host(host)
    if not name:
        return False
    for entry in hosts:
        entry = normal_host(entry)
        if entry.startswith("."):
            if name == entry[1:] or name.endswith(entry):
                return True
        elif name == entry:
            return True
    return False


CONNECT_SECONDS = 10  # how long one address of a host may take to answer before the next is tried


def connection_order(addresses: list[str]) -> list[str]:
    """The order a host's addresses are tried in: IPv4 first, each family in the resolver's order. A container network
    often has no IPv6 route while the name has IPv6 addresses too, and a resolver may list either family first; trying
    only the first address made a listed host fail now and then."""
    def is_v4(address: str) -> bool:
        try:
            return ipaddress.ip_address(address.split("%", 1)[0]).version == 4
        except ValueError:
            return False
    return [a for a in addresses if is_v4(a)] + [a for a in addresses if not is_v4(a)]


def all_public(addresses: list[str]) -> bool:
    """True when there is at least one address and every one is a global (public) address."""
    if not addresses:
        return False
    try:
        return all(ipaddress.ip_address(a.split("%", 1)[0]).is_global for a in addresses)
    except ValueError:
        return False


async def system_resolver(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return sorted({info[4][0] for info in infos})


def _say(record: dict):
    print(json.dumps(record, sort_keys=True), flush=True)


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    try:
        while True:
            data = await asyncio.wait_for(reader.read(CHUNK), IDLE_SECONDS)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (asyncio.TimeoutError, ConnectionError, OSError):
        pass
    finally:
        try:
            writer.close()
        except Exception:  # noqa: BLE001 - already closed
            pass


async def _refuse(writer: asyncio.StreamWriter, host: str, port: int, why: str, status: str = "403 Forbidden"):
    _say({"verdict": "refused", "host": host, "port": port, "why": why})
    body = f"refused by the sandbox's egress proxy: {why}\n".encode()
    writer.write(f"HTTP/1.1 {status}\r\nContent-Type: text/plain\r\nContent-Length: {len(body)}\r\n"
                 "Connection: close\r\n\r\n".encode() + body)
    try:
        await writer.drain()
    finally:
        writer.close()


def _target(method: str, target: str) -> tuple[str, int, str] | None:
    """(host, port, path) of a request line's target; None when it is not one this proxy serves."""
    if method == "CONNECT":
        host, sep, port = target.rpartition(":")
        if not sep or not port.isdigit():
            return None
        return host.strip("[]"), int(port), ""
    if not target.lower().startswith("http://"):
        return None
    rest = target[7:]
    authority, slash, path = rest.partition("/")
    host, sep, port = authority.rpartition(":")
    if not sep or not port.isdigit():
        host, port = authority, "80"
    return host.strip("[]"), int(port), "/" + path if slash else "/"


def handler(hosts: list[str], resolver: Resolver = system_resolver, ports: tuple[int, ...] = (443, 80)):
    """The connection handler for ``hosts``: what ``asyncio.start_server`` is given."""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_SECONDS)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
            writer.close()
            return
        lines = head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) != 3:
            await _refuse(writer, "", 0, "not a request line", "400 Bad Request")
            return
        method, target, version = parts
        found = _target(method, target)
        if found is None:
            await _refuse(writer, "", 0, f"{method} {target[:80]} is not served (CONNECT, or http:// by URL)",
                          "400 Bad Request")
            return
        host, port, path = found
        if method == "CONNECT" and port != 443:
            await _refuse(writer, host, port, "only port 443 is tunnelled")
            return
        if method != "CONNECT" and port not in ports:
            await _refuse(writer, host, port, f"port {port} is not served")
            return
        if not host_allowed(host, hosts):
            await _refuse(writer, host, port, "not in sandbox_hosts")
            return
        try:
            addresses = await resolver(host, port)
        except OSError as error:
            await _refuse(writer, host, port, f"does not resolve ({error})", "502 Bad Gateway")
            return
        if not all_public(addresses):
            await _refuse(writer, host, port, f"resolves to an address that is not public ({', '.join(addresses)})")
            return
        connected, errors = None, []
        for address in connection_order(addresses):  # each one already checked public
            try:
                connected = await asyncio.wait_for(asyncio.open_connection(address, port), CONNECT_SECONDS)
                break
            except (OSError, asyncio.TimeoutError) as error:
                errors.append(f"{address}: {error or type(error).__name__}")
        if connected is None:
            await _refuse(writer, host, port, f"no connection ({'; '.join(errors)})", "502 Bad Gateway")
            return
        upstream_reader, upstream_writer = connected
        _say({"verdict": "allowed", "host": normal_host(host), "port": port, "address": address})
        if method == "CONNECT":
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
        else:
            kept = [line for line in lines[1:] if line and not line.lower().startswith(("proxy-", "connection:"))]
            request = "\r\n".join([f"{method} {path} {version}", *kept, "Connection: close", "", ""])
            upstream_writer.write(request.encode("latin-1"))
            await upstream_writer.drain()
        await asyncio.gather(_pipe(reader, upstream_writer), _pipe(upstream_reader, writer))

    return handle


async def serve(hosts: list[str], listen: str, port: int, resolver: Resolver = system_resolver) -> asyncio.Server:
    server = await asyncio.start_server(handler(hosts, resolver), listen, port, limit=HEAD_LIMIT)
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="the egress proxy of a sandboxed check run")
    parser.add_argument("--listen", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=3128)
    parser.add_argument("--hosts", default="", help="comma-separated host names; .example.org takes its subdomains")
    args = parser.parse_args(argv)
    hosts = [h for h in (part.strip() for part in args.hosts.split(",")) if h]

    async def run():
        server = await serve(hosts, args.listen, args.port)
        print(f"{READY} on {args.listen}:{args.port} for {len(hosts)} host entr{'y' if len(hosts) == 1 else 'ies'}",
              flush=True)
        async with server:
            await server.serve_forever()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
