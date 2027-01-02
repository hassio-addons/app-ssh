"""Tests for Advanced SSH & Web Terminal."""

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import SSH, make_key, sign_key, ssh_agent, type_in_web_terminal
from pytest_homeassistant_app import App, StartApp, Supervisor
from pytest_homeassistant_app.basics import *

type Connect = Callable[..., SSH]

# The answer isn't in the command, which is also on the screen
WHO = 'echo "$(id -un)=$((40 + 2)) in $0"'
OLD_METHOD = "-oKexAlgorithms=ecdh-sha2-nistp256"


async def test_becomes_root(shared_app: App, ssh: Connect) -> None:
    """The user logs in with another name, but can do everything."""
    await ssh(shared_app).type(WHO, r"root=42 in -zsh")


async def test_web_terminal(shared_app: App) -> None:
    """The terminal in Home Assistant works without another login."""
    await type_in_web_terminal(shared_app, WHO, r"root=42 in zsh")


async def test_ha_command(shared_app: App, ssh: Connect) -> None:
    """Commands from a script work, like DOCS.md tells to run them."""
    result = await ssh(shared_app).run('bash -lc "ha core info"')
    assert result.ok, result.errors
    assert "version_latest:" in result.output


# Each of these has its own app, as OpenSSH blocks an address after some failures
@pytest.mark.parametrize(
    "login",
    [
        {"key": "other"},
        {"key": None, "password": ""},
        {"key": None, "password": "hassio"},
        {"user": "root"},
    ],
    ids=["other_key", "empty_password", "password", "other_user"],
)
async def test_refuses_others(
    app: App, ssh: Connect, tmp_path: Path, login: dict[str, Any]
) -> None:
    """Nobody else gets in, also not with a password if there is none."""
    if login.get("key"):
        login = {"key": make_key(tmp_path / "other")}
    result = await ssh(app, **login).run("id")
    assert not result.ok
    assert "Permission denied" in result.errors


async def test_is_strict_by_default(shared_app: App, ssh: Connect) -> None:
    """What lowers the security, is off until the user turns it on."""
    user = ssh(shared_app)
    old = await user.run("id", OLD_METHOD)
    assert "no matching key exchange method" in old.errors
    assert not (await user.start("ssh", "-W", "127.0.0.1:22", "app")).ok
    assert not (
        await user.run("id", "-oExitOnForwardFailure=yes", "-R18000:[::1]:1")
    ).ok
    assert not (await user.start("sftp", "app", text="ls /\n")).ok


async def test_folders(shared_app: App) -> None:
    """All folders are in the home folder, and the old names still work."""
    await shared_app.run("sh", "-c", "echo mine > /homeassistant/test.yaml")
    for path in ("/root/homeassistant", "/root/config", "/config"):
        assert await shared_app.read_file(f"{path}/test.yaml") == "mine\n"
    for old, new in (("addons", "local_apps"), ("addon_configs", "app_configs")):
        for folder in ("", "/root"):
            found = await shared_app.run("readlink", "-f", f"{folder}/{old}")
            assert found.strip() == f"/{new}"


@pytest.mark.parametrize("command", ["reboot", "shutdown"])
async def test_host(
    shared_app: App, ssh: Connect, supervisor: Supervisor, command: str
) -> None:
    """These do something with the machine, instead of with the app."""
    # This also skips the test in a real Home Assistant, as that would really do it
    await supervisor.respond(f"POST /host/{command}", {})
    async with asyncio.TaskGroup() as group:
        group.create_task(supervisor.wait_for_request("POST", f"/host/{command}"))
        group.create_task(ssh(shared_app).type(f"{command}; {WHO}", r"root=42 in -zsh"))


