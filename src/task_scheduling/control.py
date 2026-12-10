import argparse
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import warnings


class ControlError(ValueError):
    pass


def registry(name: str = "pygpu-scheduling") -> Path:
    directory = Path("/tmp") / f"{name}-{os.getuid()}"
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError(f"Expected a private directory owned by the current user: {directory}")
    return directory


def instance_id(root: Path) -> str:
    return hashlib.sha256(os.fsencode(root.resolve())).hexdigest()[:16]


@contextmanager
def control_socket(root: Path):
    with ExitStack() as stack:
        try:
            path = registry() / instance_id(root)
            server = stack.enter_context(socket.socket(socket.AF_UNIX))
            path.unlink(missing_ok=True)
            server.bind(str(path))
            stack.callback(path.unlink, missing_ok=True)
            server.listen()
            server.setblocking(False)
        except OSError as error:
            warnings.warn(f"Runtime control unavailable: {error}", RuntimeWarning)
            server = None
        yield server


def serve(server, handle):
    for _ in range(16):
        try:
            client, _ = server.accept()
        except BlockingIOError:
            break
        with client:
            client.settimeout(0.25)
            try:
                with client.makefile("rb") as source:
                    request = json.loads(source.readline(1024))
                if not isinstance(request, dict):
                    raise ValueError("Expected a command object")
            except (ValueError, OSError, RecursionError) as error:
                reply = {"error": str(error)}
            else:
                try:
                    reply = handle(request)
                except ControlError as error:
                    reply = {"error": str(error)}
            try:
                client.sendall(json.dumps(reply).encode())
            except OSError:
                pass


def query(path, request):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(5)
        client.connect(str(path))
        client.sendall(json.dumps(request).encode() + b"\n")
        if request["command"] in ("resize", "ban"):
            client.settimeout(None)
        with client.makefile("rb") as source:
            result = json.load(source)
    if "error" in result:
        raise ValueError(result["error"])
    return result


def main():
    parser = argparse.ArgumentParser(prog="pygpu-scheduling")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    commands.add_parser("status").add_argument("instance")
    resize = commands.add_parser("resize")
    resize.add_argument("instance")
    resize.add_argument("target", type=int)
    ban = commands.add_parser("ban")
    ban.add_argument("instance")
    ban.add_argument("device")
    for command in (ban, resize):
        command.add_argument("--mode", choices=("smooth", "force"), default="smooth")
    unban = commands.add_parser("unban")
    unban.add_argument("instance")
    device = unban.add_mutually_exclusive_group(required=True)
    device.add_argument("device", nargs="?")
    device.add_argument("--all", action="store_true")
    args = parser.parse_args()
    try:
        directory = registry()
        if args.command == "list":
            print("ID                LABEL  RUNNING  TARGET  STATE  RUN DIRECTORY")
            for path in sorted(directory.iterdir()):
                try:
                    row = query(path, {"command": "status"})
                except (FileNotFoundError, ConnectionRefusedError):
                    continue
                except TimeoutError:
                    print(f"{path.name}  busy")
                    continue
                print(f"{path.name}  {row['label']}  {row['running']}  {row['target']}  {row['state']}  {row['root']}")
        else:
            identifier = args.instance
            if not re.fullmatch("[0-9a-f]{16}", identifier):
                identifier = instance_id(Path(identifier))
            request = vars(args).copy()
            del request["instance"]
            result = query(directory / identifier, request)
            print(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
