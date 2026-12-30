# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""One Django installation. Receive scenario operations over private pipes."""

import importlib
import json
import logging
import os
import socket
import sys
import threading
from datetime import datetime
from io import StringIO
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

import django
import time_machine
from django.conf import settings
from django.core.management import call_command
from django.core.wsgi import get_wsgi_application
from django.test.utils import setup_test_environment


def restrict(event, args):
    if event == "socket.connect":
        sock, addr = args
        if sock.family != socket.AF_UNIX and addr[0] != "127.0.0.1":
            raise RuntimeError("External connection blocked")
    if event == "socket.getaddrinfo" and args[0] not in (
        "127.0.0.1",
        "localhost",
        None,
    ):
        raise RuntimeError("External DNS blocked")


class Server(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class Quiet(WSGIRequestHandler):
    def log_message(self, *args):
        pass


def command(name, *args, **kwargs):
    output = StringIO()
    try:
        call_command(name, *args, stdout=output, **kwargs)
    except Exception as exc:
        print(name, type(exc).__name__, file=sys.stderr)
        raise
    return output.getvalue()


def main():
    sys.addaudithook(restrict)
    if not __debug__:
        raise RuntimeError("Integration checks require Python assertions")
    django.setup()
    if sys.argv[1:] == ["migrate"]:
        command("migrate", interactive=False, verbosity=0)
        if os.environ["SIDE"] == "website":
            command("sync_packages")
        return
    side = importlib.import_module(os.environ["SIDE"])
    side.defaults(previous=os.environ["PREVIOUS"] == "1")
    logging.basicConfig(format="%(name)s %(levelname)s", force=True)
    setup_test_environment()
    settings.EMAIL_BACKEND = "django.core.mail.backends.filebased.EmailBackend"
    app = get_wsgi_application()
    server = make_server("127.0.0.1", 0, app, Server, Quiet)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print("RESULT", server.server_port, flush=True)
    with time_machine.travel(
        datetime.fromisoformat(os.environ["START"]), tick=False
    ) as clock:
        for line in sys.stdin:
            stamp, action, args = json.loads(line)
            clock.move_to(datetime.fromisoformat(stamp))
            if action == "connect":
                result = side.connect(*args)
            elif action == "tick":
                result = None
            elif action == "command":
                result = command(*args)
            else:
                result = getattr(side, action)(*args)
            print("RESULT", json.dumps(result, default=str), flush=True)


if __name__ == "__main__":
    main()
