"""First-time provisioning for the DAoC profile stack supported by setup-profile-server.py."""
import shlex
import subprocess

from orchestrator import servers

SCRIPT = "tools/setup-profile-server.py"
IMAGE = "daoc-profile:task5"
BUILD_SCRIPT = "tools/build-profile-server.py"
SNAPSHOT_SEARCH = 'for f in .local/baseline/*/snapshot.json; do test -f "$f" && dirname "$f"; done; true'


def sources_for(root, target, machines):
    peers = [servers.LocalShell(root)] if isinstance(target, servers.SshShell) else []
    for machine in machines:
        if isinstance(machine, dict) and machine.get("execution_mode") == "ssh":
            peer = servers.shell_for(root, machine)
            if isinstance(peer, servers.SshShell) and peer != target and peer not in peers:
                peers.append(peer)
    return peers


def readiness(target, sources):
    """Check availability only; setup validates snapshot contents and existing data again."""
    snapshot = False
    image = False
    unreachable = False
    for source in [target, *sources]:
        code, output, timed_out = source.run(SNAPSHOT_SEARCH, ".", 20)
        if timed_out or code:
            unreachable = True
        elif output.strip():
            snapshot = True
        code, _, timed_out = source.run(f"docker image inspect {IMAGE} >/dev/null", ".", 20)
        if timed_out or code == 255:
            unreachable = True
        elif code == 0:
            image = True
    buildable = False
    if not image:
        code, _, timed_out = target.run(f"python3 {BUILD_SCRIPT} --check", ".", 120)
        buildable = not timed_out and code == 0
    return {"snapshot": snapshot, "image": image, "buildable": buildable, "unreachable": unreachable}


def supported(server):
    return (server.get("setup_script") == SCRIPT and server.get("dir") == "server"
            and server.get("file") == "compose.profile.yml")


def checked(shell, command, timeout=60):
    code, output, timed_out = shell.run(command, ".", timeout)
    if timed_out or code:
        raise RuntimeError("Operation timed out." if timed_out else output.strip()[-700:] or "Operation failed.")
    return output.strip()


def command_for(shell, command):
    root = servers._shell_root(shell)
    if isinstance(shell, servers.SshShell):
        return shlex.join(["ssh", "-o", "BatchMode=yes", "--", shell.target, shell.command(command, root)])
    return f"cd {shlex.quote(root)} && {command}"


def transfer(source, read, target, write):
    pipeline = command_for(source, read) + " | " + command_for(target, write)
    subprocess.run(["/bin/bash", "-o", "pipefail", "-c", pipeline], env=servers._local_env(),
                   check=True, timeout=1800)


def provision(server, target, sources, say=print):
    if not supported(server):
        raise ValueError("This server has no supported setup script.")
    if not servers.ensure_docker(target, say):
        raise RuntimeError("Docker could not start.")
    if servers.status(server, target)["state"] == "running":
        return
    checked(target, "umask 077 && mkdir -p .local && mkdir .local/profile-setup.lock")
    try:
        # A restore is only appropriate for a brand new stack. Fail closed if Docker can't answer.
        volumes = checked(target, "docker volume ls --format '{{.Name}}'")
        names = checked(target, "docker ps -a --format '{{.Names}}'")
        if ("daoc-two-faction_db-data" in volumes.splitlines()
                or {"daoc-two-faction-db", "daoc-two-faction-server"}.intersection(names.splitlines())):
            raise RuntimeError("Existing profile containers or data found. Setup stopped to preserve them.")
        checked(target, "test ! -e .local/staging/daoc-two-faction || { echo 'Existing staging data found.'; exit 1; }")
        snapshot = None
        for source in [target, *sources]:
            code, output, _ = source.run(
                SNAPSHOT_SEARCH, ".", 20)
            if code or not output.strip():
                continue
            candidate = max(output.strip().splitlines())
            path = shlex.quote(candidate)
            if source is target:
                snapshot = path
            else:
                say("Copying the baseline snapshot over SSH.", flush=True)
                snapshot = ".local/profile-setup.lock/snapshot"
                checked(target, f"mkdir -m 700 {snapshot}")
                for filename in ("snapshot.json", "baseline.sql.gz"):
                    transfer(source, f"cat {path}/{filename}", target, f"umask 077 && cat > {snapshot}/{filename}")
            break
        if not snapshot:
            raise RuntimeError("No baseline snapshot found on the selected computer or its configured peers.")
        args = f"python3 {SCRIPT} --snapshot {snapshot}"
        checked(target, args + " --check", 300)
        if target.run(f"docker image inspect {IMAGE} >/dev/null", ".", 30)[0]:
            for source in sources:
                if source.run(f"docker image inspect {IMAGE} >/dev/null", ".", 30)[0] == 0:
                    say("Copying the profile server image over SSH.", flush=True)
                    transfer(source, f"docker image save {IMAGE}", target, "docker image load")
                    break
            else:
                say("Building the server from the project's locked source. Docker will download the required base images.", flush=True)
                build_source = ".local/profile-setup.lock/source"
                checked(target, f"python3 {BUILD_SCRIPT} prepare {build_source}", 300)
                checked(target, f"python3 {BUILD_SCRIPT} build {build_source} --tag {IMAGE}", 3600)
        say("Restoring the validated baseline and starting the profile server.", flush=True)
        checked(target, args, 1800)
        if servers.status(server, target)["state"] != "running":
            raise RuntimeError("Setup finished but the profile server is not healthy.")
    finally:
        checked(target, "rm -rf .local/profile-setup.lock")