@pytest.mark.app(
    options={"ssh": {"username": "Me", "password": "s3cret: $1", "authorized_keys": []}}
)
async def test_password(app: App, ssh: Connect) -> None:
    """A user can have a password, and the name is always in lower case."""
    assert (await ssh(app, user="me", key=None, password="s3cret: $1").run("id")).ok
    assert not (await ssh(app, user="me", key=None, password="s3cret:").run("id")).ok
    assert not (await ssh(app, user="me").run("id")).ok


async def test_certificates(start_app: StartApp, ssh: Connect, tmp_path: Path) -> None:
    """Who has a certificate for this user, can log in with it."""
    authority = make_key(tmp_path / "authority")
    public = authority.with_suffix(".pub").read_text()
    app = await start_app(
        options={"ssh": {"authorized_keys": [], "trusted_user_ca_keys": [public]}}
    )
    await app.wait_until_ready()

    for name, works in (("hassio", True), ("other", False)):
        key = make_key(tmp_path / name)
        sign_key(key, authority, name)
        assert (await ssh(app, key=key).run("id")).ok is works


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"ssh": {"authorized_keys": []}}, "set either an SSH password"),
        ({"ssh": {"sftp": True}}, 'change "ssh.username" to "root"'),
        ({"ssh": {"trusted_user_ca_keys": ["no"]}}, "No valid public keys found"),
        ({"init_commands": ["false"]}, "Failed executing init command: false"),
    ],
    ids=["login", "sftp", "certificates", "init_commands"],
)
async def test_does_not_start(
    start_app: StartApp, options: dict[str, Any], message: str
) -> None:
    """The app tells what is wrong with the options."""
    app = await start_app(options=options)
    assert await app.wait_for_exit() != 0
    assert message in await app.logs()


@pytest.mark.app(options={"ssh": {"username": "root", "sftp": True}})
async def test_sftp(app: App, ssh: Connect, tmp_path: Path) -> None:
    """The user can copy files to and from Home Assistant."""
    (tmp_path / "test.yaml").write_text("mine\n")
    text = f"put {tmp_path}/test.yaml /config/\nget /config/test.yaml {tmp_path}/back\n"
    result = await ssh(app, user="root").start("sftp", "-b-", "app", text=text)
    assert result.ok, result.errors
    assert (tmp_path / "back").read_text() == "mine\n"


@pytest.mark.app(
    options={
        "ssh": {
            "allow_agent_forwarding": True,
            "allow_remote_port_forwarding": True,
            "allow_tcp_forwarding": True,
            "compatibility_mode": True,
        }
    }
)
async def test_less_strict(app: App, ssh: Connect, key: Path, tmp_path: Path) -> None:
    """Everything that is off by default, works when it's on."""
    user = ssh(app)
    assert (await user.run("id", OLD_METHOD)).ok

    # The app also listens on 22 itself, as it's the default port
    banner = await user.start("ssh", "-W", "127.0.0.1:22", "app")
    assert banner.output.startswith("SSH-2.0-")

    # Others on the network can use it, instead of only the app itself
    found = await user.run("ss -Hltn sport = :18000", "-R0.0.0.0:18000:127.0.0.1:1")
    assert "0.0.0.0:18000" in found.output

    with ssh_agent(tmp_path, key) as agent:
        found = await ssh(app, agent=agent).run("ssh-add -L", "-A")
    assert found.output.split()[1] == key.with_suffix(".pub").read_text().split()[1]


@pytest.mark.app(options={"share_sessions": True, "ssh": {"username": "root"}})
async def test_shares_sessions(app: App, ssh: Connect) -> None:
    """The user can go on with SSH where they were in Home Assistant."""
    await type_in_web_terminal(app, WHO, r"root=42 in zsh")
    user = ssh(app, user="root")
    await user.type("echo $((50 + 5))", r"(?s)root=42 in zsh.*55")

    # A command from a script has no terminal to share
    result = await user.run('bash -lc "ha core info"')
    assert result.ok, result.errors
    assert "version_latest:" in result.output


