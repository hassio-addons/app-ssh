"""What the tests of Advanced SSH & Web Terminal need."""

import asyncio
import json
import os
import re
import subprocess
import time
from collections.abc import AsyncIterable, AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from pytest_homeassistant_app import App, AppDefaults


@dataclass
class Result:
    """How a command ended."""

    code: int
    output: str
    errors: str

    @property
    def ok(self) -> bool:
        """Return whether it worked."""
        return self.code == 0


async def wait_for_text(output: AsyncIterable[bytes], expected: str) -> str:
    """Return what a terminal shows, as soon as the expected text is there."""
    shown = ""
    try:
        async with asyncio.timeout(30):
            async for part in output:
                shown += part.decode(errors="replace")
                if re.search(expected, shown):
                    return shown
    except TimeoutError:
        pass
    pytest.fail(f"The terminal does not show {expected!r}, but this:\n{shown}")


async def type_in_web_terminal(app: App, text: str, expected: str) -> str:
    """Type a line in the terminal in Home Assistant, like `SSH.type`."""
    async with app.ingress.websocket("/ws", protocols=("tty",)) as websocket:
        size = {"AuthToken": "", "columns": 120, "rows": 40}
        await websocket.send_bytes(json.dumps(size).encode())
        await websocket.send_bytes(f"0{text}\r".encode())
        # The first byte tells what kind of message it is
        return await wait_for_text(
            (message.data[1:] async for message in websocket), expected
        )


def make_key(path: Path) -> Path:
    """Make an SSH key."""
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", path], check=True
    )
    return path


def sign_key(key: Path, authority: Path, user: str) -> None:
    """Make a certificate for a key, which `ssh` finds by itself."""
    subprocess.run(
        ["ssh-keygen", "-q", "-s", authority, "-I", user, "-n", user, f"{key}.pub"],
        check=True,
    )


@contextmanager
def ssh_agent(folder: Path, key: Path) -> Iterator[Path]:
    """Run an agent that has a key, and return its socket."""
    agent = folder / "agent"
    with subprocess.Popen(["ssh-agent", "-D", "-a", agent]) as process:
        try:
            while not agent.exists():
                assert process.poll() is None, "The agent stopped"
                time.sleep(0.05)
            environment = {"PATH": os.environ["PATH"], "SSH_AUTH_SOCK": str(agent)}
            subprocess.run(["ssh-add", "-q", key], env=environment, check=True)
            yield agent
        finally:
            process.terminate()


@dataclass
class SSH:
    """The `ssh` of a user, on another machine than the app."""

    app: App
    folder: Path
    key: Path | None
    user: str = "hassio"
    password: str | None = None
    agent: Path | None = None

    async def run(self, command: str, *arguments: str) -> Result:
        """Run a command in the app."""
        return await self.start("ssh", *arguments, "app", command)

    async def type(self, text: str, expected: str) -> str:
        """Type a line in a terminal, and return what is there after the answer."""
        async with self.open("ssh", "-tt", "app") as process:
            assert process.stdin
            assert process.stdout
            process.stdin.write(f"{text}\n".encode())
            return await wait_for_text(process.stdout, expected)

    async def start(self, program: str, *arguments: str, text: str = "") -> Result:
        """Run one of the programs of OpenSSH until it ends."""
        async with self.open(program, *arguments) as process, asyncio.timeout(60):
            output, errors = await process.communicate(text.encode())
        assert process.returncode is not None
        return Result(
            process.returncode,
            output.decode(errors="replace"),
            errors.decode(errors="replace"),
        )

    @asynccontextmanager
    async def open(
        self, program: str, *arguments: str
    ) -> AsyncIterator[asyncio.subprocess.Process]:
        """Run one of the programs of OpenSSH until the end of the block."""
        host, port = self.app.address(22)
        config = {
            "ConnectTimeout": "20",
            # The number of the port changes, and the key of the app should not
            "HostKeyAlias": "app",
            "HostName": host,
            "IdentitiesOnly": "yes",
            "IdentityFile": str(self.key) if self.key else "none",
            "NumberOfPasswordPrompts": "1",
            "Port": str(port),
            "StrictHostKeyChecking": "accept-new",
            "User": self.user,
            "UserKnownHostsFile": str(self.folder / "known_hosts"),
        }
        environment = {
            "HOME": str(self.folder),
            "PATH": os.environ["PATH"],
            "TERM": "xterm-256color",
        }
        if self.password is not None:
            # This is how `ssh` gets a password without a terminal
            ask = self.folder / "ask"
            ask.write_text('#!/bin/sh\necho "${PASSWORD}"\n')
            ask.chmod(0o700)
            environment |= {
                "PASSWORD": self.password,
                "SSH_ASKPASS": str(ask),
                "SSH_ASKPASS_REQUIRE": "force",
            }
        if self.agent:
            environment["SSH_AUTH_SOCK"] = str(self.agent)
        process = await asyncio.create_subprocess_exec(
            program,
            *("-F", "none"),
            *(f"-o{name}={value}" for name, value in config.items()),
            *arguments,
            env=environment,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            yield process
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()


@pytest.fixture(scope="session")
def key(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Return the SSH key of the user."""
    return make_key(tmp_path_factory.mktemp("key") / "id_ed25519")


@pytest.fixture
def app_defaults(key: Path) -> AppDefaults:
    """The app doesn't start if nobody can log in."""
    public = key.with_suffix(".pub").read_text().strip()
    return {"options": {"ssh": {"authorized_keys": [public]}}}


@pytest.fixture
def ssh(key: Path, tmp_path: Path) -> Callable[..., SSH]:
    """Return a function that gives the `ssh` of a user who has the key."""

    def ssh(app: App, **arguments: object) -> SSH:
        return SSH(app, tmp_path, **({"key": key} | arguments))  # type: ignore[arg-type]

    return ssh
