"""nixconvoy's test suite (nix/tests.nix), run against the built package,
the switch-guard cores it carries included - or from the source tree, on
a host with git, mergiraf and jq (`python3 tests/switch_test.py`: src/ goes
first on the path, the cores are a nix build of the crate, its own tests
skipped):

- the switch step end to end against a fake target: the real
  nixconvoy-switch binary decides, the switch module's effects loop
  performs, and every ssh call lands in fake_target.py, which plays the
  confirmed-switch helper, systemd-run and nix-env on a JSON state file;
- the batch's die() gate, the targets and nixconvoy.toml, the eval memo's
  entries, the provenance records and the drift classification other deploys
  read from them, and the real on-target switch guard;
- on scratch git repos: which targets a change reaches, nixconvoy-plan's
  rebase and union cores, pull, close, prune and undeploy, the deploy's
  announcements and records, submodules, open/review/land and the Claude
  Code hooks, and init.

Each section runs in a process of its own, as many at once as there are
cores.  The suite's own progress goes to stderr, each line prefixed by
its section; what nixconvoy prints is swallowed unless a case captures
it or its section fails (run_section)."""

from __future__ import annotations

import atexit
import collections
import contextlib
import functools
import getpass
import hashlib
import io
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import types
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, NamedTuple
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))  # the source tree, over an installed package

from nixconvoy import (
    checkout,
    cli,
    commands,
    config,
    deploy,
    guard,
    hooks,
    init,
    lanes,
    memo,
    names,
    proc,
    review,
    strings,
    switch,
    targets,
    term,
)
from nixconvoy.union import UnionQueries
from nixconvoy.wire import (
    Context,
    DriftOutcome,
    DriftParams,
    Lane,
    Ran,
    RemoveWorktree,
    RepoNames,
    UnionOutcome,
    UnionParams,
)

PROGRESS = sys.stderr

OLD, NEW = "/nix/store/old-system", "/nix/store/new-system"
KIT = "/nix/store/new-kit"
# The helper's rollback exit when the confirm landed after all.
ALREADY_CONFIRMED = 3

BRANCH, BASE, LANDED = "work/haswell-wsl/2", "a" * 40, "b" * 40
ME = ("haswell-wsl", "/home/blu/projects/homelab3")
NAMES = RepoNames("origin", "main")
OTHER = ("haswell-wsl", "/home/blu/projects/homelab2")
LISTED = {"main", BRANCH, "work/haswell-wsl/3", "work/chikuwa/1"}


def provenance_line(top: str, *, by: tuple[str, str] = OTHER,
                 pending: tuple[str, str | None] | None = (BRANCH, BASE), announce: str = "",
                 others: tuple[str, ...] = ("work/chikuwa/1",), at: float = 1e6,
                 key: str = "") -> str:
    own = pending[0] if pending else BRANCH
    doc = switch.provenance_doc(
        union="u" * 40, main="m" * 40, branches={b: "c" * 40 for b in others},
        own=own, head="h" * 40, base=pending[1] if pending else "h" * 40,
        snap="s" * 40 if pending else "", announce=announce, at=at, machine=by[0], checkout=by[1],
        pid=4242, key=key)
    return proc.dump_json({**doc, "toplevel": top})


PROVENANCE = provenance_line(NEW)


def say(line: str) -> None:
    PROGRESS.write(line + "\n")  # one write: no splicing with another thread's lines
    PROGRESS.flush()


def cores() -> int:
    """The cores this process may run on."""
    return len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1


def machine_load() -> str:
    """The machine's load averages against the cores this process may run
    on: how starved a run that failed on a deadline was."""
    try:
        return "load {:.1f} {:.1f} {:.1f} on {} cores".format(*os.getloadavg(), cores())
    except OSError:
        return "load unknown"


def at_work() -> str:
    """This process's threads and its run() children in flight."""
    return f"threads: {[x.name for x in threading.enumerate()]}; run() children: {len(proc.CHILDREN)}"


