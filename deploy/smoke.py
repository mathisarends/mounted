"""Exercise the local Notes image with disposable credentials and database."""

import argparse
import os
import secrets
import shutil
import socket
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep, time

import httpx2
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from mounted.sdk import generate


def typescript(directory, http, token):
    response = http.get("/openapi.json")
    response.raise_for_status()
    source = directory / "notes.ts"
    source.write_text(
        generate(response.json(), "typescript")
        + """
declare const process: { env: { URL: string, TOKEN: string } }
async function check() {
  const client = new Client(process.env.URL, process.env.TOKEN)
  const page = await client.page({title: "Deploy", sort: "-title", limit: 1})
  if (page.total !== 1) throw Error("Unexpected page size")
  const note = await client.get({note_id: page.items[0].id})
  if (note.text !== "OK" || note.title !== "Deployment") throw Error("Note mismatch")
  console.log("Generated TypeScript client read the note from PostgreSQL")
}
check()
""",
        encoding="utf-8",
    )
    subprocess.run(
        [
            shutil.which("npx"),
            "--yes",
            "--package",
            "typescript@5.9.3",
            "tsc",
            "--strict",
            "--target",
            "ES2022",
            "--module",
            "commonjs",
            str(source),
        ],
        check=True,
        timeout=100,
    )
    subprocess.run(
        ["node", str(source.with_suffix(".js"))],
        check=True,
        timeout=15,
        env=dict(os.environ, URL=str(http.base_url), TOKEN=token),
    )


def check(client, token):
    response = client.get("/health/ready")
    response.raise_for_status()
    assert response.json() == {"status": "ok"}
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-request-id"]
    assert client.get("/docs").status_code == 404
    assert client.get("/notes").status_code == 401
    assert client.get("/notes", headers={"Host": "invalid.example"}).status_code == 400
    client.headers["Authorization"] = "Bearer " + token
    response = client.post("/notes", json={"title": "Deployment", "text": "OK"})
    response.raise_for_status()
    assert response.status_code == 201
    assert client.get(response.headers["location"]).json() == response.json()
    for _ in range(40):
        activity = client.get("/activity")
        activity.raise_for_status()
        if activity.json() == {"created": 1}:
            print("Readiness, access controls, create, read and background job passed")
            return
        sleep(0.25)
    raise RuntimeError("Activity job did not finish")


def run(directory, *, with_typescript):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = directory / "public.pem"
    public.write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    public.chmod(0o644)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    project = "mounted-smoke-" + secrets.token_hex(6)
    env = dict(
        os.environ,
        POSTGRES_PASSWORD=secrets.token_hex(24),
        NOTES_DB_PASSWORD=secrets.token_hex(24),
        MOUNTED_PUBLIC_KEY_FILE=public.as_posix(),
        MOUNTED_PORT=str(port),
        MOUNTED_ISSUER="smoke",
        MOUNTED_AUDIENCE="notes",
        MOUNTED_ALLOWED_HOSTS='["127.0.0.1"]',
        MOUNTED_RATE_BURST="60",
        MOUNTED_RATE_PER_SECOND="10",
        MOUNTED_MAX_BODY="1048576",
    )

    def compose(*args):
        return subprocess.run(
            ["docker", "compose", "-f", "compose.yaml", "-p", project, *args],
            env=env,
            check=True,
            timeout=180,
        )

    try:
        compose("up", "--no-build", "--wait", "--wait-timeout", "120")
        token = jwt.encode(
            {
                "iss": "smoke",
                "aud": "notes",
                "sub": "alice",
                "exp": int(time()) + 180,
                "scope": "notes:read notes:write",
            },
            key,
            algorithm="RS256",
        )
        with httpx2.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
            check(client, token)
            if with_typescript:
                typescript(directory, client, token)
    except Exception:
        compose("logs", "--tail", "30", "api", "migrate")
        raise
    finally:
        compose("down", "--volumes")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--typescript", action="store_true")
    with TemporaryDirectory() as folder:
        run(Path(folder), with_typescript=parser.parse_args().typescript)
