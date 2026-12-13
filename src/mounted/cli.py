"""The mounted command line. Only dev enters the ASGI lifespan."""

import argparse
import importlib
import io
import json
import math
import sys
from contextlib import redirect_stdout
from pathlib import Path

from .app import App
from .graph import BuildError
from .inspection import inspect_app


def _target(value: str) -> tuple[str, str]:
    module, _, attribute = value.partition(":")
    if not all(part.isidentifier() for part in module.split(".")) or not attribute.isidentifier():
        raise argparse.ArgumentTypeError("expected module:app")
    return module, attribute


def _arguments(argv):
    parser = argparse.ArgumentParser(prog="mounted")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("dev", "check", "inspect", "export", "sdk"):
        sub = commands.add_parser(command)
        sub.add_argument("target", type=_target, metavar="module:app")
        if command == "check":
            sub.add_argument("--json", action="store_true")
        if command == "sdk":
            sub.add_argument("--language", choices=["python", "typescript"], required=True)
            sub.add_argument("--output", type=Path)
        if command == "inspect":
            sub.add_argument("name", nargs="?")
        if command == "dev":
            sub.add_argument("--host", default="127.0.0.1")
            sub.add_argument("--port", type=int, default=8000)
    rpc = commands.add_parser("rpc")
    rpc.add_argument("target", type=_target, metavar="module:app")
    rpc.add_argument("--path")
    rpc.add_argument("--schema", type=Path)
    rpc.add_argument("--typescript", type=Path)
    rpc.add_argument("--client-name", default="RpcClient")
    rpc.add_argument("--check", action="store_true")
    database = commands.add_parser("db")
    database.add_argument("target", type=_target, metavar="module:app")
    actions = database.add_subparsers(dest="action", required=True)
    actions.add_parser("upgrade").add_argument("revision", nargs="?", default="head")
    actions.add_parser("downgrade").add_argument("revision")
    for action in ("current", "history", "check"):
        actions.add_parser(action)
    revision = actions.add_parser("revision")
    revision.add_argument("-m", "--message", required=True)
    revision.add_argument("--autogenerate", action="store_true")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _arguments(argv)
    module, attribute = args.target
    sys.path.insert(0, str(Path.cwd()))
    try:
        # Keep import-time output out of an exported JSON document.
        with redirect_stdout(io.StringIO()):
            app = getattr(importlib.import_module(module), attribute)
            if not isinstance(app, App):
                raise TypeError("Expected a Mounted application")
            plan = app.build()
            if args.command == "check" and args.json:
                result = json.dumps(
                    {
                        "ok": True,
                        "handlers": len(plan.handlers),
                        "providers": len(plan.providers),
                        "plugins": len(plan.plugins),
                    }
                )
            elif args.command == "inspect":
                result = inspect_app(app, args.name)
            elif args.command == "export":
                result = json.dumps(app.openapi(), sort_keys=True, indent=2, allow_nan=False)
            elif args.command == "rpc":
                from .rpc.contract import generate

                spec = app.openrpc(path=args.path)
                result = json.dumps(spec, sort_keys=True, indent=2, allow_nan=False) + "\n"
                outputs = {}
                if args.schema:
                    outputs[args.schema] = result
                if args.typescript:
                    outputs[args.typescript] = generate(spec, args.client_name)
            elif args.command == "sdk":
                from .sdk import generate

                result = generate(app.openapi(), args.language)
            else:
                result = "OK"
        if args.command == "rpc":
            if not outputs:
                print(result, end="")
            for path, content in outputs.items():
                if args.check:
                    if not path.is_file() or path.read_text(encoding="utf-8") != content:
                        print(f"Generated file is stale: {path}", file=sys.stderr)
                        return 1
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(content, encoding="utf-8", newline="\n")
        elif args.command == "db":
            import asyncio

            from .migrations import run_command

            asyncio.run(run_command(plan, args))
        elif args.command == "dev":
            import uvicorn

            uvicorn.run(
                app,
                host=args.host,
                port=args.port,
                lifespan="on",
                # Open streams and sockets would otherwise block the shutdown forever.
                timeout_graceful_shutdown=math.ceil(app.shutdown_timeout),
            )
        elif args.command == "sdk" and args.output:
            args.output.write_text(result, encoding="utf-8", newline="\n")
        else:
            print(result)
        return 0
    except BuildError as exc:
        diagnostic = {
            "code": exc.code,
            "owner": exc.owner,
            "location": exc.location,
            "message": str(exc),
            "repair": exc.repair,
        }
    except Exception as exc:
        diagnostic = {
            "code": "application",
            "owner": module,
            "message": f"Mounted {args.command} failed for {module}:{attribute} ({type(exc).__name__})",
            "repair": "Check the import target and configuration",
        }
    finally:
        sys.path.pop(0)
    print(
        json.dumps(diagnostic) if getattr(args, "json", False) else diagnostic["message"],
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
