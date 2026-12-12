"""The mounted command line. Only dev enters the ASGI lifespan."""

import argparse
import importlib
import io
import json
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
            elif args.command == "sdk":
                from .sdk import generate

                result = generate(app.openapi(), args.language)
            else:
                result = "OK"
        if args.command == "dev":
            import uvicorn

            uvicorn.run(app, host=args.host, port=args.port, lifespan="on")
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
