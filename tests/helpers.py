import asyncio
import sys


async def run_cli(*args, stdin=None):
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(30):
            stdout, _ = await process.communicate(stdin)
            assert process.returncode == 0
            return stdout
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


def headers(actor, key=None):
    result = {"Authorization": "Bearer " + actor["token"]}
    if key is not None:
        result["Idempotency-Key"] = key
    return result
