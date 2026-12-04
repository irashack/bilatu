"""A plain HTTP proxy (CONNECT and absolute-URI GET) that logs each destination: the "any proxy"
lane in the stack smoke test (.github/workflows/stack.yml). Not for real use."""
import asyncio
import sys


async def pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        writer.close()


async def handle(reader, writer):
    head = await reader.readuntil(b"\r\n\r\n")
    line = head.split(b"\r\n", 1)[0].decode("latin-1")
    method, target, _ = line.split(" ", 2)
    if method == "CONNECT":
        host, port = target.rsplit(":", 1)
        print(f"CONNECT {host}:{port}", flush=True)
        up_r, up_w = await asyncio.open_connection(host, int(port))
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
    else:
        from urllib.parse import urlsplit
        u = urlsplit(target)
        print(f"{method} {u.hostname}", flush=True)
        up_r, up_w = await asyncio.open_connection(u.hostname, u.port or 80)
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        up_w.write(head.replace(target.encode(), path.encode(), 1))
    await asyncio.gather(pipe(reader, up_w), pipe(up_r, writer))


async def main():
    server = await asyncio.start_server(handle, "0.0.0.0", int(sys.argv[1]) if len(sys.argv) > 1 else 8888)
    async with server:
        await server.serve_forever()

asyncio.run(main())
