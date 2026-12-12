"""In-process smoke benchmark. Excludes networking and database latency."""

import argparse
import asyncio
import json
from statistics import median, quantiles
from time import perf_counter

from mounted import App
from mounted.security import Protection


async def run(requests, concurrency):
    app = App(plugins=[Protection(hosts=["testserver"], burst=requests + 100)])

    @app.get("/echo/{number}")
    async def echo(number: int) -> dict[str, int]:
        return {"number": number}

    timings = []
    async with app.test() as client:
        for i in range(50):
            (await client.get(f"/echo/{i}")).raise_for_status()

        async def work(start):
            for i in range(start, requests, concurrency):
                before = perf_counter()
                response = await client.get(f"/echo/{i}")
                if response.status_code != 200 or response.json() != {"number": i}:
                    raise RuntimeError("Unexpected response")
                timings.append(1000 * (perf_counter() - before))

        start = perf_counter()
        await asyncio.gather(*(work(i) for i in range(concurrency)))
        elapsed = perf_counter() - start
    return {
        "requests": len(timings),
        "concurrency": concurrency,
        "requests_per_second": round(requests / elapsed, 1),
        "p50_ms": round(median(timings), 3),
        "p95_ms": round(quantiles(timings, n=100, method="inclusive")[94], 3),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--requests", type=int, default=1000)
    parser.add_argument("--concurrency", type=int, default=10)
    args = parser.parse_args()
    if args.requests < 2 or not 1 <= args.concurrency <= args.requests:
        parser.error("Use at least two requests and a positive concurrency up to the request count")
    print(json.dumps(asyncio.run(run(args.requests, args.concurrency))))
