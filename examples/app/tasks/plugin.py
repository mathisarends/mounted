from mounted import Plugin, Service

from .application import TaskService
from .presentation import TasksHTTP


class Tasks(Plugin):
    services = (Service(TaskService, scope="call"),)
    plugins = (TasksHTTP(),)
