"""Run via uv run mounted dev examples.app.with_rpc:app."""

from mounted.rpc import RPC

from .identity import Actor, LoginRequired, verify
from .main import create_app
from .tasks.rpc import TasksRPC

app = create_app(
    extra_plugins=[
        RPC("/rpc", identity=Actor, verify=verify, denied=LoginRequired),
        TasksRPC(),
    ]
)