def remove_tree(d: Path, tell: Callable[[str], None] = say) -> None:
    """rmtree, a failure told (`tell`) with what is left in `d` and every
    process still at work there (its cwd, an open file or an argument under
    `d`): what a removal raced, shown only while it is there."""
    try:
        shutil.rmtree(d)
    except OSError as e:
        tell(f"removal of {d} failed: {e}")
        for left in sorted(d.rglob("*")):
            tell(f"  left: {left}")
        for pp in Path("/proc").iterdir():
            if not pp.name.isdigit() or int(pp.name) == os.getpid():
                continue
            try:
                cmd = (pp / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
                cwd = str((pp / "cwd").readlink())
                fds = [str(f.readlink()) for f in (pp / "fd").iterdir()]
                stat = (pp / "stat").read_text().rpartition(")")[2].split()
            except OSError:
                continue  # gone meanwhile, or not ours to read
            hits = [x for x in (cwd, *fds) if x.startswith(str(d))]
            if hits or str(d) in cmd:
                tell(f"  process {pp.name} (state {stat[0]}, parent {stat[1]}, session {stat[3]}): "
                     f"{cmd.strip()[:200]} | cwd {cwd} | in {d}: {hits[:6]}")
        tell(f"  {at_work()}")
        raise


@contextlib.contextmanager
def scratch_dir() -> Iterator[Path]:
    """A temporary directory for a case's scratch repositories, removed
    after it (remove_tree)."""
    d = Path(tempfile.mkdtemp())
    try:
        yield d
    finally:
        remove_tree(d)


def printed(f: Callable[[], object]) -> str:
    """What `f` prints to stdout."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        f()
    return out.getvalue()


def warned(f: Callable[[], object]) -> str:
    """What `f` prints to stderr."""
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        f()
    return err.getvalue()


class Terminal(io.StringIO):
    """A terminal for term.start() to take, as stdout and stderr both."""

    encoding = "utf-8"

    def isatty(self) -> bool:
        return True

    def screen(self) -> list[str]:
        """What it shows of what was written: term's cursor moves and
        erasures performed, its colors dropped."""
        lines: list[list[str]] = [[]]
        row = col = 0
        for count, code, char in re.findall(r"\033\[([\d;?]*)([A-Za-z])|([\s\S])", self.getvalue()):
            if code == "A":
                row -= int(count)
            elif code == "K":
                del lines[row][col:]
            elif char == "\r":
                col = 0
            elif char == "\n":
                row, col = row + 1, 0
                lines += [[] for _ in range(row + 1 - len(lines))]
            elif char:
                lines[row][col:col + 1] = [char]
                col += 1
        shown = ["".join(ln) for ln in lines]
        while shown and not shown[-1]:
            del shown[-1]
        return shown


@contextlib.contextmanager
def on_terminal() -> Iterator[Terminal]:
    """The block's run as on a terminal (term.LIVE), which is yielded."""
    tty = Terminal()
    with contextlib.redirect_stdout(tty), contextlib.redirect_stderr(tty):
        term.start()
        try:
            yield tty
        finally:
            term.stop()
            term.LIVE = False


def check(what: object) -> None:
    assert what


def load(path: Path) -> dict[str, object]:
    state = proc.load_json(path.read_text())
    assert isinstance(state, dict)
    return {str(k): v for k, v in state.items()}


class Clock:
    """Each reading a second after the last: verification rounds advance
    without sleeping."""

    def __init__(self) -> None:
        self.ms = 0

    def __call__(self) -> int:
        self.ms += 1000
        return self.ms


def scenario(name: str, *, helper: bool = True, check_ok: bool = True, activate_rc: int = 0,
             running: str = OLD, rollback_to: str = OLD, check_killed: bool = False,
             confirm_rc: int = 0, rollback_rc: int = 0,
             nixconvoy_switch: str = "", controller: tuple[str, ...] = (),
             custom: config.CustomSwitch | None = None) -> tuple[str | None, dict[str, object]]:
    """Run one switch; (the die message or None, the target's final state)."""
    state_file = Path(os.environ["FAKE_TARGET_STATE"])
    state_file.write_text(proc.dump_json({
        "check_ok": check_ok, "activate_rc": activate_rc, "rooted": False,
        "running": running, "profile": running, "armed": False, "rollback_to": rollback_to,
        "check_killed": check_killed, "confirm_rc": confirm_rc, "rollback_rc": rollback_rc,
    }))
    proc.ARMED.clear()
    died: str | None = None
    try:
        switch.switch("testhost", OLD, NEW, KIT if helper else "", nixconvoy_switch or guard.binary("nixconvoy-switch"),
                      provenance=PROVENANCE, controller_checks=controller, custom=custom)
    except (proc.Fail, switch.SwitchedMeanwhile) as e:
        died = str(e).splitlines()[0]
    say(f"{name}: {died or 'switched'}")
    return died, load(state_file)


def switch_cases(d: Path) -> None:
    """The switch step against the fake target, on a clock that advances a
    second a reading and sleeps that return at once."""
    me = [sys.executable, str(Path(__file__).resolve().with_name("fake_target.py"))]

    def target_cmd(target: str, argv: list[str], sudo: bool = False,
                   fresh: bool = False) -> list[str]:
        del target, sudo, fresh
        return [*me, "--fake-target", *argv]

    def switch_guard_cmd(target: str, expected: str, toplevel: str, digest: str) -> list[str]:
        del target, digest
        return [*me, "--fake-guard", expected, toplevel]

    with contextlib.ExitStack() as patched:
        for obj, name, value in ((targets, "target_cmd", target_cmd), (switch, "switch_guard_cmd", switch_guard_cmd),
                                 (proc, "monotonic_ms", Clock()), (time, "sleep", lambda _secs: None)):
            patched.enter_context(mock.patch.object(obj, name, value))
        patched.enter_context(mock.patch.dict(os.environ, FAKE_TARGET_STATE=str(d / "target.json")))
        switch_scenarios(d)


def switch_scenarios(d: Path) -> None:
    died, s = scenario("confirmed")
    assert died is None and s["running"] == NEW and s["profile"] == NEW and s["rooted"], (died, s)
    assert not proc.ARMED
    assert s.get("provenance") == PROVENANCE, s

    # A batch sibling's die() sweeps this switch's verification probes:
    # those rounds fail and are retried, the switch still confirmed.
    running_system_read, run = targets.running_system_read, switch.run
    swept: list[str] = []

    def swept_running(*args: Any, **kwargs: Any) -> tuple[str | None, bool]:
        if "running" not in swept:
            swept.append("running")
            raise proc.Fail("another target's switch failed")
        return running_system_read(*args, **kwargs)

    def swept_check(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[-1] == "check" and "check" not in swept:
            swept.append("check")
            raise proc.Fail("another target's switch failed")
        return run(cmd, **kwargs)
    with mock.patch.object(targets, "running_system_read", swept_running), mock.patch.object(switch, "run", swept_check):
        died, s = scenario("probes swept")
    assert died is None and s["running"] == NEW and swept == ["running", "check"], (died, s, swept)

    # A batch sibling's die() on its worker thread: this switch, armed,
    # still verifies and is confirmed; one not armed yet stops there.
    def sibling_died(*args: Any, **kwargs: Any) -> tuple[str | None, bool]:
        proc.EXITING = "a sibling's switch failed"
        return running_system_read(*args, **kwargs)
    with mock.patch.object(targets, "running_system_read", sibling_died), mock.patch.object(proc, "EXITING", None):
        died, s = scenario("sibling died while armed", controller=("true",))
    assert died is None and s["running"] == NEW, (died, s)
    with mock.patch.object(proc, "EXITING", "a sibling's switch failed"):
        died, s = scenario("sibling died before arming")
    assert died == "a sibling's switch failed" and s["running"] == OLD and not s["armed"], (died, s)

    died, s = scenario("verification fails", check_ok=False)
    assert "provenance" not in s, s
    assert died is not None and "did not verify (testhost: dnsmasq is not active" in died, died
    assert f"rolled back to {OLD}" in died, died
    assert s["running"] == OLD and s["profile"] == OLD, s

    # The controller_shell statements run at once in this machine's shell
    # under the prelude (a failing pipe stage fails one): every failing
    # one's last stderr line, or its exit, in the report.
    died, s = scenario("controller checks fail", controller=("true", "echo the way out is gone >&2; exit 3", "false | true"))
    assert died is not None and ('did not verify (this machine\'s check for testhost: the way out is gone; '
                                 '"false | true" exited 1') in died, died
    assert s["running"] == OLD and s["profile"] == OLD, s
    died, s = scenario("controller checks pass", controller=("true", "echo fine | grep -q fine"))
    assert died is None and s["running"] == NEW and s["profile"] == NEW, (died, s)
    # One that outlives the budget is ended with its whole process group
    # (the pipe's reader would otherwise hold the run past the budget),
    # named as timed out beside the other's failure; the switch rolls back.
    t0 = time.monotonic()
    assert switch.run_checks(("sleep 60 | cat", "echo gone >&2; exit 1"), 1) == (1, '"sleep 60 | cat" timed out; gone')
    assert switch.run_checks(("sleep 60 | cat", "true"), 1) == (-1, '"sleep 60 | cat" timed out')
    assert time.monotonic() - t0 < 3
    # A statement that reads stdin finds it empty; one its shell cannot
    # parse is found before any target is touched (deploy).
    assert switch.run_checks(("x=; read -r x || true; [ -z \"$x\" ]",), 5) == (0, None)
    assert switch.parse_checks(("true", "echo 'ok")) is not None and switch.parse_checks(("true",)) is None
    died, s = scenario("controller check hangs", controller=("sleep 60 | cat",))
    assert died is not None and "did not verify" in died and s["running"] == OLD and s["profile"] == OLD, (died, s)

    died, s = scenario("reboot needed", activate_rc=100)
    assert died is not None and "reboot testhost" in died, died
    assert s["running"] == OLD and s["profile"] == NEW, s
    assert s.get("provenance") == PROVENANCE, s  # the reboot takes the target to it

    died, s = scenario("plain", helper=False)
    assert died is None and s["running"] == NEW and s["profile"] == NEW and not s["rooted"], (died, s)
    assert s.get("unrooted"), s
    assert s.get("provenance") == PROVENANCE, s

    # A custom-switch target: its statement over ssh in its environment
    # and nothing else - no kit, profile or unit - the output recorded as
    # running once it exits 0; one that fails leaves the target as it was.
    run_it = config.CustomSwitch('"$NIXCONVOY_TOPLEVEL/run"', "--dry-run")
    died, s = scenario("custom", helper=False, custom=run_it)
    assert died is None and s["running"] == NEW and s["profile"] == OLD and not s.get("unrooted"), (died, s)
    assert s.get("provenance") == PROVENANCE, s
    calls = s["calls"]
    assert isinstance(calls, list) and [c[:2] for c in calls] == [["sh", "-c"]], calls
    assert (f"NIXCONVOY_TARGET=testhost NIXCONVOY_TOPLEVEL={NEW} NIXCONVOY_PREVIOUS={OLD} sh -c " in calls[0][2]
            and '"$NIXCONVOY_TOPLEVEL/run"' in calls[0][2] and "--dry-run" not in calls[0][2]), calls
    died, s = scenario("custom fails", helper=False, activate_rc=3, custom=run_it)
    assert died is not None and "testhost" in died and s["running"] == OLD and "provenance" not in s, (died, s)

    # Raised (switch.SwitchedMeanwhile), for the deploy to probe and plan again.
    died, s = scenario("moved", running="/nix/store/other")
    assert died is not None and "was switched by another deploy" in died, died
    assert s["running"] == "/nix/store/other" and "provenance" not in s, s
    assert "testhost was switched by another deploy" in str(switch.SwitchedMeanwhile("testhost", False))
    assert "testhost's provenance was rewritten by another deploy" in str(switch.SwitchedMeanwhile("testhost", True))

    # A dead deploy's pending rollback, taken over by this arm.
    died, s = scenario("inherited target", check_ok=False, rollback_to="/nix/store/older")
    assert died is not None and "rolled back to /nix/store/older" in died, died
    assert s["running"] == "/nix/store/older", s

    died, s = scenario("check killed", check_killed=True)
    assert died is not None and "check timed out" in died and f"rolled back to {OLD}" in died, died
    assert s["running"] == OLD and "provenance" not in s, s

    died, s = scenario("confirm lost, already confirmed", confirm_rc=1, rollback_rc=ALREADY_CONFIRMED)
    assert died is None and s.get("provenance") == PROVENANCE, (died, s)

    died, s = scenario("confirm fails", confirm_rc=1)
    assert died is not None and "verified but could not be confirmed" in died, died
    assert s["running"] == OLD, s

    crash = d / "crash"
    crash.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(3)\n")
    crash.chmod(0o755)
    died, s = scenario("nixconvoy-switch crashes", nixconvoy_switch=str(crash))
    assert died is not None and "nixconvoy-switch stopped answering" in died, died
    assert s["running"] == OLD and s["armed"] is False, s

    # On a terminal a switch ends in one line, its output kept off the
    # screen; one that fails says all of it, then why.
    with on_terminal() as tty:
        died, s = scenario("confirmed, on a terminal")
    shown = tty.screen()
    assert died is None and s["running"] == NEW, (died, s)
    assert len(shown) == 1 and re.fullmatch(r"✓ switched testhost  \d+\.\ds", shown[0]), shown
    with on_terminal() as tty:
        died, s = scenario("verification fails, on a terminal", check_ok=False)
    shown = tty.screen()
    assert died is not None and s["running"] == OLD, (died, s)
    failed = [i for i, ln in enumerate(shown) if re.fullmatch(r"✗ verifying testhost  \d+\.\ds", ln)]
    armed = [i for i, ln in enumerate(shown) if ln.startswith("    confirmed-switch: armed, rolling back to ")]
    told = [i for i, ln in enumerate(shown) if ln.startswith("nixconvoy: the switch of testhost did not verify")]
    assert failed and armed and told and failed[0] < armed[0] < told[0] == len(shown) - 1, shown


def report(text: str, *, tips: dict[str, str] | None = None,
           evict: bool = False, named: bool = True, reached: bool = True, running: str = NEW,
           in_flight: dict[str, str] | None = None, dead: list[str] | None = None) -> tuple[str, str]:
    """nixconvoy-plan's drift verdict on one drifting target carrying `text` as
    its provenance file: its report line, and the deploy's die message."""
    died = ""

    def drift() -> None:
        nonlocal died
        try:
            cx = Context(names=NAMES, me=ME, listed=sorted(LISTED), tips={BRANCH: BASE} if tips is None else tips,
                         in_flight=in_flight or {}, dead=dead or [], tz_offset=0)
            guard.decide(DriftParams(
                cx=cx, union="u" * 40, unions={}, targets=["side1"], candidates=["side1"],
                evict=evict, named=named, reached=["side1"] if reached else [],
                running={"side1": running}, built={"side1": "/nix/store/union-system"},
                provenances={"side1": text}))
        except proc.Fail as e:
            died = str(e).strip()
    return printed(drift).strip(), died


def builder_cases() -> None:
    """builder_prefix: nothing when the daemon trusts the user (a bool or
    upstream's 0/1; a store not saying), SUDO when it does not and nix as
    root is trusted, refused with the probe's failure otherwise; a nix
    without `store info` asked by `store ping`; build_cmd carries the
    prefix (with ROOT_NIX), check_builder the refusal for a builder alone."""
    Reply = tuple[int, str, str]
    cmds: list[list[str]] = []

    linux = (0, '{"system":{"value":"x86_64-linux"},"extra-platforms":{"value":["i686-linux"]}}', "")

    def fake(replies: dict[tuple[str, str], Reply]) -> Callable[..., subprocess.CompletedProcess[str]]:
        def run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            cmds.append(cmd)
            key = ("sudo" if "sudo" in cmd else "user", cmd[-2])
            assert key in {("user", "show"): linux, **replies}, cmd
            rc, out, err = {("user", "show"): linux, **replies}[key]
            p = proc.Completed(cmd, rc, out, err)
            p.timed_out = rc < 0
            return p
        return run

    old = (1, "", "error: 'info' is not a recognised command")
    cases: list[tuple[dict[tuple[str, str], Reply], list[str] | str]] = [
        ({("user", "info"): (0, '{"trusted":true,"url":"daemon"}', "")}, []),
        ({("user", "info"): (0, '{"trusted":1,"url":"daemon"}', "")}, []),
        ({("user", "info"): (0, '{"url":"local"}', "")}, []),
        ({("user", "info"): (0, '{"trusted":false}', ""), ("sudo", "info"): (0, '{"trusted":true}', "")}, list(targets.SUDO)),
        ({("user", "info"): (0, '{"trusted":0}', ""), ("sudo", "info"): (0, '{"trusted":1}', "")}, list(targets.SUDO)),
        ({("user", "info"): old, ("user", "ping"): (0, '{"trusted":0}', ""),
          ("sudo", "info"): old, ("sudo", "ping"): (0, '{"trusted":1}', "")}, list(targets.SUDO)),
        ({("user", "info"): (0, '{"trusted":0}', ""), ("sudo", "info"): (1, "", "sudo: a password is required")},
         "trusted-users), and nix as root (sudo -n -k) failed: `nix store info` failed:\nsudo: a password is required"),
        ({("user", "info"): (0, '{"trusted":0}', ""), ("sudo", "info"): (0, '{"trusted":0}', "")}, "nor root"),
        ({("user", "info"): (1, "", "error: cannot connect to socket")}, "failed:\nerror: cannot connect to socket"),
        ({("user", "info"): (-9, "", "")}, "timed out after 30 s"),
        ({("user", "info"): (0, "nonsense", "")}, "printed no JSON object:\nnonsense"),
    ]
    env_cfg = os.environ.pop("NIX_CONFIG", None)
    try:
        for replies, want in cases:
            targets.builder_prefix.cache_clear()
            targets.builder_host.cache_clear()
            config.set_cfg(config.parse(toml(builders='["big"]')))
            with mock.patch.object(targets, "run", fake(replies)):
                via = ["ssh", "me@big"]
                if isinstance(want, str):
                    assert want in dies(targets.check_builder), (replies, dies(targets.check_builder))
                    assert want in str(targets.build_cmd((), via)), replies
                else:
                    targets.check_builder()
                    assert targets.builder_host() == "big"
                    assert targets.builder_prefix(tuple(via)) == want, (replies, targets.builder_prefix(tuple(via)))
                    assert targets.build_cmd((), via) == [*want, "nix", *(targets.ROOT_NIX if want else ()), "build",
                                                          "--no-link", *targets.BUILD_OPTS]
        # This machine as the builder is probed up front like any other;
        # the local probe carries NIX_CONFIG through sudo.
        targets.builder_prefix.cache_clear()
        targets.builder_host.cache_clear()
        config.set_cfg(config.parse(toml()))
        run = fake({("user", "info"): (0, '{"trusted":false}', ""), ("sudo", "info"): (0, '{"trusted":true}', "")})
        with mock.patch.object(targets, "run", run):
            cmds.clear()
            os.environ["NIX_CONFIG"] = "builders ="
            targets.check_builder()
            assert targets.builder_host() == "" and cmds[2][:4] == [*targets.SUDO, "--preserve-env=NIX_CONFIG"], cmds
            assert cmds[0][-3:] == ["config", "show", "--json"] and "sudo" not in cmds[0], cmds[0]
            assert targets.build_cmd((), [])[:4] == [*targets.SUDO, "--preserve-env=NIX_CONFIG"]
    finally:
        os.environ.pop("NIX_CONFIG", None)
        if env_cfg is not None:
            os.environ["NIX_CONFIG"] = env_cfg
        targets.builder_prefix.cache_clear()
        targets.builder_host.cache_clear()
    say("builder: ok")


def target_cases() -> None:
    """expand_targets: names and @tags from nixconvoy.toml, once each; the
    builder by the machine nixconvoy runs on."""
    config.set_cfg(config.parse(toml(
        '[targets.a]\ntags = ["vps"]\n[targets.b]\ntags = ["vps", "lab"]\n'
        '[targets.c]\ntags = ["lab"]\n')))
    inv = ["a", "b", "c"]
    assert targets.expand_targets([], inv) == []
    assert targets.expand_targets(["@vps"], inv) == ["a", "b"]
    assert targets.expand_targets(["b", "@vps"], inv) == ["b", "a"]
    assert targets.expand_targets(["@lab", "c"], inv) == ["b", "c"]
    # The builder: the first of `builders` found usable - reachable, its
    # daemon trusting the user, building targets_arch - this machine (by
    # hostname, or {local_hostname}) realising here; each unusable one is
    # told, none usable ends the deploy.
    def fake(down: set[str], darwin: set[str]) -> Callable[..., subprocess.CompletedProcess[str]]:
        def run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            host = cmd[cmd.index("nix") - 1] if cmd[0] == "ssh" else "tester"
            if host in down:
                return proc.Completed(cmd, 255, "", "ssh: connect to host: No route to host")
            if cmd[-2] == "show":
                sysname = "aarch64-darwin" if host in darwin else "x86_64-linux"
                return proc.Completed(cmd, 0, json.dumps({"system": {"value": sysname}, "extra-platforms": {"value": []}}), "")
            return proc.Completed(cmd, 0, '{"trusted":true}', "")
        return run
    for build, down, darwin, want in (('["big"]', set(), set(), "big"),
                                      ('["tester"]', set(), set(), ""),
                                      ('["{local_hostname}"]', set(), set(), ""),
                                      ('["{local_hostname}", "big"]', set(), set(), ""),
                                      ('["{local_hostname}", "big"]', set(), {"tester"}, "big"),
                                      ('["fast", "big"]', {"fast"}, set(), "big"),
                                      ('["fast", "{local_hostname}"]', {"fast"}, set(), ""),
                                      ('["{local_hostname}", "tester", "big"]', set(), {"tester"}, "big"),
                                      ('["fast", "big"]', {"fast"}, {"big"}, None)):
        targets.builder_prefix.cache_clear()
        targets.builder_host.cache_clear()
        config.set_cfg(config.parse(toml(builders=build)))
        with mock.patch.object(targets, "run", fake(down, darwin)):
            if want is None:
                err = dies(targets.check_builder)
                assert "no usable builder among fast, big" in err \
                    and "builder fast is unusable: `nix config show` failed" in err \
                    and "builder big is unusable: its nix builds aarch64-darwin, not x86_64-linux" in err, err
            else:
                told = warned(targets.check_builder)
                assert targets.builder_host() == want, (build, targets.builder_host())
                assert ("builder fast is unusable" in told) == ("fast" in down), told
                assert ("builder tester is unusable: its nix builds aarch64-darwin" in told) == bool(darwin & {"tester"}), told
    targets.builder_prefix.cache_clear()
    targets.builder_host.cache_clear()
    # Every target over ssh, the machine of its hostname too (loopback).
    # The hostname itself need not be a target.
    config.set_cfg(config.parse(toml('[targets.a]\n[targets.tester]\n', targets_dir="")))
    assert targets.target_cmd("tester", ["true"])[0] == "ssh" and targets.target_cmd("tester", ["true"])[-1] == "true"
    assert targets.target_cmd("a", ["true"])[0] == "ssh" and targets.flake_target_names() == ["a", "tester"]
    config.set_cfg(config.parse(toml('[targets.a]\n', targets_dir="")))
    assert targets.flake_target_names() == ["a"]
    config.set_cfg(config.parse(toml('[targets.a]\ntags = ["vps"]\n[targets.zz]\ntags = ["vps"]\n')))
    for bad in (["@nope"], ["zz"], ["@vps"]):
        try:
            targets.expand_targets(bad, inv)
        except proc.Fail:
            pass
        else:
            raise AssertionError(bad)
    for shape, name, want in (("work/{local_hostname}/", "work/tester/3", True), ("work/{local_hostname}/", "work/x/1-agent-a", True),
                              ("work/{local_hostname}/", "work/tester", False), ("work/{local_hostname}/", "work//3", False),
                              ("work/{local_hostname}/", "main", False), ("nixconvoy/", "nixconvoy/lab5", True),
                              ("nixconvoy/", "nixconvoy", False), ("{local_hostname}-deploys", "a-deploys1", True),
                              ("{local_hostname}-deploys", "a/b-deploys1", False)):
        assert checkout.listed(name, shape) == want, (shape, name)
    # The allowlist of before loads still, ignored.
    assert config.parse(toml('work_branches = ["work/tester/"]\n')).branch_prefix == "work/{local_hostname}/"
    for bad_cfg, hint in ((toml('[targets.a]\ntag = ["vps"]\n'), "unknown key targets.a.tag"),
                          (toml('[build]\nstore = "a"\n'), "unknown key build"),
                          (toml(builders='["big", "{host}"]'), "builders[1] is a template over {local_hostname} alone"),
                          (toml(builders='[""]'), "builders[0] is a template over {local_hostname}, not empty"),
                          (toml().replace('builders = ["{local_hostname}"]\n', ""), "builders is required"),
                          (toml().replace('remote = "origin"\n', ""), "remote is required"),
                          (toml().replace('main_branch = "main"\n', ""), "main_branch is required"),
                          (toml(builders='"big"'), "builders is a non-empty list of templates over {local_hostname}"),
                          (toml(builders='[]'), "builders is a non-empty list of templates over {local_hostname}"),
                          (toml(builders='[3]'), "builders is a non-empty list of templates over {local_hostname}"),
                          (toml('builder = "big"\n'), "builder is gone: builders is a list"),
                          (toml('[hostnames.a]\nbuilder = "big"\n'), "[hostnames] is gone"),
                          (toml("parallel_eval = false\n"), "parallel_eval is gone"),
                          (toml().replace("config_version = 1", "config_version = true"), "not supported"),
                          (toml('[targets.a]\nlocal_only = true\n'), "unknown key targets.a.local_only"),
                          (toml('[checks]\nconfirmed = false\n'), "unknown key checks.confirmed"),
                          (toml('[checks.post_switch]\ndeadline = 20\n'), "checks.post_switch.deadline is no post_switch check"),
                          (toml('[targets.a.checks.post_switch]\nlast = true\n'), "targets.a.checks.post_switch.last is no post_switch check"),
                          (toml('[targets.a.checks.post_switch]\nssh_deadline_secs = 0\n'),
                           "targets.a.checks.post_switch.ssh_deadline_secs is a number"),
                          (toml('[checks.post_switch]\nssh_deadline_secs = false\n'), "post_switch.ssh_deadline_secs is a number"),
                          (toml('[switch]\ndeadline_secs = 20\n'), "[switch] is gone"),
                          (toml('[switch]\nauto_rollback_checks = false\n'), "[switch] is gone: a switch's checks are [checks.post_switch]"),
                          (toml('[targets.a.switch]\nauto_rollback_checks = false\n'), "[targets.a.switch] is gone"),
                          (toml('[targets.a]\nswitch = false\n'), "[targets.a.switch] is gone"),
                          (toml('[targets.a.switch]\n'), "[targets.a.switch] is gone"),
                          (toml('[targets.a]\nflake_output = "x"\n'), "targets.a.flake_output needs targets.a.switch"),
                          (toml('[targets.a]\nswitch = { shell = "x", dry_activate_args = false }\n'),
                           "targets.a.switch needs targets.a.flake_output"),
                          (toml('[targets.a]\nflake_output = "x y"\nswitch = { shell = "x", dry_activate_args = false }\n'),
                           "targets.a.switch needs targets.a.flake_output"),
                          (toml('[targets.a]\nflake_output = "x"\nswitch = { shell = "x" }\n'), "both required"),
                          (toml('[targets.a]\nflake_output = "x"\nswitch = { shell = "", dry_activate_args = false }\n'),
                           "both required"),
                          (toml('[targets.a]\nflake_output = "x"\nswitch = { shell = "x", dry_activate_args = false, '
                                'user = "root" }\n'), "both required"),
                          (toml('[targets.a]\nflake_output = "x"\nswitch = { shell = "x", dry_activate_args = true }\n'),
                           "dry_activate_args must be the arguments --dry-activate appends"),
                          (toml('[targets.a]\nflake_output = "x"\nswitch = { shell = "x", dry_activate_args = "" }\n'),
                           "dry_activate_args must be the arguments --dry-activate appends"),
                          (toml('[targets.a]\nflake_output = "x"\nswitch = { shell = "x", dry_activate_args = false }\n'
                                'checks = { post_switch = false }\n'), "post-switch checks do not apply"),
                          (toml('[checks.post_switch]\nauto_rollback_checks = false\n'), "post_switch.auto_rollback_checks is gone"),
                          (toml('[checks.post_switch]\nssh = true\n'), "post_switch.ssh is no post_switch check"),
                          (toml('[checks.post_switch]\ninternet = true\n'), "has checks but no ssh_deadline_secs"),
                          (toml('[checks]\npost_switch = {}\n[targets.a.checks.post_switch]\n'
                                'target_shell = ["x"]\n'), "targets.a.checks.post_switch has checks but no"),
                          (toml('[checks]\npost_switch = true\n'), "checks.post_switch is a table"),
                          (toml('[targets.a.checks]\npost_switch = 0\n'), "targets.a.checks.post_switch is a table"),
                          (toml('[checks]\npost_switch = 1\n'), "checks.post_switch is a table"),
                          (toml('[checks]\npre_switch = false\n'), "checks.pre_switch is a table"),
                          (toml('[checks.post_switch]\ntarget_shell = true\n'), "post_switch.target_shell is a list of statements"),
                          (toml('[checks.post_switch]\ncontroller_shell = "x"\n'), "post_switch.controller_shell is a list of statements"),
                          (toml('[checks.post_switch]\ntarget_shell = ["x", 1]\n'), "post_switch.target_shell is a list of statements"),
                          (toml('[checks.post_switch]\nbash = "x"\n'), "post_switch.bash: `bash` is gone: use target_shell"),
                          (toml('[checks.post_switch]\nrouting = true\n'), "post_switch.routing: `routing` is gone: use a controller_shell statement"),
                          (toml('[checks.post_switch]\nssh_deadline_secs = 5\ndns = true\n'), "post_switch.dns is no post_switch check"),
                          (toml('[checks.post_switch]\ninternet = false\n'), "post_switch.internet strikes nothing"),
                          (toml('[checks.post_switch]\nssh_deadline_secs = 5\ninternet = 1\n'), "post_switch.internet is true, or false"),
                          (toml('[checks.post_switch]\nssh_deadline_secs = 5\nflake = ["lint"]\n'), "post_switch.flake is a pre_switch check, not a post_switch one"),
                          (toml('[checks.pre_switch]\ninternet = true\n'), "pre_switch.internet is a post_switch check, not a pre_switch one"),
                          (toml('[checks.pre_switch]\nssh_deadline_secs = 5\n'), "pre_switch.ssh_deadline_secs is a post_switch check"),
                          (toml('[checks.pre_switch]\nflake = "lint"\n'), "pre_switch.flake is a list of the flake's check names"),
                          (toml('[checks.pre_switch]\nflake = false\n'), "pre_switch.flake strikes nothing"),
                          (toml('[checks.pre_switch]\ntarget_shell = false\n'), "pre_switch.target_shell strikes nothing"),
                          (toml('[targets.a.checks.pre_switch]\nflake = ["lint"]\n'), "a pre-switch flake check sees the tree alone"),
                          (toml('[targets.a.checks.pre_switch]\ncontroller_shell = ["x"]\n'), "a pre-switch controller_shell check sees the tree alone"),
                          (toml("precheck = 1\n"), "precheck is gone"),
                          (toml('precheck = "lint"\n'), "precheck is gone: the flake checks are [checks.pre_switch]"),
                          (toml(ssh_address_template="x@{host}"), "over {target} alone"),
                          (toml(branch_prefix="{host}-d"), "over {local_hostname} alone"),
                          # No defaults: every scalar key is required.
                          ("", "config_version is required"),
                          (toml().replace('flake_dir = "."\n', ""), "flake_dir is required"),
                          (toml().replace('targets_dir = "hosts"\n', ""), "targets_dir, or a [targets.<name>] table"),
                          (toml('[targets.a]\ndir = "../x"\n'), "targets.a.dir is a directory inside"),
                          (toml('[targets.a]\ndir = "/etc/x"\n'), "targets.a.dir is a directory inside"),
                          (toml('[targets.a]\ndir = "./"\n'), "targets.a.dir names the repository root"),
                          (toml(remote="-x"), "remote is a git remote's name"),
                          (toml(remote="."), "remote is a git remote's name"),
                          (toml(main_branch="origin/main"), "main_branch is a branch's name"),
                          (toml(main_branch="refs/heads/main"), "main_branch is a branch's name"),
                          (toml().replace('targets_arch = "x86_64-linux"\n', ""), "targets_arch is required"),
                          (toml().replace('ssh_address_template = "{target}"\n', ""), "ssh_address_template is required"),
                          (toml().replace('branch_prefix = "work/{local_hostname}/"\n', ""), "branch_prefix is required"),
                          (toml(branch_prefix="bad branch/"), "branch_prefix may hold"),
                          (toml(branch_prefix="a*b/"), "branch_prefix may hold"),
                          (toml(branch_prefix="work/{{local_hostname}}/"), "branch_prefix may hold"),
                          (toml(branch_prefix="w\u00f6rk/{local_hostname}/"), "branch_prefix may hold"),
                          (toml().replace('child_worktrees = ".claude/worktrees"\n', ""), "child_worktrees is required"),
                          (toml('[eval]\nparallel = "auto"\n'), "[eval] is gone")):
        try:
            config.parse(bad_cfg)
        except config.ConfigError as e:
            assert hint in str(e), (bad_cfg, e)
        else:
            raise AssertionError(f"accepted: {bad_cfg!r}")
    # A target's checks are appended to the fleet's ([checks.<phase>]'s), a
    # shell kind's list one check per statement, a kind set to false
    # striking the fleet's of it (never the target's own), its
    # ssh_deadline_secs replacing the fleet's; the deadline alone confirms,
    # post_switch = false (at either level) is a plain switch, a target's
    # empty table adds nothing.  The pre-switch flake checks and controller
    # statements are the fleet's alone; its target statements merge like
    # the post-switch ones.
    Check, Policy, Pre = config.Check, config.SwitchPolicy, config.PreSwitch
    c = config.parse(toml('[checks.pre_switch]\nflake = ["lint", "tests"]\ncontroller_shell = ["here"]\n'
                          'target_shell = ["there"]\n'
                          '[checks.post_switch]\nssh_deadline_secs = 45\ninternet = true\n'
                          'target_shell = ["fleet"]\ncontroller_shell = ["out"]\n'
                          '[targets.a.checks.pre_switch]\ntarget_shell = ["admit"]\n'
                          '[targets.a.checks.post_switch]\ncontroller_shell = ["mine", "too"]\n'
                          'target_shell = ["one", "two", "three"]\ninternet = true\nssh_deadline_secs = 20\n'
                          '[targets.b]\nchecks = { post_switch = false, pre_switch = { target_shell = false } }\n'
                          '[targets.e]\nchecks = { post_switch = { internet = false, target_shell = false, '
                          'controller_shell = false } }\n'
                          '[targets.f]\nchecks = { post_switch = {}, pre_switch = {} }\n'))
    a, b, d, e, f = (c.switch_policy(n) for n in "abdef")
    assert a.checks == (Check("internet"), Check("target_shell", "fleet"), Check("controller_shell", "out"),
                        Check("controller_shell", "mine"), Check("controller_shell", "too"),
                        Check("target_shell", "one"), Check("target_shell", "two"), Check("target_shell", "three")), a
    assert a.confirmed and a.deadline == 20 and a.statements("target_shell") == ("fleet", "one", "two", "three"), a
    assert a.statements("controller_shell") == ("out", "mine", "too") and a.has("internet"), a
    assert config.shell_script("x | y") == "set -eu -o pipefail\nx | y\n"
    assert b == Policy(deadline=None) and not b.confirmed and b.statements("target_shell") == (), b
    assert e == Policy(deadline=45) and e.confirmed, e
    assert d == f == c.post_switch and d == Policy((Check("internet"), Check("target_shell", "fleet"),
                                                    Check("controller_shell", "out")), 45), d
    assert c.flakes == ("lint", "tests") and c.tree_statements == ("here",)
    assert c.pre_switch_checks("a").statements("target_shell") == ("there", "admit")
    assert c.pre_switch_checks("b") == Pre((Check("flake", "lint"), Check("flake", "tests"),
                                            Check("controller_shell", "here")))
    assert c.pre_switch_checks("d") == c.pre_switch_checks("f") == c.pre_switch
    assert config.parse(toml('[checks]\npost_switch = {}\n[targets.a.checks.post_switch]\n'
                             'ssh_deadline_secs = 5\ntarget_shell = ["x"]\n')
                        ).switch_policy("a") == Policy((Check("target_shell", "x"),), 5)
    assert config.parse(toml()).post_switch == Policy((), 10) and config.parse(toml()).pre_switch == Pre()
    assert config.parse(toml('[checks]\npost_switch = false\n')).post_switch == Policy((), None)
    assert config.parse(toml('[checks]\npost_switch = {}\n')).post_switch == Policy((), None)
    with tempfile.TemporaryDirectory() as empty:
        try:
            config.load(Path(empty))
        except config.ConfigError as e:
            assert "nixconvoy init" in str(e), e
        else:
            raise AssertionError("loaded without a file")
    # A custom-switch target: its flake_output and statement, a plain
    # switch whatever the fleet's policy (its pre-switch checks still the
    # fleet's and its own), a target by its table beside targets_dir's.
    c = config.parse(toml('[checks.post_switch]\nssh_deadline_secs = 5\ninternet = true\n'
                          '[checks.pre_switch]\ntarget_shell = ["fleet"]\n'
                          '[targets.mac]\nflake_output = "dotfiles.mac"\n'
                          'switch = { shell = \'"$NIXCONVOY_TOPLEVEL/run"\', dry_activate_args = "--dry-run" }\n'
                          'checks = { pre_switch = { target_shell = ["own"] } }\n'
                          '[targets.box]\nflake_output = \'outputs."box-1"\'\n'
                          'switch = { shell = "true", dry_activate_args = false }\n'))
    mac, box = c.custom_switch("mac"), c.custom_switch("box")
    assert mac is not None and mac.statement() == '"$NIXCONVOY_TOPLEVEL/run"', mac
    assert mac.statement(dry=True) == '"$NIXCONVOY_TOPLEVEL/run" --dry-run', mac
    assert box is not None and box.dry_activate_args is None and c.custom_switch("a") is None
    assert c.target("mac").flake_output == "dotfiles.mac" and c.target("box").flake_output == 'outputs."box-1"'
    assert c.switch_policy("mac") == Policy((), None) and c.switch_policy("a").confirmed
    assert c.pre_switch_checks("mac").statements("target_shell") == ("fleet", "own")
    assert c.custom_targets == ["box", "mac"]
    with tempfile.TemporaryDirectory() as repo:
        (Path(repo) / "hosts" / "a").mkdir(parents=True)
        with contextlib.chdir(repo), mock.patch.object(config, "_CFG", c):
            assert targets.flake_target_names() == ["a", "box", "mac"]
            assert targets.UNSWITCHED in targets.probe_script("mac") and "/run/current-system" in targets.probe_script("a")
        # The file as an undeploy's reset left it is read once reload says so.
        (Path(repo) / "nixconvoy.toml").write_text(toml('[targets.mac]\nflake_output = "mac"\n'
                                                        'switch = { shell = "true", dry_activate_args = false }\n'))
        with mock.patch.object(config, "_ROOT", Path(repo)), mock.patch.object(config, "_CFG", None):
            assert config.cfg().custom_targets == ["mac"]
            (Path(repo) / "nixconvoy.toml").write_text(toml())
            assert config.cfg().custom_targets == ["mac"]
            config.reload()
            assert config.cfg().custom_targets == []
    say("targets: ok")


def gate_cases() -> None:
    """A worker thread's die() stops every later command but a finishing
    thread's; a main-thread die() stops nothing."""
    def worker() -> None:
        with contextlib.suppress(proc.Fail):
            proc.die("worker failed")
    with contextlib.redirect_stderr(io.StringIO()) as err:
        with contextlib.suppress(proc.Fail):
            proc.die("main failed")
        assert proc.EXITING is None and proc.ok(["true"])
        t = threading.Thread(target=worker)
        t.start()
        t.join()
    assert err.getvalue() == "nixconvoy: main failed\nnixconvoy: worker failed\n", err.getvalue()
    try:
        try:
            proc.run(["true"])
        except proc.Fail as e:
            assert str(e) == "worker failed", e
        else:
            raise AssertionError("ran past a worker's die()")
        with proc.finishing():
            assert proc.ok(["true"])
    finally:
        proc.EXITING = None
    say("gate: ok")


def await_cases() -> None:
    """A waited-for announcement is alive while its sha keeps changing,
    dead once unchanged past WAIT_STALE, or at first sight when its stamp
    was STALE_STAMP old at the fetch - and stays dead across looks, however
    many, until it changes again.  A key seen renewed between two looks is
    alive whatever its stamp (the announcer's clock behind)."""
    seen: dict[str, tuple[str, float]] = {}
    dead: set[str] = set()
    stale, by_stamp = checkout.WAIT_STALE, checkout.STALE_STAMP
    fetched = 10_000.0

    def p(sha: str, at: float = fetched, key: str = "work/x") -> checkout.Pending:
        return checkout.Pending(key, key, sha, 1, int(at), False, ())

    assert deploy.news_of(p("a"), 0, fetched, seen, dead)
    assert deploy.news_of(p("a"), stale, fetched, seen, dead)  # not past it yet
    assert deploy.news_of(p("b"), stale + 1, fetched, seen, dead)
    assert not deploy.news_of(p("b"), 2 * stale + 2, fetched, seen, dead) and dead == {"work/x"}
    for t in (2 * stale + 3, 10 * stale):  # a later look, an await redone: dead still
        assert not deploy.news_of(p("b"), t, fetched, seen, dead) and dead == {"work/x"}
    assert deploy.news_of(p("c"), 10 * stale + 1, fetched, seen, dead) and not dead  # renewed: a re-run
    # Renewed since the last look: alive, its stamp however old.
    assert deploy.news_of(p("d", fetched - 10 * by_stamp), 10 * stale + 2, fetched, seen, dead) and not dead
    # First sight: a stale stamp is dead at once, a fresh or future one not.
    assert not deploy.news_of(p("e", fetched - by_stamp - 1, "work/y"), 0, fetched, seen, dead)
    assert dead == {"work/y"}
    assert deploy.news_of(p("f", fetched, "work/y"), 1, fetched, seen, dead) and not dead  # renewed: alive
    assert deploy.news_of(p("h", fetched - by_stamp + 1, "work/z"), 0, fetched, seen, dead)
    assert deploy.news_of(p("i", fetched + by_stamp, "work/w"), 0, fetched, seen, dead)
    assert deploy.news_of(p("j", 0, "work/v"), 0, 0.0, seen, dead) and dead == set()  # no fetch yet
    say("await: ok")


def memo_cases() -> None:
    """A memo entry round-trips through its file, an entry with keys this
    version does not know (an older one's) still loads, one missing its
    toplevel is no entry; a tree's proof is found in the log once appended,
    past a torn line, and a prune leaves the log alone; and the dry
    activation's report is parsed."""
    top = memo.Top("/nix/store/new", "/nix/store/new.drv", "/nix/store/kit", "/nix/store/kit.drv")
    with tempfile.TemporaryDirectory() as d:
        memo.memo_write(Path(d) / "e", top)
        assert memo.memo_read(Path(d) / "e") == top
        assert memo.memo_read(Path(d) / "missing") is None
        log = Path(d) / "prechecks.jsonl"
        assert not memo.tree_proven(log, "lint", "a" * 40)
        memo.prove_tree(log, "lint", "a" * 40, top)
        log.write_text(log.read_text() + '{"check": "lint", "tree": "b')
        memo.prove_tree(log, "lint", "c" * 40, top)
        assert memo.tree_proven(log, "lint", "a" * 40) and memo.tree_proven(log, "lint", "c" * 40)
        assert not memo.tree_proven(log, "lint", "b" * 40) and not memo.tree_proven(log, "other", "a" * 40)
        doc = json.loads(log.read_text().splitlines()[0])
        assert doc["checkout"] == str(Path.cwd().resolve()) and doc["drv"] == top.drv and "T" in doc["at"]
        (Path(d) / "e").unlink()
        memo.memo_prune(Path(d))
        assert log.exists() and memo.tree_proven(log, "lint", "c" * 40)
    assert memo.memo_entry({"out": "o", "drv": "d", "protected": {}}) == memo.Top("o", "d", "", "")
    # A custom-switch target's flake output with no derivation (a path) is
    # an entry for as long as the path is there; its key and what of
    # nixconvoy.toml reaches it name the output and the statement.
    with tempfile.TemporaryDirectory() as d:
        held, entries = Path(d) / "held", Path(d) / "memo"
        held.write_text("")
        entries.mkdir()
        memo.memo_write(entries / "kept.json", memo.Top(str(held), "", "", ""))
        memo.memo_write(entries / "gone.json", memo.Top(str(Path(d) / "collected"), "", "", ""))
        memo.memo_prune(entries)
        assert (entries / "kept.json").exists() and not (entries / "gone.json").exists()
        custom = '[targets.mac]\nflake_output = "{}"\nswitch = {{ shell = "{}", dry_activate_args = false }}\n'
        (Path(d) / "nixconvoy.toml").write_text(toml(custom.format("dotfiles.mac", "run")))
        assert memo.kit_part(d, "mac") == "output dotfiles.mac"
        was = memo.switch_inputs(memo.union_config(d), "mac")
        assert was != memo.switch_inputs(config.parse(toml(custom.format("dotfiles.mac", "run --more"))), "mac")
        assert was != memo.switch_inputs(config.parse(toml(custom.format("other", "run"))), "mac")
        assert was == memo.switch_inputs(config.parse(toml(custom.format("dotfiles.mac", "run"))), "mac")
    assert memo.memo_entry({"out": "o"}) is None
    assert targets.unit_changes("would restart the following units: nftables.service, nginx.service\n"
                                "would reload the following units: postgresql.service\n"
                                "would start the following units: foo.service\n") == {
        "restart": ["nftables.service", "nginx.service"], "reload": ["postgresql.service"]}
    say("memo: ok")


def provenance_cases() -> None:
    """The drift core (switch-guard/src/plan/drift.rs, whose own tests hold
    the cases) on the provenances provenance_doc writes."""
    # What deploy reads off a provenance itself: who wrote it, and the
    # record it names (a target an earlier run here switched without its
    # push: its record is pushed with this run's).
    mine = ("tester", str(Path.cwd()))
    assert deploy.by_me(provenance_line(NEW, by=mine), "tester") and not deploy.by_me(provenance_line(NEW), "tester")
    assert not deploy.by_me(provenance_line(NEW, by=mine), "other") and not deploy.by_me("{", "tester")
    assert deploy.previous_record(provenance_line(NEW)) == ""
    doc = proc.load_json(provenance_line(NEW))
    assert isinstance(doc, dict)
    with_record = proc.dump_json({**doc, "record": "r" * 40})
    assert deploy.previous_record(with_record) == "r" * 40
    line, died = report(provenance_line(NEW))
    assert line.startswith(f"side1: refused: runs an increment of {BRANCH}") and \
        f"{OTHER[0]}:{OTHER[1]} (pid 4242) at 13:46" in line, line
    assert f"origin/{BRANCH} is still at {BASE[:12]}" in line, line
    assert "side1 runs another" in died and "--evict side1" in died, died
    line, died = report(provenance_line(NEW), reached=False)
    assert line.startswith(f"side1: left alone: runs an increment of {BRANCH}") and \
        "does not reach it" in line and not died, (line, died)
    line, died = report(provenance_line(NEW), tips={BRANCH: LANDED})
    assert (line, died) == ("", ""), (line, died)
    # An announced increment: refused while origin's pending ref of its
    # branch is uncleared - the refusal naming the deploy as dead when this
    # run found it so - and abandoned once it was cleared without the push.
    announced = provenance_line(NEW, announce="p" * 40)
    assert proc.load_json(announced)["pending"]["announce"] == "p" * 40  # type: ignore[index]
    line, died = report(announced, in_flight={BRANCH: "q" * 40})
    assert line.startswith("side1: refused: ") and "dead" not in line and \
        "push its branch from its checkout" in died and "--evict side1" in died, (line, died)
    line, died = report(announced, in_flight={BRANCH: "q" * 40}, dead=[BRANCH])
    assert "that deploy looks dead" in line and \
        f"The deploy of {BRANCH} looks dead" in died and \
        f"git push origin :{checkout.PENDING_REFS}/{BRANCH}" in died, (line, died)
    line, died = report(announced)
    assert line.startswith("side1: will switch, reverting it: ") and "its deploy is over" in line and \
        not died, (line, died)
    # A main checkout's, under its own ref.
    nightly = provenance_line(NEW, by=("chikuwa", "/var/lib/homelab"), pending=("main", BASE),
                           announce="p" * 40, key="main@chikuwa")
    assert proc.load_json(nightly)["pending"]["key"] == "main@chikuwa"  # type: ignore[index]
    line, died = report(nightly, tips={"main": BASE}, in_flight={"main@chikuwa": "q" * 40}, dead=["main@chikuwa"])
    assert line.startswith("side1: refused: ") and "The deploy of main looks dead" in died and \
        f"{checkout.PENDING_REFS}/main@chikuwa" in died, (line, died)
    line, died = report(nightly, tips={"main": BASE}, in_flight={"main@haswell-wsl": "q" * 40})
    assert line.startswith("side1: will switch, reverting it: ") and not died, (line, died)
    line, died = report(provenance_line(NEW), in_flight={BRANCH: "q" * 40}, dead=[BRANCH])
    assert "dead" not in line and "push its branch from its checkout" in died, (line, died)
    line, _ = report(provenance_line(NEW), evict=True)
    assert line.endswith("taken over by --evict"), line
    line, _ = report(provenance_line(NEW), evict=True, named=False, reached=False)
    assert line.startswith("side1: left alone: "), line
    line, _ = report(provenance_line(NEW), evict=True, named=False)
    assert line.endswith("taken over by --evict"), line
    line, _ = report(provenance_line(NEW, pending=None, others=("work/M3-Air/9",)))
    assert "side1: refused: runs work of work/M3-Air/9" in line, line
    assert report(provenance_line(NEW, by=ME)) == ("", "")
    assert report("") == ("side1: will switch", "")
    assert report("{not json") == ("side1: will switch", "")
    assert report(provenance_line(OLD)) == ("side1: will switch", "")
    # A provenance of another version is none.
    assert report(json.dumps({**json.loads(provenance_line(NEW)), "version": 1})) == ("side1: will switch", "")
    assert report(provenance_line(NEW), running=OLD)[0] == "side1: will switch"
    assert report(provenance_line(NEW), running="/nix/store/union-system")[0] == "side1: up to date"

    text = provenance_line(NEW)
    p = targets.parse_probe(f"{NEW}\n{text}")
    assert p.running == NEW and p.provenance == text, p
    assert p.digest == hashlib.sha256(text.encode()).hexdigest(), p
    p = targets.parse_probe(f"{OLD}\n")
    assert p == targets.Probe(OLD, "", hashlib.sha256(b"").hexdigest()), p
    assert targets.kit_link(NEW) == "/var/lib/nixconvoy/post-switch-checks/new-system"
    # An unread target carries what ssh said, told under the refusal.
    with mock.patch.object(targets, "target_cmd",
                           return_value=["sh", "-c", "echo 'Host key verification failed.' >&2; exit 255"]):
        p = targets.probe("side1")
    assert p.running is None and p.error == "Host key verification failed.", p
    with mock.patch.object(targets, "target_cmd", return_value=["sh", "-c", "exit 255"]):
        assert targets.probe("side1").error == "exit 255, nothing said"
    # A login that worked on a machine with no running system is not ssh's failure.
    with mock.patch.object(targets, "target_cmd", return_value=["false"]):
        assert targets.probe("side1").error == f"connected, but {targets.CURRENT_SYSTEM} could not be read (exit 1): is it a NixOS machine?"
    with mock.patch.object(targets, "target_cmd",
                           return_value=["sh", "-c", "seq 1 9 >&2; echo 'Permission denied (publickey).' >&2; exit 255"]):
        assert targets.probe("side1").error == "5\n6\n7\n8\n9\nPermission denied (publickey)."
    told = strings.DEPLOY_UNREACHABLE(targets="a", reasons=strings.DEPLOY_UNREACHABLE_REASON(address="me@a", error="x"))
    assert told.endswith("re-run\n  ssh me@a: x"), told
    with mock.patch.object(targets, "target_cmd", return_value=["sh", "-c", "echo late >&2; exec sleep 5"]), \
            mock.patch.object(targets, "PROBE_TIMEOUT", 0.2):
        assert targets.probe("side1").error == "no answer within 0.2 s\nlate"

    with mock.patch.object(switch, "rev"), mock.patch.object(switch, "current_branch"):
        def record(branch: str | None, head: str, origin: str | None, snap: str) -> object:
            switch.current_branch = lambda: branch
            r = {"HEAD": head, f"refs/remotes/origin/{branch}": origin, "refs/remotes/origin/main": "m"}
            switch.rev = lambda ref: r.get(ref)
            return switch.provenance_record("u", [("work/chikuwa/1", "c")], snap)["pending"]

        assert record("work/haswell-wsl/3", "h", "h", "") is None
        assert record("work/haswell-wsl/3", "h", "h", "s") == {
            "branch": "work/haswell-wsl/3", "base": "h", "head": "s"}
        switch.current_branch = lambda: "work/haswell-wsl/3"
        assert switch.provenance_record("u", [], "s", "p")["pending"] == {
            "branch": "work/haswell-wsl/3", "base": "h", "head": "s", "announce": "p",
            "key": "work/haswell-wsl/3"}
        assert switch.provenance_record("u", [], "s", "p", "k")["pending"] == {
            "branch": "work/haswell-wsl/3", "base": "h", "head": "s", "announce": "p", "key": "k"}
        assert record("work/haswell-wsl/3", "h2", "h", "") == {
            "branch": "work/haswell-wsl/3", "base": "h", "head": "h2"}
        assert record("main", "lock", "m", "") == {"branch": "main", "base": "m", "head": "lock"}
        # Detached at origin/main counts as main's; a hand commit there is pending.
        assert record(None, "m", None, "") is None
        assert record(None, "h", None, "") == {"branch": "main", "base": "m", "head": "h"}
    say("provenance classification: ok")


def guard_cases(d: Path) -> None:
    """The real switch guard (switch_guard_script, flock and all) in a
    scratch directory, through the window a provenance written only after the
    switch left open: B probes while A's switch is between activation and
    confirmation."""
    cur, profile, provenance = d / "current-system", d / "profile", d / "deploy" / "provenance.json"
    targets.CURRENT_SYSTEM, targets.SYSTEM_PROFILE = str(cur), str(profile)
    targets.SWITCH_LOCK, targets.PROVENANCE_FILE, targets.PROVENANCE_WRITER = str(d / "lock"), str(provenance), ""

    def point(link: Path, to: str) -> None:
        link.unlink(missing_ok=True)
        link.symlink_to(to)

    # The target's scripts run here rather than over ssh to this host.
    def probe() -> targets.Probe:
        return targets.parse_probe(subprocess.run(["sh", "-c", targets.probe_script()], capture_output=True,
                                                  text=True, check=True).stdout)

    def guard(expected: str, top: str, digest: str) -> subprocess.Popen[str]:
        return subprocess.Popen(["bash", "-c", switch.switch_guard_script(expected, top, digest)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def until_eof(g: subprocess.Popen[str]) -> str:
        assert g.stdin is not None and g.stdout is not None
        g.stdin.close()
        try:
            g.wait(2)
        except subprocess.TimeoutExpired:
            g.kill()
            raise
        return g.stdout.read().strip()

    def lock(g: subprocess.Popen[str], line: str) -> str:
        assert g.stdin is not None and g.stdout is not None
        first = g.stdout.readline().strip()
        if first != "LOCKED":
            return first
        g.stdin.write(line + "\n")
        g.stdin.flush()
        return g.stdout.readline().strip()

    def drift(p: targets.Probe) -> str:
        return report(p.provenance, running=p.running or "")[0]

    point(cur, OLD)
    point(profile, OLD)
    b_early = probe()
    assert b_early.running == OLD and b_early.provenance == "", b_early
    a = guard(OLD, NEW, probe().digest)
    assert lock(a, provenance_line(NEW)) == "WROTE"
    b_claimed = probe()  # A claimed, not yet activated
    point(cur, NEW)  # A's test activation: verification starts
    b_mid = probe()
    assert b_mid.running == NEW and "refused: runs an increment" in drift(b_mid), b_mid
    # Probes from before the activation wait on A's lock and then abort.
    late = [guard(b.running or "", "/nix/store/b-system", b.digest) for b in (b_early, b_claimed)]
    assert until_eof(a) == "", "A's claim stands: the target runs NEW"
    assert [lock(g, provenance_line("/nix/store/b-system")) for g in late] == [f"MOVED {NEW}"] * 2
    for g in late:
        until_eof(g)
    assert probe().digest == b_mid.digest
    # A third switch that rolls back puts A's provenance back.
    c = guard(NEW, "/nix/store/c-system", b_mid.digest)
    assert lock(c, provenance_line("/nix/store/c-system")) == "WROTE"
    until_eof(c)
    assert probe().digest == b_mid.digest
    # One staged for a reboot keeps its claim: the profile names it.
    c = guard(NEW, "/nix/store/c-system", b_mid.digest)
    assert lock(c, provenance_line("/nix/store/c-system")) == "WROTE"
    point(profile, "/nix/store/c-system")
    until_eof(c)
    staged = probe()
    assert '"toplevel": "/nix/store/c-system"' in staged.provenance, staged
    # Same running system, rewritten provenance: B's compare fails.
    g = guard(NEW, "/nix/store/b-system", b_mid.digest)
    assert lock(g, "") == f"MOVED {NEW}, its provenance rewritten by another deploy"
    until_eof(g)
    # A rolled-back switch onto a target with no provenance leaves none.
    provenance.unlink()
    point(profile, NEW)
    g = guard(NEW, "/nix/store/d-system", probe().digest)
    assert lock(g, provenance_line("/nix/store/d-system")) == "WROTE"
    until_eof(g)
    assert not provenance.exists()
    # A guard let go while the target runs the unconfirmed system (the
    # deploy was killed) keeps the claim, and the timer's rollback after it
    # leaves it there: a provenance of another system than the one running,
    # which names no record the target ran (deploy.chains_on).
    g = guard(NEW, "/nix/store/d-system", probe().digest)
    assert lock(g, provenance_line("/nix/store/d-system")) == "WROTE"
    point(cur, "/nix/store/d-system")
    until_eof(g)
    point(cur, NEW)
    left = probe()
    assert left.running == NEW and '"toplevel": "/nix/store/d-system"' in left.provenance, left
    assert lanes.running_record("a", left.provenance, left.running) is None

    # What a failed switch's target is settled on (switched_to): the system
    # it runs with its profile naming it too - its provenance then.
    with mock.patch.object(targets, "target_cmd", lambda _name, argv, **_kw: argv):
        assert targets.switched_to("a", NEW) == left.provenance
        assert targets.switched_to("a", OLD) is None
        provenance.unlink()
        assert targets.switched_to("a", NEW) == ""
        point(profile, OLD)  # armed: the confirm sets the profile
        assert targets.switched_to("a", NEW) is None
        point(profile, NEW)
        point(cur, OLD)  # staged for a reboot
        assert targets.switched_to("a", NEW) is None
        point(cur, NEW)

    # A custom-switch target's guard and probe (custom_guard_script, flock
    # or lockf as this machine has), its state under the ssh user's home:
    # never switched it reads as UNSWITCHED; a claim stands once `current`
    # names the output, a probe from before it waits on the lock and is
    # refused, and a statement that failed puts the provenance back.
    config.set_cfg(config.parse(toml('[targets.mac]\nflake_output = "mac"\n'
                                     'switch = { shell = "true", dry_activate_args = false }\n')))
    home = d / "home"
    home.mkdir()
    at_home = {**os.environ, "HOME": str(home)}
    state = home / ".local" / "state" / "nixconvoy" / "mac"

    def cprobe() -> targets.Probe:
        return targets.parse_probe(subprocess.run(["sh", "-c", targets.probe_script("mac")], capture_output=True,
                                                  text=True, check=True, env=at_home).stdout)

    def cguard(expected: str, top: str, digest: str) -> subprocess.Popen[str]:
        return subprocess.Popen(["sh", "-c", switch.custom_guard_script("mac", expected, top, digest)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=at_home)

    fresh = cprobe()
    assert fresh.running == targets.UNSWITCHED and fresh.provenance == "", fresh
    g = cguard(targets.UNSWITCHED, NEW, fresh.digest)
    assert lock(g, provenance_line(NEW)) == "WROTE"
    waiting = cguard(targets.UNSWITCHED, "/nix/store/b-system", fresh.digest)
    point(state / "current", NEW)  # the statement exited 0 (root_script)
    assert until_eof(g) == ""
    assert lock(waiting, provenance_line("/nix/store/b-system")) == f"MOVED {NEW}"
    until_eof(waiting)
    ran = cprobe()
    assert ran.running == NEW and '"toplevel": "/nix/store/new-system"' in ran.provenance, ran
    assert lanes.running_record("mac", ran.provenance, ran.running) is not None
    g = cguard(NEW, "/nix/store/c-system", ran.digest)
    assert lock(g, provenance_line("/nix/store/c-system")) == "WROTE"
    until_eof(g)  # its statement failed: `current` still names NEW
    assert cprobe() == ran
    g = cguard(NEW, "/nix/store/c-system", fresh.digest)
    assert lock(g, "") == f"MOVED {NEW}, its provenance rewritten by another deploy"
    until_eof(g)
    # The statement as the target runs it (custom_cmd), nix-store played
    # by a link: in its environment, no previous on a first switch, and
    # the output recorded only once it exits 0.
    bin_ = d / "custom-tools"
    bin_.mkdir()
    (bin_ / "nix-store").write_text('#!/bin/sh\nln -sfn "$5" "$2"\n')
    (bin_ / "nix-store").chmod(0o755)
    there = {**at_home, "PATH": f"{bin_}:{os.environ['PATH']}"}
    with mock.patch.object(targets, "target_cmd", lambda _name, argv, **_kw: argv):
        def statement(previous: str, text: str) -> int:
            return subprocess.run(targets.custom_cmd("mac", "/nix/store/d-system", previous, text,
                                                     then=targets.root_script("mac", "current", "/nix/store/d-system")),
                                  check=False, env=there).returncode
        said = 'echo "$NIXCONVOY_TARGET $NIXCONVOY_TOPLEVEL [$NIXCONVOY_PREVIOUS]" >"$HOME/said"'
        assert statement(NEW, f"{said}; false | true") != 0 and cprobe().running == NEW  # the prelude's pipefail
        assert (home / "said").read_text() == f"mac /nix/store/d-system [{NEW}]\n"
        assert statement(targets.UNSWITCHED, said) == 0 and cprobe().running == "/nix/store/d-system"
        assert (home / "said").read_text() == "mac /nix/store/d-system []\n"
        assert targets.switched_to("mac", NEW) is None
        # Rooted as staged from its copy on, whatever the statement then does.
        assert subprocess.run(["sh", "-c", targets.root_script("mac", "staged", "/nix/store/e-system")],
                              check=False, env=there).returncode == 0
        assert (state / "staged").readlink() == Path("/nix/store/e-system") and cprobe().running == "/nix/store/d-system"
        with mock.patch.dict(os.environ, HOME=str(home)):
            assert targets.switched_to("mac", "/nix/store/d-system") == ran.provenance

    # The kit's rooting script: switched plainly, the system's own link goes
    # (`own`, which the store holds, so the prune alone would keep it); either
    # way so does the link of a system the store no longer holds, and a
    # failed rooting fails the script.
    kits, tools = d / "kits", d / "tools"
    targets.KIT_DIR = str(kits)
    held, own = itertools.islice((p for p in Path("/nix/store").iterdir() if not p.name.startswith(".")), 2)
    kits.mkdir()
    tools.mkdir()
    for name in ("gone-system", held.name, own.name):
        point(kits / name, str(held))
    (tools / "nix-store").write_text('#!/bin/sh\nexit "$ROOTING"\n')
    (tools / "nix-store").chmod(0o755)

    def root(kit: str, rooting: int = 0) -> int:
        return subprocess.run(["sh", "-c", targets.kit_root_script(str(own), kit)], check=False,
                              env={"PATH": f"{tools}:{os.environ['PATH']}", "ROOTING": str(rooting)}).returncode

    assert root("") == 0
    assert [p.name for p in kits.iterdir()] == [held.name], list(kits.iterdir())
    assert root("/nix/store/a-kit") == 0
    assert root("/nix/store/a-kit", rooting=1) != 0
    say("switch guard: ok")


def toml(extra: str = "", precheck: str = "", builders: str = '["{local_hostname}"]', **over: str) -> str:
    """A nixconvoy.toml with every required key (the defaults the scratch
    repos use, `over` overriding; `builders` a TOML value), `extra`
    appended, then `precheck` as the one flake check."""
    keys = {"flake_dir": ".", "targets_dir": "hosts", "targets_arch": "x86_64-linux", "ssh_address_template": "{target}",
            "remote": "origin", "main_branch": "main", "branch_prefix": "work/{local_hostname}/", "child_worktrees": ".claude/worktrees", **over}
    return ("config_version = 1\n" + "".join(f'{k} = "{v}"\n' for k, v in keys.items())
            + f"builders = {builders}\n" + extra + (f'[checks.pre_switch]\nflake = ["{precheck}"]\n' if precheck else ""))


def sh(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


def put(where: Path, name: str, text: str, msg: str = "") -> None:
    (where / name).parent.mkdir(parents=True, exist_ok=True)
    (where / name).write_text(text)
    sh(where, "add", name)
    if msg:
        sh(where, "commit", "--quiet", "-m", msg)


@functools.cache
def git_config() -> str:
    """The scratch repositories' global git config, this process's: no
    maintenance after a commit, a fetch or a push received - detached, it
    repacks once two loose objects hash into objects/17, under a scratch
    repository's removal.  A receive-pack reads it, as it would not
    GIT_CONFIG_COUNT's."""
    fd, path = tempfile.mkstemp(prefix="gitconfig-")
    with os.fdopen(fd, "w") as f:
        f.write("[maintenance]\n\tauto = false\n[receive]\n\tautoGC = false\n")
    atexit.register(Path(path).unlink)
    return path


def scratch_env() -> None:
    os.environ.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                       "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_NOSYSTEM": "1",
                       "GIT_CONFIG_GLOBAL": git_config()})
    # The scratch repos keep their flake under nixos/, with a repo lint as
    # the precheck.
    config.set_cfg(config.parse(toml(precheck="lint", flake_dir="nixos", targets_dir="nixos/hosts")))
    clear_memo()


def clear_memo() -> None:
    for cached in (memo.union_objects, memo.scan_sound, memo.target_eval_reads, memo.path_inputs, memo.file_facts):
        cached.cache_clear()


@contextlib.contextmanager
def scratch_origin(d: Path, files: dict[str, str], *, wb: str | None = None,
                   seeded: Callable[[Path], object] = lambda _seed: None,
                   names: RepoNames = NAMES) -> Iterator[tuple[Path, Path, Path]]:
    """(origin, seed, co): a bare origin whose main holds a nixconvoy.toml
    (its work branches work/<machine>/...), `files` and what `seeded`
    adds in the seed clone, and the checkout co cloned from it, on `wb`
    when given and the cwd throughout.  `names` other than origin/main
    name the remote and main in both clones and in the toml (the suite's
    configuration too, for the run)."""
    origin, seed, co = d / "origin.git", d / "seed", d / "homelab9"
    sh(d, "init", "--quiet", "--bare", "-b", names.main, str(origin))
    sh(d, "clone", "--quiet", "-o", names.remote, str(origin), str(seed))
    settings = toml(precheck="lint", flake_dir="nixos", targets_dir="nixos/hosts",
                    remote=names.remote, main_branch=names.main)
    if names != NAMES:
        config.set_cfg(config.parse(settings))
    put(seed, "nixconvoy.toml", settings)
    for name, text in files.items():
        put(seed, name, text)
    seeded(seed)
    sh(seed, "commit", "--quiet", "-m", "seed")
    sh(seed, "push", "--quiet", names.remote, f"HEAD:{names.main}")
    sh(d, "clone", "--quiet", "-o", names.remote, str(origin), str(co))
    prev = Path.cwd()
    os.chdir(co)
    config.set_root(co)
    try:
        if wb is not None:
            checkout.ensure_on_work_branch(wb)
        yield origin, seed, co
    finally:
        os.chdir(prev)
        config.set_root(prev)


def reach_cases(d: Path) -> None:
    """reached_targets on a scratch repo of two targets: which of them this
    checkout's work changes a read file or lock entry of, measured from
    what each target's provenance recorded of the branch."""
    scratch_env()
    wb = "work/tester/9"
    lock = {"version": 7, "root": "root", "nodes": {
        "root": {"inputs": {"nixpkgs": "nixpkgs", "p": "p", "q": "q", "r": "r"}},
        "nixpkgs": {"locked": {"rev": "n1"}}, "p": {"locked": {"rev": "p1"}}, "q": {"locked": {"rev": "q1"}},
        "r": {"locked": {"rev": "r1"}}}}
    files = {
        "nixos/flake.nix": "{\n  outputs = { self, nixpkgs, p, q, r }: {\n"
        "    hosts = [ ./hosts/a/configuration.nix ./hosts/b/configuration.nix ];\n"
        "    specialArgs = { inherit p q; };\n"
        "    checks.x86_64-linux.lint = import ./lint/check.nix {\n      inherit r;\n      root = ../.;\n    };\n"
        "    lib.lint = import ./lib/lint.nix { };\n  };\n}\n",
        "nixos/flake.lock": proc.dump_json(lock),
        # The lint reads the whole flake directory; skipped as the precheck.
        "nixos/lint/check.nix": "{ }: { src = ../.; }\n",
        "nixos/pkgs/tool.nix": "1\n",
        "nixos/pkgs/other.nix": "1\n",
        # Named like the precheck attribute, but under `lib`: flake.nix reads it.
        "nixos/lib/lint.nix": "1\n",
        "nixos/hosts/a/configuration.nix": "{ p, ... }: { imports = [ ../../modules/x.nix ]; }\n",
        "nixos/hosts/b/configuration.nix": "{ q, ... }: { imports = [ ../../modules/y.nix ]; }\n",
        "nixos/modules/x.nix": "{ pkgs, ... }: { environment.systemPackages = [ (import ../pkgs/tool.nix) ]; }\n",
        "nixos/modules/y.nix": "{ ... }: { }\n",
        "README.md": "docs\n",
    }
    with scratch_origin(d, files, wb=wb) as (_origin, _seed, co):
        targets = ["a", "b"]

        def reached(provenances: dict[str, str] | None = None) -> set[str]:
            tip = sh(co, "rev-parse", "HEAD")
            clear_memo()
            runs = {h: json.loads(text)["branches"].get(wb) for h, text in (provenances or {}).items()
                    if text.startswith('{"')}
            return memo.reached_targets(str(co), tip, targets, tip, runs)

        def provenance(**tips: str) -> str:
            return proc.dump_json({"version": 2, "main": sh(co, "rev-parse", "origin/main"),
                                     "branches": tips})

        main0 = sh(co, "rev-parse", "HEAD")
        assert reached() == set()
        put(co, "README.md", "docs, more\n", "docs")
        assert reached() == set()
        put(co, "nixos/modules/x.nix", "{ pkgs, ... }: { environment.systemPackages = [ (import ../pkgs/tool.nix) ]; x = 1; }\n", "x")
        c_x = sh(co, "rev-parse", "HEAD")
        assert reached() == {"a"}
        # Without targets_dir the [targets] tables are the inventory and
        # `dir` each one's scan root: b without one keys on flake.nix and
        # what it names outside the other targets' directories (its own
        # configuration file here), so x.nix still reaches a alone.
        tables = toml('[targets.a]\ndir = "nixos/hosts/a"\n[targets.b]\n', precheck="lint", flake_dir="nixos",
                      targets_dir="")
        config.set_cfg(config.parse(tables))
        assert config.cfg().inventory == ["a", "b"] and config.cfg().target_root("b") is None
        assert reached() == {"a"}
        # nixos/hosts holds a and b, so it is the hosts directory: a's is
        # read whole (a file nothing imports counts), b's skipped for a.
        put(co, "nixos/hosts/a/unused.nix", "{ }\n", "unused under a")
        assert reached() == {"a"}
        put(co, "nixos/hosts/b/unused.nix", "{ }\n", "unused under b")
        assert reached() == {"a", "b"}
        sh(co, "reset", "--quiet", "--hard", "HEAD~2")
        # Every table is a target, a builder's too (one that is no
        # target needs no table).
        c = config.parse(tables.replace('builders = ["{local_hostname}"]', 'builders = ["big"]')
                         + '[targets.big]\nssh_address = "me@big"\n')
        assert c.inventory == ["a", "b", "big"], c.inventory
        # A second directory holding subdirectories named after the
        # targets, which flake.nix names too (shared profiles): neither is
        # taken for the hosts directory, nothing skipped, both read whole.
        put(co, "nixos/profiles/a/p.nix", "{ }\n")
        put(co, "nixos/profiles/b/p.nix", "{ }\n")
        put(co, "nixos/flake.nix", (co / "nixos/flake.nix").read_text().replace(
            "./hosts/b/configuration.nix ];", "./hosts/b/configuration.nix ./profiles/a ./profiles/b ];"), "profiles")
        c_prof = sh(co, "rev-parse", "HEAD")
        put(co, "nixos/profiles/b/p.nix", "{ p = 1; }\n", "profile b")
        assert reached({"a": provenance(**{wb: c_prof}), "b": provenance(**{wb: c_prof})}) == {"a", "b"}
        sh(co, "reset", "--quiet", "--hard", "HEAD~2")
        with_b = tables.replace("[targets.b]\n", '[targets.b]\ndir = "nixos/hosts/b"\n')
        config.set_cfg(config.parse(with_b))
        assert config.cfg().target_root("b") == "nixos/hosts/b"
        assert reached() == {"a"}
        # A target whose directory holds the flake does not hide the other
        # targets' reads of what flake.nix names: a's configuration, and
        # so x.nix, is b's to read then.
        config.set_cfg(config.parse(with_b.replace('dir = "nixos/hosts/a"', 'dir = "nixos"')))
        assert reached() == {"a", "b"}
        scratch_env()
        # A package file counts for the targets importing it; one nothing
        # imports reaches no target, though the precheck's lint names its
        # whole directory.
        put(co, "nixos/pkgs/tool.nix", "2\n", "tool")
        put(co, "nixos/pkgs/other.nix", "2\n", "other")
        assert reached({"a": provenance(**{wb: c_x})}) == {"a"}
        c_tool = sh(co, "rev-parse", "HEAD")
        put(co, "nixos/pkgs/other.nix", "3\n", "other again")
        assert reached({"a": provenance(**{wb: c_tool}), "b": provenance(**{wb: c_tool})}) == set()
        c_tool = sh(co, "rev-parse", "HEAD")
        put(co, "nixos/lib/lint.nix", "2\n", "lib lint")
        assert reached({"a": provenance(**{wb: c_tool}), "b": provenance(**{wb: c_tool})}) == {"a", "b"}
        c_tool = sh(co, "rev-parse", "HEAD")
        # A module naming a directory that holds the flake keys its target
        # on the whole tree, and the scan says so.
        put(co, "nixos/modules/y.nix", "{ ... }: { all = ../.; }\n", "y whole")
        c_whole = sh(co, "rev-parse", "HEAD")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            assert reached({"a": provenance(**{wb: c_tool}), "b": provenance(**{wb: c_tool})}) == {"b"}
        assert "b keys on the whole nixos/ tree: nixos/modules/y.nix" in err.getvalue(), err.getvalue()
        # ...so an edit nothing imports reaches it from then on.
        put(co, "nixos/pkgs/other.nix", "4\n", "other under whole")
        assert reached({"a": provenance(**{wb: c_whole}), "b": provenance(**{wb: c_whole})}) == {"b"}
        # The repository root likewise: the flake's source is the whole repo.
        put(co, "nixos/modules/y.nix", "{ ... }: { all = ../..; }\n", "y root")
        c_root = sh(co, "rev-parse", "HEAD")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            assert reached({"a": provenance(**{wb: c_whole}), "b": provenance(**{wb: c_whole})}) == {"b"}
        assert "b keys on the whole repository: nixos/modules/y.nix" in err.getvalue(), err.getvalue()
        put(co, "README.md", "docs, under root\n", "docs under root")
        assert reached({"a": provenance(**{wb: c_root}), "b": provenance(**{wb: c_root})}) == {"b"}
        put(co, "nixos/modules/y.nix", "{ ... }: { }\n", "y plain")
        c_tool = sh(co, "rev-parse", "HEAD")
        # A lock bump reaches the targets whose files name the input.
        lock["nodes"]["q"]["locked"]["rev"] = "q2"
        put(co, "nixos/flake.lock", proc.dump_json(lock), "bump q")
        c_q = sh(co, "rev-parse", "HEAD")
        assert reached() == {"a", "b"}
        assert reached({"a": provenance(**{wb: c_tool})}) == {"b"}
        # An input only the precheck's stanza names reaches no target.
        lock["nodes"]["r"]["locked"]["rev"] = "r2"
        put(co, "nixos/flake.lock", proc.dump_json(lock), "bump r")
        assert reached({"a": provenance(**{wb: c_q}), "b": provenance(**{wb: c_q})}) == set()
        c_q = sh(co, "rev-parse", "HEAD")
        # What a target already runs of this branch is not new work for it:
        # a recorded tip between the merge base and HEAD narrows the delta,
        # one at HEAD empties it, an unknown or foreign one is ignored.
        assert reached({"a": provenance(**{wb: c_x}), "b": provenance(**{wb: c_q})}) == {"a"}
        assert reached({"a": provenance(**{wb: c_q}), "b": provenance(**{wb: c_q})}) == set()
        assert reached({"a": provenance(**{wb: "f" * 40}), "b": provenance(**{"work/other/1": c_q})}) == {"a", "b"}
        assert reached({"a": "", "b": "{not json"}) == {"a", "b"}
        # A file moved out of a directory a target reads whole changes that
        # target, though the move lists no path it reads any more.
        put(co, "nixos/hosts/a/extra.nix", "{ }\n", "extra")
        c_extra = sh(co, "rev-parse", "HEAD")
        sh(co, "mv", "nixos/hosts/a/extra.nix", "nixos/modules/extra.nix")
        sh(co, "commit", "--quiet", "-m", "moved")
        assert reached({"a": provenance(**{wb: c_extra}), "b": provenance(**{wb: c_extra})}) == {"a"}
        # An input taken as a relative path (a submodule's gitlink) is read
        # from the tree: moving it reaches the targets naming the input.
        lock["nodes"]["p"] = {"locked": {"path": "./vendor/p", "type": "path"}}
        sh(co, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},nixos/vendor/p")
        put(co, "nixos/flake.lock", proc.dump_json(lock), "p as a path input")
        c_p = sh(co, "rev-parse", "HEAD")
        sh(co, "update-index", "--add", "--cacheinfo", f"160000,{'2' * 40},nixos/vendor/p")
        sh(co, "commit", "--quiet", "-m", "p moved")
        assert reached({"a": provenance(**{wb: c_p}), "b": provenance(**{wb: c_p})}) == {"a"}
        # A recorded tip on main's side of the merge base (the branch had
        # nothing then; main moved since) is the merge base.
        upstream = sh(co, "commit-tree", f"{main0}^{{tree}}", "-p", main0, "-m", "upstream")
        sh(co, "push", "--quiet", "origin", f"{upstream}:main")
        sh(co, "fetch", "--quiet")
        sh(co, "rebase", "--quiet", "origin/main")
        assert reached({"a": provenance(**{wb: main0}), "b": provenance(**{wb: main0})}) == {"a", "b"}
        # Between two commits, as the wait for a deploy under way measures
        # its increment (reached_between): x.nix's change reaches a alone.
        tip = sh(co, "rev-parse", "HEAD")
        clear_memo()
        assert memo.reached_between(str(co), tip, targets, f"{c_x}^", c_x) == {"a"}
        assert memo.reached_between(str(co), tip, targets, c_x, c_x) == set()
        assert memo.reached_between(str(co), tip, ["b"], f"{c_x}^", c_x) == set()
        # The staged increment a deploy decides on: docs reach nothing,
        # a module its target.
        (co / "README.md").write_text("docs, staged\n")
        sh(co, "add", "README.md")
        assert not deploy.increment_reaches(checkout.staged_snapshot(), targets)
        (co / "nixos/modules/x.nix").write_text("{ ... }: { x = 2; }\n")
        sh(co, "add", "nixos/modules/x.nix")
        assert deploy.increment_reaches(checkout.staged_snapshot(), targets)
        sh(co, "reset", "--quiet", "--hard", "HEAD")
    say("reach: ok")


def lanes_cases(d: Path) -> None:
    """What a target runs of a branch, by its deploy records (lanes): the
    commit standing for the one a record holds once the branch moved, the
    targets a branch's later work is not deployed to, the record a target
    runs, an attested one included, and what a landing finds undeployed."""
    scratch_env()
    wb, other = "work/tester/9", "work/other/1"
    files = {
        "nixos/flake.nix": "{\n  outputs = { self, nixpkgs }: {\n"
        "    hosts = [ ./hosts/a/configuration.nix ./hosts/b/configuration.nix ];\n  };\n}\n",
        "nixos/flake.lock": proc.dump_json({"version": 7, "root": "root", "nodes": {"root": {"inputs": {}}}}),
        "nixos/hosts/a/configuration.nix": "{ ... }: { imports = [ ../../modules/x.nix ]; }\n",
        "nixos/hosts/b/configuration.nix": "{ ... }: { imports = [ ../../modules/y.nix ]; }\n",
        "nixos/modules/x.nix": "{ ... }: { }\n",
        "nixos/modules/y.nix": "{ ... }: { }\n",
        "README.md": "docs\n",
    }
    with scratch_origin(d, files, wb=wb) as (_origin, seed, co):
        main0 = sh(co, "rev-parse", "origin/main")
        sh(seed, "switch", "--quiet", "-c", other)
        put(seed, "nixos/modules/x.nix", "{ ... }: { x = 1; }\n", "o1: a's")
        put(seed, "nixos/modules/y.nix", "{ ... }: { y = 1; }\n", "o2: b's")
        put(seed, "README.md", "docs, more\n", "o3: nobody's")
        sh(seed, "push", "--quiet", "origin", other)
        sh(co, "fetch", "--quiet")
        tip = sh(co, "rev-parse", f"origin/{other}")
        o1, o2 = sh(co, "rev-parse", f"{tip}~2"), sh(co, "rev-parse", f"{tip}~1")

        # The commit of the branch standing for the one a record holds.
        def rebase_map(rewritten: dict[str, str]) -> None:
            """The branch's rebase map as fetched from origin."""
            checkout.write_rebase_map(other, rewritten)
            sh(co, "update-ref", f"{checkout.REBASE_MAP_REFS}/{other}", proc.rev(f"{checkout.REWRITTEN_REFS}/{other}") or "")
            sh(co, "update-ref", "-d", f"{checkout.REWRITTEN_REFS}/{other}")

        ahead = out_at(co, tip, "pending")
        was1 = sh(co, "commit-tree", f"{o1}^{{tree}}", "-p", main0, "-m", "o1 before a rebase")
        assert lanes.carried_commit(other, o1, tip) == o1 and lanes.carried_commit(other, tip, tip) == tip
        assert lanes.carried_commit(other, ahead, tip) == tip  # its push on its way
        # Reset back within its increments: what is left of it.
        assert lanes.carried_commit(other, tip, o2) == o2
        # No rebase map places it: dropped, as is a commit not here at all.
        assert lanes.carried_commit(other, was1, tip) is None and lanes.carried_commit(other, "f" * 40, tip) is None
        # A rebase's rewrite.
        rebase_map({was1: o1})
        assert lanes.carried_commit(other, was1, tip) == o1
        assert lanes.carried_commit(other, out_at(co, main0, "never replayed"), tip) is None
        # One the rebase dropped (its change upstream already) stands for
        # the one before it; one not in this repository, for its rewrite -
        # unless the branch dropped that since.
        assert lanes.carried_commit(other, out_at(co, was1, "dropped by the rebase"), tip) == o1
        rebase_map({was1: o1, "e" * 40: o2, "d" * 40: was1})
        assert lanes.carried_commit(other, "e" * 40, tip) == o2 and lanes.carried_commit(other, "d" * 40, tip) is None
        rebase_map({was1: o1})
        assert checkout.read_rebase_map(other) == {was1: o1}
        assert checkout.read_rebase_map(wb) == {} and checkout.read_rebase_map(wb, local=True) == {}

        # An increment a target was switched onto, minted anew by a redone
        # stage (or a re-run) before the branch took it: superseded by the
        # branch's commit of the same change, else it stands for its parent.
        minted = sh(co, "commit-tree", f"{tip}^{{tree}}", "-p", o2, "-m", "o3, as a first stage minted it")
        minted2 = sh(co, "commit-tree", f"{o2}^{{tree}}", "-p", o1, "-m", "o2, as a first stage minted it")
        apart = sh(co, "commit-tree", f"{o1}^{{tree}}", "-p", o2, "-m", "a change the branch never took")
        assert lanes.carried_commit(other, minted, tip) == o2

        def ran(c: str, branch: str = other) -> dict[str, object]:
            return {"branches": {other: c}, "pending": {"branch": branch, "head": c}}

        assert deploy.superseded(other, tip, [ran(minted), ran(minted2), ran(o2), ran(apart)]) == {
            minted: tip, minted2: o2}
        assert deploy.superseded(other, tip, [ran(minted, branch=wb), {"branches": {other: minted}}]) == {}
        # The same change on another parent (o2 between them on the branch):
        # the branch's commit carries o2, which a target running it lacks.
        readme = sh(co, "rev-parse", f"{tip}:README.md")
        tree = proc.out(["git", "mktree"], cwd=str(co), input="\n".join(
            f"100644 blob {readme}\tREADME.md" if ln.endswith("\tREADME.md") else ln
            for ln in sh(co, "ls-tree", o1).splitlines()) + "\n")
        displaced = sh(co, "commit-tree", tree, "-p", o1, "-m", "o3 before o2")
        assert deploy.superseded(other, tip, [ran(displaced)]) == {}
        # A patch that is no UTF-8 (a small secret diffs as text) has its patch-id all the same.
        secret = d / "secret.age"
        secret.write_bytes(b"\xd0\xff age\r\n")
        blob = sh(co, "hash-object", "-w", str(secret))
        tree = proc.out(["git", "mktree"], cwd=str(co), input=f"100644 blob {blob}\tsecret.age\n")
        raw = sh(co, "commit-tree", tree, "-p", main0, "-m", "a secret")
        assert list(deploy.patch_ids("--no-walk", raw)) == [raw]
        rebase_map({was1: o1, minted: tip})
        assert lanes.carried_commit(other, minted, tip) == tip
        assert deploy.superseded(other, tip, [ran(minted)]) == {}, "the rebase map places it already"
        rebase_map({was1: o1})
        # This repository's map merged with origin's: its own entries first,
        # origin's where its own is no rewrite the branch holds.
        checkout.write_rebase_map(other, {was1: "f" * 40, "e" * 40: o2})
        checkout.merge_rebase_map(other, tip)
        assert checkout.read_rebase_map(other, local=True) == {was1: o1, "e" * 40: o2}
        sh(co, "update-ref", "-d", f"{checkout.REWRITTEN_REFS}/{other}")

        # The targets behind the branch: those reading what it changed past
        # the commit their record holds.
        head = sh(co, "rev-parse", "HEAD")

        def behind(**held: str | None) -> dict[str, str]:
            clear_memo()
            docs: dict[str, dict[str, object] | None] = {
                h: None if c is None else {"branches": {other: c} if c else {}} for h, c in held.items()}
            return lanes.lagging(str(co), head, other, tip, docs)

        assert behind(a=o1, b=o1) == {"b": o1}  # o2 is b's; o3 nobody's
        assert behind(a=o2, b=o2) == {} and behind(a=tip, b=tip) == {}
        assert behind(a=None, b="") == {"a": "", "b": ""}  # no record, or none of the branch
        assert behind(a=was1, b=o2) == {}  # a runs o1 as it was before the rebase
        assert behind(a="", b=o1) == {"a": "", "b": o1}
        clear_memo()
        assert lanes.cuts(str(co), head, [(other, tip)], {"a": None, "b": {"branches": {other: o1}}}) == [
            ("a", other, ""), ("b", other, o1)]

        # The record a target runs: its provenance's, or an attested one
        # chained on that with the system it runs.
        def history(target: str, sha: str) -> None:
            sh(co, "update-ref", f"refs/remotes/origin/{checkout.DEPLOYED_PREFIX}/{target}", sha)

        def record(parent: str, **doc: object) -> str:
            return checkout.record_commit("a", head, [parent, main0], "s", proc.dump_json(doc))

        rec = record("", toplevel=NEW, branches={other: o1})
        provenance = proc.dump_json({"toplevel": NEW, "record": rec, "branches": {other: o1}})
        assert lanes.running_record("a", provenance, OLD) is None and lanes.running_record("a", "{not json", NEW) is None
        assert lanes.running_record("a", proc.dump_json({"toplevel": NEW}), NEW) == ({"toplevel": NEW}, "")
        ran = lanes.running_record("a", provenance, NEW)
        assert ran is not None and ran[1] == rec and ran[0]["branches"] == {other: o1}
        history("a", rec)
        assert lanes.running_record("a", provenance, NEW) == ran and lanes.history_doc("a") == lanes.record_doc(rec)
        attested = record(rec, toplevel=NEW, attested=True, branches={other: tip})
        history("a", attested)
        ran = lanes.running_record("a", provenance, NEW)
        assert ran is not None and ran[1] == attested and ran[0]["branches"] == {other: tip}
        # Not one of another system, a switch's record, or a history not chained on the provenance's.
        history("a", record(attested, toplevel=OLD, attested=True, branches={}))
        assert lanes.running_record("a", provenance, NEW) == ran
        history("a", record(rec, toplevel=NEW, branches={other: tip}))
        assert lanes.running_record("a", provenance, NEW) == (json.loads(provenance), rec)
        history("a", record("", toplevel=NEW, attested=True, branches={other: tip}))
        assert lanes.running_record("a", provenance, NEW) == (json.loads(provenance), rec)

        # The record a target's next one chains on: the one it runs, its
        # provenance's when that names one not here - or, the provenance
        # being another system's (a switch rolled back once its guard had
        # let go), the tip of its history, not the record nothing ran.
        def chained(text: str, running: str) -> str:
            return deploy.chains_on("a", lanes.running_record("a", text, running))

        unpushed_rec = record("", toplevel=NEW)
        history("a", rec)
        assert chained(provenance, NEW) == rec
        assert chained(proc.dump_json({"toplevel": NEW, "record": unpushed_rec}), NEW) == unpushed_rec
        # One naming no record, or none here, leaves the history's tip too.
        gone = proc.dump_json({"toplevel": NEW, "record": "e" * 40})
        assert chained(gone, NEW) == rec and chained(proc.dump_json({"toplevel": NEW}), NEW) == rec
        rolled_back = record(rec, toplevel="/nix/store/rolled-back")
        mine = {"machine": "tester", "checkout": str(Path.cwd())}
        stale = proc.dump_json({"toplevel": "/nix/store/rolled-back", "record": rolled_back, "by": mine})
        assert chained(stale, NEW) == rec and chained("", NEW) == rec and chained("{not json", NEW) == rec
        assert deploy.chains_on("never-deployed", None) == ""
        assert deploy.chains_on("never-deployed", ({"toplevel": NEW}, "")) == ""

        # The record an earlier run here left unpushed: one the target
        # runs, by this checkout, that its history lacks.
        def unpushed(text: str, running: str, me: str = "tester") -> str:
            return deploy.unrecorded("a", lanes.running_record("a", text, running), text, me)

        ran_unpushed = record(rec, toplevel="/nix/store/next")
        claim = proc.dump_json({"toplevel": "/nix/store/next", "record": ran_unpushed, "by": mine})
        assert unpushed(claim, "/nix/store/next") == ran_unpushed
        assert unpushed(claim, "/nix/store/next", me="other") == ""
        assert unpushed(stale, NEW) == "", "rolled back: nothing ran the record"
        assert unpushed(proc.dump_json({"toplevel": NEW, "record": "e" * 40, "by": mine}), NEW) == ""
        history("a", ran_unpushed)
        assert unpushed(claim, "/nix/store/next") == ""
        history("a", record(ran_unpushed, toplevel="/nix/store/later"))
        assert unpushed(claim, "/nix/store/next") == "", "a later deploy chained on it"
        sh(co, "update-ref", "-d", f"refs/remotes/origin/{checkout.DEPLOYED_PREFIX}/a")
        assert unpushed(claim, "/nix/store/next") == ran_unpushed

        # What a landing finds not deployed: by the history branches alone.
        for h in ("a", "b"):
            sh(co, "update-ref", "-d", f"refs/remotes/origin/{checkout.DEPLOYED_PREFIX}/{h}")
        put(co, "nixos/modules/x.nix", "{ ... }: { mine = 1; }\n", "c1: a's")
        c1 = sh(co, "rev-parse", "HEAD")

        def undeployed() -> list[str]:
            clear_memo()
            return lanes.undeployed(wb, "HEAD", str(co))

        assert undeployed() == ["a"]
        history("a", record("", toplevel=NEW, branches={wb: c1}))
        assert undeployed() == []
        put(co, "nixos/modules/y.nix", "{ ... }: { mine = 1; }\n", "c2: b's")
        assert undeployed() == ["b"]
        history("b", record("", toplevel=NEW, branches={wb: c1}))
        assert undeployed() == ["b"]
        history("b", record("", toplevel=NEW, branches={wb: sh(co, "rev-parse", "HEAD")}))
        assert undeployed() == []
        # The landing itself: refused on them unless --not-yet-deployed.
        sh(co, "update-ref", "-d", f"refs/remotes/origin/{checkout.DEPLOYED_PREFIX}/b")
        assert f"{wb} is not yet deployed to b:" in dies(lambda: commands.holds(wb, "HEAD"))
        assert "landing with b not yet deployed" in printed(lambda: commands.holds(wb, "HEAD", not_yet_deployed=True))
        assert not sh(co, "worktree", "list").count("deploy-wt")
    say("lanes: ok")


FAKE_GIT = r"""#!{python}
# Each network command takes the first line of the plan off it - `<before|after> <error>` -
# and fails with that error, before or after git ran; with no line left, it is git's own.
import pathlib, subprocess, sys
ERRORS = {{
    "http": "error: RPC failed; HTTP 502 curl 22 The requested URL returned error: 502\n",
    "inband": "remote: Internal Server Error\n ! [remote rejected] x -> y (Internal Server Error)\n",
    "refused": " ! [rejected] x -> y (fetch first)\n",
    "stall": "error: RPC failed; curl 28 Operation too slow. Less than 1 bytes/sec transferred the last 10 seconds\n",
}}
args = sys.argv[1:]
verb = next(a for i, a in enumerate(args) if not a.startswith("-") and (i == 0 or args[i - 1] != "-c"))
plan = pathlib.Path({plan!r})
lines = plan.read_text().splitlines() if verb in ("push", "fetch", "ls-remote") else []
if verb in ("push", "fetch", "ls-remote"):
    with plan.with_suffix(".calls").open("a") as calls:
        calls.write(verb + "\n")
if not lines:
    sys.exit(subprocess.run([{git!r}, *args]).returncode)
plan.write_text("".join(ln + "\n" for ln in lines[1:]))
when, error = lines[0].split()
if when == "after":
    subprocess.run([{git!r}, *args], capture_output=True)
sys.stderr.write(ERRORS[error])
sys.exit(1)
"""


def remote_cases(d: Path) -> None:
    """git_remote against an origin that fails on its own side (a fake git
    ahead on PATH): retried whether or not the command landed, a leased
    deletion that landed not repeated, any other failure and a spent
    budget left as they are; git() runs no network verb."""
    scratch_env()
    wb = "work/tester/9"
    with scratch_origin(d, {"a.txt": "one\n"}) as (origin, _seed, co):
        sh(co, "checkout", "--quiet", "-b", wb)
        stub, plan = d / "stub", d / "plan"
        stub.mkdir()
        (stub / "git").write_text(FAKE_GIT.format(python=sys.executable, plan=str(plan), git=shutil.which("git")))
        (stub / "git").chmod(0o755)

        def planned(*failures: str) -> None:
            plan.write_text("".join(f + "\n" for f in failures))
            plan.with_suffix(".calls").write_text("")

        def calls() -> list[str]:
            return plan.with_suffix(".calls").read_text().split()

        def at(ref: str) -> str:
            return sh(origin, "rev-parse", "-q", "--verify", ref)

        def gone(ref: str) -> bool:
            return not sh(origin, "for-each-ref", ref)
        base = sh(co, "rev-parse", "HEAD")
        with mock.patch.dict(os.environ, {"PATH": f"{stub}{os.pathsep}{os.environ['PATH']}"}), \
                mock.patch.object(proc, "RETRY_WAITS", (0.01, 0.01)):
            # Refused in-band before anything landed: the retry lands it, said once.
            planned("before inband")
            put(co, "b.txt", "b\n", "b")
            b = sh(co, "rev-parse", "HEAD")
            lease = f"--force-with-lease=refs/heads/{wb}:"
            note = warned(lambda: proc.git_remote("push", "origin", f"{wb}:refs/heads/{wb}", lease))
            assert note == ("note: git push: the remote failed on its own side (remote: Internal Server Error); "
                            "retrying in 0.01 s\n"), note
            assert calls() == ["push", "push"] and at(wb) == b
            # Landed, then an HTTP 5xx: the same push again finds it done, the lease as it was.
            planned("after http")
            put(co, "c.txt", "c\n", "c")
            c = sh(co, "rev-parse", "HEAD")
            with contextlib.redirect_stderr(io.StringIO()):
                proc.git_remote("push", "origin", f"{wb}:refs/heads/{wb}", f"{lease}{b}")
            assert calls() == ["push", "push"] and at(wb) == c
            assert sh(co, "rev-parse", f"refs/remotes/origin/{wb}") == c
            # A push cut off as stalled is not asked again: the stall guard bounds it.
            planned("before stall")
            p = proc.git_remote("push", "origin", f"{wb}:refs/heads/{wb}", check=False)
            assert p.returncode != 0 and not p.retried and calls() == ["push"]
            # A refusal settles a push, unless it answers the retry of one that may be going through yet.
            planned("before refused")
            p = proc.git_remote("push", "origin", f"{wb}:refs/heads/{wb}", check=False)
            assert p.returncode != 0 and proc.refused(p) and calls() == ["push"]
            planned("before http", "before refused")
            with contextlib.redirect_stderr(io.StringIO()):
                p = proc.git_remote("push", "origin", f"{wb}:refs/heads/{wb}", check=False)
            assert p.returncode != 0 and p.retried and not proc.refused(p) and calls() == ["push", "push"]
            # A fetch, and the failures a retry may follow: two.
            planned("before http", "before inband")
            with contextlib.redirect_stderr(io.StringIO()):
                assert checkout.fetch_origin().returncode == 0
            assert calls() == ["fetch"] * 3
            planned("before http", "before http", "before http")
            with contextlib.redirect_stderr(io.StringIO()):
                p = proc.git_remote("ls-remote", "origin", check=False)
            assert p.returncode == 1 and "error: 502" in p.stderr and calls() == ["ls-remote"] * 3
            # Any other failure is the command's answer, as is a server error past the time given.
            planned("before refused")
            assert warned(lambda: proc.git_remote("push", "origin", f"{wb}:refs/heads/{wb}", check=False)) == ""
            assert calls() == ["push"]
            planned("before http")
            with mock.patch.object(proc, "RETRY_WAITS", (30, 30)):
                p = proc.git_remote("fetch", "--quiet", "origin", check=False, timeout=20)
            assert p.returncode == 1 and calls() == ["fetch"]
            # A leased deletion that landed: its ref gone is all there was to do...
            ref, other = "refs/nixconvoy/t/one", "refs/nixconvoy/t/two"
            sh(co, "push", "--quiet", "origin", f"{c}:{ref}", f"{c}:{other}")
            planned("after inband")
            with contextlib.redirect_stderr(io.StringIO()):
                p = proc.git_remote("push", "origin", *checkout.delete_args({ref: c}), check=False)
            assert p.returncode == 0 and calls() == ["push", "ls-remote"] and gone(ref)
            # ...asked again when the remote fails to say so, the server error the answer if it never does...
            for failures, rc in ((["before http"], 0), (["before http", "before inband"], 1)):
                sh(co, "push", "--quiet", "origin", f"{c}:{ref}")
                planned("after inband", *failures)
                with contextlib.redirect_stderr(io.StringIO()):
                    p = proc.git_remote("push", "origin", *checkout.delete_args({ref: c}), check=False)
                assert p.returncode == rc and calls() == ["push", "ls-remote", "ls-remote"] and gone(ref), p
                assert rc == 0 or ("Internal Server Error" in p.stderr and "stale info" not in p.stderr), p
            # ...one that did not is made again, with what the first left undone...
            sh(co, "push", "--quiet", "origin", f"{c}:{ref}")
            sh(co, "push", "--quiet", "origin", f":{other}")
            planned("before inband")
            with contextlib.redirect_stderr(io.StringIO()):
                p = proc.git_remote("push", "origin", *checkout.delete_args({ref: c, other: c}), check=False)
            assert p.returncode == 0 and calls() == ["push", "ls-remote", "push"] and gone(ref)
            # ...and beside other refs in an atomic push, those are pushed again without it.
            sh(co, "push", "--quiet", "origin", f"{c}:{ref}")
            planned("after http")
            with contextlib.redirect_stderr(io.StringIO()):
                p = proc.git_remote("push", "--atomic", "origin", f"+{base}:{other}", f":{ref}",
                                    f"--force-with-lease={ref}:{c}", check=False)
            assert p.returncode == 0 and calls() == ["push", "ls-remote", "push"] and gone(ref) and at(other) == base
            # A ref another writer put there since is still refused.
            sh(co, "push", "--quiet", "origin", f"{base}:{ref}")
            planned("before inband")
            with contextlib.redirect_stderr(io.StringIO()):
                p = proc.git_remote("push", "origin", *checkout.delete_args({ref: c}), check=False)
            assert p.returncode != 0 and "stale info" in p.stderr and at(ref) == base
        # What the remote alone can have caused, and what a network or another writer can too.
        for theirs in ("fatal: unable to access 'https://o/r.git/': The requested URL returned error: 503",
                       "error: RPC failed; HTTP 500 curl 22 The requested URL returned error: 500",
                       " ! [remote rejected] a -> b (internal server error)",
                       "remote: fatal error in commit_refs\n ! [remote rejected] a -> b (failure)",
                       "remote: fatal error in commit_refs_rules",
                       "remote: Unexpected system error after push was received.",
                       "fatal: remote error: \n  Storage server temporarily offline. See https://status.github.com"):
            assert proc.SERVER_ERROR.search(theirs), theirs
        stall = "error: RPC failed; curl 28 Operation too slow. Less than 1 bytes/sec transferred the last 10 seconds"

        def said(stderr: str) -> proc.Completed:
            return proc.Completed([], 1, "", stderr)

        # What the remote refused for good, and what another try may get through.
        for final in (" ! [rejected] a -> b (fetch first)", " ! [remote rejected] a -> b (hook declined)",
                      "fatal: unable to access 'https://o/r.git/': The requested URL returned error: 403",
                      "remote: Repository not found.\nfatal: repository 'https://o/r.git/' not found"):
            assert proc.refused(said(final)), final
        for open_ in (stall, " ! [remote rejected] a -> b (Internal Server Error)",
                      "fatal: unable to access 'https://o/r.git/': The requested URL returned error: 429",
                      "fatal: unable to access 'https://o/r.git/': Could not resolve host: o"):
            assert not proc.refused(said(open_)), open_
        for other in ("error: RPC failed; curl 92 HTTP/2 stream 5 was not closed cleanly: INTERNAL_ERROR (err 2)", stall,
                      "error: RPC failed; curl 56 Recv failure: Connection reset by peer",
                      "fatal: the remote end hung up unexpectedly", " ! [remote rejected] a -> b (failure)",
                      " ! [remote rejected] a -> b (cannot lock ref 'refs/heads/b')",
                      " ! [rejected] a -> b (stale info)", "The requested URL returned error: 429",
                      "fatal: unable to access 'https://o/r.git/': The requested URL returned error: 403"):
            assert not proc.SERVER_ERROR.search(other), other
        for local in (("fetch", "--quiet", "origin"), ("submodule", "update", "--init")):
            try:
                proc.git(*local)
            except AssertionError as e:
                assert "git_remote" in str(e), e
            else:
                raise AssertionError(f"git() ran {local}")
    say("remote: ok")


def names_cases(d: Path) -> None:
    """nixconvoy.toml's `remote` and `main_branch`: a repository whose
    remote is `up` and whose main is `trunk`, through the rebase and union
    cores, land, status and the prompt's note."""
    scratch_env()
    names = RepoNames("up", "trunk")
    wb, other = "work/tester/9", "work/other/1"
    with scratch_origin(d, {"a.txt": "one\n"}, wb=wb, names=names) as (_origin, seed, co):
        assert checkout.current_branch() == wb
        assert sh(co, "config", f"branch.{wb}.merge") == "refs/heads/trunk"
        assert sh(co, "config", f"branch.{wb}.remote") == "up" and sh(co, "remote") == "up"
        # An upstream on another remote is re-pointed.
        sh(co, "remote", "add", "origin", str(_origin))
        sh(co, "config", f"branch.{wb}.remote", "origin")
        checkout.ensure_on_work_branch(wb)
        assert sh(co, "config", f"branch.{wb}.remote") == "up"
        sh(co, "remote", "remove", "origin")
        put(seed, "a.txt", "ONE\n", "upstream")
        sh(seed, "push", "--quiet", "up", "HEAD:trunk")
        sh(co, "fetch", "--quiet")
        put(co, "b.txt", "local\n", "local")
        checkout.ensure_rebased()
        assert proc.is_ancestor("refs/remotes/up/trunk", "HEAD") and (co / "a.txt").read_text() == "ONE\n"
        assert sh(co, "log", "--format=%s", "up/trunk..HEAD") == "local"
        put(seed, "a.txt", "UNO\n", "upstream 2")
        sh(seed, "push", "--quiet", "up", "HEAD:trunk")
        sh(co, "fetch", "--quiet")
        put(co, "a.txt", "one\nlocal\n")
        assert f"rebasing {wb} onto up/trunk is not clean" in dies(checkout.ensure_rebased)
        sh(co, "restore", "--staged", "--worktree", "a.txt")
        checkout.ensure_rebased()
        # The union: the other branch, on up, merged on up/trunk.
        sh(seed, "switch", "--quiet", "-c", other)
        put(seed, "o.txt", "other\n", "other")
        sh(seed, "push", "--quiet", "up", other)
        sh(co, "fetch", "--quiet")
        fetched: Future[subprocess.CompletedProcess[str]] = Future()
        fetched.set_result(subprocess.CompletedProcess([], 0))
        q = UnionQueries(lambda: "HEAD", fetched, lambda: None, lambda *_: False)
        try:
            done = guard.decide(UnionParams(names, wb, False, proc.rev("refs/remotes/up/trunk")), q)
        finally:
            q.drop()
        assert done.branches == [(other, sh(co, "rev-parse", f"up/{other}"))], done
        assert sh(co, "rev-parse", f"{done.union}^") == sh(co, "rev-parse", "up/trunk")
        # The prompt's notes, and status.
        checkout.note_prefix(co)
        assert (co / ".git/nixconvoy/main-ref").read_text() == "up/trunk\n"
        assert f"{wb} +1" in printed(commands.status)
        # A landing: trunk on up moves, the branch is reset onto it (no
        # flake here to tell what it has not deployed).
        mock.patch.object(lanes, "undeployed", lambda *_: []).start()
        put(co, "COMMIT_MSG.md", "mine\n", "msg")
        sh(co, "push", "--quiet", "up", wb)
        commands.land()
        trunk = sh(co, "rev-parse", "up/trunk")
        assert sh(co, "log", "-1", "--format=%s", trunk) == "mine"
        assert sh(co, "rev-parse", "HEAD") == trunk and sh(co, "rev-parse", f"up/{wb}") == trunk
        assert "b.txt" in sh(co, "ls-tree", "--name-only", trunk).split()
        assert f"{wb} = up/trunk (idle)" in printed(commands.status)
    config.set_cfg(config.parse(toml()))


def landing_rebase_cases(d: Path) -> None:
    """The rebase core past what a landing squashed and through the
    conflicts mergiraf solves: a branch carrying another's commits that
    main now holds as one squash replays its own alone; two imports added
    at the same spot merge structurally."""
    scratch_env()
    wb, other = "work/tester/9", "work/other/1"
    files = {"a.txt": "one\ntwo\nthree\n", "m.py": "import os\n"}
    with scratch_origin(d, files, wb=wb) as (_origin, seed, co):
        # The other branch: two commits to one line, which this branch sits
        # on; then landed on main as one squash.
        sh(seed, "switch", "--quiet", "-c", other)
        put(seed, "a.txt", "one\nTWO-x1\nthree\n", "x1")
        put(seed, "a.txt", "one\nTWO-x2\nthree\n", "x2")
        sh(seed, "push", "--quiet", "origin", other)
        sh(co, "fetch", "--quiet")
        sh(co, "rebase", "--quiet", f"origin/{other}")
        put(co, "b.txt", "local\n", "local")
        sh(seed, "switch", "--quiet", "main")
        squash = sh(seed, "commit-tree", f"{other}^{{tree}}", "-p", "main", "-m", "landing of other")
        sh(seed, "push", "--quiet", "origin", f"{squash}:main")
        sh(seed, "reset", "--quiet", "--hard", squash)
        sh(co, "fetch", "--quiet")
        checkout.ensure_rebased()
        assert sh(co, "rev-parse", "HEAD~1") == squash
        assert sh(co, "log", "--format=%s", "origin/main..HEAD") == "local"
        assert (co / "a.txt").read_text() == "one\nTWO-x2\nthree\n"

        # An import added on each side at the same spot: git stops, mergiraf keeps both.
        put(seed, "m.py", "import os\nimport re\n", "re")
        sh(seed, "push", "--quiet", "origin", "HEAD:main")
        sh(co, "fetch", "--quiet")
        put(co, "m.py", "import os\nimport sys\n", "sys")
        checkout.ensure_rebased()
        assert (co / "m.py").read_text() == "import os\nimport re\nimport sys\n", (co / "m.py").read_text()
        assert sh(co, "log", "--format=%s", "origin/main..HEAD") == "sys\nlocal"
        assert checkout.git_op_in_progress() is None and not sh(co, "status", "--porcelain")

        # A side's deletion is nobody's to solve: left as it was.
        sh(seed, "rm", "--quiet", "m.py")
        sh(seed, "commit", "--quiet", "-m", "gone")
        sh(seed, "push", "--quiet", "origin", "HEAD:main")
        sh(co, "fetch", "--quiet")
        put(co, "m.py", "import os\nimport sys\nimport re\n", "still")
        before = sh(co, "rev-parse", "HEAD")
        assert "not clean" in dies(checkout.ensure_rebased)
        assert sh(co, "rev-parse", "HEAD") == before and checkout.git_op_in_progress() is None
        assert not sh(co, "status", "--porcelain")

    # Sitting exactly on the other's tip, its state set aside as the core's
    # tmp commits: those never pass for the landed prefix (the pops after
    # the rebase would take main's own commits).
    for stale in ("origin.git", "seed", "homelab9"):
        remove_tree(d / stale)
    with scratch_origin(d, files, wb=wb) as (_origin, seed, co):
        sh(seed, "switch", "--quiet", "-c", other)
        put(seed, "a.txt", "one\nTWO-x1\nthree\n", "x1")
        put(seed, "a.txt", "one\nTWO-x2\nthree\n", "x2")
        sh(seed, "push", "--quiet", "origin", other)
        sh(co, "fetch", "--quiet")
        sh(co, "rebase", "--quiet", f"origin/{other}")
        put(co, "COMMIT_MSG.md", "mine\n")
        (co / "a.txt").write_text("one\nTWO-x2\nTHREE\n")
        sh(seed, "switch", "--quiet", "main")
        squash = sh(seed, "commit-tree", f"{other}^{{tree}}", "-p", "main", "-m", "landing of other")
        sh(seed, "push", "--quiet", "origin", f"{squash}:main")
        sh(co, "fetch", "--quiet")
        checkout.ensure_rebased()
        assert sh(co, "rev-parse", "HEAD") == squash
        assert sh(co, "diff", "--cached", "--name-only") == "COMMIT_MSG.md"
        assert sh(co, "diff", "--name-only") == "a.txt" and (co / "a.txt").read_text() == "one\nTWO-x2\nTHREE\n"


def counterpart_cases(d: Path) -> None:
    """A replayed commit's pin after its submodule's rebase onto a landing
    (submodule.counterpart): its own rewrite; for a commit the rebase
    dropped, the rewrite of the one before it, or the default branch's
    tip with none before it; for one of the landed prefix, the commit that
    landed it; one the rebased branch holds, itself; one unknown here, the
    rebased tip; never behind the pin the rebase has there."""
    scratch_env()
    from nixconvoy import submodule  # noqa: PLC0415 - after scratch_env's config
    r = d / "dep"
    sh(d, "init", "--quiet", "-b", "main", str(r))

    def commit(name: str) -> str:
        put(r, f"{name}.txt", f"{name}\n", name)
        return sh(r, "rev-parse", "HEAD")
    base = commit("base")
    landed, a1, a2, a3 = commit("landed"), commit("a1"), commit("a2"), commit("a3")
    sh(r, "switch", "--quiet", "-c", "upstream-first", base)
    upstream_first = commit("x1")  # its change upstream already: dropped with nothing before it
    sh(r, "switch", "--quiet", "-c", "onto", base)
    landing, onto = commit("landing"), commit("landed since")
    a1r, a3r = commit("a1 rebased"), commit("a3 rebased")
    pending = submodule.Pending(submodule.Sub("dep", r, "dep", r, ".nixconvoy_submodule_dep.json"), "wb", a3, a3r,
                                {a1: a1r, a3: a3r}, frozenset({landed}), landing, onto)
    assert [submodule.counterpart(pending, p, landing) for p in (a1, a2, a3, landed, upstream_first, a1r, "0" * 40)] \
        == [a1r, a1r, a3r, landing, onto, a1r, a3r]
    assert [submodule.counterpart(pending, p, onto) for p in (base, landed, a1)] == [onto, onto, a1r]
    say("counterparts: ok")


def git_cases(d: Path) -> None:
    """The rebase and union cores (switch-guard/src/plan/) driven through
    nixconvoy's git queries in scratch clones of a scratch origin; pull,
    close, prune and undeploy on them."""
    scratch_env()

    def state(where: Path) -> tuple[str, ...]:
        return (sh(where, "rev-parse", "HEAD"), sh(where, "diff", "--cached"), sh(where, "diff"),
                sh(where, "status", "--porcelain"))

    wb = "work/tester/9"
    with scratch_origin(d, {"a.txt": "one\ntwo\nthree\n"}, wb=wb) as (origin, seed, co):
        assert checkout.current_branch() == wb
        assert sh(co, "config", f"branch.{wb}.merge") == "refs/heads/main"
        put(co, "b.txt", "local\n", "local")
        put(co, "COMMIT_MSG.md", "mine\n", "msg")
        put(seed, "a.txt", "ONE\ntwo\nthree\n", "upstream")
        sh(seed, "push", "--quiet", "origin", "HEAD:main")
        sh(co, "fetch", "--quiet")

        # with_main: origin/main merged in aside, the same commit each
        # time, the checkout where it was.
        before = state(co)
        merged = checkout.with_main("HEAD")
        assert merged != "HEAD" and checkout.with_main("HEAD") == merged and state(co) == before
        assert sh(co, "show", f"{merged}:a.txt") == "ONE\ntwo\nthree" and sh(co, "show", f"{merged}:b.txt") == "local"

        # Staged, unstaged and untracked changes ride the rebase.
        put(co, "a.txt", "one\ntwo\nTHREE\n")
        (co / "b.txt").write_text("local, unstaged\n")
        (co / "u.txt").write_text("untracked\n")
        checkout.ensure_rebased()
        assert proc.is_ancestor("refs/remotes/origin/main", "HEAD")
        assert sh(co, "diff", "--cached", "--name-only") == "a.txt"
        assert sh(co, "diff", "--name-only") == "b.txt"
        assert (co / "a.txt").read_text() == "ONE\ntwo\nTHREE\n"
        assert "?? u.txt" in sh(co, "status", "--porcelain")
        assert sh(co, "log", "-1", "--format=%s") == "msg"
        assert checkout.with_main("HEAD") == "HEAD"
        assert checkout.with_main("refs/remotes/origin/main^") == proc.rev("refs/remotes/origin/main")

        # A conflicting staged change: left exactly as it was.
        put(seed, "a.txt", "ONE\nTWO-upstream\nthree\n", "upstream 2")
        sh(seed, "push", "--quiet", "origin", "HEAD:main")
        sh(co, "fetch", "--quiet")
        put(co, "a.txt", "one\nTWO-local\nTHREE\n")
        before = state(co)
        err = dies(checkout.ensure_rebased)
        assert f"rebasing {wb} onto origin/main is not clean" in err, err
        assert state(co) == before and checkout.git_op_in_progress() is None
        conflicting = checkout.staged_snapshot()
        assert "origin/main does not merge cleanly" in dies(lambda: checkout.with_main(conflicting))
        sh(co, "restore", "--staged", "--worktree", "a.txt")
        checkout.ensure_rebased()

        # A dead run's tmp commit is popped back into the index.
        sh(co, "add", "b.txt")
        sh(co, "commit", "--quiet", "-m", "tmp: staged (ensure_rebased)")
        checkout.pop_tmp_commits()
        assert sh(co, "log", "-1", "--format=%s") == "msg"
        assert sh(co, "diff", "--cached", "--name-only") == "b.txt"
        sh(co, "commit", "--quiet", "-m", "b")

        # The union: another branch merged, COMMIT_MSG.md dropped.
        sh(seed, "switch", "--quiet", "-c", "work/other/1")
        put(seed, "o.txt", "other\n", "other")
        put(seed, "COMMIT_MSG.md", "theirs\n", "their msg")
        sh(seed, "push", "--quiet", "origin", "work/other/1")
        sh(co, "fetch", "--quiet")
        fetched: Future[subprocess.CompletedProcess[str]] = Future()
        fetched.set_result(subprocess.CompletedProcess([], 0))
        staged: list[list[str]] = []
        refreshes: list[str] = []

        laned: list[tuple[list[str], list[tuple[str, str]], list[str]]] = []

        def stage(wt: str, union: str, listed: list[str], branches: list[tuple[str, str]],
                  lanes: list[tuple[str, Lane]]) -> bool:
            assert sh(Path(wt), "rev-parse", "HEAD") == union
            assert listed == ["work/{local_hostname}/"], listed
            assert [b for b, _ in branches] == ["work/other/1"], branches
            staged.append(sorted(p.name for p in Path(wt).iterdir()))
            for lwt, lane in lanes:
                assert sh(Path(lwt), "rev-parse", "HEAD") == lane.union and (lwt == wt) == (lane.union == union)
                laned.append((lane.targets, lane.branches, sorted(p.name for p in Path(lwt).iterdir())))
            return False

        def union(main0: str | None = None, as_if: dict[str, str] | None = None,
                  cuts: list[tuple[str, str, str]] | None = None) -> tuple[UnionOutcome, str]:
            q = UnionQueries(lambda: "HEAD", fetched, lambda: refreshes.append("r"), stage,
                             cuts=None if cuts is None else lambda _wt, _union, _branches: cuts, as_if=as_if)
            try:
                with contextlib.redirect_stdout(io.StringIO()) as said:
                    done = guard.decide(UnionParams(NAMES, wb, False, main0 or proc.rev("refs/remotes/origin/main")), q)
            finally:
                q.drop()
            return done, said.getvalue()

        done, _ = union()
        assert done.branches == [("work/other/1", proc.rev("refs/remotes/origin/work/other/1"))], done
        assert sh(co, "rev-parse", f"{done.union}^") == proc.rev("refs/remotes/origin/main")
        assert staged == [[".git", "a.txt", "b.txt", "nixconvoy.toml", "o.txt"]], staged
        # Targets running less of the branch get a union of their own: x
        # the branch's first commit alone (the same tree, so the same
        # union: its worktree shared), y none of it, in a worktree of its
        # own; z, at its tip, is in no lane.
        tip = proc.rev("refs/remotes/origin/work/other/1") or ""
        first = proc.rev(f"{tip}^") or ""
        same, said = union(cuts=[("x", "work/other/1", first), ("y", "work/other/1", ""), ("z", "work/other/1", tip),
                                 ("x", "work/gone/1", "")])
        assert same.union == done.union and laned == [
            (["y"], [], [".git", "a.txt", "b.txt", "nixconvoy.toml"]),
            (["x"], [("work/other/1", first)], [".git", "a.txt", "b.txt", "nixconvoy.toml", "o.txt"])], laned
        assert "union for y, the other branches as deployed there:" in said, said
        assert not sh(co, "worktree", "list").count("deploy-wt")
        # A fetch that moved origin/main redoes the union on the refreshed
        # checkout.
        redo, said = union(main0="0" * 40)
        assert refreshes == ["r"] and redo.union == done.union, (refreshes, redo)
        assert "redoing the union" in said, said
        # A branch taken to be elsewhere than origin's tip of it (an
        # undeploy's dry activation) is unioned from there; not at all
        # once the checkout's state holds that commit.
        other = proc.rev("refs/remotes/origin/work/other/1^") or ""
        back, _ = union(as_if={"work/other/1": other})
        assert back.branches == [("work/other/1", other)] and back.union == done.union, back  # less COMMIT_MSG.md alone
        q = UnionQueries(lambda: "HEAD", fetched, lambda: None, lambda *_: True,
                         as_if={"work/other/1": proc.rev("refs/remotes/origin/main") or ""})
        try:
            alone = guard.decide(UnionParams(NAMES, wb, False, proc.rev("refs/remotes/origin/main")), q)
        finally:
            q.drop()
        assert alone.branches == [] and "o.txt" not in sh(co, "ls-tree", "--name-only", alone.union), alone

        # A conflict mergiraf cannot solve names the branch's checkout.
        put(seed, "b.txt", "theirs\n", "their b")
        sh(seed, "push", "--quiet", "origin", "work/other/1")
        sh(co, "fetch", "--quiet")
        err = dies(union)
        assert "cannot union work branch work/other/1;" in err, err
        assert "\n  b.txt\n" in err, err

        # A sync from main: a main checkout there, so main is fast-forwarded
        # and the work branch left where it was; back on the branch, it is
        # rebased and pushed.
        sh(co, "switch", "--quiet", "main")
        sh(seed, "switch", "--quiet", "main")
        put(seed, "a.txt", "ONE\nTWO-upstream\nthree\nfour\n", "upstream 3")
        sh(seed, "push", "--quiet", "origin", "HEAD:main")
        tip = sh(co, "rev-parse", wb)
        good, status = checkout.update_checkout(co)
        assert good and status == "fast-forwarded main onto origin/main", status
        assert sh(co, "rev-parse", wb) == tip
        sh(co, "switch", "--quiet", wb)
        good, status = checkout.update_checkout(co)
        assert good and f"rebased {wb}" in status and status.endswith(f"pushed {wb}"), status
        assert proc.is_ancestor("refs/remotes/origin/main", f"refs/remotes/origin/{wb}")
        assert checkout.update_checkout(co) == (True, "up to date")
        # The rebase's rewrites are the branch's rebase map, pushed with it.
        kept = checkout.read_rebase_map(wb, local=True)
        assert kept[tip] == sh(co, "rev-parse", wb), kept
        assert set(sh(co, "rev-list", f"origin/main..{wb}").split()) <= set(kept.values()), kept
        assert sh(seed, "ls-remote", "origin", f"{checkout.REBASE_MAP_REFS}/{wb}").split()[0] == proc.rev(
            f"{checkout.REWRITTEN_REFS}/{wb}")
        sh(co, *checkout.fetch_args())
        assert checkout.read_rebase_map(wb) == kept
        # A later rebase's are composed in, and only the rewrites the
        # branch still holds are kept: the tip replayed again, a commit
        # replayed for the first time, the rest dropped by that rebase.
        checkout.note_rewritten(wb, {kept[tip]: "c" * 40, "d" * 40: "e" * 40}, {"c" * 40, "e" * 40})
        assert checkout.read_rebase_map(wb, local=True) == {tip: "c" * 40, kept[tip]: "c" * 40, "d" * 40: "e" * 40}
        assert checkout.read_rebase_map(wb) == kept
        sh(co, "update-ref", f"{checkout.REWRITTEN_REFS}/{wb}", proc.rev(f"{checkout.REBASE_MAP_REFS}/{wb}") or "")

        # A review subagent's worktree: a detached HEAD at another work
        # branch's tip.  Nothing of its own, so a pull leaves it alone...
        def left_alone(got: tuple[bool, str]) -> bool:
            return got[0] and got[1].startswith("detached HEAD left as is")
        rv = co / "worktrees" / "review"
        sh(co, "worktree", "add", "--quiet", "--detach", str(rv), "origin/work/other/1")
        assert left_alone(got := checkout.update_checkout(rv)), got
        # ...while its own work branch, not checked out, is rebased in a
        # throwaway worktree and pushed.
        own = checkout.identity_of(rv.resolve(), None).wb
        assert own is not None
        sh(co, "branch", own, "origin/work/other/1")
        good, status = checkout.update_checkout(rv)
        assert good and f"rebased {own}" in status and status.endswith(f"pushed {own}"), status
        assert proc.is_ancestor("refs/remotes/origin/main", f"refs/remotes/origin/{own}")
        sh(co, "push", "--quiet", "origin", f":{own}")
        sh(co, "branch", "-D", own)
        sh(co, "fetch", "--quiet", "--prune")
        # ...or at a tip since landed (its tree less COMMIT_MSG.md is
        # main's), the reflog that held it gone...
        sh(seed, "switch", "--quiet", "work/other/1")
        sh(seed, "rebase", "--quiet", "origin/main")
        put(seed, "o.txt", "other, more\n", "more")
        sh(seed, "push", "--quiet", "--force", "origin", "work/other/1")
        sh(co, "fetch", "--quiet")
        more = sh(seed, "rev-parse", "HEAD")
        sh(seed, "rm", "--quiet", "COMMIT_MSG.md")
        sh(seed, "commit", "--quiet", "-m", "squashed")
        landed = sh(seed, "commit-tree", "HEAD^{tree}", "-p", "origin/main", "-m", "squashed")
        sh(seed, "push", "--quiet", "--force", "origin", f"{landed}:main", f"{landed}:work/other/1")
        sh(co, "fetch", "--quiet")
        sh(co, "reflog", "expire", "--expire=all", "refs/remotes/origin/work/other/1")
        sh(rv, "checkout", "--quiet", "--detach", more)
        assert left_alone(got := checkout.update_checkout(rv)), got
        # ...or at one its branch left behind unlanded (an undeploy, a
        # rebase), which the remote-tracking ref's reflog holds...
        sh(seed, "reset", "--quiet", "--hard", more)
        put(seed, "o.txt", "other, undone\n", "to be undone")
        undone = sh(seed, "rev-parse", "HEAD")
        sh(seed, "push", "--quiet", "--force", "origin", "work/other/1")
        sh(co, "fetch", "--quiet")
        sh(seed, "push", "--quiet", "--force", "origin", f"{landed}:work/other/1")
        sh(co, "fetch", "--quiet")
        sh(rv, "checkout", "--quiet", "--detach", undone)
        assert left_alone(got := checkout.update_checkout(rv)), got
        # ...but a commit of its own strands.
        put(rv, "r.txt", "review\n", "by hand")
        good, status = checkout.update_checkout(rv)
        assert not good and "carries commits" in status, status
        sh(rv, "reset", "--quiet", "--hard", "HEAD~1")
        out = printed(commands.status)
        line = next(ln for ln in out.splitlines() if "review" in ln)
        assert "nothing of its own" in line and "close review removes it" in line, line
        # close keeps a worktree with anything of its own, saying why, and
        # removes an empty one; a sweep (no names) keeps an unlocked one.
        out = printed(lambda: commands.close_worktrees([]))
        assert "/review: kept, unlocked" in out, out
        put(rv, "r.txt", "review\n", "by hand")
        out = printed(lambda: commands.close_worktrees(["rev"]))
        assert "/review: kept, it carries commits not on origin" in out, out
        sh(rv, "reset", "--quiet", "--hard", "HEAD~1")
        (rv / "u.txt").write_text("untracked\n")
        out = printed(lambda: commands.close_worktrees(["rev"]))
        assert "/review: kept, it has uncommitted" in out, out
        assert rv.exists() and Path.cwd().resolve() == co.resolve()
        (rv / "u.txt").unlink()
        # A sweep removes one whose session is dead, but not while it owns a
        # local work branch carrying commits origin lacks.
        exited = subprocess.Popen(["true"])
        exited.wait()
        sh(co, "worktree", "lock", "--reason", f"claude agent review (pid {exited.pid})", str(rv))
        own = checkout.identity_of(rv.resolve(), None).wb
        assert own is not None
        put(co, "unpushed.txt", "x\n", "unpushed")
        sh(co, "branch", own, "HEAD")
        sh(co, "reset", "--quiet", "--hard", "HEAD~1")
        out = printed(lambda: commands.close_worktrees([]))
        assert f"/review: kept, it owns {own}, which carries commits not on origin" in out, out
        sh(co, "branch", "-D", own)
        out = printed(lambda: commands.close_worktrees([]))
        assert out.endswith("/review: empty, removed\n"), out
        assert not rv.exists() and Path.cwd().resolve() == co.resolve()
        out = printed(lambda: commands.close_worktrees([]))
        assert out.startswith("no subagent worktree under"), out
        sh(co, "worktree", "add", "--quiet", "--detach", str(rv), "origin/main")
        # The shell that ran a prune from inside it occupies it; only
        # a named close, ending its own session, discounts its invoker.
        probe = ("import sys; from pathlib import Path; from nixconvoy.commands import occupied; "
                 "d = Path(sys.argv[1]); print(occupied(d), occupied(d, invoker=True))")
        got = subprocess.run(["sh", "-c", 'cd "$1" && "$2" -c "$3" "$1"; :', "sh", str(rv.resolve()),
                              sys.executable, probe], env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
                             capture_output=True, text=True, check=True).stdout
        assert got == "True False\n", got
        # Unlike a named close, prune keeps a worktree whose session still runs even
        # when that session is the one asking: it may resume the agent.
        if (parent := os.getppid()) > 1:
            pstart = Path(f"/proc/{parent}/stat").read_text().rpartition(")")[2].split()[19]
            sh(co, "worktree", "lock", "--reason", f"claude agent review (pid {parent} start {pstart})", str(rv))
            out = printed(lambda: commands.close_worktrees([]))
            assert "/review: kept, the claude session" in out, out
            # ...unless its agent stopped: that session ended for it, while
            # nothing relocked it since the stop (a resume does).
            held = f"claude agent review (pid {parent} start {pstart})"
            why = commands.prune_one(rv.resolve(), named=True, stopped=commands.Stop(parent, f"{held} 1.2"))
            assert why is not None and why.startswith("the claude session"), why
            # A lock naming no session tells no relock apart: kept.
            sh(co, "worktree", "unlock", str(rv))
            sessionless = f"claude agent review {checkout.SESSIONLESS}"
            sh(co, "worktree", "lock", "--reason", sessionless, str(rv))
            why = commands.prune_one(rv.resolve(), named=True, stopped=commands.Stop(parent, sessionless))
            assert why is not None and "no claude session" in why, why
            sh(co, "worktree", "unlock", str(rv))
            sh(co, "worktree", "lock", "--reason", held, str(rv))
            exclude = Path(sh(rv, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "info" / "exclude"
            exclude.parent.mkdir(exist_ok=True)
            kept_out = exclude.read_text() if exclude.exists() else ""
            exclude.write_text(kept_out + "target/\n")
            (rv / "target").mkdir()
            (rv / "target" / "build").write_text("x\n")
            why = commands.prune_one(rv.resolve(), named=True, stopped=commands.Stop(parent, held))
            assert why is not None and why.startswith("it has uncommitted"), why
            (rv / "target" / "build").unlink()
            (rv / "target").rmdir()
            exclude.write_text(kept_out)
            # A removal git refuses leaves the lock as it was.
            (rv / "u.txt").write_text("untracked\n")
            os.chdir(rv)
            queries = commands.PruneQueries(rv.resolve(), [])
            try:
                refused = queries(RemoveWorktree())
            finally:
                queries.close()
                os.chdir(co)
            assert isinstance(refused, Ran) and not refused.ok and rv.exists(), refused
            assert checkout.worktree_lock(rv) == held
            (rv / "u.txt").unlink()
            assert commands.prune_one(rv.resolve(), named=True, stopped=commands.Stop(parent, held)) is None
            assert not rv.exists() and Path.cwd().resolve() == co.resolve()
            sh(co, "worktree", "add", "--quiet", "--detach", str(rv), "origin/main")
        # Where an agent's transcript says it started, and is now.
        log = Path(tempfile.mkdtemp()) / "agent-a1.jsonl"
        log.write_bytes(b'[1]\n\xff\xfe\n{"type":"user","cwd":"/a"}\nnot json\n{"type":"x"}\n{"cwd":"/b"}\n')
        assert commands.transcript_cwd(log) == Path("/a") and commands.transcript_cwd(log, last=True) == Path("/b")
        assert commands.transcript_cwd(log.with_name("none.jsonl")) is None
        # Claude Code's lock names the spawning session's process and its start
        # time: a named close keeps the worktree while that lives, lifted
        # once it is gone (or its pid reused by a process started at another
        # time); undeploy, which removes nothing, does not mind.
        me = os.getpid()
        start = Path(f"/proc/{me}/stat").read_text().rpartition(")")[2].split()[19]
        sh(co, "worktree", "lock", "--reason", f"claude agent review (pid {me} start {start})", str(rv))
        out = printed(lambda: commands.close_worktrees(["rev"]))
        assert "/review: kept, the claude session" in out, out
        assert rv.exists()
        sh(co, "worktree", "unlock", str(rv))
        # ...unless that session is the one running this: an ancestor process.
        if (parent := os.getppid()) > 1:
            pstart = Path(f"/proc/{parent}/stat").read_text().rpartition(")")[2].split()[19]
            sh(co, "worktree", "lock", "--reason", f"claude agent review (pid {parent} start {pstart})", str(rv))
            assert not checkout.lock_live(f"claude agent review (pid {parent} start {pstart})")
            sh(co, "worktree", "unlock", str(rv))
        sh(co, "worktree", "lock", "--reason", f"claude agent review (pid {me} start 1)", str(rv))
        # As the CLI runs it: under the worktree's deploy lock.  A never
        # deployed worktree has nothing to undeploy; a named close removes
        # it once empty (its lock's session counted as ended for it).
        commands.enter_sub("rev")
        (rv / "e.txt").write_text("edit\n")
        sh(rv, "add", "e.txt")
        held = checkout.lock_checkout()
        assert held is not None
        err = dies(lambda: commands.undeploy("origin/main"))
        held.close()
        assert "homelab9/review is not on its work branch" in err and "nothing to undeploy" in err, err
        sh(rv, "reset", "--quiet", "--hard")
        assert rv.exists() and not sh(rv, "status", "--porcelain")
        os.chdir(co)
        out = printed(lambda: commands.close_worktrees(["rev"]))
        assert out.endswith("/review: empty, removed\n"), out
        assert not rv.exists() and Path.cwd().resolve() == co.resolve()
        # The create hook's lock naming no session: the sweep keeps it, a
        # named close removes it.
        sh(co, "worktree", "add", "--quiet", "--detach", str(rv), "origin/main")
        sh(co, "worktree", "lock", "--reason", f"claude agent review {checkout.SESSIONLESS}", str(rv))
        out = printed(lambda: commands.close_worktrees([]))
        assert "/review: kept, its create found no claude session" in out, out
        out = printed(lambda: commands.close_worktrees(["rev"]))
        assert out.endswith("/review: empty, removed\n"), out
        assert not rv.exists()
        # --force removes whatever it holds, with its branches.
        sh(co, "worktree", "add", "--quiet", "--detach", str(rv), "origin/main")
        put(rv, "r.txt", "review\n", "by hand")
        (rv / "u.txt").write_text("untracked\n")
        out = printed(lambda: commands.close_worktrees(["rev"]))
        assert "/review: kept, it has uncommitted" in out, out
        out = printed(lambda: commands.close_worktrees(["rev"], force=True))
        assert "/review: removed (--force)" in out, out
        assert not rv.exists() and Path.cwd().resolve() == co.resolve()

        # A subagent's pushed branch, undeployed and deleted with its
        # worktree: a review checkout at its old tip holds commits of its own.
        sub_wb = f"{wb}-review"
        sh(co, "worktree", "add", "--quiet", "-b", sub_wb, str(rv), "origin/main")
        put(rv, "s.txt", "sub\n", "sub work\n\nReaches: a\nDeployed: a")
        sh(rv, "push", "--quiet", "origin", sub_wb)
        sh(co, "fetch", "--quiet")
        tip = proc.rev(f"refs/remotes/origin/{sub_wb}")
        commands.enter_sub("rev")
        assert commands.undeploy("origin/main")
        # Undeployed: reset onto origin/main here and there, the worktree kept.
        assert rv.exists() and sh(rv, "branch", "--show-current") == sub_wb
        assert proc.rev(f"refs/remotes/origin/{sub_wb}") == proc.rev("refs/remotes/origin/main")
        os.chdir(co)
        commands.close_worktrees(["rev"])
        assert not rv.exists() and proc.rev(f"refs/remotes/origin/{sub_wb}") is None
        sh(seed, "fetch", "--quiet")
        sh(seed, "switch", "--quiet", "--detach", "origin/main")
        put(seed, "a.txt", "ONE\nTWO-upstream\nthree\nfour\nfive\n", "upstream 4")
        sh(seed, "push", "--quiet", "origin", "HEAD:main")
        sh(co, "fetch", "--quiet")
        sh(co, "worktree", "add", "--quiet", "--detach", str(rv), str(tip))
        good, status = checkout.update_checkout(rv)
        assert not good and "carries commits" in status, status
        commands.enter_sub("rev")
        assert "nothing to undeploy" in dies(lambda: commands.undeploy("origin/main"))  # detached: not on its branch
        assert rv.exists()
        os.chdir(co)
        commands.close_worktrees(["rev"], force=True)
        assert not rv.exists()

        # undeploy alone: the latest increment off the branch, here and on
        # origin, its deployed targets named for the deploy that follows;
        # unstaged edits elsewhere and untracked files stay.
        co9, wb9 = d / "homelab90", "work/tester/90"
        sh(d, "clone", "--quiet", str(origin), str(co9))
        os.chdir(co9)
        checkout.ensure_on_work_branch(wb9)
        assert "nothing to undeploy: no increment beyond origin/main" in dies(commands.undeploy)
        put(co9, "i1.txt", "one\n", "inc 1\n\nReaches: a\nApplied: a")  # Applied: the trailer key before the rename, still read
        put(co9, "i2.txt", "two\n", "inc 2\n\nReaches: a, b\nDeployed: a, b")
        sh(co9, "push", "--quiet", "origin", wb9)
        sh(co9, "fetch", "--quiet")
        tip, parent = sh(co9, "rev-parse", "HEAD"), sh(co9, "rev-parse", "HEAD^")
        assert "--back-to nope: no such commit" in dies(lambda: commands.undeploy("nope"))
        assert "nothing to undeploy: HEAD is HEAD" in dies(lambda: commands.undeploy("HEAD"))
        (co9 / "i1.txt").write_text("one, edited\n")
        (co9 / "u.txt").write_text("untracked\n")
        put(co9, "s.txt", "staged\n")
        assert "staged but undeployed changes present" in dies(commands.undeploy)
        sh(co9, "rm", "--cached", "--quiet", "s.txt")
        (co9 / "s.txt").unlink()
        put(co9, "h.txt", "hand\n", "a hand commit, no deploy's")
        assert "a hand commit, no deploy's is not a deploy's increment" in dies(commands.undeploy)
        assert "is not a deploy's increment" in dies(lambda: commands.undeploy("origin/main"))
        sh(co9, "reset", "--quiet", "--keep", "HEAD^")
        # A dry activation: the same checks, the commit the branch would
        # be reset onto told to the deploy, nothing moved here or on origin.
        before, as_if = state(co9), {}
        with contextlib.redirect_stdout(io.StringIO()) as out:
            assert commands.undeploy(as_if=as_if)
        said = out.getvalue()
        assert f"--dry-activate: would undeploy {wb9}'s 1 increment(s)" in said and "deployed to a, b" in said, said
        assert as_if == {wb9: parent} and state(co9) == before and proc.rev(f"refs/remotes/origin/{wb9}") == tip
        assert checkout.increment_fate(wb9, tip, parent, None) == "kept"
        assert checkout.increment_fate(wb9, tip, parent, None, parent) == "abandoned"
        assert checkout.increment_fate(wb9, "f" * 40, parent, None, parent) == "unknown", "never fetched"
        with contextlib.redirect_stdout(io.StringIO()) as out:
            assert commands.undeploy()
        said = out.getvalue()
        assert f"undeployed {wb9}'s 1 increment(s)" in said and f"\n  {tip[:7]}" in said and \
            "deployed to a, b" in said and f"reset onto {parent[:12]}" in said, said
        assert sh(co9, "rev-parse", "HEAD") == parent and proc.rev(f"refs/remotes/origin/{wb9}") == parent
        assert not (co9 / "i2.txt").exists() and (co9 / "i1.txt").read_text() == "one, edited\n"
        assert (co9 / "u.txt").exists() and sh(co9, "status", "--porcelain") == "M i1.txt\n?? u.txt"  # stripped
        # An unstaged edit to the increment's own file: nothing moves.
        before = state(co9)
        err = dies(commands.undeploy)
        assert "unstaged edits" in err and "i1.txt" in err, err
        assert state(co9) == before and proc.rev(f"refs/remotes/origin/{wb9}") == parent
        sh(co9, "restore", "i1.txt")
        # --back-to origin/main: every increment, their targets together.
        put(co9, "i3.txt", "three\n", "inc 3\n\nReaches: c\nDeployed: c")
        assert f"is not on {wb9}" in dies(lambda: commands.undeploy(tip[:12]))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            assert commands.undeploy("origin/main")
        said = out.getvalue()
        assert f"undeployed {wb9}'s 2 increment(s)" in said and "deployed to a, c" in said \
            and "reset onto origin/main" in said, said
        assert sh(co9, "rev-parse", "HEAD") == proc.rev("refs/remotes/origin/main") == proc.rev(f"refs/remotes/origin/{wb9}")
        assert (co9 / "u.txt").exists() and not (co9 / "i1.txt").exists()
        assert "nothing to undeploy: no increment beyond origin/main" in dies(commands.undeploy)
        assert "nothing to undeploy: no increment beyond origin/main" in dies(lambda: commands.undeploy("origin/main"))
    say("git cores: ok")


def announce_cases(d: Path) -> None:
    """The announcement of a deploy's pending state and its renewals, the
    deploy records and the push that ends a deploy, on a scratch origin:
    what a deploy elsewhere sees of a deploy under way (checkout.announced),
    what it leaves behind."""
    scratch_env()
    wb = "work/tester/9"
    # The renewal thread makes only the first push (HEARTBEAT, __main__):
    # each renewal below is driven on this thread, dated after the first and
    # after each other (a new commit each), so no assertion waits on the
    # thread or races it.
    with scratch_origin(d, {"a.txt": "one\n"}, wb=wb) as (_origin, seed, co):
        put(co, "a.txt", "one\ntwo\n")
        snap = checkout.staged_snapshot()
        t0 = int(time.time())
        dates = (f"{t0 + 1000 + k} +0000" for k in itertools.count(1))

        def renew(ann: checkout.Announce) -> str:
            with mock.patch.dict(checkout.DATELESS_ENV, GIT_COMMITTER_DATE=next(dates)):
                assert ann._push(), ann.detail
            return ann.sha

        def beat(ann: checkout.Announce, beats: int) -> None:
            """The renewal loop itself (Announce._beat) on this thread: its
            first push, then `beats` renewals, its timer returning at once and
            each push dated after the last, the last one's date on origin."""
            renewals: list[str] = []

            def wait(_secs: float) -> bool:
                if len(renewals) == beats:
                    return True
                renewals.append(next(dates))
                checkout.DATELESS_ENV["GIT_COMMITTER_DATE"] = renewals[-1]
                return False
            with mock.patch.dict(checkout.DATELESS_ENV, GIT_COMMITTER_DATE=next(dates)), \
                    mock.patch.object(ann, "_stop", types.SimpleNamespace(wait=wait)):
                ann._beat()
            assert len(renewals) == beats, renewals
            assert sh(co, "log", "-1", "--format=%cd", "--date=raw", ann.sha) == renewals[-1]
            assert sh(seed, "ls-remote", "origin", f"{checkout.PENDING_REFS}/{ann.key}").split()[0] == ann.sha
        # Announced: listed as under way by a fetch anywhere, the author
        # date the deploy's start, this run's own branch left out.
        ann = checkout.Announce(wb, snap)
        assert ann.collect(), ann.detail
        assert ann.key == wb
        first = ann.sha
        sh(co, *checkout.fetch_args())
        assert sh(co, "rev-parse", f"{first}^{{tree}}") == sh(co, "rev-parse", f"{snap}^{{tree}}")
        assert sh(co, "rev-parse", f"{first}^") == sh(co, "rev-parse", "HEAD")
        assert sh(co, "log", "-1", "--format=%s", first) == \
            f"pending increment of {wb} from tester:{co} (pid {os.getpid()})"
        (pend,) = checkout.pending_announcements()
        assert pend.key == pend.branch == wb and pend.sha == first and not pend.settled and \
            t0 <= pend.since <= pend.at <= t0 + 2, (pend, t0, time.time())
        assert checkout.announced(wb) == {}
        assert checkout.announced(None) == {wb: first}
        # Renewed while the deploy runs: a fresh commit of the same tree on
        # origin, the author date kept (the rank), the committer date new.
        renew(ann)
        sh(co, *checkout.fetch_args())
        (renewed,) = checkout.pending_announcements()
        assert renewed.sha != first and renewed.since == pend.since and renewed.at > pend.at and \
            sh(co, "rev-parse", f"{renewed.sha}^{{tree}}") == sh(co, "rev-parse", f"{snap}^{{tree}}"), renewed
        # A re-run of an announcement carrying no record (nothing switched
        # onto it) ranks as the fresh run it is.
        ann.stop()
        t1 = int(time.time())
        again = checkout.Announce(wb, snap)
        assert again.collect(), again.detail
        assert t1 <= again.since <= t1 + 2 and again.records == (), (again.since, again.records, t1, time.time())
        # Withdrawn (the deploy ended without a switch): deleted, the
        # renewals over.
        again.withdraw()
        sh(co, *checkout.fetch_args())
        assert checkout.pending_announcements() == []
        assert proc.rev(f"{checkout.PENDING_REFS}/{wb}") is None
        assert sh(seed, "ls-remote", "origin", f"{checkout.PENDING_REFS}/{wb}") == ""
        assert not again._thread.is_alive()

        # The deploy records: the union's tree, chained on the target's
        # previous record first, then main, the branches and the increment;
        # a parent not here is left out.  Carried by the announcement from
        # before the switch: parents of its commit, kept by the renewals.
        ann = checkout.Announce(wb, snap)
        assert ann.collect(), ann.detail
        committed = checkout.deployed_commit(snap, "two\n\nReaches: a\nDeployed: a")
        main = proc.rev("refs/remotes/origin/main")
        assert main is not None
        rec1 = checkout.record_commit("a", snap, ["", main, "f" * 40, committed], "two", '{"doc": 1}')
        assert sh(co, "log", "-1", "--format=%P", rec1).split() == [main, committed]
        assert sh(co, "log", "-1", "--format=%s%n%b", rec1) == 'deploy a: two\n{"doc": 1}'
        rec2 = checkout.record_commit("a", snap, [rec1, main, committed, main], "three", "{}")
        assert sh(co, "log", "-1", "--format=%P", rec2).split() == [rec1, main, committed]
        assert ann.carry({"a": rec1, "b": rec2}) is None
        carried = ann.sha
        assert sh(co, "log", "-1", "--format=%P", carried).split() == [sh(co, "rev-parse", "HEAD"), rec1, rec2]
        assert sh(seed, "ls-remote", "origin", f"{checkout.PENDING_REFS}/{wb}").split()[0] == carried
        assert renew(ann) != carried and sh(co, "log", "-1", "--format=%P", ann.sha).split()[1:] == [rec1, rec2]
        # So do the renewal loop's own beats, each a new commit.
        beat(ann, 2)
        assert sh(co, "log", "-1", "--format=%P", ann.sha).split()[1:] == [rec1, rec2]
        # A re-run of a carried announcement keeps its rank and carries on.
        sh(co, *checkout.fetch_args())
        (pend,) = checkout.pending_announcements()
        assert pend.carried and pend.records == (rec1, rec2), pend
        rerun = checkout.Announce(wb, snap)
        assert rerun.collect(), rerun.detail
        assert rerun.since == ann.since and rerun.records == (rec1, rec2)
        assert sh(co, "log", "-1", "--format=%P", rerun.sha).split()[1:] == [rec1, rec2]
        rerun.stop()
        # A stage redone keeps carrying them until it carries its own:
        # none, here.
        ann.retarget(snap)
        assert ann.records == (rec1, rec2)
        assert ann.carry({}) is None
        assert sh(co, "log", "-1", "--format=%P", ann.sha).split() == [sh(co, "rev-parse", "HEAD")]
        assert ann.carry({"a": rec1, "b": rec2}) is None
        # The push that ends the deploy, atomic: the work branch, the
        # records onto the history branches and the announcement deleted.
        checkout.adopt_commit(wb, committed)
        checkout.push_deployed(wb, ann, {"a": rec1, "b": rec2})
        sh(co, *checkout.fetch_args())
        assert proc.rev(f"refs/remotes/origin/{wb}") == committed
        assert proc.rev(f"refs/remotes/origin/{checkout.DEPLOYED_PREFIX}/a") == rec1
        assert proc.rev(f"refs/remotes/origin/{checkout.DEPLOYED_PREFIX}/b") == rec2
        assert checkout.pending_announcements() == []
        assert sh(seed, "ls-remote", "origin", f"{checkout.PENDING_REFS}/*") == ""
        # The local copy went with the fetch's prune.
        assert proc.rev(f"{checkout.PENDING_REFS}/{wb}") is None
        # A main checkout's deploy: the records alone.
        checkout.push_deployed(None, None, {"a": rec2})
        sh(co, *checkout.fetch_args())
        assert proc.rev(f"refs/remotes/origin/{checkout.DEPLOYED_PREFIX}/a") == rec2
        assert proc.rev(f"refs/remotes/origin/{checkout.DEPLOYED_PREFIX}/b") == rec2
        # The rebase map moved with the branch on origin as it is: the map alone.
        checkout.note_rewritten(wb, {"d" * 40: committed}, {committed})
        checkout.push_deployed(wb, None, {})
        sh(co, *checkout.fetch_args())
        assert checkout.read_rebase_map(wb) == {"d" * 40: committed}
        # Leased on origin's map as fetched, apart from the atomic push: one
        # another clone pushed since stays, the records land all the same.
        def git_in(where: Path, *args: str, text: str) -> str:
            return subprocess.run(["git", *args], cwd=where, input=text, check=True, capture_output=True,
                                  text=True).stdout.strip()

        blob = git_in(seed, "hash-object", "-w", "--stdin", text=proc.dump_json({"rewritten": {"f" * 40: committed}}))
        tree = git_in(seed, "mktree", text=f"100644 blob {blob}\t{checkout.REBASE_MAP_FILE}\n")
        theirs = sh(seed, "commit-tree", tree, "-m", "another clone's map")
        sh(seed, "push", "--quiet", "origin", f"+{theirs}:{checkout.REBASE_MAP_REFS}/{wb}")
        checkout.note_rewritten(wb, {"e" * 40: committed}, {committed})
        assert "the next deploy's push merges it in" in warned(lambda: checkout.push_deployed(wb, None, {"a": rec2}))
        assert sh(seed, "ls-remote", "origin", f"{checkout.REBASE_MAP_REFS}/{wb}").split()[0] == theirs
        sh(co, *checkout.fetch_args())
        assert proc.rev(f"refs/remotes/origin/{checkout.DEPLOYED_PREFIX}/a") == rec2
        # The next push retries it, merged with what that fetch brought and leased on it.
        checkout.push_deployed(wb, None, {})
        sh(co, *checkout.fetch_args())
        assert checkout.read_rebase_map(wb) == {"d" * 40: committed, "e" * 40: committed, "f" * 40: committed}
        # Nothing to push: no push made.
        with mock.patch.object(checkout, "git_remote", side_effect=AssertionError("pushed")):
            checkout.push_deployed(wb, None, {})
        # A main checkout's announcement (its HEAD origin lacks), under
        # main@<machine>-<checkout>, is settled by the push that ends its
        # deploy and cleared by the push of main
        # that lands that HEAD, not by nixconvoy.
        key = checkout.announce_key("main")
        assert key.startswith("main@tester-") and len(key) == len("main@tester-") + 8, key
        ann = checkout.Announce("main", "HEAD")
        assert ann.collect(), ann.detail
        assert ann.key == key
        checkout.push_deployed(None, ann, {"a": rec2})
        sh(co, *checkout.fetch_args())
        (pend,) = checkout.pending_announcements()
        assert (pend.key, pend.branch, pend.settled) == (key, "main", True), pend
        sh(co, "push", "--quiet", "origin", "HEAD:main")
        sh(co, *checkout.fetch_args())
        assert checkout.pending_announcements() == []
        assert sh(seed, "ls-remote", "origin", f"{checkout.PENDING_REFS}/{key}") != ""
        # Cleared, it is swept by the next deploy's ending push.
        checkout.push_deployed(None, None, {"a": rec2})
        sh(co, *checkout.fetch_args())
        assert sh(seed, "ls-remote", "origin", f"{checkout.PENDING_REFS}/{key}") == ""
        # One announcing a HEAD main holds already (a deploy with nothing
        # pending, announced for its records - new ones: a record origin's
        # history branch holds, as its tip or an ancestor, is not carried)
        # is under way, not cleared, until settled.
        ann = checkout.Announce("main", "HEAD")
        assert ann.collect(), ann.detail
        rec2b = checkout.record_commit("a", snap, [rec2, main], "three again", "{}")
        assert ann.carry({"a": rec2b}) is None
        sh(co, *checkout.fetch_args())
        assert [p.key for p in checkout.pending_announcements()] == [key] and checkout.announcements()[1] == {}
        checkout.push_deployed(None, ann, {"a": rec2b})
        sh(co, *checkout.fetch_args())
        assert checkout.pending_announcements() == [] and list(checkout.announcements()[1]) == [key]
        # The sweep is not atomic: a cleared announcement renewed since the
        # fetch (its lease stale) stays, the others go.
        other = f"main@other-{'0' * 8}"
        plain = out_at(co, sh(co, "rev-parse", "refs/remotes/origin/main"), "pending increment of main from other")
        sh(co, "push", "--quiet", "origin", f"{plain}:{checkout.PENDING_REFS}/{other}")
        sh(co, *checkout.fetch_args())
        assert sorted(checkout.announcements()[1]) == sorted([key, other])
        moved = out_at(co, plain, "renewed")
        sh(co, "push", "--quiet", "--force", "origin", f"{moved}:{checkout.PENDING_REFS}/{key}")
        checkout.push_deployed(None, None, {})
        assert sh(seed, "ls-remote", "origin", f"{checkout.PENDING_REFS}/{other}") == ""
        assert sh(seed, "ls-remote", "origin", f"{checkout.PENDING_REFS}/{key}").split()[0] == moved
        sh(co, "push", "--quiet", "origin", f":{checkout.PENDING_REFS}/{key}")
        # Attested records go with the sweep, ref by ref: one leased on the
        # record origin's history branch holds lands, one leased on a record
        # it moved past is refused, and the swept announcement goes anyway.
        sh(co, "push", "--quiet", "origin", f"{plain}:{checkout.PENDING_REFS}/{other}")
        sh(co, *checkout.fetch_args())
        att_a = checkout.record_commit("a", snap, [rec2b, main], "attested", "{}")
        att_b = checkout.record_commit("b", snap, [rec2, main], "attested", "{}")
        assert warned(lambda: checkout.push_deployed(None, None, {}, {"a": (att_a, rec1), "b": (att_b, rec2)})) == ""
        assert sh(seed, "ls-remote", "origin", f"refs/heads/{checkout.DEPLOYED_PREFIX}/a").split()[0] == rec2b
        assert sh(seed, "ls-remote", "origin", f"refs/heads/{checkout.DEPLOYED_PREFIX}/b").split()[0] == att_b
        assert sh(seed, "ls-remote", "origin", f"{checkout.PENDING_REFS}/{other}") == ""
        sh(co, *checkout.fetch_args())
        # The branch not pushed (its lease failed): the announcement stays,
        # so the deploy still counts as under way (dead, once its renewals
        # stop) until a push of the branch clears it.
        ann = checkout.Announce(wb, snap)
        assert ann.collect(), ann.detail
        put(co, "a.txt", "one\ntwo\nthree\n", "three")
        sh(seed, "fetch", "--quiet", "origin", f"+refs/heads/{wb}:refs/heads/{wb}")
        sh(seed, "switch", "--quiet", wb)
        put(seed, "b.txt", "theirs\n", "theirs")
        sh(seed, "push", "--quiet", "origin", wb)
        err = warned(lambda: checkout.push_deployed(wb, ann, {"a": rec1}))
        assert "the push failed; the next run's push retries it" in err and "[rejected]" in err, err
        sh(co, *checkout.fetch_args())
        assert list(checkout.announced(None)) == [wb]
        # Atomic: the history branch did not move either.
        assert proc.rev(f"refs/remotes/origin/{checkout.DEPLOYED_PREFIX}/a") == rec2b
        assert checkout.clear_refspec(wb) == [f"--force-with-lease={checkout.PENDING_REFS}/{wb}:{ann.sha}",
                                              f":{checkout.PENDING_REFS}/{wb}"]
        sh(co, "push", "--quiet", "origin", f":{checkout.PENDING_REFS}/{wb}")
        # A main checkout's announcement carrying records, unsettled (its
        # deploy died, or its ending push did), is under way until origin's
        # history branches hold
        # every record it carries: cleared then, and swept.
        sh(co, "push", "--quiet", "origin", "HEAD:main")
        sh(co, *checkout.fetch_args())
        ann = checkout.Announce("main", "HEAD")
        assert ann.collect(), ann.detail
        rec3 = checkout.record_commit("a", snap, [rec2b, main], "four", "{}")
        rec4 = checkout.record_commit("b", snap, [rec2, main], "four", "{}")
        assert ann.carry({"a": rec3, "b": rec4}) is None
        ann.stop()
        sh(co, *checkout.fetch_args())
        assert [p.key for p in checkout.pending_announcements()] == [key] and checkout.announcements()[1] == {}
        sh(co, "push", "--quiet", "origin", f"+{rec3}:refs/heads/{checkout.DEPLOYED_PREFIX}/a")
        sh(co, *checkout.fetch_args())
        assert [p.key for p in checkout.pending_announcements()] == [key] and checkout.announcements()[1] == {}
        later = checkout.record_commit("b", snap, [rec4, main], "five", "{}")
        sh(co, "push", "--quiet", "origin", f"+{later}:refs/heads/{checkout.DEPLOYED_PREFIX}/b")
        sh(co, *checkout.fetch_args())
        assert checkout.pending_announcements() == [] and list(checkout.announcements()[1]) == [key]
        checkout.push_deployed(None, None, {})
        assert sh(seed, "ls-remote", "origin", f"{checkout.PENDING_REFS}/{key}") == ""

        # A switch failed: the records of the targets that switched all
        # the same go to their history branches at once - one whose switch
        # succeeded, one whose failed switch left it settled on the
        # record's system (its activation reported failures) and one the
        # run carried - past the die() under way; a target rolled back, or
        # settled under another record, keeps its history.
        def history_of(h: str) -> str:
            return sh(seed, "ls-remote", "origin", f"refs/heads/{checkout.DEPLOYED_PREFIX}/{h}").split()[0]

        recs: dict[str, str] = {h: checkout.record_commit(h, snap, [main], f"failed run: {h}", "{}") for h in "abcde"}
        tops: dict[str, memo.Top] = {h: memo.Top(f"/nix/store/{h}-system", "", "", "") for h in "abcd"}
        found: dict[str, str | None] = {"b": proc.dump_json({"record": recs["b"]}), "c": None,
                                        "d": proc.dump_json({"record": rec1})}
        asked: list[tuple[str, str]] = []

        def settled(name: str, top: str) -> str | None:
            asked.append((name, top))
            return found[name]

        before = {h: history_of(h) for h in "ab"}
        with mock.patch.object(targets, "switched_to", settled), mock.patch.object(proc, "EXITING", "a switch died"):
            note = warned(lambda: deploy.record_switched({"a": True, "b": False, "c": False, "d": False}, recs, tops))
        assert sorted(asked) == [(h, f"/nix/store/{h}-system") for h in "bcd"], asked
        assert f"note: a, b switched, so the deploy records go to {checkout.DEPLOYED_PREFIX}/<target>" in note, note
        assert {h: history_of(h) for h in "abe"} == {h: recs[h] for h in "abe"} and before["a"] != recs["a"]
        assert sh(seed, "ls-remote", "origin", f"refs/heads/{checkout.DEPLOYED_PREFIX}/c",
                  f"refs/heads/{checkout.DEPLOYED_PREFIX}/d") == ""
        assert not proc.is_finishing()
        # Nothing switched, nothing carried: no push.
        with mock.patch.object(targets, "switched_to", lambda _name, _top: None), \
                mock.patch.object(checkout, "git_remote", side_effect=AssertionError("pushed")):
            assert warned(lambda: deploy.record_switched({"c": False}, {"c": recs["c"]}, tops)) == ""
    say("announcements: ok")


def out_at(co: Path, parent: str, msg: str) -> str:
    """A commit of `parent`'s tree on `parent` with the message `msg`."""
    return sh(co, "commit-tree", f"{parent}^{{tree}}", "-p", parent, "-m", msg)


def dies(f: Callable[[], object]) -> str:
    """Run `f`, which must die() (cli.main: exit 1 after one): its stderr."""
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        try:
            f()
        except proc.Fail:
            return err.getvalue()
        except SystemExit as e:
            assert e.code == 1, e.code
            return err.getvalue()
    raise AssertionError("did not die")


def submodule_cases(d: Path) -> None:
    """The submodule flow on scratch repos: the planted worktree (the
    checkouts being clones, each has the repository under its own
    .git/modules/dep, its working tree the checkout's own), a deploy's
    sync (the branch pushed, the gitlink pinned and staged), the union of
    two branches, a landing (squashed onto the submodule's main, pinned
    there), the catch-up onto a moved main, the main checkout's working
    tree kept at its pin, and the removal."""
    scratch_env()
    # The submodule's url is a local path, which git's submodule clone refuses by default.
    os.environ.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "protocol.file.allow",
                       "GIT_CONFIG_VALUE_0": "always"})
    from nixconvoy import submodule  # noqa: PLC0415 - after scratch_env's config
    submodule.nar_hash = lambda name, repo, sha: f"nar:{sha}"  # noqa: ARG005 - nix is not in the suite's sandbox
    dep_origin, dep_seed = d / "dep.git", d / "dep-seed"
    sh(d, "init", "--quiet", "--bare", "-b", "main", str(dep_origin))
    sh(d, "clone", "--quiet", str(dep_origin), str(dep_seed))
    put(dep_seed, "tool.py", "v1\n", "dep v1")
    sh(dep_seed, "push", "--quiet", "origin", "HEAD:main")
    config.set_cfg(config.parse(toml(flake_dir="nixos", targets_dir="nixos/hosts")))

    wb = "work/tester/9"
    path = "nixos/submodules/dep"
    pin_file = "nixos/submodules/.nixconvoy_submodule_dep.json"
    staged = f"{pin_file}\n{path}"  # a pin, as git lists it: the pin file and the gitlink
    v1 = sh(dep_seed, "rev-parse", "HEAD")
    lock = {"nodes": {"dep": {"flake": False, "locked": {"path": "./submodules/dep", "type": "path"},
                              "original": {"path": "./submodules/dep", "type": "path"}, "parent": []},
                      "root": {"inputs": {"dep": "dep"}}},
            "root": "root", "version": 7}

    def pinned(top: Path | None = None) -> str | None:
        sub = submodule.owner(top or co, path)
        assert sub is not None
        return submodule.pin(sub, top or co)

    def dep(top: Path | None = None) -> submodule.Sub:
        return submodule.present_one(top or co, "dep")

    def dep_ref(ref: str) -> str:
        """The submodule origin's `ref` (the first match of a pattern), "" for none."""
        return (sh(dep_seed, "ls-remote", str(dep_origin), ref).split() or [""])[0]

    files = {".gitmodules": f'[submodule "dep"]\n\tpath = {path}\n\turl = {dep_origin}\n',
             "nixos/flake.lock": proc.dump_json(lock) + "\n",
             pin_file: submodule.pin_text(int(sh(dep_seed, "show", "-s", "--format=%ct", v1)), f"nar:{v1}")}
    with scratch_origin(d, files,
                        seeded=lambda seed: sh(seed, "update-index", "--add", "--cacheinfo", f"160000,{v1},{path}")) \
            as (origin, seed, co):
        dep_repo = co / ".git/modules/dep"  # the repository, as git keeps a submodule's
        assert (co / path).is_dir() and not any((co / path).iterdir())  # unpopulated, as cloned
        checkout.ensure_on_work_branch(wb)
        assert submodule.present(co) == []
        assert "no submodule of this repository (they are: dep)" in dies(lambda: submodule.create("other", wb))
        ax = submodule.create("dep", wb)
        assert ax == co / path and submodule.branch_at(ax) == wb
        assert sh(ax, "rev-parse", "HEAD") == v1
        assert sh(ax, "config", f"branch.{wb}.merge") == "refs/heads/main"
        assert (dep_repo / "HEAD").exists() and (ax / ".git").is_file()
        assert (dep_repo / checkout.STATE_DIR / submodule.MARKER).exists()
        assert dep().repo == dep_repo
        assert not sh(co, "status", "--porcelain")  # planted at the pinned rev
        assert submodule.create("dep", wb) == ax  # idempotent
        assert submodule.sync(wb, None) == []  # nothing of its own: no push, the pin as it was
        assert not submodule.own(co) and submodule.notes(co) == ["submodule dep"]

        # Staged in the worktree: committed on its branch, pushed, the gitlink pinned and staged here.
        put(ax, "tool.py", "v2\n")
        assert "submodule dep has staged changes" in dies(lambda: submodule.sync(wb, None))
        assert "dry activation cannot carry" in dies(lambda: submodule.sync(wb, None, dry=True))
        told = submodule.sync(wb, "dep: v2")
        v2 = sh(ax, "rev-parse", "HEAD")
        assert v2 != v1 and sh(ax, "log", "-1", "--format=%s") == "dep: v2"
        assert dep_ref(f"refs/heads/{wb}") == v2
        assert len(told) == 2 and "pushed" in told[0] and "pinned" in told[1], told
        assert sh(co, "diff", "--cached", "--name-only") == staged
        assert pinned() == v2
        # A record an announcement carries (a parent of its commit) pins
        # what its tree names, for as long as the announcement stands.
        fake = sh(ax, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "on no branch")
        env = {**os.environ, "GIT_INDEX_FILE": str(d / "record-index")}
        for cmd in (["read-tree", "HEAD"], ["update-index", "--cacheinfo", f"160000,{fake},{path}"]):
            subprocess.run(["git", *cmd], cwd=co, env=env, check=True)
        tree = subprocess.run(["git", "write-tree"], cwd=co, env=env, check=True,
                              capture_output=True, text=True).stdout.strip()
        record = sh(co, "commit-tree", tree, "-p", "HEAD", "-m", "record")
        ann = checkout.Announce(wb, "HEAD")
        assert ann.collect(), ann.detail
        assert ann.carry({"a": record}) is None
        sh(co, *checkout.fetch_args())
        assert fake in submodule.pinned_revs(dep())
        ann.withdraw()
        sh(co, *checkout.fetch_args())
        assert fake not in submodule.pinned_revs(dep())
        assert submodule.sync(wb, "again") == []  # settled: nothing to do
        assert submodule.sync(wb, None, dry=True) == []  # deployed state: a dry run may carry it
        assert submodule.own(co)
        assert submodule.notes(co) == ["submodule dep +1"]
        # A worktree reset below what the tree deploys: refused rather than
        # pinned away; a hand rebase of it (the same patch) passes.
        sh(ax, "reset", "--quiet", "--hard", v1)
        err = dies(lambda: submodule.sync(wb, "again"))
        assert "was reset below the work the tree deploys" in err and "dep: v2" in err, err
        sh(ax, "reset", "--quiet", "--hard", v2)
        sh(ax, "commit", "--quiet", "--amend", "-m", "dep: v2, amended")
        told = submodule.sync(wb, "same patch")
        v2b = sh(ax, "rev-parse", "HEAD")
        assert v2b != v2 and pinned() == v2b and len(told) == 2, told
        sh(ax, "reset", "--quiet", "--hard", v2)
        noted = warned(lambda: submodule.sync(wb, "back"))  # the same patch again: nothing to say
        assert pinned() == v2 and not noted, noted
        # An amend that changes the patch: pinned, the deployed commit it
        # leaves behind named.
        (ax / "tool.py").write_text("v2, changed\n")
        sh(ax, "add", "tool.py")
        sh(ax, "commit", "--quiet", "--amend", "--no-edit")
        noted = warned(lambda: submodule.sync(wb, "changed"))
        v2c = sh(ax, "rev-parse", "HEAD")
        assert pinned() == v2c
        assert "leaves 1 deployed commit(s) behind" in noted and v2[:7] in noted, noted
        sh(ax, "reset", "--quiet", "--hard", v2)
        submodule.sync(wb, "back")
        assert pinned() == v2
        assert dep_ref(f"refs/heads/{wb}") == v2

        # A landing refuses what it would lose or never deployed.
        (ax / "tool.py").write_text("v2 edited\n")
        assert "unstaged edits" in dies(lambda: submodule.prepare_one(dep(), wb, "m"))
        sh(ax, "checkout", "--", "tool.py")
        (ax / "loose.txt").write_text("x\n")  # untracked: harmless, the worktree stays
        put(ax, "tool.py", "v3\n", "hand commit, never deployed")
        assert "not what the tree pins" in dies(lambda: submodule.prepare_one(dep(), wb, "m"))
        assert "not deployed yet" in dies(lambda: submodule.sync(wb, None, dry=True))
        # An undeploy's dry activation back to a commit pinning it elsewhere
        # would reset it first: left out.
        assert submodule.pin_at("HEAD", path, co) != pinned()
        assert submodule.sync(wb, None, dry=True, at="HEAD") == []
        sh(ax, "reset", "--quiet", "--hard", v2)

        # The deploy's commit of the pin, then the landing: the branch squashed onto its main.
        sh(co, "commit", "--quiet", "-m", "dep: v2")

        # undeploy: the pin the latest increment moved is put back, its
        # worktree reset below it and the branch pushed so, what stops it
        # (staged changes, an unstaged edit the reset would lose) checked
        # ahead of the checkout's own reset.
        tip = sh(co, "rev-parse", "HEAD")
        moved = submodule.moved_pins(co, wb, tip, f"{tip}^")
        assert [(s.name, was) for s, was in moved] == [("dep", v1)], moved
        put(ax, "tool.py", "staged\n")
        assert "submodule dep has staged changes" in dies(lambda: submodule.moved_pins(co, wb, tip, f"{tip}^"))
        sh(ax, "reset", "--quiet", "--hard", v2)
        (ax / "tool.py").write_text("v2 edited\n")
        err = dies(lambda: submodule.moved_pins(co, wb, tip, f"{tip}^"))
        assert "unstaged edits, which the reset would lose" in err and "tool.py" in err, err
        err = dies(lambda: submodule.undeploy_pins(moved, wb))
        assert "the reset onto" in err and sh(ax, "rev-parse", "HEAD") == v2, err
        sh(ax, "checkout", "--", "tool.py")
        submodule.undeploy_pins(moved, wb)
        assert sh(ax, "rev-parse", "HEAD") == v1 and (ax / "loose.txt").exists()
        assert dep_ref(f"refs/heads/{wb}") == v1
        assert dep_ref(f"{submodule.PAST_REFS}/{wb}/{v2}") == v2
        sh(ax, "reset", "--quiet", "--hard", v2)  # ...and back, as a deploy would carry it again
        submodule.sync(wb, "again")
        assert pinned() == v2 and dep_ref(f"refs/heads/{wb}") == v2

        # An undeploy's deploy has no message for what is staged in a
        # submodule of the checkout it runs from, its MSG_FILE alone
        # included: refused before anything moves.
        deploy.refuse_staged(co)
        put(co, "inc.txt", "x\n", "an increment\n\nReaches: a\nDeployed: a")
        put(ax, "COMMIT_MSG.md", "a draft\n")
        argv0, sys.argv = sys.argv, ["nixconvoy", "undeploy"]
        try:
            with mock.patch.object(cli, "deploy") as deploys:
                err = dies(cli.main)
        finally:
            sys.argv = argv0
            atexit.unregister(proc.PERF.write)
            for held in proc.HELD:
                held.close()
            proc.HELD.clear()
            os.chdir(co)
        assert "submodule dep has staged changes, which the deploy would carry" in err, err
        assert sh(co, "rev-parse", "HEAD^") == tip and sh(ax, "rev-parse", "HEAD") == v2
        deploys.assert_not_called()
        sh(co, "reset", "--quiet", "--hard", tip)
        sh(ax, "rm", "--quiet", "--cached", "COMMIT_MSG.md")
        (ax / "COMMIT_MSG.md").unlink()

        # Another checkout pins the submodule on its own branch: the union
        # merges the two branches, pushed as the submodule origin's
        # refs/nixconvoy/union/dep, and pins the gitlink there.
        co8, wb8 = d / "homelab8", "work/tester/8"
        sh(d, "clone", "--quiet", str(origin), str(co8))
        os.chdir(co8)
        checkout.ensure_on_work_branch(wb8)
        ax8 = submodule.create("dep", wb8)
        put(ax8, "tool2.py", "b\n")
        submodule.sync(wb8, "dep: b")
        b1 = sh(ax8, "rev-parse", "HEAD")
        sh(co8, "commit", "--quiet", "-m", "dep: b")
        sh(co8, "push", "--quiet", "origin", wb8)
        os.chdir(co)
        sh(co, "fetch", "--quiet")
        settled: Future[subprocess.CompletedProcess[str]] = Future()
        settled.set_result(subprocess.CompletedProcess([], 0))

        def union() -> UnionOutcome:
            q = UnionQueries(lambda: "HEAD", settled, lambda: None, lambda *_: False)
            try:
                done = guard.decide(UnionParams(NAMES, wb, False, proc.rev("refs/remotes/origin/main")), q)
            finally:
                q.drop()
            return done

        done = union()
        u = sh(co, "rev-parse", f"{done.union}:{path}")
        assert dep_ref(f"{submodule.UNION_REFS}/dep/{u}") == u
        assert sh(dep_repo, "rev-parse", f"{u}^1") == v2 and sh(dep_repo, "rev-parse", f"{u}^2") == b1
        assert sh(dep_repo, "show", f"{u}:tool.py") == "v2" and sh(dep_repo, "show", f"{u}:tool2.py") == "b"
        assert union().union == done.union  # deterministic
        assert not sh(dep_repo, "worktree", "list", "--porcelain").count("submodule-merge")
        # The branches conflicting is the other branch's conflict.
        put(ax8, "tool.py", "vB\n", "dep: vB")
        sh(ax8, "push", "--quiet", "--force", "origin", wb8)
        os.chdir(co8)
        submodule.set_pin(dep(co8), sh(ax8, "rev-parse", "HEAD"), co8)
        sh(co8, "commit", "--quiet", "-m", "dep: vB")
        sh(co8, "push", "--quiet", "origin", wb8)
        os.chdir(co)
        sh(co, "fetch", "--quiet")
        err = dies(union)
        assert f"cannot union work branch {wb8};" in err and path in err, err
        sh(ax8, "reset", "--quiet", "--hard", b1)
        sh(ax8, "push", "--quiet", "--force", "origin", wb8)
        sh(co8, "reset", "--quiet", "--hard", "HEAD~1")
        sh(co8, "push", "--quiet", "--force", "origin", wb8)
        sh(co, "fetch", "--quiet")
        assert union().union == done.union
        # Union refs are kept, pinned or not.
        sh(dep_repo, "push", "--quiet", "origin", f"{v1}:{submodule.UNION_REFS}/dep/{v1}")
        submodule.FETCHED.clear()
        assert union().union == done.union
        assert sh(dep_seed, "ls-remote", str(dep_origin), f"{submodule.UNION_REFS}/dep/*").split()[1::2] == sorted(
            [f"{submodule.UNION_REFS}/dep/{u}", f"{submodule.UNION_REFS}/dep/{v1}"])

        put(co, "COMMIT_MSG.md", "dep v2 landed\n", "msg")
        (ax / "COMMIT_MSG.md").write_text("dep v2 landed\n\nthe submodule's own message\n")  # untracked
        put(dep_seed, "other.txt", "x\n", "upstream meanwhile")
        sh(dep_seed, "push", "--quiet", "origin", "HEAD:main")
        # Past refs: the landing deletes those no ref of origin pins (wb8 pins b1).
        put(dep_seed, "junk.txt", "j\n", "a tip nothing pins")
        junk = sh(dep_seed, "rev-parse", "HEAD")
        sh(dep_seed, "reset", "--quiet", "--hard", "HEAD~1")
        sh(dep_seed, "push", "--quiet", "origin", f"{junk}:{submodule.PAST_REFS}/gone/{junk}")
        sh(dep_repo, "push", "--quiet", "origin", f"{b1}:{submodule.PAST_REFS}/keep/{b1}")
        # The main checkout (the seed clone, on main) holds the repository's
        # own working tree once it is cloned there: on the default branch at
        # the rev the checkout pins, no worktree of nixconvoy's (nothing to
        # deploy from a main checkout), and kept at the pin by the sweep
        # after a landing or a pull (the landing itself leaves it alone:
        # nothing of its may stop main's commit), an untracked file of its
        # riding along; one on another branch is left where it is.
        main_wt = seed / path
        assert submodule.repository(submodule.sub_of("dep", submodule.entries(seed)["dep"], seed), seed) \
            == seed / ".git/modules/dep"
        assert sh(main_wt, "rev-parse", "HEAD") == v1 and submodule.branch_at(main_wt) == "main"
        assert not sh(seed, "status", "--porcelain")
        assert submodule.present(seed) == [] and [s.name for s in submodule.planted(seed)] == ["dep"]
        assert submodule.main_checkouts() == [seed]
        (main_wt / "scratch.txt").write_text("s\n")
        # Prepared, then main's push refused: the landing commit waits
        # under a temporary ref, and nothing else has moved - the default
        # branch, the worktree and its message, the checkout's branch and
        # index - so there is nothing to take back; the ref goes with the
        # prune of the next landing finished.
        before, main_before = sh(co, "rev-parse", "HEAD"), dep_ref("refs/heads/main")
        landings = submodule.prepare_all(wb, "dep v2 landed")
        assert len(landings) == 1 and landings[0].pending is not None and landings[0].settle
        refused = landings[0].pending
        assert dep_ref(f"{submodule.PAST_REFS}/{wb}/{refused}") == refused
        assert dep_ref("refs/heads/main") == main_before and sh(ax, "rev-parse", "HEAD") == v2
        assert (ax / "COMMIT_MSG.md").exists() and pinned() == v2
        assert sh(co, "rev-parse", "HEAD") == before and not sh(co, "diff", "--cached")
        # What main's commit is built from: the tip with the pin on the landing, on no ref.
        tip = submodule.pinned_commit(before, landings, co)
        assert sh(co, "rev-parse", f"{tip}^") == before and sh(co, "rev-parse", f"{tip}:{path}") == refused
        assert sh(co, "show", f"{tip}:{pin_file}") == submodule.pin_content(dep(), refused, co).strip()
        assert submodule.pinned_commit(tip, landings, co) == tip and sh(co, "rev-parse", "HEAD") == before
        assert submodule.Landing.of(json.loads(json.dumps(landings[0].record()))) == landings[0]
        # The landing itself, from the start: main pushed (not here), then
        # finished - by a run that finds the worktree worked in since, which
        # leaves it where it is, then by another, which does what is left.
        landings = submodule.prepare_all(wb, "dep v2 landed")
        pending = landings[0].pending
        assert pending is not None
        sh(co, "reset", "--quiet", "--keep", submodule.pinned_commit(before, landings, co))  # as main's commit pins
        # The default branch's push failing: asked again by a later run,
        # unless the origin refused it.  The worktree removed since, it
        # goes from the repository.
        gone = landings[0]._replace(sub=landings[0].sub._replace(dir=d / "nowhere"))
        push = submodule.git_remote

        def failing(stderr: str) -> Callable[..., proc.Completed]:
            def run(*args: str, **kw: Any) -> proc.Completed:
                if args[0] == "push" and args[-1].endswith(":refs/heads/main"):
                    return proc.Completed(list(args), 1, "", stderr)
                return push(*args, **kw)
            return run

        with mock.patch.object(submodule, "git_remote", failing("fatal: unable to access 'o': Could not resolve host")):
            assert "tries again" in warned(lambda: check(not submodule.finish_all([gone])))
        with mock.patch.object(submodule, "git_remote", failing("fatal: unable to access 'o': Could not resolve host")), \
                mock.patch.object(submodule, "prune_past_refs", side_effect=proc.Fail("no prune")):  # a failure past it
            assert "finishing its landing failed: no prune" in warned(lambda: check(not submodule.finish_all([gone])))
        with mock.patch.object(submodule, "git_remote", failing(" ! [remote rejected] x -> main (hook declined)")):
            assert "moved since fetch?" in warned(lambda: check(submodule.finish_all([gone])))
        assert dep_ref("refs/heads/main") == main_before
        assert submodule.finish_all([gone])
        assert dep_ref("refs/heads/main") == pending and sh(ax, "rev-parse", "HEAD") == v2
        assert (ax / "COMMIT_MSG.md").exists()
        put(ax, "later.txt", "l\n", "worked in since")
        later = sh(ax, "rev-parse", "HEAD")
        assert submodule.finish_all(landings)
        assert dep_ref("refs/heads/main") == pending and sh(ax, "rev-parse", "HEAD") == later
        assert (ax / "COMMIT_MSG.md").exists() and dep_ref(f"refs/heads/{wb}") == v2
        sh(ax, "reset", "--quiet", "--hard", v2)
        assert submodule.finish_all(landings)
        assert not dep_ref(f"{submodule.PAST_REFS}/gone/*")
        assert dep_ref(f"{submodule.PAST_REFS}/keep/{b1}") == b1
        # The branch's deployed tip v2, pinned by nothing once the landing
        # moved wb, goes with the next prune that has fetched it - here
        # the finish run once more, with nothing else left to do.
        assert dep_ref(f"{submodule.PAST_REFS}/{wb}/*") == v2
        assert submodule.fetch_refs("dep", dep_repo) and submodule.finish_all(landings)
        assert not dep_ref(f"{submodule.PAST_REFS}/{wb}/*")
        dep_main = dep_ref("refs/heads/main")
        assert sh(ax, "rev-parse", "HEAD") == dep_main
        assert sh(main_wt, "rev-parse", "HEAD") == v1
        sh(main_wt, "switch", "--quiet", "-c", "aside")
        with contextlib.redirect_stderr(io.StringIO()) as said:
            assert not submodule.catch_up_repos()
        assert sh(main_wt, "rev-parse", "HEAD") == v1 and "on aside, not main, left as it is" in said.getvalue()
        sh(main_wt, "switch", "--quiet", "main")
        with contextlib.redirect_stdout(io.StringIO()) as noted:
            assert submodule.catch_up_repos()  # the pin is still v1: settled, silent
        assert sh(main_wt, "rev-parse", "HEAD") == v1 and not noted.getvalue()
        sh(seed, "update-index", "--cacheinfo", f"160000,{dep_main},{path}")  # main's pin, as a landing moves it
        sh(seed, "commit", "--quiet", "-m", "pinned on the landing")
        with contextlib.redirect_stdout(io.StringIO()) as noted:
            assert submodule.catch_up_repos()
        assert sh(main_wt, "rev-parse", "HEAD") == dep_main and submodule.branch_at(main_wt) == "main"
        assert f"{main_wt} (submodule dep): main at {dep_main[:12]}" in noted.getvalue(), noted.getvalue()
        assert sh(main_wt, "status", "--porcelain") == "?? scratch.txt"
        (main_wt / "scratch.txt").unlink()
        assert not (dirty := sh(seed, "status", "--porcelain")), dirty  # the gitlink clean: the working tree at the pin
        sh(main_wt, "switch", "--quiet", "--detach")  # a hand `git submodule update` leaves it so
        with contextlib.redirect_stdout(io.StringIO()) as noted:
            assert submodule.catch_up_repos()
        assert submodule.branch_at(main_wt) == "main" and f"main at {dep_main[:12]}" in noted.getvalue()
        (main_wt / "own.txt").write_text("o\n")
        sh(main_wt, "add", "own.txt")
        sh(main_wt, "commit", "--quiet", "-m", "a commit of the main checkout's own")
        with contextlib.redirect_stderr(io.StringIO()) as said:
            assert not submodule.catch_up_repos()
        assert "holds commits not on origin/main, left as it is" in said.getvalue(), said.getvalue()
        assert submodule.repo_notes() == []  # committed: no edit to note
        (main_wt / "own.txt").write_text("edited\n")
        assert submodule.repo_notes() == [(f"{main_wt} (dep): 1 edited file - no deploy picks these up; "
                                           "`nixconvoy open --submodule dep` is where dep is worked on")]
        sh(main_wt, "reset", "--quiet", "--hard", dep_main)
        assert sh(ax, "log", "-1", "--format=%B", dep_main) == "dep v2 landed\n\nthe submodule's own message"
        assert not (ax / "COMMIT_MSG.md").exists()
        assert sh(ax, "show", f"{dep_main}:tool.py") == "v2" and sh(ax, "show", f"{dep_main}:other.txt") == "x"
        assert sh(ax, "rev-list", "--count", f"{v1}..{dep_main}") == "2"  # upstream's, then the squash
        assert pinned() == dep_main
        after_land = sh(co, "rev-parse", "HEAD")
        assert not sh(co, "diff", "--cached") and sh(co, "log", "-1", "--format=%s").startswith("submodule dep:")
        assert (ax / "loose.txt").exists() and submodule.own(co)  # untracked: kept, and the worktree's own
        (ax / "loose.txt").unlink()
        assert not submodule.own(co)
        submodule.finish_all(submodule.prepare_all(wb, "dep v2 landed"))  # a retry: nothing left to do
        assert sh(co, "log", "-1", "--format=%s").startswith("submodule dep:")

        # Landed, the worktree stays on its branch at the landed commit, pushed so.
        assert ax.exists() and submodule.branch_at(ax) == wb
        assert dep_ref(f"refs/heads/{wb}") == dep_main
        assert submodule.keeps(dep(), co) is None
        # The removal (close <input>): worktree and branch gone, here and
        # on the origin, the branch's last tip kept under PAST_REFS there;
        # the directory stays, empty, so the gitlink is not deleted.
        submodule.remove_all(co)
        assert ax.is_dir() and not any(ax.iterdir()) and not sh(co, "status", "--porcelain")
        assert not dep_ref(f"refs/heads/{wb}")
        assert dep_ref(f"{submodule.PAST_REFS}/{wb}/{dep_main}") == dep_main
        assert submodule.present(co) == []
        assert f"refs/heads/{wb}" not in sh(dep_repo, "for-each-ref", "--format=%(refname)")

        # close <input> --force's pieces: reset onto the submodule's main,
        # the deployed pin put back to origin/main's, staged; close refuses until then.
        sh(co, "push", "--quiet", "origin", f"HEAD:refs/heads/{wb}")
        ax = submodule.create("dep", wb)  # from origin/main (the branch went)
        put(ax, "tool.py", "v4\n")
        submodule.sync(wb, "dep: v4")
        v4 = sh(ax, "rev-parse", "HEAD")
        assert pinned() == v4
        sh(co, "commit", "--quiet", "-m", "dep: v4")
        assert submodule.orphaned(co) == []
        why = submodule.keeps(dep(), co)
        assert why is not None and why.startswith("it carries commits not on origin/main"), why
        submodule.reset_one(dep(), wb)
        assert submodule.restore(dep(), co)
        assert ax.exists() and sh(ax, "rev-parse", "HEAD") == dep_main
        assert dep_ref(f"refs/heads/{wb}") == dep_main
        assert pinned() == v1  # origin/main's
        assert sh(co, "diff", "--cached", "--name-only") == staged
        assert submodule.keeps(dep(), co) is None
        sh(co, "reset", "--quiet", "--hard", "HEAD")  # the pin back on the branch's...
        why = submodule.keeps(dep(), co)
        assert why is not None and why.startswith("the tree still pins"), why
        submodule.remove_all(co)  # ...what --force does, the pin then restored
        assert submodule.orphaned(co) == ["dep"]  # the worktree gone, the pin still the branch's

        # The landing on main: the other checkout's rebase onto it meets the
        # landed gitlink and rebases its branch onto the landed default
        # branch, once; each replayed commit pins the rebase of its own pin
        # (the committed increment b1's, the deploy's staged one t2's), so
        # the increment still moves the pin it moved; the branch is pushed
        # once the rebase is through.
        sh(co, "push", "--quiet", "--force", "origin", f"{after_land}:refs/heads/main")
        os.chdir(co8)
        put(ax8, "tool3.py", "c\n", "dep: c")  # a deploy's increment from before the landing...
        t2 = sh(ax8, "rev-parse", "HEAD")
        sh(ax8, "push", "--quiet", "--force", "origin", wb8)
        submodule.set_pin(dep(co8), t2, co8)  # ...its pin staged, as that deploy's sync left it
        sh(co8, "fetch", "--quiet")
        # A text conflict beside the gitlink: the rebase is the hand's, told
        # what to do at the gitlink's stop (the landing merges the submodule).
        co9 = d / "homelab9b"
        sh(d, "clone", "--quiet", str(origin), str(co9))
        put(co9, "note.txt", "main's\n", "note")
        sh(co9, "push", "--quiet", "origin", "HEAD:main")
        shutil.rmtree(co9)
        sh(co8, "fetch", "--quiet")
        put(co8, "note.txt", "mine\n")  # staged, as a deploy's state
        err = dies(checkout.ensure_rebased)
        assert f"rebasing {wb8} onto origin/main is not clean" in err and "Could not read" not in err and \
            f"at a stop on {path} keep this branch's own pin" in err and \
            f"git update-index --cacheinfo 160000,$(git rev-parse :3:{path}),{path}" in err, err
        assert sh(ax8, "rev-parse", "HEAD") == t2 and pinned(co8) == t2 and checkout.git_op_in_progress() is None
        sh(co8, "rm", "--quiet", "--cached", "note.txt")
        (co8 / "note.txt").unlink()
        sh(co8, "push", "--quiet", "--force", "origin", f"{after_land}:refs/heads/main")  # main as it was
        sh(co8, "fetch", "--quiet")
        # The submodule's worktree cannot follow (edits): the rebase's
        # failure says why git could not do it alone and what to do.
        (ax8 / "tool2.py").write_text("b, edited\n")
        err = dies(checkout.ensure_rebased)
        assert f"rebasing {wb8} onto origin/main is not clean" in err and "submodule dep's pin" in err and \
            f"its worktree ({ax8}) has edits" in err and "Could not read" not in err, err
        assert sh(ax8, "rev-parse", "HEAD") == t2 and pinned(co8) == t2
        sh(ax8, "checkout", "--", "tool2.py")
        said = printed(checkout.ensure_rebased)
        assert proc.is_ancestor("refs/remotes/origin/main", "HEAD")
        b2 = sh(ax8, "rev-parse", "HEAD")
        assert b2 not in (b1, t2) and proc.is_ancestor(dep_main, b2, cwd=str(ax8))
        assert sh(ax8, "show", f"{b2}:tool.py") == "v2" and sh(ax8, "show", f"{b2}:tool3.py") == "c"
        assert pinned(co8) == b2
        b1r = sh(ax8, "rev-parse", f"{b2}^")
        assert b1r != b1 and sh(ax8, "show", f"{b1r}:tool2.py") == "b" and \
            sh(ax8, "log", "-1", "--format=%s", b1r) == sh(ax8, "log", "-1", "--format=%s", b1)
        assert sh(co8, "rev-parse", f"HEAD:{path}") == b1r
        assert sh(co8, "log", "--format=%s", "origin/main..HEAD").split("\n") == ["dep: b"], sh(co8, "log", "--format=%s", "origin/main..HEAD")
        assert sh(co8, "status", "--porcelain") == f"M  {pin_file}\nM  {path}"
        sh(co8, "commit", "--quiet", "-m", "dep: c")  # the deploy's commit of the increment
        assert said.count("rebased onto origin/main") == 1, said
        assert dep_ref(f"refs/heads/{wb8}") == b2
        assert dep_ref(f"{submodule.PAST_REFS}/{wb8}/{t2}") == t2
        assert submodule.PENDING == {}

        # The default branch moving again, with no conflict to meet it (no
        # deploy pinned anything since): the catch-up every pull, landing
        # and deploy runs brings each worktree onto the new tip as it brings
        # the checkout onto main.  One with commits of its own (co8's,
        # pinned in its branch) is rebased, pushed and pinned, staged; one
        # with nothing of its own is fast-forwarded with its unstaged edits
        # intact, nothing pushed or pinned; one whose edits touch what
        # landed is left as it was and named, failing the pull.
        sh(dep_seed, "fetch", "--quiet")
        sh(dep_seed, "reset", "--quiet", "--hard", "origin/main")
        put(dep_seed, "more.txt", "m\n", "upstream once more")
        sh(dep_seed, "push", "--quiet", "origin", "HEAD:main")
        new_main = sh(dep_seed, "rev-parse", "HEAD")
        submodule.FETCHED.clear()
        os.chdir(co)
        # The main checkout's working tree follows its pin in the sweep's
        # last pass, a worktree of the submodule present or not; an
        # untracked file there that the new tip brings leaves it as it was,
        # named.
        assert sh(main_wt, "rev-parse", "HEAD") == dep_main
        sh(seed, "update-index", "--cacheinfo", f"160000,{new_main},{path}")
        sh(seed, "commit", "--quiet", "-m", "pinned on the new main")
        (main_wt / "more.txt").write_text("mine\n")
        with contextlib.redirect_stderr(io.StringIO()) as said:
            assert not submodule.catch_up_repos()
        assert f"{main_wt} (submodule dep): " in said.getvalue() and "more.txt" in said.getvalue() \
            and "would be overwritten" in said.getvalue(), said.getvalue()
        assert sh(main_wt, "rev-parse", "HEAD") == dep_main and (main_wt / "more.txt").read_text() == "mine\n"
        assert not sh(main_wt, "status", "--porcelain", "-uno")
        (main_wt / "more.txt").unlink()
        with contextlib.redirect_stdout(io.StringIO()) as noted:
            assert submodule.catch_up_repos()
        assert sh(main_wt, "rev-parse", "HEAD") == new_main
        assert f"{main_wt} (submodule dep): main at {new_main[:12]}" in noted.getvalue(), noted.getvalue()
        with contextlib.redirect_stdout(io.StringIO()) as noted:
            assert submodule.catch_up_repos()  # settled: silent
        assert not noted.getvalue()
        good, status = checkout.update_checkout(co8)
        assert good, status
        b3 = sh(ax8, "rev-parse", "HEAD")
        assert b3 != b2 and proc.is_ancestor(new_main, b3, cwd=str(ax8))
        assert sh(ax8, "show", f"{b3}:tool3.py") == "c" and sh(ax8, "show", f"{b3}:more.txt") == "m"
        assert dep_ref(f"refs/heads/{wb8}") == b3
        os.chdir(co8)
        assert pinned(co8) == b3
        assert sh(co8, "diff", "--cached", "--name-only") == staged
        sh(co8, "commit", "--quiet", "-m", "dep: b on the new main")
        os.chdir(co)
        ax = submodule.create("dep", wb)  # from origin/main: nothing of its own
        assert submodule.restore(dep(), co)  # the orphaned pin back to main's
        sh(ax, "reset", "--quiet", "--hard", dep_main)
        (ax / "tool.py").write_text("edited\n")  # unstaged, a file the landing left alone
        pin_before = pinned()
        assert submodule.catch_up(co, wb) == []
        assert sh(ax, "rev-parse", "HEAD") == new_main
        assert (ax / "tool.py").read_text() == "edited\n" and not sh(ax, "diff", "--cached", "--name-only")
        assert pin_before == dep_main and pinned() == new_main  # the pin follows the fast-forward
        assert not dep_ref(f"refs/heads/{wb}")
        sh(ax, "reset", "--quiet", "--hard", dep_main)
        (ax / "more.txt").write_text("mine\n")  # what the landing added
        problems = submodule.catch_up(co, wb)
        assert len(problems) == 1 and "is not clean, left as it was" in problems[0], problems
        assert sh(ax, "rev-parse", "HEAD") == dep_main and (ax / "more.txt").read_text() == "mine\n"
        assert not sh(ax, "status", "--porcelain", "-uno")
        os.chdir(co8)
        good, status = checkout.update_checkout(co)
        assert not good and "submodule dep: rebasing" in status and "is not clean" in status, status
        (ax / "more.txt").unlink()
        os.chdir(co)
        assert submodule.catch_up(co, wb) == []
        assert sh(ax, "rev-parse", "HEAD") == new_main
        # land --with-children, three participants with the submodule: a
        # landing with work is squashed onto the end of the line the ones
        # before it left, one with nothing of its own follows its pin
        # (behind the line, and never the base of the next); main pins the
        # line's end and the default branch moves onto it.
        co7, wb7 = d / "homelab7", "work/tester/7"
        sh(d, "clone", "--quiet", str(origin), str(co7))
        os.chdir(co7)
        checkout.ensure_on_work_branch(wb7)
        ax7 = submodule.create("dep", wb7)
        submodule.sync(wb7, None)
        assert sh(ax7, "rev-parse", "HEAD") == new_main
        put(ax7, "tool7.py", "n\n")
        submodule.sync(wb7, "dep: n")
        sh(co7, "commit", "--quiet", "-m", "dep: n")
        os.chdir(co8)
        chain = submodule.prepare_all(wb8, "b landed")
        os.chdir(co)
        chain += submodule.prepare_all(wb, "nothing of its own", chain)
        os.chdir(co7)
        chain += submodule.prepare_all(wb7, "n landed", chain)
        os.chdir(co)
        assert len(chain) == 3 and chain[1].pending is None and chain[1].landed == new_main
        lb, ln = chain[0].landed, chain[2].landed
        dep7 = co7 / ".git/modules/dep"  # co7's repository, which fetched the line's earlier landings
        assert sh(dep7, "rev-parse", f"{lb}^") == new_main and sh(dep7, "rev-parse", f"{ln}^") == lb
        assert sh(dep7, "show", f"{ln}:tool2.py") == "b" and sh(dep7, "show", f"{ln}:tool7.py") == "n"
        # Each participant's tip as main's commit is built from it: pinned on its landing.
        tips = {top: submodule.pinned_commit(sh(top, "rev-parse", "HEAD"), [e], top)
                for top, e in zip((co8, co, co7), chain, strict=True)}
        assert [sh(top, "rev-parse", f"{tip}:{path}") for top, tip in tips.items()] == [lb, new_main, ln]
        assert pinned(co8) == b3 and sh(co8, "rev-parse", f"{tips[co8]}^") == sh(co8, "rev-parse", "HEAD")  # not moved
        assert submodule.line_end(chain, "dep") == ln and submodule.line_end(chain[:2], "dep") == lb
        submodule.check_pins(sh(co7, "rev-parse", f"{tips[co7]}^{{tree}}"), chain, co7)  # the union's pick: the end
        for top in (co, co8):  # a tree pinning something else
            behind = sh(top, "rev-parse", f"{tips[top]}:{path}")
            assert behind != ln
            err = dies(functools.partial(submodule.check_pins, sh(top, "rev-parse", f"{tips[top]}^{{tree}}"), chain, top))
            assert f"the landed tree pins {behind[:12]}, not the end of its landings {ln[:12]}" in err, err
        submodule.finish_all(chain)
        assert dep_ref("refs/heads/main") == ln
        assert sh(ax8, "rev-parse", "HEAD") == lb and sh(ax7, "rev-parse", "HEAD") == ln
        assert dep_ref(f"refs/heads/{wb8}") == lb and dep_ref(f"refs/heads/{wb7}") == ln
        assert sh(ax, "rev-parse", "HEAD") == new_main
        # A landing of the deployed commit's very tree is dated as that
        # commit, the pin's date standing, a landing tried again too; where
        # main, or a tip the branch left behind, is another tree dated as
        # late, it is dated now.
        os.chdir(co7)
        sh(co7, "reset", "--quiet", "--keep", tips[co7])  # as main's commit pins
        put(ax7, "tool7.py", "n2\n")
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2090-01-01T00:00:00Z"}):
            submodule.sync(wb7, "dep: n2")
            sh(co7, "commit", "--quiet", "-m", "dep: n2")
        n2 = sh(ax7, "rev-parse", "HEAD")
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2095-01-01T00:00:00Z"}):
            newer_main = sh(ax7, "commit-tree", f"{ln}^{{tree}}", "-p", ln, "-m", "main, past the deployed commit")
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2099-01-01T00:00:00Z"}):
            kept = submodule.prepare_one(dep(co7), wb7, "n2 landed").landed
            again = submodule.prepare_one(dep(co7), wb7, "n2 landed, tried again").landed
            redated = submodule.prepare_one(dep(co7), wb7, "n2 landed", newer_main).landed
            sh(ax7, "push", "--quiet", "origin", f"{newer_main}:{submodule.PAST_REFS}/{wb7}/{newer_main}")
            past = submodule.prepare_one(dep(co7), wb7, "n2 landed").landed
        stamps = [int(sh(dep7, "show", "-s", "--format=%ct", rev)) for rev in (n2, kept, again, newer_main, redated, past)]
        assert sh(dep7, "rev-parse", f"{kept}^{{tree}}") == sh(dep7, "rev-parse", f"{n2}^{{tree}}") and again != kept
        assert stamps[0] == stamps[1] == stamps[2] < stamps[3] < stamps[4] == stamps[5], stamps
        # A past ref the default branch is not yet dated past outlives a landing's prune.
        submodule.prune_past_refs(dep(co7))
        assert dep_ref(f"{submodule.PAST_REFS}/{wb7}/{newer_main}") == newer_main
        sh(ax7, "push", "--quiet", "origin", f":refs/heads/{wb7}", *(
            f":{r}" for r in sh(dep_seed, "ls-remote", str(dep_origin), f"{submodule.PAST_REFS}/{wb7}/*").split()[1::2]))
        os.chdir(co)
        # A dry activation leaves the submodule where it is; the deploy's
        # own submodule step brings it along.
        sh(ax, "reset", "--quiet", "--hard", dep_main)
        assert submodule.sync(wb, None, dry=True) == [] and sh(ax, "rev-parse", "HEAD") == dep_main
        submodule.FETCHED.clear()  # a deploy of its own: co's repository has yet to see the line's end
        assert submodule.sync(wb, None) == []
        assert sh(ax, "rev-parse", "HEAD") == ln  # the default branch as the chained landing left it
        submodule.remove_all(co)
        # The pin file: every pin also writes the rev beside the gitlink,
        # staged; a union merge is dated a second past its parents'
        # newest, for a version taken from the pinned commit's date.
        s = submodule.sub_of("dep", submodule.entries(co)["dep"], co)
        assert s.pin_file == pin_file
        pins = co / pin_file

        def date(rev: str) -> int:
            return int(sh(dep_repo, "show", "-s", "--format=%ct", rev))

        submodule.set_pin(s, new_main, co)
        assert json.loads(pins.read_text()) == {"committed": date(new_main), "narHash": f"nar:{new_main}"}
        assert pin_file in sh(co, "diff", "--cached", "--name-only").split()
        sh(dep_seed, "checkout", "--quiet", dep_main)
        put(dep_seed, "side.txt", "s\n", "side")  # diverging from new_main
        side = sh(dep_seed, "rev-parse", "HEAD")
        sh(dep_seed, "push", "--quiet", "origin", f"{side}:refs/heads/side")
        sh(dep_repo, "fetch", "--quiet", "origin")
        merge = submodule.merge_commit("dep", dep_repo, new_main, side, "union")
        assert merge is not None and merge not in (new_main, side)
        assert date(merge) == max(date(new_main), date(side)) + 1
        assert submodule.merge_commit("dep", dep_repo, new_main, side, "union") == merge  # deterministic
        submodule.set_pin(s, merge, co)
        assert json.loads(pins.read_text()) == {"committed": date(merge), "narHash": f"nar:{merge}"}
        # A stale file (a hand-moved gitlink: its date is not the pinned
        # commit's) is rewritten by a deploy on a work branch, only said
        # in a main checkout; the index's copy is what counts.
        pins.write_text('{"committed": 1, "narHash": "nar:0"}\n')
        sh(co, "add", pin_file)
        assert warned(lambda: submodule.heal_pins(co, None, False)) and json.loads(pins.read_text())["committed"] == 1
        assert submodule.heal_pins(co, wb, False) == [f"submodule dep: {pin_file} rewritten for {merge[:12]}"]
        assert json.loads(pins.read_text()) == {"committed": date(merge), "narHash": f"nar:{merge}"}
        assert pin_file not in sh(co, "diff", "--name-only").split()  # staged as written
        # Stale: a malformed file, an older format, a date not the commit's;
        # not told where the repository is not cloned or lacks the commit.
        good = submodule.pin_text(date(merge), f"nar:{merge}")
        assert not submodule.pin_stale(s, merge, good)
        assert all(submodule.pin_stale(s, merge, t) for t in ('{"rev": "x"}\n', "{}", "nonsense", '{"committed": "1", "narHash": "n"}\n'))
        assert submodule.pin_stale(s, merge, submodule.pin_text(date(merge) + 1, f"nar:{merge}"))
        assert not submodule.pin_stale(s._replace(repo=d / "nowhere"), merge, submodule.pin_text(1, "n"))
        assert not submodule.pin_stale(s, "0" * 40, submodule.pin_text(1, "n"))
        assert submodule.heal_pins(co, wb, False) == []
        # The gitlink gone, the file goes with it; back, it is back.
        sh(co, "update-index", "--force-remove", "--", path)  # the gitlink alone: the dir, populated by now, stays
        assert submodule.heal_pins(co, wb, False) == [f"submodule dep: {pin_file} removed, its gitlink gone"]
        # A pin file no configured submodule claims (one removed or renamed) goes too.
        stray = "nixos/submodules/.nixconvoy_submodule_gone.json"
        put(co, stray, '{"rev": "0"}\n')
        assert warned(lambda: submodule.heal_pins(co, None, False)) and (co / stray).exists()
        assert submodule.heal_pins(co, wb, False) == [f"{stray} removed: no submodule's pin file"]
        assert not (co / stray).exists() and stray not in sh(co, "ls-files").split()
        assert not pins.exists() and pin_file not in sh(co, "ls-files").split()
        sh(co, "update-index", "--add", "--cacheinfo", f"160000,{merge},{path}")
        assert submodule.heal_pins(co, wb, False) == [f"submodule dep: {pin_file} rewritten for {merge[:12]}"]
        assert json.loads(pins.read_text()) == {"committed": date(merge), "narHash": f"nar:{merge}"}
        # A landing end to end, its run cut short past main's push: main
        # pins the landing commit, which its temporary ref alone holds,
        # and nothing else has moved.  The next run finishes it.
        co5, wb5 = d / "homelab5", "work/tester/5"
        sh(d, "clone", "--quiet", str(origin), str(co5))
        os.chdir(co5)
        checkout.ensure_on_work_branch(wb5)
        ax5 = submodule.create("dep", wb5)
        submodule.sync(wb5, None)
        put(ax5, "tool5.py", "five\n")
        submodule.sync(wb5, "dep: five")
        put(co5, "COMMIT_MSG.md", "five landed\n", "dep: five")
        sh(co5, "push", "--quiet", "origin", wb5)
        tip5, sub5, dep_was = sh(co5, "rev-parse", "HEAD"), sh(ax5, "rev-parse", "HEAD"), dep_ref("refs/heads/main")
        on_file = checkout.state_path(commands.LANDINGS)
        with mock.patch.object(lanes, "undeployed", lambda *_: []), mock.patch.object(commands, "catch_up_rest"):
            with mock.patch.object(commands, "complete", side_effect=KeyboardInterrupt), \
                    contextlib.suppress(KeyboardInterrupt):
                commands.land()
            main5 = sh(origin, "rev-parse", "main")
            landed5 = sh(co5, "rev-parse", f"{main5}:{path}")
            assert landed5 != sub5 and sh(co5, "log", "-1", "--format=%s", main5) == "five landed" and on_file.exists()
            assert dep_ref(f"{submodule.PAST_REFS}/{wb5}/{landed5}") == landed5 and dep_ref("refs/heads/main") == dep_was
            assert sh(co5, "rev-parse", "HEAD") == tip5 and sh(ax5, "rev-parse", "HEAD") == sub5 and pinned(co5) == sub5
            commands.land()
        assert dep_ref("refs/heads/main") == landed5 and not dep_ref(f"{submodule.PAST_REFS}/{wb5}/{landed5}")
        assert sh(ax5, "rev-parse", "HEAD") == landed5 and dep_ref(f"refs/heads/{wb5}") == landed5
        assert sh(co5, "rev-parse", "HEAD") == main5 and pinned(co5) == landed5 and not on_file.exists()
        assert not sh(co5, "status", "--porcelain") and sh(origin, "rev-parse", wb5) == main5
        assert json.loads((co5 / pin_file).read_text())["narHash"] == f"nar:{landed5}"
        # A pin moved under the main checkout's working tree (a plain `git
        # pull`) is no change of the checkout's: the stale gitlink stays
        # out of a catch-up, which origin's later pin would else stop, and
        # a deploy's rebase leaves the tree at the pin it moved.  A pin
        # the main checkout staged is its own, and named as such.
        sh(seed, "fetch", "--quiet")

        def pulled() -> str:
            sh(seed, "reset", "--quiet", "--hard", f"{main5}~1")
            sh(main_wt, "checkout", "--quiet", "-B", "main", v1)
            assert sh(seed, "status", "--porcelain") == f"M {path}"
            return sh(seed, "rev-parse", f"HEAD:{path}")

        before5 = pulled()
        assert len({v1, before5, landed5}) == 3
        submodule.FETCHED.clear()
        good, status = checkout.update_checkout(seed)
        assert good and sh(seed, "rev-parse", "HEAD") == main5, status
        assert sh(main_wt, "rev-parse", "HEAD") == v1 and sh(seed, "status", "--porcelain") == f"M {path}"
        pulled()
        sh(seed, "add", path)
        good, status = checkout.update_checkout(seed)
        assert not good and "is the main checkout" in status and "open --submodule" not in status, status
        assert sh(seed, "rev-parse", "HEAD") == sh(seed, "rev-parse", f"{main5}~1") and sh(seed, "diff", "--cached", "--name-only") == path
        pulled()
        os.chdir(seed)
        with contextlib.redirect_stdout(io.StringIO()):
            checkout.ensure_rebased()
        assert sh(seed, "rev-parse", "HEAD") == main5 and sh(main_wt, "rev-parse", "HEAD") == landed5
        assert not (dirty := sh(seed, "status", "--porcelain")), dirty
        # An agent checkout's worktree at a commit its checkout does not
        # pin, with an edit, while main pins the submodule elsewhere: the
        # checkout's rebase leaves the gitlink out, where the edit would
        # stop the submodule's own, and the worktree follows in the catch-up.
        put(ax5, "own.txt", "o\n", "a commit no deploy pinned")
        (ax5 / "tool5.py").write_text("edited\n")
        assert sh(co5, "status", "--porcelain") == f"M {path}"
        sh(dep_seed, "fetch", "--quiet")
        sh(dep_seed, "reset", "--quiet", "--hard", "origin/main")
        put(dep_seed, "seven.txt", "7\n", "upstream seven")
        sh(dep_seed, "push", "--quiet", "origin", "HEAD:main")
        seven = sh(dep_seed, "rev-parse", "HEAD")
        sh(seed, "update-index", "--cacheinfo", f"160000,{seven},{path}")
        sh(seed, "commit", "--quiet", "-m", "pinned on seven")
        sh(seed, "push", "--quiet", "origin", "HEAD:main")
        submodule.FETCHED.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            good, status = checkout.update_checkout(co5)
        assert good and proc.is_ancestor(sh(seed, "rev-parse", "HEAD"), "HEAD", cwd=str(co5)), status
        assert proc.is_ancestor(seven, "HEAD", cwd=str(ax5)) and submodule.branch_at(ax5) == wb5
        assert (ax5 / "tool5.py").read_text() == "edited\n" and (ax5 / "own.txt").exists()

        # A MSG_FILE the worktree tracks rides on its branch, which the
        # checkout pins as ever, and is no part of a build: the pin file
        # records the commit stripped of it, kept on the origin under
        # PAST_REFS by the branch's push, and the union pins that - the
        # very pin file a landing of it leaves on main.
        co4, wb4 = d / "homelab4", "work/tester/4"
        sh(d, "clone", "--quiet", str(origin), str(co4))
        os.chdir(co4)
        checkout.ensure_on_work_branch(wb4)
        ax4 = submodule.create("dep", wb4)
        dep4 = co4 / ".git/modules/dep"
        submodule.sync(wb4, None)

        def at4(rev: str, fmt: str = "%ct") -> str:
            return sh(ax4, "show", "-s", f"--format={fmt}", rev)

        def tree4(rev: str) -> str:
            return sh(ax4, "rev-parse", f"{rev}^{{tree}}")

        def files4(rev: str) -> list[str]:
            return sh(ax4, "ls-tree", "--name-only", rev).split()

        def pin4(ref: str = "") -> dict[str, Any]:
            return json.loads(sh(co4, "show", f"{ref}:{pin_file}"))

        def unioned4() -> tuple[str, str]:
            """What a union's strip leaves of the checkout's HEAD: its pin and pin file."""
            wt = d / "union4"
            sh(co4, "worktree", "add", "--quiet", "--detach", str(wt), "HEAD")
            try:
                submodule.pin_built(wt)
                return sh(wt, "rev-parse", f":{path}"), sh(wt, "show", f":{pin_file}")
            finally:
                sh(co4, "worktree", "remove", "--force", str(wt))

        by_tree = mock.patch.object(submodule, "nar_hash", lambda _name, repo, sha: "nar:" + sh(repo, "rev-parse", f"{sha}^{{tree}}"))
        by_tree.start()
        put(ax4, "tool4.py", "four\n")
        put(ax4, "COMMIT_MSG.md", "dep: four, in its own words\n")
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2096-01-01T00:00:00Z"}):
            told = submodule.sync(wb4, "dep: four")
        f1 = sh(ax4, "rev-parse", "HEAD")
        s1 = submodule.built(ax4, f1)
        assert pinned(co4) == f1 and s1 != f1 and at4(s1, "%P") == f1 and at4(s1) == at4(f1), (f1, s1)
        assert files4(f1) == ["COMMIT_MSG.md", *files4(s1)] and sh(ax4, "show", f"{s1}:tool4.py") == "four"
        assert submodule.built(dep4, f1) == s1 and submodule.built(ax4, s1) == s1  # the same wherever it is made
        assert dep_ref(f"refs/heads/{wb4}") == f1 and dep_ref(f"{submodule.PAST_REFS}/{wb4}/{s1}") == s1
        assert len(told) == 2 and "pushed" in told[0] and f"pinned on {f1[:12]}" in told[1], told
        assert pin4() == {"committed": int(at4(f1)), "narHash": f"nar:{tree4(s1)}", "built": s1}
        assert submodule.sync(wb4, "again") == [] and submodule.sync(wb4, None, dry=True) == []
        sh(co4, "commit", "--quiet", "-m", "dep: four")
        assert not sh(co4, "status", "--porcelain")  # the gitlink is the worktree's HEAD
        u1 = unioned4()
        assert u1 == (s1, submodule.pin_text(int(at4(f1)), f"nar:{tree4(s1)}").strip()), u1
        # The pin file told from one not of what is built, or malformed there.
        assert not submodule.pin_stale(dep(co4), f1, sh(co4, "show", f":{pin_file}"))
        assert submodule.pin_stale(dep(co4), f1, submodule.pin_text(int(at4(f1)), f"nar:{tree4(f1)}"))
        assert submodule.pin_stale(dep(co4), s1, sh(co4, "show", f":{pin_file}"))
        assert submodule.pin_stale(dep(co4), f1, json.dumps({"committed": int(at4(f1)), "narHash": "n", "built": {"rev": "x"}}))
        # The stripped commit is pinned for as long as a branch's pin file names it.
        sh(co4, "push", "--quiet", "origin", wb4)
        sh(co4, *checkout.fetch_args())
        assert {f1, s1} <= submodule.pinned_revs(dep(co4))
        # A commit of the message alone moves the pin with the branch and nothing of what is built.
        put(ax4, "COMMIT_MSG.md", "dep: four, reworded\n")
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2097-01-01T00:00:00Z"}):
            told = submodule.sync(wb4, "dep: its message")
        f2 = sh(ax4, "rev-parse", "HEAD")
        assert f2 != f1 and pinned(co4) == f2 and submodule.built(ax4, f2) == s1 and len(told) == 2, told
        # A repository of the user's own, not under modules/: no core.worktree in it.
        plain4 = d / "plain4"
        sh(d, "clone", "--quiet", "--branch", wb4, sh(ax4, "remote", "get-url", "origin"), str(plain4))
        assert submodule.built(plain4 / ".git", f1) == s1 == submodule.built(plain4 / ".git", f2)
        assert pin4() == pin4("HEAD")
        sh(co4, "commit", "--quiet", "-m", "dep: its message")
        assert unioned4() == u1 and not sh(co4, "status", "--porcelain")
        # The landing of what was built keeps its date and tree - the
        # branch's own tips, the same tree but for the message, dating
        # nothing later - under the message as the worktree has it: main's
        # pin file is the union's.
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2098-01-01T00:00:00Z"}):
            landing = submodule.prepare_one(dep(co4), wb4, "the fallback")
        assert landing.pending == landing.landed and landing.settle and tree4(landing.landed) == tree4(s1)
        assert at4(landing.landed) == at4(s1) and at4(landing.landed, "%s") == "dep: four, reworded"
        assert sh(ax4, "rev-parse", "HEAD") == f2 and pinned(co4) == f2
        tip4 = submodule.pinned_commit(sh(co4, "rev-parse", "HEAD"), [landing], co4)
        assert sh(co4, "show", f"{tip4}:{pin_file}") == u1[1]
        # A pin file of the head's own facts (one from before "built": the
        # message in its hash) is not what a landing would keep: dated
        # now.  Where the origin does not keep what is built, the file is
        # of it all the same, unnamed - what an evaluation filtering the
        # message out reads of the pin - and a landing keeps that; the
        # next deploy's push lets it name the rev.
        raw = submodule.pin_text(int(at4(f2)), f"nar:{tree4(f2)}")
        bare = submodule.pin_text(int(at4(s1)), f"nar:{tree4(s1)}")
        submodule.put_pin(dep(co4), raw, co4)
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2098-01-01T00:00:00Z"}):
            assert at4(submodule.prepare_one(dep(co4), wb4, "the fallback").landed) != at4(s1)
        sh(ax4, "push", "--quiet", "origin", f":{submodule.PAST_REFS}/{wb4}/{s1}")
        sh(ax4, "update-ref", "-d", f"{submodule.PAST_REFS}/{wb4}/{s1}")
        assert submodule.pin_stale(dep(co4), f2, raw) and submodule.pin_content(dep(co4), f2, co4) == bare
        assert not submodule.pin_stale(dep(co4), f2, bare)
        assert submodule.pin_stale(dep(co4), f1, submodule.pin_text(int(at4(f1)), f"nar:{tree4(f1)}"))  # the date tells nothing
        assert len(submodule.heal_pins(co4, wb4, False)) == 1 and sh(co4, "show", f":{pin_file}") == bare.strip()
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2098-01-01T00:00:00Z"}):
            assert at4(submodule.prepare_one(dep(co4), wb4, "the fallback").landed) == at4(s1)
        told = submodule.sync(wb4, None)
        assert len(told) == 1 and "rewritten" in told[0] and not sh(co4, "status", "--porcelain"), told
        assert dep_ref(f"{submodule.PAST_REFS}/{wb4}/{s1}") == s1 and submodule.pin_stale(dep(co4), f2, bare)
        # The next increment, and its undeploy: the worktree back on the
        # branch's tip of the increment before, message commits and all.
        put(ax4, "tool4.py", "four, more\n")
        noted = warned(lambda: submodule.sync(wb4, "dep: more"))
        f3 = sh(ax4, "rev-parse", "HEAD")
        s3 = submodule.built(ax4, f3)
        assert pinned(co4) == f3 and at4(s3, "%P") == f3 and not noted, noted
        assert dep_ref(f"{submodule.PAST_REFS}/{wb4}/{s3}") == s3
        sh(co4, "commit", "--quiet", "-m", "dep: more")
        assert unioned4()[0] == s3
        # Two branches' pins met in a union: the one holding the other as
        # it is (its pin file names what is built of it), else the merge
        # of what is built of each, which a commit of the message alone
        # on either leaves as it was.
        assert submodule.union_rev(dep(co4), co4, f3, f1) == f3
        aside = out_at(ax4, seven, "another branch's")
        merged = submodule.union_rev(dep(co4), co4, f3, aside)
        assert merged is not None and at4(merged, "%P").split() == [s3, aside] and files4(merged) == files4(s3)
        assert submodule.built(ax4, merged) == merged
        put(ax4, "COMMIT_MSG.md", "dep: four and more\n", "the message alone")
        assert submodule.union_rev(dep(co4), co4, sh(ax4, "rev-parse", "HEAD"), aside) == merged
        sh(ax4, "reset", "--quiet", "--hard", f3)
        tip = sh(co4, "rev-parse", "HEAD")
        # What an older increment's pin file names stays pinned, and kept
        # on the origin by the branch's push: a union may carry the branch there.
        sh(co4, "push", "--quiet", "--force", "origin", wb4)
        sh(co4, *checkout.fetch_args())
        assert pin4(f"{tip}~2")["built"] == s1 and {s1, s3} <= submodule.pinned_revs(dep(co4))
        sh(ax4, "push", "--quiet", "origin", f":{submodule.PAST_REFS}/{wb4}/{s1}")
        sh(ax4, "update-ref", "-d", f"{submodule.PAST_REFS}/{wb4}/{s1}")
        submodule.push_branch(dep(co4), wb4)
        assert dep_ref(f"{submodule.PAST_REFS}/{wb4}/{s1}") == s1
        # Under a gitlink conflict the union takes the pin file of the
        # branch whose pin holds the other's, as that branch has it -
        # written anew when it is not that pin's.
        env = {**os.environ, "GIT_INDEX_FILE": str(d / "aside-index")}

        def aside4(rev: str, text: str) -> str:
            """Another checkout's increment on the first here: the pin on `rev`, its file `text`."""
            blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=co4, input=text, check=True,
                                  capture_output=True, text=True).stdout.strip()
            for cmd in (["read-tree", f"{tip}~2"], ["update-index", "--cacheinfo", f"160000,{rev},{path}",
                                                   "--cacheinfo", f"100644,{blob},{pin_file}"]):
                subprocess.run(["git", *cmd], cwd=co4, env=env, check=True)
            tree = subprocess.run(["git", "write-tree"], cwd=co4, env=env, check=True, capture_output=True, text=True).stdout.strip()
            return sh(co4, "commit-tree", tree, "-p", f"{tip}~2", "-m", f"another checkout's, on {rev}")

        other, off = aside4(f2, raw), aside4(f3, submodule.pin_text(1, "nar:0"))
        for ours, theirs in ((tip, other), (other, tip), (other, off), (off, other)):
            wt = d / "union4"
            sh(co4, "worktree", "add", "--quiet", "--detach", str(wt), ours)
            try:
                assert subprocess.run(["git", "merge", "--quiet", "--no-edit", theirs], cwd=wt, capture_output=True,
                                      check=False).returncode == 1
                assert submodule.solve_union(wt, path) and submodule.solve_union(wt, pin_file)
                assert (sh(wt, "rev-parse", f":{path}"), sh(wt, "show", f":{pin_file}")) == (f3, sh(co4, "show", f"{tip}:{pin_file}"))
                assert not sh(wt, "ls-files", "-u")
                submodule.pin_built(wt)
                assert sh(wt, "rev-parse", f":{path}") == s3 and "built" not in json.loads(sh(wt, "show", f":{pin_file}"))
            finally:
                sh(co4, "worktree", "remove", "--force", str(wt))
        # An increment's fate is told from it as a union builds it: one a
        # reset dropped, its submodule pin the union's still, is abandoned.
        built4 = submodule.as_built(tip, co4)
        assert sh(co4, "rev-parse", f"{built4}:{path}") == s3 and sh(co4, "rev-parse", f"{built4}^") == tip
        assert submodule.as_built("refs/remotes/origin/main", co4) == "refs/remotes/origin/main"
        union4 = sh(co4, "commit-tree", f"{built4}^{{tree}}", "-p", "refs/remotes/origin/main", "-m", "a union")
        put(co4, "dropped.txt", "x\n", "an increment since dropped")
        dropped = sh(co4, "rev-parse", "HEAD")
        sh(co4, "reset", "--quiet", "--hard", tip)
        assert checkout.increment_fate(wb4, dropped, union4, None, tip) == "abandoned"
        assert checkout.increment_fate(wb4, tip, union4, None, f"{tip}^") == "kept"
        moved = submodule.moved_pins(co4, wb4, tip, f"{tip}^")
        assert [(s.name, was) for s, was in moved] == [("dep", f2)], moved
        sh(co4, "reset", "--quiet", "--keep", f"{tip}^")
        submodule.undeploy_pins(moved, wb4)
        assert sh(ax4, "rev-parse", "HEAD") == f2 and dep_ref(f"refs/heads/{wb4}") == f2
        assert (ax4 / "COMMIT_MSG.md").read_text() == "dep: four, reworded\n"
        assert submodule.sync(wb4, None) == [] and pinned(co4) == f2 and not sh(co4, "status", "--porcelain")
        # Main pinning the submodule elsewhere: the checkout's rebase takes
        # the worktree onto the default branch and pins each increment on
        # its commit's rewrite, the pin file saying what is built of it,
        # which the push keeps on the origin.
        sh(dep_seed, "fetch", "--quiet")
        sh(dep_seed, "reset", "--quiet", "--hard", "origin/main")
        put(dep_seed, "eight.txt", "8\n", "upstream eight")
        sh(dep_seed, "push", "--quiet", "origin", "HEAD:main")
        eight = sh(dep_seed, "rev-parse", "HEAD")
        sh(seed, "update-index", "--cacheinfo", f"160000,{eight},{path}")
        sh(seed, "commit", "--quiet", "-m", "pinned on eight")
        sh(seed, "push", "--quiet", "origin", "HEAD:main")
        submodule.FETCHED.clear()
        sh(co4, "fetch", "--quiet")
        with contextlib.redirect_stdout(io.StringIO()):
            checkout.ensure_rebased()
        r2 = sh(ax4, "rev-parse", "HEAD")
        r1 = sh(ax4, "rev-parse", f"{r2}^")
        assert r2 != f2 and r1 != f1 and sh(ax4, "rev-parse", f"{r1}^") == eight, (r1, r2)
        assert pinned(co4) == r2 and sh(co4, "rev-parse", f"HEAD^:{path}") == r1 and not sh(co4, "status", "--porcelain")
        s4 = submodule.built(ax4, r2)
        assert at4(s4, "%P") == r1 and "COMMIT_MSG.md" not in files4(s4) and "eight.txt" in files4(s4)
        assert pin4("HEAD")["built"] == s4 == pin4("HEAD^")["built"]
        assert dep_ref(f"refs/heads/{wb4}") == r2 and dep_ref(f"{submodule.PAST_REFS}/{wb4}/{s4}") == s4
        assert submodule.PENDING == {}
        by_tree.stop()

        # A clone made in the submodule's place holds its own repository: no
        # close, forced or not, of it or of what it is in, deletes that or
        # changes anything on the way.
        co16 = d / "homelab16"
        sh(d, "clone", "--quiet", str(origin), str(co16))
        sh(co16, "checkout", "--quiet", "-b", "work/tester/16")
        co17, sub16 = d / "homelab17", co16 / ".claude/worktrees/s"
        sh(co16, "worktree", "add", "--quiet", "-b", "work/tester/17", str(co17))
        sh(co16, "worktree", "add", "--quiet", "--lock", "-b", "work/tester/16-s", str(sub16))
        for top16, close in ((co16, lambda: commands.close_submodules(["dep"], force=True)),
                            (co17, lambda: commands.close_checkout(co17, force=True)),
                            (co17, lambda: commands.close_checkout(co17)),
                            (sub16, lambda: commands.remove_sub(sub16, ["work/tester/16-s"]))):
            os.chdir(co16)
            ax16 = top16 / path
            if not (ax16 / ".git").exists():
                sh(d, "clone", "--quiet", sh(ax4, "remote", "get-url", "origin"), str(ax16))
                sh(ax16, "branch", "aside")
            before = sh(top16, "status", "--porcelain")
            assert "holds its whole repository" in dies(close) and submodule.own(top16), top16
            assert sh(ax16, "rev-parse", "aside") and sh(top16, "status", "--porcelain") == before, top16
        assert checkout.worktree_lock(sub16) is not None
        # One first added in a linked worktree, its repository in that one's
        # own git dir: no close of the worktree deletes it, the submodule
        # closed or not, until it is moved.
        co18, sub18 = d / "homelab18", co16 / ".claude/worktrees/t"
        for top18, wb18 in ((co18, "work/tester/18"), (sub18, "work/tester/16-t")):
            sh(co16, "worktree", "add", "--quiet", "-b", wb18, str(top18))
            sh(top18, "submodule", "--quiet", "add", sh(ax4, "remote", "get-url", "origin"), "extra")
            sh(top18 / "extra", "branch", "aside")
            sh(top18, "commit", "--quiet", "-m", "extra")
        repo18 = co16 / ".git/worktrees/homelab18/modules/extra"
        assert submodule.own_modules(co18) == [repo18.resolve()] and submodule.own_modules(co16) == []
        assert submodule.own(sub18) and "repositories in its git dir" in dies(lambda: commands.remove_sub(sub18, ["work/tester/16-t"]))
        os.chdir(co16)
        for populated in (True, False):
            if not populated:
                submodule.remove_one(submodule.present_one(co18, "extra"))
            for force in (True, False):
                assert "repositories in its git dir" in dies(lambda f=force: commands.close_checkout(co18, force=f)), (populated, force)
            assert sh(repo18, "rev-parse", "aside") and submodule.own(co18), populated
        (co16 / ".git/modules").mkdir(exist_ok=True)
        repo18.rename(co16 / ".git/modules/extra")
        sh(co16, "merge", "--quiet", "work/tester/18")
        commands.close_checkout(co18, force=True)
        sh(co16, "submodule", "--quiet", "update", "--init", "--", "extra")
        assert not co18.exists() and sh(co16 / "extra", "rev-parse", "aside") and not sh(co16 / "extra", "status", "--porcelain")
        # An unforced close of a subagent's says the same, and goes through
        # once the repository is moved, the directories of its name left.
        def close_t() -> str:
            shown = io.StringIO()
            with contextlib.redirect_stdout(shown), contextlib.redirect_stderr(shown):
                commands.close_worktrees(["t"])
            return shown.getvalue()

        sh(co16, "push", "--quiet", "origin", "work/tester/16-t:main")
        sh(co16, *checkout.fetch_args())
        moved18 = f"{co16.resolve()}/.git/worktrees/t/modules/extra to {co16.resolve()}/.git/modules/extra"
        assert moved18 in close_t() and sub18.is_dir()
        submodule.remove_one(submodule.present_one(sub18, "extra"))
        assert moved18 in close_t() and sub18.is_dir()
        mods18 = co16 / ".git/worktrees/t/modules"
        (mods18 / "a").mkdir()
        (mods18 / "extra").rename(mods18 / "a/b")
        assert submodule.own_modules(sub18) == [(mods18 / "a/b").resolve()]
        (mods18 / "a/b").rename(d / "moved18")
        assert submodule.own_modules(sub18) == []
        said = close_t()
        assert not sub18.exists(), said
        os.chdir(co)
    say("submodules: ok")


def open_cases(d: Path) -> None:
    """`nixconvoy open --child <name>`: the subagent worktree under the checkout, its
    branch and lock, reused on a second open; a worktree nested anywhere
    in a checkout is its subagent's, another repository's is not.  `open
    <path>` / `close <path>`: an agent checkout beside the others on a
    free listed work branch.  `land --with-children`: the checkout and its
    subagent worktree landed as one commit."""
    scratch_env()
    # No flake here to scan: what each branch has not deployed is given.
    undeployed: dict[str, list[str]] = {}
    mock.patch.object(lanes, "undeployed", lambda branch, *_: undeployed.get(branch, [])).start()
    with scratch_origin(d, {"a.txt": "one\n"}, wb="work/tester/9") as (origin, seed, co):
        w = commands.open_worktree("task", "claude agent task (pid 1 start 2) 3.4")
        assert w == co / ".claude/worktrees/task" and checkout.branch_at(w) == "worktree-task"
        # Nothing ignored the directory: open excluded it for the clone.
        assert "/.claude/worktrees/\n" in (co / ".git/info/exclude").read_text()
        assert not sh(co, "status", "--porcelain")
        assert sh(w, "rev-parse", "HEAD") == sh(co, "rev-parse", "origin/main")
        assert checkout.worktree_lock(w) == "claude agent task (pid 1 start 2) 3.4"
        assert checkout.identity_of(w.resolve(), "worktree-task") == checkout.Checkout("sub", "work/tester/9-task")
        assert checkout.sub_parent(w.resolve()) == co.resolve() and checkout.sub_parent(co.resolve()) is None
        # status: this machine's subagent branches on origin that no live
        # session's worktree owns are orphans, with a worktree or without;
        # an agent checkout's and another machine's are origin's alone.
        tree = sh(co, "rev-parse", "origin/main^{tree}")
        pushed = ("work/tester/9-task", "work/tester/9-gone", "work/tester/8", "work/other/9-x")
        for b in pushed:
            sh(co, "push", "--quiet", "origin", sh(co, "commit-tree", "-p", "origin/main", "-m", b, tree) + f":refs/heads/{b}")
        said = printed(commands.status)
        mine, _, others = said.partition("orphaned subagent branches")[2].partition("on origin only")
        assert [ln.split()[0] for ln in mine.splitlines() if ln.startswith("  ")] == [pushed[1], pushed[0]], said
        assert "(no worktree)" in mine and str(w.resolve()) in mine, said
        assert [ln.split()[0] for ln in others.splitlines() if ln.startswith("  ")] == [pushed[3], pushed[2]], said
        sh(co, "worktree", "unlock", str(w))
        sh(co, "worktree", "lock", "--reason", f"claude agent task (pid {os.getpid()})", str(w))
        assert commands.orphans(checkout.origin_tips()) == [(pushed[1], None)]  # its session alive
        sh(co, "worktree", "unlock", str(w))
        sh(co, "worktree", "lock", "--reason", "claude agent task (pid 1 start 2) 3.4", str(w))
        sh(co, "push", "--quiet", "origin", *(f":refs/heads/{b}" for b in pushed))
        # Nested deeper, still this checkout's; a worktree of another
        # repository nested here (a submodule's) is nobody's subagent.
        deep = co / "elsewhere/deeper/other"
        sh(co, "worktree", "add", "--quiet", "--detach", str(deep), "origin/main")
        assert checkout.sub_parent(deep.resolve()) == co.resolve()
        sh(co, "worktree", "remove", "--force", str(deep))
        foreign = d / "foreign"
        sh(d, "init", "--quiet", "-b", "main", str(foreign))
        put(foreign, "f.txt", "f\n", "foreign")
        sh(foreign, "worktree", "add", "--quiet", "--detach", str(co / ".claude/worktrees/foreign"))
        assert checkout.sub_parent((co / ".claude/worktrees/foreign").resolve()) is None
        assert commands.subs_of(co.resolve()) == [w.resolve()]
        # review: a name is a subagent worktree (exact, or a unique prefix)
        # or a branch (the worktree on it), never a diff argument.
        assert review.targets(["task", "--stat"], co) == ([w], ["--stat"])
        assert review.targets(["ta"], co) == ([w], [])
        assert review.targets(["worktree-task", "a.txt"], co) == ([w], ["a.txt"])
        assert review.targets(["--with-children", "--stat"], co) == ([co, w], ["--stat"])
        assert "no subagent worktree, submodule, branch or path named nope" in dies(lambda: review.targets(["nope"], co))
        assert "named foreign" in dies(lambda: review.targets(["foreign"], co))  # no configured submodule
        # The same names for land, undeploy and close (names.worktree): a
        # branch stands for the worktree on it, which land and undeploy
        # take whatever checkout it is, close only as a subagent worktree.
        assert names.resolve("work/tester/9", co) == co.resolve() and names.resolve("main", co) == "main"  # seed is a clone
        assert names.resolve("origin/main", co) == "origin/main"  # a remote branch no checkout is on
        assert names.worktree("ta", co, "land", subagent=False) == w.resolve()
        assert names.worktree("work/tester/9", co, "land", subagent=False) == co.resolve()
        assert "not a subagent worktree" in dies(lambda: names.worktree("work/tester/9", co, "close"))
        assert "is on branch origin/main" in dies(lambda: names.worktree("origin/main", co, "land", subagent=False))
        err = dies(lambda: names.worktree("nope", co, "close"))
        assert "named nope" in err and "homelab9/task" in err, err
        # An exact worktree name beats a branch, a branch beats a prefix;
        # a branch is this repository's, never a sibling clone's.
        sh(co, "branch", "--quiet", "ta", "origin/main")
        assert names.resolve("ta", co) == "ta" and names.resolve("t", co) == w.resolve()
        sh(co, "worktree", "add", "--quiet", "--detach", str(co / ".claude/worktrees/maintenance"), "origin/main")
        assert names.resolve("main", co) == "main" and names.resolve("mai", co) == (co / ".claude/worktrees/maintenance").resolve()
        sh(co, "worktree", "remove", "--force", str(co / ".claude/worktrees/maintenance"))
        sh(d, "clone", "--quiet", str(origin), str(d / "aclone"))
        sh(d / "aclone", "checkout", "--quiet", "-b", "work/tester/9", "origin/main")
        assert names.resolve("work/tester/9", co) == co.resolve()
        sh(co, "branch", "-D", "ta")
        shutil.rmtree(d / "aclone")
        # close takes a branch with slashes as a branch, a path as a path;
        # a name is never a path, a directory of that name or not.
        assert not cli.is_path("work/tester/9") and cli.is_path("sub/new")
        assert cli.is_path("../homelab5") and cli.is_path("worktrees/")
        assert not cli.is_path("worktrees") and not cli.is_path("task")
        # A submodule's name (declared in .gitmodules) never names a
        # worktree, whatever worktree it prefixes.
        (co / ".gitmodules").write_text('[submodule "ta"]\n\tpath = deps/ta\n\turl = x\n'
                                        '[submodule "tb"]\n\tpath = deps/tb\n\turl = x\n')
        assert "ta is a submodule" in dies(lambda: names.worktree("ta", co, "land"))
        assert "ta is a submodule" in dies(lambda: commands.open_worktree("ta", None))
        # close: a declared submodule's name means the submodule, a path a
        # checkout, anything else a subagent worktree - one kind per call;
        # several submodules each get their say.
        argv0, cwd0 = sys.argv, Path.cwd()
        try:
            os.chdir(co)
            for argv, want in ((["close", "ta", "task"], "usage:"), (["close", "ta", "../x/"], "usage:"),
                               (["close", "task", "../x/"], "usage:"),
                               (["close", "ta"], "no worktree of submodule ta under this checkout"),
                               (["close", "ta", "tb"], "close failed for submodule ta, tb")):
                sys.argv = ["nixconvoy", *argv]
                assert want in dies(cli.main), argv
                for held in proc.HELD:  # the checkout lock a close takes, until exit
                    held.close()
                proc.HELD.clear()
        finally:
            sys.argv = argv0
            os.chdir(cwd0)
        (co / ".gitmodules").unlink()
        put(w, "COMMIT_MSG.md", "task done\n")
        put(w, "b.txt", "two\n")
        with (d / "review.out").open("w") as f, contextlib.redirect_stdout(f):
            assert review.main(["task", "--stat"]) == 0
        shown = (d / "review.out").read_text()
        assert shown.startswith(f"══ {co.name}/task ══\n") and "task done" in shown.partition("\n\n")[0] and "b.txt" in shown, shown
        assert "COMMIT_MSG.md" not in shown.partition("\n\n")[2]  # the diff leaves the message out
        sh(w, "reset", "--quiet", "--hard", "HEAD")
        # An agent checkout beside the others, on the branch named after its
        # path, pushed at once; one origin holds already (another checkout's,
        # or its subagent's, say on a machine sharing the prefix) is refused
        # until --branch takes it over or names another.
        sh(seed, "push", "--quiet", "origin", "HEAD:refs/heads/work/tester/other", "HEAD:refs/heads/work/tester/x-task")
        five = commands.open_checkout(d / "homelab5", None)
        assert five == d / "homelab5" and checkout.branch_at(five) == "work/tester/homelab5"
        assert sh(co, "rev-parse", "origin/work/tester/homelab5") == sh(co, "rev-parse", "origin/main")
        assert "origin holds work/tester/other" in dies(lambda: commands.open_checkout(d / "other", None))
        assert "origin holds work/tester/x-task" in dies(lambda: commands.open_checkout(d / "x", None))
        # A suffix may hold a '-': the branch is then shaped as a subagent's
        # of a shorter-named checkout, which opens all the same while this
        # one stands.  A branch a checkout or a subagent worktree here owns
        # (the subagent's from before its first deploy) is never opened,
        # nor a subagent worktree whose branch would be a checkout's.
        fw = commands.open_checkout(d / "homelab-firewall", None)
        assert checkout.branch_at(fw) == "work/tester/homelab-firewall"
        assert checkout.branch_at(commands.open_checkout(d / "homelab", None)) == "work/tester/homelab"
        commands.close_checkout(d / "homelab")
        assert f"is the work branch of {w.resolve()}" in dies(lambda: commands.open_checkout(d / "y", "9-task"))
        assert f"is the work branch of {fw.resolve()}" in dies(lambda: commands.open_checkout(d / "y", "homelab-firewall"))
        commands.open_checkout(d / "9-kid", None)
        assert "would own work/tester/9-kid" in dies(lambda: commands.open_worktree("kid", None))
        # Two subagent worktrees, neither deployed, would own one branch: the
        # second is refused, whichever checkout's it is.
        os.chdir(d / "9-kid")
        commands.open_worktree("x", None)
        os.chdir(co)
        assert "would own work/tester/9-kid-x" in dies(lambda: commands.open_worktree("kid-x", None))
        commands.open_worktree("kid-z", None)
        os.chdir(d / "9-kid")
        assert "would own work/tester/9-kid-z" in dies(lambda: commands.open_worktree("z", None))
        commands.remove_sub((d / "9-kid/.claude/worktrees/x").resolve(), [])
        os.chdir(co)
        commands.remove_sub((co / ".claude/worktrees/kid-z").resolve(), [])
        commands.close_checkout(d / "9-kid")
        # Mid-rebase (HEAD detached) the checkout still owns its branch; the
        # default name is not opened over a subagent's branch either; a
        # removed subagent's branch under a standing checkout's does not
        # hold the shorter name.
        put(fw, "r.txt", "r\n", "to rebase")
        sh(fw, "-c", "sequence.editor=sed -i.bak 1s/^pick/edit/", "rebase", "--quiet", "-i", "HEAD~1")
        assert checkout.branch_at(fw) is None
        assert checkout.branch_owners(co.resolve())["work/tester/homelab-firewall"] == fw.resolve()
        sh(fw, "rebase", "--abort")
        sh(fw, "reset", "--quiet", "--hard", "HEAD~1")
        assert f"is the work branch of {w.resolve()}" in dies(lambda: commands.open_checkout(d / "9-task", None))
        sh(seed, "push", "--quiet", "origin", "HEAD:refs/heads/work/tester/homelab-firewall-gone")
        commands.close_checkout(commands.open_checkout(d / "homelab", None))
        sh(seed, "push", "--quiet", "origin", ":refs/heads/work/tester/homelab-firewall-gone")
        sh(co, "fetch", "--quiet", "--prune")
        commands.close_checkout(d / "homelab-firewall")
        assert "work/tester/main-<name>" in dies(lambda: commands.open_checkout(d / "y", "main"))
        one = commands.open_checkout(d / "other", "other")  # --branch <branch-suffix>
        assert one == d / "other" and checkout.branch_at(one) == "work/tester/other"
        assert sh(one, "rev-parse", "HEAD") == sh(co, "rev-parse", "origin/work/tester/other")
        # The branch has one writer: origin's tip must be the one this
        # repository last pushed or took from origin at open (noted under
        # PUSHED_REFS; a rebase onto a moved main leaves it noted), be in
        # the local branch, or be on origin/main (reset from elsewhere);
        # anything else is another checkout's commit, refused before a
        # switch and by every push.
        assert checkout.pushed_tip("work/tester/other") == sh(co, "rev-parse", "origin/work/tester/other")
        checkout.ensure_sole_writer("work/tester/other")
        put(one, "d.txt", "d\n", "mine")
        os.chdir(one)
        checkout.push_work_branch("work/tester/other")
        os.chdir(co)
        assert checkout.pushed_tip("work/tester/other") == sh(one, "rev-parse", "HEAD")
        checkout.ensure_sole_writer("work/tester/other")
        put(seed, "m.txt", "m\n", "main moved")
        sh(seed, "push", "--quiet", "origin", "HEAD:main")
        sh(co, "fetch", "--quiet")
        sh(one, "rebase", "--quiet", "origin/main")
        assert sh(one, "rev-parse", "HEAD") != sh(co, "rev-parse", "origin/work/tester/other")
        checkout.ensure_sole_writer("work/tester/other")
        sh(seed, "push", "--quiet", "--force", "origin", "origin/main:refs/heads/work/tester/other")
        sh(co, "fetch", "--quiet")
        checkout.ensure_sole_writer("work/tester/other")
        put(seed, "c.txt", "c\n", "other checkout's increment")
        sh(seed, "push", "--quiet", "--force", "origin", "HEAD:refs/heads/work/tester/other")
        sh(co, "fetch", "--quiet")
        assert "moved on origin" in dies(lambda: checkout.ensure_sole_writer("work/tester/other"))
        assert "moved on origin" in dies(lambda: checkout.push_work_branch("work/tester/other"))
        # The message's remedy: this checkout's increments carried onto
        # origin's copy, which the branch then contains - with a staged
        # edit riding along, and still once a moved main rebases it again.
        put(one, "e.txt", "e\n")
        sh(one, "rebase", "--quiet", "--autostash", "origin/work/tester/other")
        checkout.ensure_sole_writer("work/tester/other")
        assert sh(one, "ls-tree", "--name-only", "HEAD", "c.txt", "d.txt").split() == ["c.txt", "d.txt"]
        assert "A  e.txt" in sh(one, "status", "--porcelain")
        sh(one, "reset", "--quiet", "--hard", "origin/work/tester/other")
        checkout.ensure_sole_writer("work/tester/other")
        # No note, or a stale one (a push the note missed): the reflog decides.
        checkout.forget_pushed("work/tester/other")
        checkout.ensure_sole_writer("work/tester/other")
        checkout.note_pushed("work/tester/other", sh(co, "rev-parse", "origin/main"))
        checkout.ensure_sole_writer("work/tester/other")
        # A branch this repository held already is reused without a push.
        sh(co, "branch", "--quiet", "work/tester/loc", "origin/main")
        assert checkout.branch_at(commands.open_checkout(d / "loc", None)) == "work/tester/loc"
        assert "work/tester/loc" not in checkout.origin_tips()
        commands.close_checkout(d / "loc")
        whole = commands.open_checkout(d / "whole", "work/tester/whole")  # --branch <whole name>
        assert checkout.branch_at(whole) == "work/tester/whole" and "work/tester/whole" in checkout.origin_tips()
        commands.close_checkout(d / "whole")
        assert "work/tester/whole" not in checkout.origin_tips()
        sh(seed, "reset", "--quiet", "--hard", "origin/main")
        sh(one, "reset", "--quiet", "--hard", "origin/main")
        sh(seed, "push", "--quiet", "--force", "origin", "origin/main:refs/heads/work/tester/other")
        sh(co, "fetch", "--quiet")
        # A sibling whose tree cannot even be parsed as a configuration is
        # caught up on this checkout's listing, not its own.
        (one / "nixconvoy.toml").write_text("config_version = 1\n")
        assert checkout.catch_up([one]) and (one / "nixconvoy.toml").read_text() == "config_version = 1\n"
        sh(one, "checkout", "--", "nixconvoy.toml")
        assert sh(five, "rev-parse", "HEAD") == sh(co, "rev-parse", "origin/main~1")  # opened before main moved
        assert sh(five, "config", "branch.work/tester/homelab5.merge") == "refs/heads/main"
        assert checkout.identity_of(five.resolve(), "work/tester/homelab5") == checkout.Checkout("agent", "work/tester/homelab5")
        assert "exists already" in dies(lambda: commands.open_checkout(d / "homelab5", None))
        assert "nested" in dies(lambda: commands.open_checkout(co / "inside", None))
        assert "not a work branch" in dies(lambda: commands.open_checkout(d / "x", "work/other/1"))
        # A main checkout is never closed: off its work branch, that is what
        # an agent checkout is.
        sh(five, "switch", "--quiet", "--detach")
        assert "is a main checkout (detached)" in dies(lambda: commands.close_checkout(d / "homelab5"))
        sh(five, "switch", "--quiet", "work/tester/homelab5")
        # Removed once it holds nothing of its own, its branch with it.
        put(five, "b.txt", "b\n")
        assert "holds edits" in dies(lambda: commands.close_checkout(d / "homelab5"))
        commands.close_checkout(d / "homelab5", force=True)
        commands.close_checkout(d / "other")
        assert not five.exists() and not one.exists()
        assert not sh(co, "branch", "--list", "work/tester/homelab5", "work/tester/other")
        sh(co, "fetch", "--quiet", "--prune")
        assert not {"work/tester/homelab5", "work/tester/other"} & set(checkout.origin_tips())
        assert "no worktree of this repository" in dies(lambda: commands.close_checkout(foreign))
        os.chdir(w)
        assert "primary worktree" in dies(lambda: commands.close_checkout(co))
        os.chdir(co)
        # land --with-children: the parent's increment and the sub's, each deployed
        # (committed on its work branch and pushed), land as one commit
        # under the parent's COMMIT_MSG.md with the sub's appended; every
        # branch resets onto it.
        put(co, "p.txt", "parent\n")
        put(co, "COMMIT_MSG.md", "the union\n- the sub's piece\n", "parent increment")
        sh(co, "push", "--quiet", "origin", "work/tester/9")
        sh(w, "switch", "--quiet", "-c", "work/tester/9-task")
        (w / "COMMIT_MSG.md").write_text("the sub: s.txt\n")
        sh(w, "add", "COMMIT_MSG.md")
        put(w, "s.txt", "sub\n", "sub increment\n\nReaches: a, b\nDeployed: a")
        sh(w, "push", "--quiet", "origin", "work/tester/9-task")
        put(w, "n.txt", "unstaged\n")
        sh(w, "reset", "--quiet", "n.txt")
        # An undeploy ends in one deploy from this checkout, without a
        # message: whichever checkouts it names, changes staged here and a
        # run holding this checkout's lock are refused before anything moves.
        tips = [sh(x, "rev-parse", "HEAD") for x in (co, w)]
        argv0 = sys.argv

        def undeploys(*args: str) -> str:
            sys.argv = ["nixconvoy", "undeploy", *args]
            try:
                return dies(cli.main)
            finally:
                for held in proc.HELD:
                    held.close()
                proc.HELD.clear()
                os.chdir(co)

        try:
            with mock.patch.object(cli, "deploy") as deploys:
                put(co, "q.txt", "staged\n", "tmp: staged (ensure_rebased)")  # as a dead run left them
                for args in (["task"], [], ["work/tester/9"], ["--with-children"], ["work/tester/9", "task"],
                             ["task", "--dry-activate"]):
                    err = undeploys(*args)
                    assert err == f"nixconvoy: {co} has staged changes, which the deploy after the undeploy would carry: " \
                                  "deploy or unstage them first\n", (args, err)
                    assert [sh(x, "rev-parse", "HEAD") for x in (co, w)] == tips, args
                sh(co, "rm", "--quiet", "--cached", "q.txt")
                (co / "q.txt").unlink()
                lock = checkout.lock_checkout()
                assert lock is not None and "is running in this checkout" in undeploys("task")
                lock.close()
                assert [sh(x, "rev-parse", "HEAD") for x in (co, w)] == tips
                deploys.assert_not_called()
                # A worktree another run holds is that one's failure: the
                # rest are undone, and deployed.
                spare = commands.open_worktree("spare", None)
                sh(spare, "switch", "--quiet", "-c", "work/tester/9-spare")
                put(spare, "t.txt", "spare\n", "spare increment\n\nReaches: a\nDeployed: a")
                sh(spare, "push", "--quiet", "origin", "work/tester/9-spare")
                os.chdir(w)
                lock = checkout.lock_checkout()
                os.chdir(co)
                # A landing left unfinished in another worktree is resumed
                # with this checkout free for it to take.
                resumed: list[tuple[str, bool]] = []
                with mock.patch.object(commands, "resume_landings",
                                       lambda: resumed.append((Path.cwd().name, checkout.deploy_running(co)))):
                    err = undeploys("task", "spare")
                assert lock is not None and "is running in task's worktree" in err and "undeploy failed in task" in err, err
                assert resumed == [("spare", False), (co.name, True)], resumed
                lock.close()
                assert sh(w, "rev-parse", "HEAD") == tips[1]
                assert sh(spare, "rev-parse", "HEAD") == sh(co, "rev-parse", "origin/work/tester/9-spare") \
                    == sh(co, "rev-parse", "origin/main")
                deploys.assert_called_once_with([], None, False, as_if=None)
                commands.close_worktrees(["spare"], force=True)
                assert not spare.exists()
        finally:
            sys.argv = argv0
            atexit.unregister(proc.PERF.write)
        # The sub's COMMIT_MSG.md edited and staged after its deploy: no
        # undeployed change (the landing reads the file itself); any
        # other is one.
        put(w, "COMMIT_MSG.md", "the sub: s.txt\n- its detail\n")
        put(w, "x.txt", "x\n")
        assert "has staged but undeployed changes" in dies(commands.land_with_children)
        sh(w, "rm", "--quiet", "--cached", "x.txt")
        (w / "x.txt").unlink()
        # The sub's work is not deployed to b: the landing is refused
        # unless --not-yet-deployed; the draft stays staged for the deploy
        # a refusal asks for.
        undeployed["work/tester/9-task"] = ["b"]
        assert "work/tester/9-task is not yet deployed to b:" in dies(commands.land_with_children)
        assert sh(w, "status", "--porcelain").splitlines() == ["M  COMMIT_MSG.md", "?? n.txt"]
        told = printed(lambda: commands.land_with_children(not_yet_deployed=True))
        assert "landing with b not yet deployed:" in told
        undeployed.clear()
        assert not sh(co, "worktree", "list").count("deploy-wt")
        main = sh(co, "rev-parse", "origin/main")
        assert sh(co, "ls-tree", "--name-only", main).split() == ["a.txt", "m.txt", "nixconvoy.toml", "p.txt", "s.txt"]
        assert sh(co, "log", "-1", "--format=%B", main).strip() == (
            "the union\n\n- the sub's piece\n\nthe sub: s.txt\n- its detail")  # the sub's appended
        assert sh(co, "rev-parse", "HEAD") == main and checkout.branch_at(co) == "work/tester/9"
        assert sh(w, "rev-parse", "HEAD") == main and checkout.branch_at(w) == "work/tester/9-task"
        assert sh(co, "rev-parse", "origin/work/tester/9") == main
        assert sh(co, "rev-parse", "origin/work/tester/9-task") == main
        assert not sh(co, "status", "--porcelain") and sh(w, "status", "--porcelain") == "?? n.txt"
        assert f"has no {config.MSG_FILE}" in dies(commands.land_with_children)  # consumed by the landing
        # land -m: a quick landing with no COMMIT_MSG.md, folded like one;
        # beside the file, committed or a draft on disk, it is refused.
        put(co, "q.txt", "quick\n", "quick increment")
        sh(co, "push", "--quiet", "origin", "work/tester/9")
        put(w, "s2.txt", "sub\n", "sub increment 2")
        sh(w, "push", "--quiet", "origin", "work/tester/9-task")
        commands.land_with_children(message="quick land\n- by -m\n")
        main = sh(co, "rev-parse", "origin/main")
        assert sh(co, "log", "-1", "--format=%B", main).strip() == "quick land\n\n- by -m"
        landed = sh(co, "ls-tree", "--name-only", main).split()
        assert sh(co, "rev-parse", "HEAD") == main and "q.txt" in landed and "s2.txt" in landed
        assert sh(w, "rev-parse", "HEAD") == main
        put(co, "r.txt", "r\n")
        put(co, "COMMIT_MSG.md", "from the file\n", "r increment")
        sh(co, "push", "--quiet", "origin", "work/tester/9")
        tip = sh(co, "rev-parse", "HEAD")
        assert f"work/tester/9 has a {config.MSG_FILE} and -m was given" in dies(lambda: commands.land(message="from -m"))
        assert sh(co, "rev-parse", "HEAD") == tip and sh(co, "rev-parse", "origin/main") == main
        assert not sh(co, "status", "--porcelain")
        commands.land()
        main = sh(co, "rev-parse", "origin/main")
        assert sh(co, "log", "-1", "--format=%B", main).strip() == "from the file"
        put(co, "r2.txt", "r\n", "r2 increment")
        sh(co, "push", "--quiet", "origin", "work/tester/9")
        (co / "COMMIT_MSG.md").write_text("a draft\n")  # on disk alone: refused too
        assert f"has a {config.MSG_FILE} and -m was given" in dies(lambda: commands.land(message="from -m"))
        assert (co / "COMMIT_MSG.md").read_text() == "a draft\n" and sh(co, "rev-parse", "origin/main") == main
        (co / "COMMIT_MSG.md").unlink()
        commands.land(message="from -m")
        main = sh(co, "rev-parse", "origin/main")
        assert sh(co, "log", "-1", "--format=%B", main).strip() == "from -m"
        assert sh(co, "rev-parse", "HEAD") == main and not sh(co, "status", "--porcelain")
        # A COMMIT_MSG.md staged after the last deploy is not an undeployed
        # change: the landing commits under it, over the deployed one.
        put(co, "r3.txt", "r\n")
        put(co, "COMMIT_MSG.md", "deployed draft\n", "r3 increment")
        sh(co, "push", "--quiet", "origin", "work/tester/9")
        put(co, "COMMIT_MSG.md", "staged only\n- never deployed\n")
        put(co, "r4.txt", "r\n")
        assert "staged but undeployed changes present" in dies(commands.land)
        sh(co, "rm", "--quiet", "--cached", "r4.txt")
        (co / "r4.txt").unlink()
        # A landing refused past its checks (main moved under its push)
        # leaves the draft as it was, staged: the landing's own commits
        # and resets on the branch never carry it.  The re-run lands under it.
        from nixconvoy import submodule  # noqa: PLC0415 - after scratch_env's config
        prepare_all = submodule.prepare_all

        def main_moving(wb: str, msg: str) -> list[submodule.Landing]:
            sh(seed, "fetch", "--quiet")
            sh(seed, "reset", "--quiet", "--hard", "origin/main")
            put(seed, "moved.txt", "m\n", "landed elsewhere")
            sh(seed, "push", "--quiet", "origin", "HEAD:main")
            return prepare_all(wb, msg)

        tip = sh(co, "rev-parse", "HEAD")
        # A conflicted draft is no staged change the exclusion passes over.
        ours = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=co, input="ours\n", capture_output=True,
                   text=True, check=True).stdout.strip()
        subprocess.run(["git", "update-index", "--index-info"], cwd=co, text=True, check=True,
            input=f"100644 {ours} 2\t{config.MSG_FILE}\n100644 {ours} 3\t{config.MSG_FILE}\n")
        assert "staged but undeployed changes present" in dies(commands.land)
        sh(co, "reset", "--quiet", "--", config.MSG_FILE)
        sh(co, "add", config.MSG_FILE)
        assert sh(co, "rev-parse", "HEAD") == tip and sh(co, "status", "--porcelain") == "M  COMMIT_MSG.md"
        on_file = checkout.state_path(commands.LANDINGS)
        with mock.patch.object(submodule, "prepare_all", main_moving):
            assert "pushing main failed (moved since fetch?)" in dies(commands.land)
        assert sh(co, "rev-parse", "HEAD") == tip and sh(co, "status", "--porcelain") == "M  COMMIT_MSG.md"
        assert (co / "COMMIT_MSG.md").read_text() == "staged only\n- never deployed\n"
        assert not on_file.exists()  # main moved away from it: nothing left to finish
        commands.land()
        main = sh(co, "rev-parse", "origin/main")
        assert sh(co, "log", "-1", "--format=%B", main).strip() == "staged only\n\n- never deployed"
        assert sh(co, "rev-parse", "HEAD") == main and not sh(co, "status", "--porcelain")
        assert "moved.txt" in sh(co, "ls-tree", "--name-only", main).split()
        # The file deleted (staged or not) is no message: land -m takes over.
        put(co, "r5.txt", "r\n")
        put(co, "COMMIT_MSG.md", "deleted draft\n", "r5 increment")
        sh(co, "push", "--quiet", "origin", "work/tester/9")
        sh(co, "rm", "--quiet", "COMMIT_MSG.md")
        assert f"has no {config.MSG_FILE}" in dies(commands.land)
        commands.land(message="over the deleted")
        main = sh(co, "rev-parse", "origin/main")
        assert sh(co, "log", "-1", "--format=%B", main).strip() == "over the deleted"
        assert sh(co, "rev-parse", "HEAD") == main and not sh(co, "status", "--porcelain")
        # A push of main that fails without saying whether origin took it:
        # nothing is taken back, and the landing stays on file.  Origin
        # took it after all: the re-run finishes that landing.
        git_remote, sent = commands.git_remote, []

        def unsure(*args: str, **kw: Any) -> proc.Completed:
            if args[0] == "push" and args[-1].endswith(":refs/heads/main"):
                sent.append(args[-1].split(":")[0])
                return proc.Completed(list(args), 1, "", "error: RPC failed; curl 28 Operation too slow")
            return git_remote(*args, **kw)

        def lost(land: Callable[[], None]) -> str:
            """A landing whose push of main fails so: the commit it sent."""
            with mock.patch.object(commands, "git_remote", unsure):
                assert "origin may yet take it" in dies(land)
            return sent[-1]

        put(co, "u1.txt", "u\n")
        put(co, "COMMIT_MSG.md", "unsure\n", "u1 increment")
        sh(co, "push", "--quiet", "origin", "work/tester/9")
        put(co, "COMMIT_MSG.md", "unsure, redrafted\n")
        tip = sh(co, "rev-parse", "HEAD")

        def rejected(*args: str, **kw: Any) -> proc.Completed:
            if args[0] == "push" and args[-1].endswith(":refs/heads/main"):
                return proc.Completed(list(args), 1, "", " ! [remote rejected] x -> main (protected branch hook declined)")
            return git_remote(*args, **kw)

        # Origin refusing the push settles it: nothing is left on file.
        with mock.patch.object(commands, "git_remote", rejected):
            assert "pushing main failed (moved since fetch?)" in dies(commands.land)
        assert not on_file.exists() and sh(co, "rev-parse", "HEAD") == tip
        took = lost(commands.land)
        assert on_file.exists() and sh(co, "rev-parse", "HEAD") == tip
        assert sh(co, "status", "--porcelain") == "M  COMMIT_MSG.md" and sh(co, "rev-parse", "origin/main") == main
        sh(co, "push", "--quiet", "origin", f"{took}:refs/heads/main")
        told = printed(commands.land)
        assert f"origin took {took[:12]}" in told and "landed on main" in told, told
        assert sh(co, "rev-parse", "HEAD") == took and not sh(co, "status", "--porcelain") and not on_file.exists()
        assert sh(origin, "rev-parse", "work/tester/9") == took and sh(w, "rev-parse", "HEAD") == took
        assert sh(co, "log", "-1", "--format=%B", took).strip() == "unsure, redrafted"
        # Finished by a deploy or a pull instead, the next work staged by
        # then: that stays staged, its draft with it.
        put(co, "u2.txt", "u\n")
        put(co, "COMMIT_MSG.md", "the second\n", "u2 increment")
        sh(co, "push", "--quiet", "origin", "work/tester/9")
        took = lost(commands.land)
        sh(co, "push", "--quiet", "origin", f"{took}:refs/heads/main")
        put(co, "u3.txt", "u\n")
        put(co, "COMMIT_MSG.md", "the next draft\n")
        assert f"origin took {took[:12]}" in printed(commands.resume_landings)
        assert sh(co, "rev-parse", "HEAD") == took and not on_file.exists()
        assert sh(co, "status", "--porcelain").splitlines() == ["A  COMMIT_MSG.md", "A  u3.txt"]
        assert (co / "COMMIT_MSG.md").read_text() == "the next draft\n"
        assert sh(origin, "rev-parse", "work/tester/9") == took
        sh(co, "commit", "--quiet", "-m", "u3 increment")
        sh(co, "push", "--quiet", "origin", "work/tester/9")
        # Origin never took it: the landing stays on file while main may
        # yet, a failure to finish nothing a deploy stops for; the re-run
        # lands anew, and its finish takes the one main can no longer take off file.
        took = lost(commands.land)
        commands.resume_landings()
        assert on_file.exists() and sh(co, "rev-parse", "origin/main") != took
        put(co, "COMMIT_MSG.md", "the next draft, redone\n")
        commands.land()
        main = sh(co, "rev-parse", "origin/main")
        assert main != took and sh(co, "rev-parse", "HEAD") == main and not on_file.exists()
        assert sh(co, "log", "-1", "--format=%B", main).strip() == "the next draft, redone"
        # Main moving elsewhere is what ends the wait: origin can no longer take the push.
        put(co, "u5.txt", "u\n")
        put(co, "COMMIT_MSG.md", "the fifth\n", "u5 increment")
        sh(co, "push", "--quiet", "origin", "work/tester/9")
        took = lost(commands.land)
        sh(seed, "fetch", "--quiet")
        sh(seed, "reset", "--quiet", "--hard", "origin/main")
        put(seed, "moved2.txt", "m\n", "landed elsewhere")
        sh(seed, "push", "--quiet", "origin", "HEAD:main")
        commands.resume_landings()
        assert not on_file.exists() and sh(co, "rev-parse", "HEAD") != took
        commands.land()
        main = sh(co, "rev-parse", "origin/main")
        assert sh(co, "rev-parse", "HEAD") == main and sh(co, "log", "-1", "--format=%B", main).strip() == "the fifth"
        assert {"moved2.txt", "u5.txt"} <= set(sh(co, "ls-tree", "--name-only", main).split())
        # A run cut short past main's push: the next one finishes it,
        # each checkout of a land --with-children under its own lock.
        put(co, "c1.txt", "c\n")
        put(co, "COMMIT_MSG.md", "cut short\n", "c1 increment")
        sh(co, "push", "--quiet", "origin", "work/tester/9")
        put(w, "c2.txt", "c\n", "sub increment 3")
        sh(w, "push", "--quiet", "origin", "work/tester/9-task")
        tips = sh(co, "rev-parse", "HEAD"), sh(w, "rev-parse", "HEAD")
        with mock.patch.object(commands, "complete", side_effect=KeyboardInterrupt), \
                contextlib.suppress(KeyboardInterrupt):
            commands.land_with_children()
        took = sh(origin, "rev-parse", "main")
        assert took != main and on_file.exists() and (sh(co, "rev-parse", "HEAD"), sh(w, "rev-parse", "HEAD")) == tips
        # A child another run holds is left to the next: the landing stays on file.
        os.chdir(w)
        busy = checkout.lock_checkout()
        os.chdir(co)
        assert busy is not None and "is running there" in warned(commands.resume_landings)
        assert on_file.exists() and sh(co, "rev-parse", "HEAD") == took and sh(w, "rev-parse", "HEAD") == tips[1]
        busy.close()
        told = printed(commands.land_with_children)
        assert f"origin took {took[:12]}" in told, told
        assert sh(co, "rev-parse", "HEAD") == took and sh(w, "rev-parse", "HEAD") == took and not on_file.exists()
        assert sh(origin, "rev-parse", "work/tester/9") == took and sh(origin, "rev-parse", "work/tester/9-task") == took
        assert not sh(co, "status", "--porcelain") and sh(w, "status", "--porcelain") == "?? n.txt"
        assert sh(co, "log", "-1", "--format=%B", took).strip() == "cut short"
        # Work done here since the landing that was cut short: `land`
        # finishes that one, then lands the new work.
        put(co, "d1.txt", "d\n")
        put(co, "COMMIT_MSG.md", "first of two\n", "d1 increment")
        sh(co, "push", "--quiet", "origin", "work/tester/9")
        with mock.patch.object(commands, "complete", side_effect=KeyboardInterrupt), \
                contextlib.suppress(KeyboardInterrupt):
            commands.land()
        took = sh(origin, "rev-parse", "main")
        put(co, "d2.txt", "d\n", "d2 increment")
        sh(co, "push", "--quiet", "origin", "work/tester/9")
        told = printed(lambda: commands.land(message="second of two"))
        main = sh(origin, "rev-parse", "main")
        assert f"origin took {took[:12]}" in told and sh(co, "rev-parse", f"{main}^") == took, told
        assert sh(co, "rev-parse", "HEAD") == main and not on_file.exists() and not sh(co, "status", "--porcelain")
        assert sh(co, "log", "-1", "--format=%B", main).strip() == "second of two"
        assert {"d1.txt", "d2.txt"} <= set(sh(co, "ls-tree", "--name-only", main).split())
        # A checkout with an edit in the way of a landing finished by a
        # later run is left where it is, the edit and all, for its catch-up.
        put(co, "e1.txt", "e\n")
        put(co, "COMMIT_MSG.md", "edited since\n", "e1 increment")
        sh(co, "push", "--quiet", "origin", "work/tester/9")
        put(w, "e2.txt", "e\n", "sub increment 4")
        sh(w, "push", "--quiet", "origin", "work/tester/9-task")
        left = sh(w, "rev-parse", "HEAD")
        with mock.patch.object(commands, "complete", side_effect=KeyboardInterrupt), \
                contextlib.suppress(KeyboardInterrupt):
            commands.land_with_children()
        took = sh(origin, "rev-parse", "main")
        (w / "e1.txt").write_text("mine\n")  # untracked, where the landing has the parent's file
        assert f"{w.name} has an edit in the way of the landing" in warned(commands.resume_landings)
        assert sh(co, "rev-parse", "HEAD") == took and not on_file.exists()
        assert sh(w, "rev-parse", "HEAD") == left and (w / "e1.txt").read_text() == "mine\n"
        (w / "e1.txt").unlink()
        good, status = checkout.update_checkout(w)
        assert good and checkout.tree_less_msg("HEAD", str(w)) == sh(co, "rev-parse", f"{took}^{{tree}}"), status
        # Cut short inside the finish, the branch moved here but not on origin: the next run pushes it.
        put(co, "f1.txt", "f\n")
        put(co, "COMMIT_MSG.md", "half finished\n", "f1 increment")
        sh(co, "push", "--quiet", "origin", "work/tester/9")
        with mock.patch.object(commands, "finish", side_effect=KeyboardInterrupt), \
                contextlib.suppress(KeyboardInterrupt):
            commands.land()
        took = sh(origin, "rev-parse", "main")
        assert sh(co, "rev-parse", "HEAD") == took and sh(origin, "rev-parse", "work/tester/9") != took and on_file.exists()
        commands.land()
        assert sh(origin, "rev-parse", "work/tester/9") == took and not on_file.exists()
        assert sh(co, "rev-parse", "HEAD") == took and not sh(co, "status", "--porcelain")
        main = took
        # Which message a landing commits under.
        assert checkout.landing_message(None, "s\n- b\n", "x") == "s\n\n- b"
        assert checkout.landing_message("m\n- b", "", "x") == "m\n\n- b"
        assert checkout.landing_message(" m ", " \n", "x") == "m"  # a blank file is none
        assert f"x has a {config.MSG_FILE} and -m was given" in dies(lambda: checkout.landing_message("m", "f\n", "x"))
        assert f"sub y has a {config.MSG_FILE}" in dies(lambda: checkout.landing_message("m", "d\n", "sub y"))
        # The file a landing reads: the worktree's, tracked or not.
        assert checkout.message_on_file(str(co)) == ""
        put(co, "COMMIT_MSG.md", "in HEAD\n", "msg")
        (co / "COMMIT_MSG.md").write_text("on disk\n")
        assert checkout.message_on_file(str(co)) == "on disk\n"
        (co / "COMMIT_MSG.md").unlink()
        assert checkout.message_on_file(str(co)) == ""  # deleted: HEAD's is not read
        sh(co, "reset", "--quiet", "--hard", main)
        # The CLI: -m is land's alone, one non-empty message for one branch,
        # never a flag's name.
        argv0 = sys.argv
        try:
            for argv in (["undeploy", "-m", "x"], ["undeploy", "--submodule", "dep"], ["close", "--submodule", "dep"],
                         ["open", "--child", "--branch", "b", "x"], ["open", "--child", "--submodule", "x"], ["open", "--child"],
                         ["close", "--after", "1"], ["close", "--stopped", "1"], ["open", "--lock", "x", "y"],
                         ["hook"], ["hook", "nope"], ["hook", "session-start", "x"],
                         ["undeploy", "--back-to"], ["undeploy", "--back-to", "--with-children"], ["land", "--back-to", "x"],
                         ["land", "--dry-activate"],
                         ["land", "-m", ""], ["land", "-m", " ", "--with-children"], ["land", "-m", "--with-children"],
                         ["land", "-m", "x", "a", "b"], ["land", "-m"],
                         ["--help"], ["-h"], ["deploy", "--help"], ["open", "-h"], ["init", "--help"]):
                sys.argv = ["nixconvoy", *argv]
                err = dies(cli.main)
                assert err.startswith("usage:"), (argv, err)
        finally:
            sys.argv = argv0
            atexit.unregister(proc.PERF.write)
        assert commands.open_worktree("task", "claude agent task (pid 1 start 2) 5.6") == w  # reused, relocked
        assert checkout.worktree_lock(w) == "claude agent task (pid 1 start 2) 5.6"
        assert commands.open_worktree("task", None) == w  # by hand: the lock kept
        assert checkout.worktree_lock(w) == "claude agent task (pid 1 start 2) 5.6"
        h = commands.open_worktree("hand", None)
        assert checkout.worktree_lock(h) == f"nixconvoy open --child hand {checkout.SESSIONLESS}"
        assert "letters, digits" in dies(lambda: commands.open_worktree("bad name", None))
        # The create hook: the worktree locked with the session's pid and
        # start time, then a token of the create; sessionless without one.
        got = printed(lambda: hooks.worktree_create("hooked", 1))
        assert got.strip() == str(co / ".claude/worktrees/hooked")
        lock = checkout.worktree_lock(co / ".claude/worktrees/hooked") or ""
        assert lock.startswith("claude agent hooked (pid 1" + (" start " if Path("/proc/1/stat").exists() else ")")), lock
        assert checkout.lock_pid_alive(lock) is True
        stdin0, sys.stdin, sys.argv = sys.stdin, io.StringIO(json.dumps({"name": "viahook", "cwd": str(co)})), ["nixconvoy", "hook", "worktree-create"]
        project0 = os.environ.pop("CLAUDE_PROJECT_DIR", None)
        try:
            got = printed(cli.main)
        finally:
            sys.stdin, sys.argv = stdin0, argv0
            if project0 is not None:
                os.environ["CLAUDE_PROJECT_DIR"] = project0
        assert got.strip() == str(co / ".claude/worktrees/viahook")
        assert (checkout.worktree_lock(co / ".claude/worktrees/viahook") or "").startswith("claude agent viahook ")
        # A message resuming a stopped agent: the worktree its transcript
        # started in recreated first; anything else sent is let through.
        (d / "sess/subagents").mkdir(parents=True)
        gone = co / ".claude/worktrees/agent-a1b2"
        (d / "sess/subagents/agent-a1b2.jsonl").write_text(json.dumps({"cwd": str(gone)}) + "\n")
        for to in ("main", "a1b2"):
            hooks.worktree_resume({"tool_input": {"to": to}, "transcript_path": str(d / "sess.jsonl")})
        assert (checkout.worktree_lock(gone) or "").startswith("claude agent agent-a1b2 ")
        assert Path.cwd().resolve() == co.resolve()
        # Whatever fails, the resume is refused (exit 2), never let through.
        create0 = hooks.worktree_create

        def broken(name: str, session: int | None) -> None:
            raise OSError(f"no room for {name} (session {session})")
        hooks.worktree_create = broken
        try:
            with contextlib.redirect_stderr(io.StringIO()) as err:
                try:
                    hooks.worktree_resume({"tool_input": {"to": "a1b2"}, "transcript_path": str(d / "sess.jsonl")})
                except SystemExit as e:
                    assert e.code == 2, e.code
                else:
                    raise AssertionError("resumed")
            assert "no room for agent-a1b2" in err.getvalue(), err.getvalue()
        finally:
            hooks.worktree_create = create0
        # Claude Code letting go of a worktree (worktree-remove): kept while
        # another live session holds it or it holds anything, else removed
        # with its branch.
        sh(co, "worktree", "unlock", str(gone))
        sh(co, "worktree", "lock", "--reason", f"claude agent agent-a1b2 (pid {os.getpid()})", str(gone))
        assert "kept: another claude session holds it" in dies(lambda: hooks.worktree_remove(str(gone)))
        sh(co, "worktree", "unlock", str(gone))
        (gone / "u.txt").write_text("u\n")
        assert "kept: it has uncommitted" in dies(lambda: hooks.worktree_remove(str(gone)))
        (gone / "u.txt").unlink()
        (gone / ".claude/worktrees").mkdir(parents=True)
        (gone / ".claude/worktrees/build.log").write_text("ignored\n")  # excluded, as nested worktrees are
        assert "kept: it has uncommitted" in dies(lambda: hooks.worktree_remove(str(gone)))
        shutil.rmtree(gone / ".claude")
        put(gone, "g.txt", "g\n", "by hand")
        assert "kept: it carries commits" in dies(lambda: hooks.worktree_remove(str(gone)))
        sh(gone, "reset", "--quiet", "--hard", "HEAD~1")
        hooks.worktree_remove(str(gone))
        assert not gone.exists() and proc.rev("refs/heads/worktree-agent-a1b2") is None
        assert Path.cwd().resolve() == co.resolve()
        # ...in a repository nixconvoy does not manage, by those rules alone.
        bare, plain = d / "plain.git", d / "plain"
        sh(d, "init", "--quiet", "--bare", "-b", "main", str(bare))
        sh(d, "clone", "--quiet", str(bare), str(plain))
        put(plain, "p.txt", "p\n", "plain")
        sh(plain, "push", "--quiet", "origin", "HEAD:main")
        pw = plain / ".claude/worktrees/x"
        sh(plain, "worktree", "add", "--quiet", "--lock", "-b", "worktree-x", str(pw), "origin/main")
        mods = plain / ".git/worktrees/x/modules"
        sh(d, "init", "--quiet", "--bare", str(mods / "m"))
        assert "would go with it" in dies(lambda: hooks.worktree_remove(str(pw))) and (mods / "m/HEAD").exists()
        shutil.rmtree(mods)
        hooks.worktree_remove(str(pw))
        assert not pw.exists() and not sh(plain, "branch", "--list", "worktree-x")
        os.chdir(co)
        # The plugin's run.sh: in a nixconvoy repository the input goes to
        # `nixconvoy hook <event>` (a stub here) with its status; in one
        # nixconvoy does not manage nixconvoy never runs, the create and
        # remove do what Claude Code's own git would, the rest say nothing.
        put(plain, "q.txt", "q\n", "local only")
        run_sh = ROOT / "integrations/claude-code/hooks/run.sh"
        tools = {t: subprocess.run(["sh", "-c", f"command -v {t}"], capture_output=True, text=True, check=False)
                 .stdout.strip() for t in ("sh", "bash", "git", "jq", "cat", "mkdir", "basename", "tail", "dirname")}
        assert all(tools.values()), tools
        stub = d / "stub"  # the tools by name alone: no directory of theirs, which may hold a nixconvoy
        stub.mkdir()
        for t, p in tools.items():
            (stub / t).symlink_to(p)
        (stub / "nixconvoy").write_text(f"#!{tools['sh']}\necho \"stub $*: $(cat)\"\nexit 99\n")
        (stub / "nixconvoy").chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"}
        env["PATH"] = str(stub)

        def hook(event: str, **given: object) -> subprocess.CompletedProcess[str]:
            return subprocess.run(["bash", str(run_sh), event], input=json.dumps(given), capture_output=True,
                                  text=True, check=False, env=env, cwd=str(plain))
        def cases() -> None:
            r = hook("worktree-resume", cwd=str(co), tool_input={"to": "a1b2"})
            assert r.returncode == 99 and r.stdout.startswith("stub hook worktree-resume: {") and "a1b2" in r.stdout, r
            r = hook("session-start", cwd=str(co))
            assert r.returncode == 0 and not r.stdout and not r.stderr, r  # the prune's say is dropped
            for event in ("session-start", "subagent-stop", "worktree-resume"):
                r = hook(event, cwd=str(plain), tool_input={"to": "a1b2"}, transcript_path=str(d / "none.jsonl"))
                assert r.returncode == 0 and not r.stdout and not r.stderr, (event, r)
            r = hook("worktree-create", cwd=str(plain), name="x")
            assert r.returncode == 0 and r.stdout.strip() == str(pw), r
            assert sh(pw, "symbolic-ref", "--short", "HEAD") == "worktree-x"
            assert sh(pw, "rev-parse", "HEAD") == sh(plain, "rev-parse", "origin/main")  # not the local tip
            assert sh(plain, "status", "--porcelain") == ""  # the nested worktree excluded
            assert hook("worktree-create", cwd=str(plain), name="x").stdout.strip() == str(pw)  # reused
            shutil.rmtree(pw)  # deleted by hand: pruned and made again
            assert hook("worktree-create", cwd=str(plain), name="x").stdout.strip() == str(pw) and (pw / ".git").exists()
            r = hook("worktree-create", cwd=str(plain), name="../y")
            assert r.returncode == 1 and "worktree name" in r.stderr, r
            r = hook("worktree-remove", worktree_path=str(pw))
            assert r.returncode == 0, r
            assert not pw.exists() and not sh(plain, "branch", "--list", "worktree-x")
            assert hook("worktree-remove", worktree_path=str(pw)).returncode == 0  # gone already
        cases()
        os.chdir(co)
        # The session a hook acts for: the nearest ancestor named claude.
        if Path("/proc/self").exists():
            fake = d / "claude"
            fake.symlink_to(sh_path := subprocess.run(["sh", "-c", "command -v sh"], capture_output=True, text=True, check=True).stdout.strip())
            assert sh_path
            env = {**os.environ, "PYTHONPATH": str(Path(hooks.__file__).parent.parent)}
            # The no-op after python keeps the shell from exec'ing it in place.
            told = subprocess.run([str(fake), "-c", f'echo $$; {sys.executable} -c "from nixconvoy import hooks; print(hooks.claude_session())"; :'],
                                  capture_output=True, text=True, check=True, env=env).stdout.split()
            assert len(told) == 2 and told[0] == told[1], told
            assert hooks.claude_session() is None or hooks.claude_session() in checkout.ancestor_pids()
    say("open: ok")


def init_cases(d: Path) -> None:
    """`nixconvoy init`: nixconvoy.toml from the repository (the flake under
    nixos/, the nixosConfigurations as nix names them - a fake nix here -
    the one system literal), the ssh address template as this user, this
    machine's work-branch pattern, nothing staged; a second init refused;
    refused without nix."""
    scratch_env()

    repo = d / "repo"
    hosts: list[str] | None = ["a", "b"]

    def fake_nix(self: init.NixProbe, ref: str, attr: str, what: str,  # noqa: ARG001 - NixProbe.json's signature
                 apply: str | None = None, optional: bool = False) -> object | None:  # noqa: ARG001
        if hosts is None:
            self.notes.append(f"no nix on PATH: {what} not read")
            return None
        return hosts if attr == "nixosConfigurations" else None

    def run_cli(argv: list[str]) -> None:
        os.chdir(repo / "nixos" / "hosts")  # main chdirs to the root and stays
        sys.argv = ["nixconvoy", *argv]
        with mock.patch.object(init.NixProbe, "json", fake_nix):
            cli.main()

    sh(d, "init", "--quiet", "-b", "main", str(repo))
    put(repo, "nixos/flake.nix", "{ outputs = _: { }; }\n")
    put(repo, "nixos/hosts/a/configuration.nix", "{ }\n")
    put(repo, "nixos/hosts/b/configuration.nix", '{ nixpkgs.hostPlatform = "aarch64-linux"; }\n')
    put(repo, "nixos/hosts/b/emu.nix", '{ boot.binfmt.emulatedSystems = [ "riscv64-linux" ]; }\n')  # not a platform
    put(repo, "nixos/modules/m.nix", '{ x = "x86_64-darwin"; }\n')  # outside the hosts directory
    put(repo, "nixos/submodules/dep/.keep", "")
    put(repo, "nixos/pkgs/p1/default.nix", "{ }\n")  # packages, not hosts
    put(repo, "nixos/pkgs/p2/default.nix", "{ }\n")
    put(repo, "nixos/pkgs/p3/default.nix", "{ }\n")
    prev = Path.cwd()
    me = getpass.getuser()
    try:
        assert "usage:" in dies(lambda: run_cli(["init", "--ssh-domain", "lan"]))
        assert not (repo / "nixconvoy.toml").exists()
        assert "usage:" in dies(lambda: run_cli(["status", "x"]))  # a command without the toml still reaches its arguments
        assert not (repo / ".git/nixconvoy/branch-prefix").exists()
        run_cli(["init"])
        c = config.load(repo)
        assert (c.flake_dir, c.targets_dir, c.targets_arch) == ("nixos", "", "aarch64-linux"), c
        assert c.inventory == ["a", "b"] and c.target_root("a") is None
        assert c.ssh_template == me + "@{target}" and c.branch_prefix == "nixconvoy/", c
        assert c.child_worktrees == ".claude/worktrees" and c.builders == ("{local_hostname}",) and not c.flakes
        assert (c.remote, c.main_branch) == ("origin", "main"), c  # no remote: assumed
        assert set(c.targets) == {"a", "b"} and not c.target("a").dir
        text = (repo / "nixconvoy.toml").read_text()
        assert "[targets.a]\n" in text and "[targets.b]\n" in text and "# flake = " in text, text
        assert "?? nixconvoy.toml" in sh(repo, "status", "--porcelain")  # written, not staged
        assert "already there" in dies(lambda: run_cli(["init"]))
        assert (repo / ".git/nixconvoy/branch-prefix").read_text() == "nixconvoy/\n"  # init notes the prefix (the repo's, not the suite's)
        assert (repo / ".git/nixconvoy/main-ref").read_text() == "origin/main\n"
        (repo / ".git/nixconvoy/branch-prefix").unlink()
        assert "usage:" in dies(lambda: run_cli(["status", "x"]))  # as does any later command
        assert (repo / ".git/nixconvoy/branch-prefix").read_text() == "nixconvoy/\n"
        (repo / "nixconvoy.toml").unlink()
        # The flake named, relative to where init runs; the one remote and
        # its HEAD's branch detected.
        up = d / "up.git"
        sh(d, "init", "--quiet", "--bare", "-b", "trunk", str(up))
        sh(repo, "remote", "add", "up", str(up))
        sh(repo, "commit", "--quiet", "-m", "seed")
        sh(repo, "push", "--quiet", "up", "HEAD:trunk")
        sh(repo, "fetch", "--quiet", "up")
        sh(repo, "symbolic-ref", "refs/remotes/up/HEAD", "refs/remotes/up/trunk")
        run_cli(["init", ".."])
        c = config.load(repo)
        assert (c.flake_dir, c.branch_prefix) == ("nixos", "nixconvoy/"), c
        assert (c.remote, c.main_branch) == ("up", "trunk"), c
        assert (repo / ".git/nixconvoy/main-ref").read_text() == "up/trunk\n"
    finally:
        os.chdir(prev)
    # A name that is no bare TOML key is quoted; no targets is no file.
    c = config.parse(init.render(flake="nixos", system="x86_64-linux", ssh="me@{target}",
                                 prefix="nixconvoy/", checks=[],
                                 targets=["a", "b", "web.example.com"]))
    assert not c.targets_dir and c.inventory == ["a", "b", "web.example.com"] and c.target_root("a") is None, c
    try:
        config.parse(init.render(flake="nixos", system="x86_64-linux", ssh="me@{target}", prefix="nixconvoy/",
                                 checks=[], targets=[]))
    except config.ConfigError as e:
        assert "targets_dir, or a [targets.<name>] table" in str(e), e
    else:
        raise AssertionError("an empty inventory parsed")
    # A new branch's base: the configured main as fetched; in a repository
    # without nixconvoy.toml (the plugin's create hook runs there too)
    # origin's HEAD, else HEAD.
    assert commands.default_base(repo) == "refs/remotes/up/trunk"
    (repo / "nixconvoy.toml").unlink()
    assert commands.default_base(repo) == "HEAD"
    sh(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/up/trunk")
    assert commands.default_base(repo) == "refs/remotes/origin/HEAD"
    # A flake with no nixosConfigurations yet: refused.
    hosts = []
    assert "no nixosConfigurations yet" in dies(lambda: run_cli(["init"]))
    assert not (repo / "nixconvoy.toml").exists()
    # Without nix the targets cannot be read: refused, nothing written.
    bare = d / "bare"
    sh(d, "init", "--quiet", "-b", "main", str(bare))
    put(bare, "flake.nix", "{ outputs = _: { }; }\n")
    os.chdir(bare)
    hosts = None
    try:
        sys.argv = ["nixconvoy", "init"]
        with mock.patch.object(init.NixProbe, "json", fake_nix):
            err = dies(cli.main)
        assert "could not be read" in err and "no nix on PATH" in err, err
        assert not (bare / "nixconvoy.toml").exists()
    finally:
        os.chdir(prev)
    # An optional attribute the flake lacks leaves no note; another failure does.
    notes: list[str] = []
    nix = init.NixProbe(notes)
    nix.fetched["."] = True
    failure = "error: flake '.' does not provide attribute 'checks.x86_64-linux'"

    def failing(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, "", failure)

    with mock.patch.object(init.subprocess, "run", failing):
        assert nix.json(".", "checks.x86_64-linux", "checks", optional=True) is None and not notes, notes
        assert nix.json(".", "checks.x86_64-linux", "checks") is None and len(notes) == 1, notes
        failure = "error: infinite recursion encountered"
        assert nix.json(".", "checks.x86_64-linux", "checks", optional=True) is None and len(notes) == 2, notes
    say("init: ok")


def in_scratch(cases: Callable[[Path], None]) -> Callable[[], None]:
    def run() -> None:
        with scratch_dir() as d:
            cases(d)
    return run


def term_cases() -> None:
    """A step's row on a terminal and the line it ends in (term.step);
    off one, its label alone."""
    with on_terminal() as tty:
        with term.step("building x...", "built x") as st:
            st.show("copying path '/nix/store/0123456789abcdfghijklmnpqrsvwxyz-a'...\n")
            sys.stdout.write("a line ")  # held until its end: another thread's goes in whole
            assert len(tty.screen()) == 1 and "building x" in tty.screen()[0], tty.screen()
            print("printed meanwhile")
            print("note: said to stderr", file=sys.stderr)
            during = tty.screen()
        with term.step("copying closure to x...", keep=re.compile("kept")) as st:
            st.log("a line kept")
            st.log("a line dropped")
        with term.step("a part of it...", part=True):
            pass
        print(term.good("landed on main\nits second line"))
        print(term.line(strings.CHECKOUT_CATCH_UP_LINE, "dim", name="homelab2", status="up to date"))
        try:
            with term.step("switching x...") as st:
                st.log("what it said")
                proc.die("the switch of x failed")
        except proc.Fail:
            pass
        with contextlib.suppress(proc.Fail), term.step("copying closure to y..."):
            raise proc.Fail("swept by the failure above")  # not its own: no line
        proc.run(["true"], capture=False)  # the terminal is the command's meanwhile
        assert term.clip("日本語のログ", 7) == "日本語…" and term.cells("日本語…") == 7
        assert term.clip("abcdefgh", 5) == "abcd…" and term.clip("abcde", 5) == "abcde" and term.clip("abc", 0) == ""
        said = term.relay(subprocess.Popen(["sh", "-c", "echo its last words >&2"], stderr=term.child_stderr(),
                                           text=True).stderr)
        said()
        assert "its last words" in tty.screen()[-1], tty.screen()
    assert during[:2] == ["a line printed meanwhile", "note: said to stderr"], during
    assert len(during) == 3 and re.fullmatch(r". building x  0s  copying path '/nix/store/a'\.\.\.", during[2]), during
    took = r"  \d+\.\ds"
    for line, want in zip(tty.screen()[2:], (
            "✓ built x" + took, "✓ copying closure to x" + took, "    a line kept",
            "✓ landed on main", "its second line", "homelab2: up to date",
            "✗ switching x" + took, "    what it said", "nixconvoy: the switch of x failed",
            "its last words"), strict=True):
        assert re.fullmatch(want, line), tty.screen()
    assert "\033[36mnote:\033[0m said" in tty.getvalue(), tty.getvalue()
    assert "\033[1mhomelab2\033[0m: \033[2mup to date\033[0m\n" in tty.getvalue(), tty.getvalue()
    assert term.line(strings.CHECKOUT_CATCH_UP_LINE, "dim", name="homelab2", status="up to date") == "homelab2: up to date"

    def plain() -> None:
        with term.step("building x...", "built x") as st:
            st.log("its output")
            st.say("verifying x...")
    assert printed(plain) == "building x...\nits output\nverifying x...\n", printed(plain)

    # The drift core's lines: those saying the same of several targets as one.
    verdict = DriftOutcome(affected=["a"], plan=["a"], drift={"a": ("this-branch", "")})
    with on_terminal() as tty:
        deploy.say_drift(["  a: will switch", "  b: up to date", "  c: up to date"], verdict, ["a", "b", "c"])
        deploy.say_drift(["  a: will switch", "something else"], verdict, ["a", "b", "c"])
    assert tty.screen() == ["  a: will switch", "  b, c: up to date", "  a: will switch", "something else"], tty.screen()
    assert "\033[36m  a: will switch" in tty.getvalue() and "\033[2m  b, c: up to date" in tty.getvalue()
    with on_terminal() as tty:
        deploy.say_union("union: merging work/x/1: abc1234 increment 1")
        deploy.say_union("origin moved since the last fetch; redoing the union")
    assert tty.screen() == ["union: merging work/x/1: abc1234 increment 1",
                            "origin moved since the last fetch; redoing the union"], tty.screen()
    assert tty.getvalue().count("\033[36m") == 1, tty.getvalue()
    assert "\033[36munion: merging work/x/1\033[0m: abc1234 increment 1" in tty.getvalue(), tty.getvalue()


def unit_cases() -> None:
    for cases in (gate_cases, provenance_cases, target_cases, builder_cases, memo_cases, await_cases,
                  term_cases):
        cases()


# The sections, one process each (`--section <name>`), the longest first:
# a section chdirs, sets the config and patches modules, so no process
# holds two.
SECTIONS: dict[str, Callable[[], None]] = {
    **{cases.__name__.removesuffix("_cases"): in_scratch(cases)
       for cases in (submodule_cases, open_cases, git_cases, counterpart_cases, switch_cases, announce_cases,
                     reach_cases, lanes_cases, guard_cases, landing_rebase_cases, names_cases, remote_cases,
                     init_cases)},
    "units": unit_cases,
}


GUARD_BIN = "NIXCONVOY_TEST_GUARD_BIN"  # the cores' bin/ for a source-tree run, main() to its sections


def guard_bin() -> str:
    """Where the sections find nixconvoy-plan and nixconvoy-switch: "" for
    guard's own BIN (beside the installed package), else (the source tree)
    a nix build of the crate without its tests."""
    if (guard.BIN / "nixconvoy-plan").is_file():
        return ""
    say("building the switch-guard cores (nix build .#switch-guard.unchecked)")
    try:
        p = subprocess.run(["nix", "build", "--no-link", "--print-out-paths", ".#switch-guard.unchecked"],
                           cwd=ROOT, capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError) as e:
        say(f"the cores could not be built: {getattr(e, 'stderr', '') or e}")
        sys.exit(1)
    return f"{p.stdout.strip()}/bin"


# How much of what nixconvoy printed a failed section shows, per stream.
SWALLOWED_LINES = 40


def raised_at(e: BaseException) -> str:
    """Where in this file `e` was raised (its innermost frame here) and the
    first line of what it says."""
    here = [f for f in traceback.extract_tb(e.__traceback__) if Path(f.filename).name == Path(__file__).name]
    where = f"line {here[-1].lineno} ({here[-1].name}: {here[-1].line})" if here else "no line of the suite"
    said = str(e).splitlines()
    return f"{where}: {type(e).__name__}: {said[0][:300] if said else ''}"


def run_section(name: str) -> None:
    """The section `name` in this process.  A failure - an exit with a
    code too, die()'s under cli.main - says what a pass keeps quiet: how
    long it ran and under what load, the threads left, the end of what
    nixconvoy printed, then its traceback and, last, on one line (sure to
    be among those main() repeats), where this file raised it and each
    failure it was raised while handling: a removal's (scratch_dir) hides
    the assertion before it otherwise."""
    proc.this_machine = lambda: "tester"
    if bin_dir := os.environ.get(GUARD_BIN):
        guard.BIN = Path(bin_dir)
    config.set_cfg(config.parse(toml()))
    swallowed = {"stdout": io.StringIO(), "stderr": io.StringIO()}
    t0 = time.monotonic()
    try:
        # No announcement renews on its timer: announce_cases drives the renewals.
        with contextlib.redirect_stdout(swallowed["stdout"]), contextlib.redirect_stderr(swallowed["stderr"]), \
                mock.patch.object(checkout, "HEARTBEAT", 3600):
            SECTIONS[name]()
    except (Exception, SystemExit) as e:
        if isinstance(e, SystemExit) and not e.code:
            raise
        say(f"failed after {time.monotonic() - t0:.1f}s; {machine_load()}; {at_work()}")
        for stream, text in swallowed.items():
            lines = text.getvalue().splitlines()
            for line in lines[-SWALLOWED_LINES:]:
                say(f"  nixconvoy's {stream}: {line}")
            if len(lines) > SWALLOWED_LINES:
                say(f"  ({len(lines) - SWALLOWED_LINES} earlier lines of its {stream} left out)")
        traceback.print_exc(file=PROGRESS)
        chain: list[BaseException] = []
        at: BaseException | None = e
        while at is not None and at not in chain:
            chain.append(at)
            at = at.__cause__ or (None if at.__suppress_context__ else at.__context__)
        say("failed at " + "; while handling: ".join(raised_at(x) for x in chain))
        sys.exit(e.code if isinstance(e, SystemExit) and isinstance(e.code, int) else 1)


# The lines of a failed build's log nix's error shows (its log-lines
# default): what the suite's last lines must say of a failure by
# themselves, since a deploy's build prints no more of it.
NIX_LOG_LINES = 25


class SectionRun(NamedTuple):
    code: int
    secs: float
    # Its last lines, as relayed.
    tail: list[str]


def relay(name: str) -> SectionRun:
    """A section's process, its lines relayed as they come, prefixed by
    its name, with a cache dir of its own: the sections' scratch repos
    share tree SHAs, so one's proofs and prunes would reach another's.
    Its exit code (1 when it could not run or left its cache dir busy),
    how long it took and its last lines."""
    cache = Path(tempfile.mkdtemp(prefix=f"{name}-cache-"))
    tail: collections.deque[str] = collections.deque(maxlen=NIX_LOG_LINES)
    t0 = time.monotonic()

    def tell(line: str) -> None:
        tail.append(f"[{name}] {line.rstrip()}")
        say(tail[-1])
    try:
        with subprocess.Popen([sys.executable, __file__, "--section", name], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                              env={**os.environ, "XDG_CACHE_HOME": str(cache)}) as child:
            assert child.stdout
            try:
                for line in child.stdout:
                    tell(line)
            except BaseException:
                child.kill()
                raise
        code = child.returncode
    except Exception as e:  # noqa: BLE001 - every failure is the section's
        tell(repr(e))
        code = 1
    secs = time.monotonic() - t0
    try:
        remove_tree(cache, tell)
    except OSError:
        tell("its cache dir could not be removed (above)")
        code = code or 1
    return SectionRun(code, secs, list(tail))


def main() -> None:
    if sys.argv[1:2] == ["--section"]:
        run_section(sys.argv[2])
        return
    os.environ[GUARD_BIN] = guard_bin()
    given = os.environ.get("NIX_BUILD_CORES", "")
    with ThreadPoolExecutor(min(int(given) if given.isdigit() and int(given) else cores(), len(SECTIONS))) as pool:
        ran = dict(zip(SECTIONS, pool.map(relay, SECTIONS), strict=True))
    # A pass says them too: what a failed run's are measured against.
    say("seconds: " + ", ".join(f"{name} {r.secs:.1f}" for name, r in ran.items()) + f"; {machine_load()}")
    failed = {name: r for name, r in ran.items() if r.code}
    if failed:
        # Each failure's last lines again, the log's last (NIX_LOG_LINES):
        # of as many failures as fit there.
        share = max((NIX_LOG_LINES - 1) // len(failed), 2)
        for r in list(failed.values())[:(NIX_LOG_LINES - 1) // share]:
            for line in r.tail[-share:]:
                say(line)
        say("failed: " + ", ".join(f"{name} (exit {r.code}, {r.secs:.1f}s)" for name, r in failed.items()) + f"; {machine_load()}")
        sys.exit(1)


if __name__ == "__main__":
    main()