@pytest.mark.parametrize("share", [False, True], ids=["own_session", "shared_session"])
async def test_bash(start_app: StartApp, ssh: Connect, *, share: bool) -> None:
    """Those who don't like ZSH, get Bash everywhere."""
    app = await start_app(options={"zsh": False, "share_sessions": share})
    await app.wait_until_ready()
    await type_in_web_terminal(app, WHO, r"root=42 in bash")
    # Without a shared session, it's the login shell of the user, which has a dash
    shell = "bash" if share else "-bash"
    await ssh(app).type(WHO, rf"root=42 in {shell}")


@pytest.mark.parametrize("level", ["debug", "trace"])
async def test_debug(start_app: StartApp, ssh: Connect, level: str) -> None:
    """Looking for a problem doesn't cause another one."""
    app = await start_app(options={"log_level": level})
    await app.wait_until_ready()
    assert not (await ssh(app, key=None, password="wrong").run("id")).ok
    for _ in range(2):
        result = await ssh(app).run("id")
        assert result.ok, result.errors
    assert "debug1: " in await app.logs()


@pytest.mark.app(
    options={
        "packages": ["this-does-not-exist", "figlet"],
        "init_commands": [
            "for name in a b; do\n  touch /tmp/${name}\ndone",
            "figlet -v",
        ],
    }
)
async def test_customizes_the_app(app: App) -> None:
    """Users can add packages and commands, and a mistake in one isn't the end."""
    await app.run("ls", "/tmp/a", "/tmp/b")
    logs = await app.logs()
    assert "Failed installing package this-does-not-exist" in logs
    assert "FIGlet" in logs


@pytest.mark.app(
    options={"packages": ["figlet"]}, env={"https_proxy": "http://127.0.0.1:9"}
)
async def test_works_without_internet(app: App, ssh: Connect) -> None:
    """The user can still log in to find out what is wrong with the network."""
    assert "in the background once it is" in await app.logs()
    assert (await ssh(app).run("id")).ok


@pytest.mark.app(
    options={"ssh": {"username": "", "authorized_keys": []}}, ports={"22/tcp": None}
)
async def test_without_ssh(app: App) -> None:
    """Those who only use it in Home Assistant, don't need to set up a login."""
    await type_in_web_terminal(app, WHO, r"root=42 in zsh")
    assert "sshd" not in await app.run("ps", "-e")


@pytest.mark.app(options={"legacy_paths": False})
async def test_without_the_old_folders(app: App) -> None:
    """The user can get rid of the old names."""
    for folder in ("/", "/root"):
        found = (await app.run("ls", folder)).split()
        assert "homeassistant" in found
        assert not {"config", "addons", "addon_configs"} & set(found)


async def test_keeps_what_the_user_did(app: App, ssh: Connect) -> None:
    """History, settings and keys are still there after a restart."""
    user = ssh(app)
    await user.type(
        f"git config --global user.name Me; echo Host nas > ~/.ssh/config; {WHO}",
        "root=42",
    )
    await app.restart()
    # This also checks that the app still has the same key, like the SSH client does
    await user.type(
        "git config user.name; cat ~/.ssh/config; history",
        r"(?s)Me\b.*Host nas.*git config --global",
    )


async def test_clients_are_ready(
    start_app: StartApp, ssh: Connect, supervisor: Supervisor
) -> None:
    """The user doesn't need a password for the broker and database."""
    await supervisor.start_service("mqtt")
    await supervisor.start_service("mysql")
    app = await start_app(options={"ssh": {"username": "root"}})
    await app.wait_until_ready()
    user = ssh(app, user="root")
    result = await user.run(
        "mosquitto_pub -t a -m hello -r && mosquitto_sub -t a -C 1 -W 10"
    )
    assert result.output == "hello\n", result.errors
    result = await user.run("mariadb -N -e 'SELECT 40 + 2'")
    assert result.output == "42\n", result.errors
