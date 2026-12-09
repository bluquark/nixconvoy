"""A deploy: probe, snapshot and its announcement, union (waiting for a
deploy under way that reaches the same targets), eval, tree gate, build,
copy and the records' push, switch, then commit and push."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import time
import traceback
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path

from . import checkout, lanes, memo, proc, strings, submodule, targets, term
from .checkout import (
    DEPLOYED_PREFIX,
    PENDING_REFS,
    STALE_STAMP,
    WAIT_STALE,
    Announce,
    GitQueries,
    Pending,
    add_worktree,
    adopt_commit,
    announced,
    commit_deployed,
    current_branch,
    deployed_commit,
    drop_worktree,
    ensure_on_work_branch,
    ensure_rebased,
    ensure_sole_writer,
    fetch_origin,
    note_pushed,
    note_rewritten,
    origin_tips,
    pending_announcements,
    pop_tmp_commits,
    push_deployed,
    push_work_branch,
    read_rebase_map,
    record_commit,
    staged_differs,
    staged_snapshot,
    this_prefix,
    with_main,
    work_branch_name,
)
from .config import MSG_FILE, CustomSwitch, SwitchPolicy, cfg, main_ref, remote_ref, repo_names
from .guard import binary, decide
from .memo import Top
from .proc import PERF, Fail, die, dump_json, is_ancestor, load_json, out, rev
from .switch import SwitchedMeanwhile, parse_checks, provenance_record, switch
from .targets import Probe, expand_targets, flake_target_names
from .union import UnionQueries
from .wire import Context, DriftOutcome, DriftParams, Lane, UnionParams

# Seconds between the looks at origin while waiting for a deploy under way.
WAIT_POLL = 5
# How many times a run whose target another deploy switched meanwhile
# probes again and redoes its plan (memoized: seconds) before giving up.
SWITCH_REDOS = 2


def news_of(p: Pending, now: float, fetched: float, seen: dict[str, tuple[str, float]],
            dead: set[str]) -> bool:
    """Whether `p`'s deploy is alive by its renewals: `seen` keeps each
    key's sha as last seen and when it changed (the caller's monotonic
    clock, `now`, as of a successful fetch).  One first seen with its last
    renewal STALE_STAMP old by its own stamp against the fetch's wall time
    `fetched` (0.0: no fetch yet, the rule skipped), or unchanged for
    WAIT_STALE, is dead (`dead`, said once) until it changes again - a
    re-run from that checkout, said too."""
    sha, changed = seen.get(p.key, ("", now))
    first = not sha
    if sha != p.sha:
        seen[p.key] = (p.sha, now)
        changed = now
        if p.key in dead:
            print(strings.DEPLOY_ALIVE_AGAIN(key=p.key), flush=True)
            dead.discard(p.key)
    if p.key in dead:
        return False
    if first and fetched and fetched - p.at > STALE_STAMP:
        print(strings.DEPLOY_STALE_STAMP(key=p.key, minutes=(fetched - p.at) / 60), flush=True)
    elif now - changed > WAIT_STALE:
        print(strings.DEPLOY_NO_NEWS(key=p.key, secs=WAIT_STALE), flush=True)
    else:
        return True
    dead.add(p.key)
    return False


def short(union: str) -> str:
    """The union's commit as a verdict names it: abbreviated on a terminal."""
    return union[:12] if term.LIVE else union


def say_drift(lines: list[str], verdict: DriftOutcome, names: list[str]) -> None:
    """The drift core's verdict `lines` (each a target's name, a colon
    and what becomes of it) on a terminal, where the step kept them: those
    saying the same of several targets as one line, each colored by its
    targets' part in `verdict` - to be switched, left as it is (dim), or
    neither.  Lines not so shaped are said as they are."""
    said: dict[str, list[str]] = {}
    for ln in lines:
        m = re.fullmatch(r"\s*([^\s:]+): (.*)", ln)
        if m is None or m.group(1) not in names:
            print("\n".join(lines))
            return
        said.setdefault(m.group(2), []).append(m.group(1))
    for what, hs in said.items():
        style = ("cyan" if all(h in verdict.plan for h in hs) else
                 "dim" if not any(h in verdict.drift or h in verdict.affected for h in hs) else "yellow")
        print(term.paint(strings.DEPLOY_VERDICT_LINE(targets=", ".join(hs), verdict=what), style))


def say_union(line: str) -> None:
    """A line of the union core's, the branch it merges in cyan (a branch
    name holds no colon, so the first one past the prefix ends it)."""
    cut = line.find(":", len(strings.UNION_MERGING_PREFIX)) if line.startswith(strings.UNION_MERGING_PREFIX) else 0
    print(term.paint(line[:cut], "cyan") + line[cut:] if cut > 0 else line, flush=True)


def exit_on_signal(signum: int, _frame: object) -> None:
    """SIGTERM and SIGHUP end the run: the children killed, as by die(),
    and SystemExit raised, so a deploy's finally clauses (the
    announcement's withdrawal) still run.  A switch armed by then is left
    to its rollback timer."""
    proc.kill_children(strings.DEPLOY_KILLED_BY_SIGNAL(signum=signum))
    raise SystemExit(128 + signum)


class Run:
    """What deploy() keeps of run_deploy past its end: the announcement,
    which run_deploy makes itself for a deploy with nothing pending once
    it has targets to switch, for their records to ride."""

    def __init__(self, ann: Announce | None) -> None:
        self.ann = ann
        # The targets a deploy that ended well went on without, their lane
        # not merging: deploy() ends on them once the announcement is settled.
        self.unmerged: list[str] = []


def claims(provenance: str, me: str, branch: str) -> bool:
    """Whether a target's provenance is this checkout's announced, unpushed
    increment of `branch`."""
    try:
        doc = load_json(provenance)
    except ValueError:
        return False
    if not isinstance(doc, dict):
        return False
    pend, by = doc.get("pending"), doc.get("by")
    return (isinstance(pend, dict) and isinstance(by, dict) and bool(pend.get("announce"))
            and pend.get("branch") == branch
            and (by.get("machine"), by.get("checkout")) == (me, str(Path.cwd())))


def by_me(provenance: str, me: str) -> bool:
    """Whether a target's provenance was written by a deploy from this
    checkout."""
    try:
        doc = load_json(provenance)
    except ValueError:
        return False
    by = doc.get("by") if isinstance(doc, dict) else None
    return isinstance(by, dict) and (by.get("machine"), by.get("checkout")) == (me, str(Path.cwd()))


def previous_record(provenance: str) -> str:
    """The deploy record a target's provenance names, "" when none."""
    try:
        doc = load_json(provenance)
    except ValueError:
        return ""
    rec = doc.get("record") if isinstance(doc, dict) else None
    return rec if isinstance(rec, str) else ""


def chains_on(target: str, ran: tuple[dict[str, object], str] | None) -> str:
    """The record `target`'s next one chains on, "" for none: the one it
    runs (`ran`: lanes.running_record), else the tip of its history.  A
    provenance of another system than the one running says nothing of
    what ran - a switch rolled back once its guard had let go leaves one,
    as does a system staged for a reboot - and one naming no record here
    gives nothing to chain on."""
    return (ran[1] if ran is not None else "") or lanes.history_tip(target) or ""


def unrecorded(target: str, ran: tuple[dict[str, object], str] | None, provenance: str, me: str) -> str:
    """The record `target` runs (`ran`: lanes.running_record) by a deploy
    from this checkout whose push never landed - its history branch lacks
    it, as its tip or an ancestor of it (a later deploy there chained on
    it) - else ""."""
    r = previous_record(provenance)
    if ran is None or not r or not by_me(provenance, me) or rev(f"{r}^{{commit}}") is None:
        return ""
    tip = lanes.history_tip(target)
    return r if tip is None or not is_ancestor(r, tip) else ""


def patch_ids(*log_args: str) -> dict[str, str]:
    """The patch-id of each non-merge commit `git log` lists, by commit:
    whitespace counts, MSG_FILE does not (a redo may reword it).  The
    patches pass as bytes, as they are: a secret diffs as text, and the
    last hunk's newline counts."""
    patches = subprocess.run(["git", "log", "-p", "--binary", "--no-merges", "--format=commit %H", *log_args,
                              "--", ":(top)", f":(top,exclude){MSG_FILE}"], capture_output=True, check=True).stdout
    ids = subprocess.run(["git", "patch-id", "--verbatim"], input=patches, capture_output=True, check=True).stdout
    pairs = (ln.split() for ln in ids.decode().splitlines())
    return {c: p for p, c in pairs}


def same_place(branch: str, c: str, m: str, tip: str) -> bool:
    """Whether the branch's commit `m` (at `tip`) sits where `c` did: on the
    same parent, on main both (each the branch's first increment), or on
    the commit standing for `c`'s parent (lanes.carried_commit) - so `m`
    and what precedes it are no more than what a target running `c` runs."""
    pc, pm = rev(f"{c}^"), rev(f"{m}^")
    if pc is None or pm is None:
        return False
    if pc == pm or (is_ancestor(pc, main_ref()) and is_ancestor(pm, main_ref())):
        return True
    return lanes.carried_commit(branch, pc, tip, local=True) == pm


def superseded(branch: str, tip: str, docs: list[dict[str, object]]) -> dict[str, str]:
    """The increments of `branch` that targets run (`docs`, their records)
    though the branch at `tip` lacks them and its rebase map places none,
    each by the branch's one commit of the same change in the same place
    (same_place): the deployed_commit of
    a stage since redone, or of a run that died or whose switch failed
    elsewhere before adopting it, minted anew since.  Unmapped, one reads
    to carried_commit as a commit a rebase dropped, standing for the one
    before it, and a deploy elsewhere would union the branch for that
    target without it."""
    known = read_rebase_map(branch, local=True)
    loose: set[str] = set()
    for doc in docs:
        pend, branches = doc.get("pending"), doc.get("branches")
        c = branches.get(branch) if isinstance(branches, dict) else None
        if (isinstance(c, str) and isinstance(pend, dict) and pend.get("branch") == branch
                and pend.get("head") == c and c not in known and rev(f"{c}^{{commit}}") is not None
                and not is_ancestor(c, tip)):
            loose.add(c)
    if not loose:
        return {}
    on_branch: dict[str, list[str]] = {}
    for m, p in patch_ids(f"{main_ref()}..{tip}").items():
        on_branch.setdefault(p, []).append(m)
    return {c: same[0] for c, p in patch_ids("--no-walk", *sorted(loose)).items()
            if len(same := on_branch.get(p, [])) == 1 and same_place(branch, c, same[0], tip)}


def record_switched(switched: dict[str, bool], records: dict[str, str], tops: dict[str, Top]) -> None:
    """Once a switch failed, the push of each record a target runs all
    the same, so its history branch says so though the deploy dies: those
    of `switched` (whether each target's switch succeeded) and the ones
    `records` carries beside theirs (unrecorded).  A target whose switch
    failed counts when it is found settled on the record's system, its
    provenance naming the record (targets.switched_to): one whose
    activation reported failures is confirmed all the same once it
    verifies."""
    def runs(h: str) -> bool:
        proc.set_finishing(True)
        if switched[h]:
            return True
        try:
            text = targets.switched_to(h, tops[h].out)
        except Fail:
            return False
        return text is not None and previous_record(text) == records[h]

    with proc.finishing():
        with ThreadPoolExecutor(max(1, len(switched))) as pool:
            ran = [h for h, ok in zip(switched, pool.map(runs, switched), strict=True) if ok]
        landed = {h: sha for h, sha in records.items() if h in ran or h not in switched}
        if not landed:
            return
        if ran:
            print(strings.DEPLOY_RECORDING_SWITCHED(targets=", ".join(ran), prefix=DEPLOYED_PREFIX), file=sys.stderr)
        push_deployed(None, None, landed)


def increment_reaches(snap: str, all_targets: list[str]) -> bool:
    """Whether the staged increment `snap` (staged_snapshot) changes
    something a target's evaluation reads - a path of the eval memo's read
    scan over the snapshot, or a lock entry of an input those files name -
    by the scan alone, no eval; one that cannot tell reaches every target."""
    wt = add_worktree(snap)
    try:
        return bool(memo.reached_between(wt, snap, all_targets, "HEAD", snap))
    finally:
        drop_worktree(wt)


def commit_unreached(wb: str, msg: str, snap: str) -> None:
    """The increment `snap`, reaching no target: committed onto `wb` and
    pushed, after the tree gate (memo.tree_gate) unless it has nothing to
    run (no build gates it), with nothing evaluated, built or switched -
    the probes started are dropped unread: the targets have nothing to
    catch up on from it."""
    if memo.tree_checks_due(snap):
        targets.check_builder()
        wt = add_worktree(snap)
        try:
            with term.step(strings.DEPLOY_RUNNING_PRECHECK, strings.DEPLOY_PRECHECK_RAN):
                err = memo.tree_gate(wt, snap)
                if err:
                    die(strings.PROC_WITH_NOTHING_DONE(problem=err))
        finally:
            drop_worktree(wt)
    PERF.mark("commit-push")
    commit_deployed(wb, snap, f"{msg}\n\nReaches: none\nDeployed: none")
    with commit_push(wb, committed=True):
        push_work_branch(wb)
    print(term.good(strings.DEPLOY_REACHES_NONE))


@contextmanager
def commit_push(wb: str | None, committed: bool) -> Iterator[None]:
    """The commit-push phase's step, while the checkout is on the work
    branch `wb` with a tip origin lacks (the increment this deploy
    `committed` onto it, or an earlier deploy's): the push within says
    what it pushes, and the step ends in the tip committed and pushed (a
    push updates the remote-tracking ref) - or, origin still without it,
    failed."""
    head = rev(f"refs/heads/{wb}") if wb else None
    if wb is None or head is None or current_branch() != wb or rev(remote_ref(wb)) == head:
        yield
        return
    with term.step() as s:
        yield
        if rev(remote_ref(wb)) == head:
            s.done = (strings.DEPLOY_COMMITTED_PUSHED if committed else strings.CHECKOUT_PUSHED)(wb=wb, sha=head[:12])
        else:
            s.ok = False
            s.label = strings.CHECKOUT_PUSHING(what=strings.CHECKOUT_PUSHING_BRANCH(wb=wb, sha=head[:12])).removesuffix("...")


def refuse_staged(top: Path) -> None:
    """Die when the checkout `top` or a submodule of it has staged changes,
    which a deploy from it commits: the one an undeploy ends in has no
    message for them."""
    if staged_differs(str(top)):
        die(strings.UNDEPLOY_DEPLOYER_STAGED(path=top))
    for sub in submodule.present(top):
        if submodule.staged(sub.dir):
            die(strings.SUBMODULE_UNDEPLOY_STAGED(name=sub.name))


def deploy(filter_targets: list[str], msg: str | None, evict: bool, dry: bool = False,
           as_if: dict[str, str] | None = None) -> None:
    """`msg` describes the staged increment (default: the checkout's name
    and the increment's number on its branch); with nothing staged the
    deploy converges the targets on the union as it is.
    `evict`: this checkout's view alone - no other work branch in the
    union, no wait for a deploy under way, and a target running another
    checkout's refused work switched over when this work reaches it or
    `filter_targets` names it.
    `dry`: stop after the dry activation of every target that would be
    switched, printing the units it would stop, restart or reload; nothing
    is switched, committed or pushed.
    `as_if` (an undeploy's dry activation, so `dry`): the work branches
    taken to be at these commits - this checkout's own as the state the
    union builds on, another's as origin's tip of it - and the checkout
    left where it is, origin/main merged in aside (with_main) rather than
    rebased onto."""
    dry = dry or as_if is not None
    skip = os.environ.get("NIXCONVOY_SKIP_SWITCH") == "1"
    all_targets = flake_target_names()
    filter_targets = expand_targets(filter_targets, all_targets)
    me = proc.this_machine()

    candidates = filter_targets or list(all_targets)

    main0 = rev(main_ref())
    # Non-candidates are probed best-effort: the verdict reports their
    # drift.
    probe_names: list[str] = [] if skip else list(all_targets)
    pool = ThreadPoolExecutor(1 + len(probe_names) + len(submodule.present(Path.cwd())))
    fetch = pool.submit(fetch_origin, "--no-auto-gc")
    if not dry:  # a dry activation brings no submodule along
        submodule.prefetch(Path.cwd(), pool)
    probes = {n: pool.submit(targets.probe, n) for n in probe_names}
    pool.shutdown(wait=False)

    pop_tmp_commits()
    wb = work_branch_name()
    cur = current_branch()
    if wb is not None and cur not in (wb, cfg().main_branch, None):
        # A subagent worktree's fresh branch: the provenance must name wb.
        had = rev(f"refs/heads/{wb}") is not None
        up = rev(remote_ref(wb))
        if not had and up is not None and not is_ancestor(up, main_ref()):
            # Recovered from origin only while empty there (a removed
            # worktree's): increments there are another worktree's of
            # this name (a machine sharing the prefix).
            die(strings.DEPLOY_FOREIGN_INCREMENTS(remote=cfg().remote, wb=wb, main_ref=main_ref(),
                                                  remote_wb=remote_ref(wb)))
        ensure_on_work_branch(wb)
        if not had and (made := rev(f"refs/heads/{wb}")) is not None:
            note_pushed(wb, made)  # the branch as taken from origin's empty copy, or fresh
    elif wb is None and cur not in (cfg().main_branch, None):
        die(strings.DEPLOY_NOT_WORK_BRANCH(branch=cur, prefix=this_prefix(), main_branch=cfg().main_branch))

    def increment_name() -> str:
        n = int(out(["git", "rev-list", "--count", f"{main_ref()}..HEAD"])) + 1
        return strings.DEPLOY_INCREMENT_NAME(checkout=Path.cwd().name, n=n)

    if msg is None and wb is not None and not dry and (
            staged_differs() or any(submodule.staged(sub.dir, less_msg=True) for sub in submodule.present(Path.cwd()))):
        msg = increment_name()
    snap = ""
    if as_if is not None:
        refuse_staged(Path.cwd())
    PERF.mark("submodules")
    for told in submodule.sync(wb, msg, dry=dry, at=(as_if or {}).get(wb or "")):
        print(told)
    if msg is None and wb is not None and not dry and staged_differs():
        # A pin the submodule step staged on its own (a catch-up) is an
        # increment too.
        msg = increment_name()
    PERF.mark("snapshot")
    if staged_differs():
        if wb is None:
            die(strings.DEPLOY_STAGED_ON_MAIN)
        ensure_on_work_branch(wb)  # the increment must land (and union) on wb
        # A snapshot's tree is HEAD + staged, so one taken on a stale HEAD
        # would commit main's changes away.
        fetch.result()
        ensure_sole_writer(wb)
        ensure_rebased()
        snap = staged_snapshot()
        # An increment that changes nothing any target's evaluation reads
        # is committed without a deploy, the targets left to the next
        # deploy reaching one; naming targets asks for a deploy.
        PERF.mark("reach")
        if msg and not (dry or skip or evict or filter_targets) and not increment_reaches(snap, all_targets):
            # The probes are never collected: an ssh to a dark target must
            # not hold the exit.
            proc.kill_children(strings.DEPLOY_REACHES_NO_TARGET)
            commit_unreached(wb, msg, snap)
            return
    elif msg:
        die(strings.DEPLOY_NOTHING_STAGED)
    else:
        if wb is not None and current_branch() == wb:  # a detached subagent worktree commits nothing onto it
            fetch.result()
            ensure_sole_writer(wb)
        if as_if is None:
            ensure_rebased()

    # The pending state the targets' provenances will name - the increment, or
    # a HEAD origin lacks (the nightly's lock commit on main) - is announced
    # for as long as this run lives.
    ann: Announce | None = None
    own = current_branch() or cfg().main_branch  # detached: at origin/main (ensure_rebased)
    if not dry and not skip and (snap or rev("HEAD") != rev(remote_ref(own))):
        ann = Announce(own, snap or "HEAD")
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, exit_on_signal)
    pushed = False
    run = Run(ann)
    try:
        pushed = run_deploy(filter_targets, candidates, all_targets, msg, evict, dry, skip,
                             me, main0, wb, snap, run, fetch, probes, as_if)
    finally:
        lazy = run.ann is not ann
        ann = run.ann
        if ann is not None and not pushed:
            if ann.claimed and lazy:
                # Those targets run (or may run) the records it carries:
                # kept, for their history to chain on them.
                ann.stop()
                print(strings.DEPLOY_ANNOUNCEMENT_KEPT_RECORDS(targets=", ".join(ann.claimed), remote=cfg().remote,
                                                              pending_refs=PENDING_REFS, key=ann.key),
                      file=sys.stderr)
            elif ann.claimed:
                # Those targets run the increment (or a switch onto it was
                # started): the announcement stays, dead, so a deploy
                # elsewhere is refused there rather than reverting it,
                # until a re-run here ends with the push.
                ann.stop()
                print(strings.DEPLOY_ANNOUNCEMENT_KEPT_INCREMENT(targets=", ".join(ann.claimed), remote=cfg().remote,
                                                                pending_refs=PENDING_REFS, key=ann.key),
                      file=sys.stderr)
            else:
                ann.withdraw()
    if run.unmerged:
        die(strings.DEPLOY_UNMERGED(targets=", ".join(run.unmerged)))


def run_deploy(filter_targets: list[str], candidates: list[str], all_targets: list[str],
               msg: str | None, evict: bool, dry: bool, skip: bool, me: str,
               main0: str | None, wb: str | None, snap: str, run: Run,
               fetch: Future[subprocess.CompletedProcess[str]], probes: dict[str, Future[Probe]],
               as_if: dict[str, str] | None = None) -> bool:
    """The deploy from its union on: whether its announcement is left to
    the push that ends it (push_deployed), rather than to withdraw."""
    ann = run.ann

    def own_head() -> str:
        """The commit this checkout's committed state is taken to be."""
        return "HEAD" if as_if is None else with_main(as_if.get(wb or "", "HEAD"))

    head = own_head()
    running: dict[str, str | None] = {}
    probed: dict[str, Probe] = {}
    # The record each probed target runs, read once per probe.
    records_run: dict[str, tuple[dict[str, object], str] | None] = {}

    def collect_probes() -> None:
        nonlocal running, probed
        probed = {n: f.result() for n, f in probes.items()}
        running = {n: p.running for n, p in probed.items()}
        records_run.clear()
        unreachable = [h for h in candidates if running.get(h) is None]
        if unreachable:
            said = {h: probed[h].error for h in unreachable if h in probed and probed[h].error}
            die(strings.DEPLOY_UNREACHABLE(targets=", ".join(unreachable), reasons="".join(
                strings.DEPLOY_UNREACHABLE_REASON(address=targets.ssh_address(h), error=e.replace("\n", "\n    "))
                for h, e in said.items())))
        if ann is not None:
            # A target running this checkout's announced increment from
            # an earlier run that ended without its push: still its claim.
            for h, pr in probed.items():
                if h not in ann.claimed and claims(pr.provenance, me, ann.branch):
                    ann.claimed.append(h)

    if not skip:
        PERF.mark("probe")
        collect_probes()
        # Custom-switch targets build on themselves: a deploy of those
        # alone asks for a builder only if its tree gate has to build.
        if any(cfg().custom_switch(h) is None for h in candidates):
            targets.check_builder()

    plan: list[str] = []
    # Each built target's switch policy (the union's), and its statement
    # when it is a custom-switch target.
    policies: dict[str, SwitchPolicy] = {}
    customs: dict[str, CustomSwitch | None] = {}
    affected: list[str] = []
    left_alone: list[str] = []
    # The targets whose lane did not merge (a main checkout's deploy goes on without them).
    unmerged: list[str] = []
    tops: dict[str, Top] = {}
    committed = ""
    records: dict[str, str] = {}
    # The records of targets found running their union's system already
    # (lanes), each with the record it chains on.
    attested: dict[str, tuple[str, str]] = {}
    provenances: dict[str, str] = {}

    def running_records() -> dict[str, tuple[dict[str, object], str] | None]:
        """The record each probed target runs (lanes.running_record)."""
        if not records_run:
            records_run.update({h: lanes.running_record(h, pr.provenance, pr.running) for h, pr in probed.items()})
        return records_run

    def own_runs(tip: str) -> dict[str, str | None]:
        """The commit of this checkout's branch (as it is at `tip`) each
        probed target runs, by its record: None for none, or one the
        branch no longer holds."""
        own = current_branch() or cfg().main_branch
        found: dict[str, str | None] = {}
        for h, r in running_records().items():
            doc = r[0] if r is not None else {}
            branches = doc.get("branches")
            c = branches.get(own) if isinstance(branches, dict) else None
            if c is None and own == cfg().main_branch:
                c = doc.get("main")
            if isinstance(c, str) and wb is not None:
                c = lanes.carried_commit(own, c, tip, local=True)
            found[h] = c if isinstance(c, str) else None
        return found

    def cuts(wt: str, union: str, branches: list[tuple[str, str]]) -> list[tuple[str, str, str]]:
        """The union core's Cuts: over the candidates, by the records they run."""
        return lanes.cuts(wt, union, branches,
                          {h: r[0] if r is not None else None for h, r in running_records().items()
                           if h in candidates and running.get(h) is not None})

    def refresh() -> None:
        nonlocal snap, head
        if as_if is not None:
            head = own_head()
            return
        ensure_rebased()
        if snap:
            snap = staged_snapshot()
        if ann is not None:
            ann.retarget(snap or "HEAD")

    # The announcements (by key) whose deploy is dead as far as this run
    # can tell (news_of: a stale stamp at first sight, or no renewal for
    # WAIT_STALE seconds while waited for): told to the drift core, which
    # names the dead deploy when it refuses a target running its increment.
    dead: set[str] = set()
    # Each announcement as last seen, and when it last changed (this
    # machine's clock, as of a successful fetch): across the waits of a
    # run, so a dead key seen again unchanged stays dead.
    seen: dict[str, tuple[str, float]] = {}

    def await_pending(wt: str, union: str) -> bool:
        """The union core's AwaitPending (step 4a): while another checkout's
        deploy is under way (its announcement) and its increment reaches a
        candidate this checkout's own work reaches too (memo.reached_between
        on `union`, checked out in `wt`), wait for it to end rather than
        build without it and be refused (or rebuild) once it switched.
        Only deploys announced before this one are waited for, so two never
        wait for each other; one whose announcement was last renewed
        STALE_STAMP seconds before the fetch that first showed it, or is not
        renewed for WAIT_STALE seconds of successful looks at origin, is
        taken for dead (until it is renewed again: a re-run); one settled
        (over, its push pending) is not waited for.
        Whether it waited: the targets are then probed again, and the union
        redone with what landed."""
        nonlocal probes
        if evict or skip:
            return False
        own = ann.key if ann is not None else None
        rank = (ann.since, ann.branch) if ann is not None else None
        mine: list[str] | None = None
        told: set[str] = set()
        waited = False
        started = status_at = time.monotonic()
        while True:
            waiting: dict[str, list[str]] = {}
            now, fetched = time.monotonic(), checkout.FETCHED_AT
            for p in pending_announcements():
                if p.key == own or p.settled:
                    continue
                # Judged whatever its rank: a dead one the drift core names.
                if not news_of(p, now, fetched, seen, dead) or (rank is not None and (p.since, p.branch) >= rank):
                    continue
                if mine is None:
                    mine = sorted(memo.reached_targets(wt, union, candidates, snap or head, own_runs(snap or head)))
                # The announced state against what the union has of the
                # branch: its parent (the announcer's HEAD) when origin has
                # that, else origin's tip of the branch - a wider diff, so
                # main's changes count too, but never a narrower one.
                tip = rev(remote_ref(p.branch))
                base = f"{p.sha}^" if tip is None or is_ancestor(f"{p.sha}^", tip) else tip
                both = memo.reached_between(wt, union, mine, base, p.sha)
                if both:
                    waiting[p.key] = sorted(both)
            if not waiting:
                break
            for b, hs in waiting.items():
                if b not in told:
                    told.add(b)
                    print(strings.DEPLOY_WAITING(key=b, targets=", ".join(hs)), flush=True)
            if now - status_at >= 60:
                status_at = now
                print(strings.DEPLOY_STILL_WAITING(keys=", ".join(waiting), minutes=(now - started) / 60),
                      flush=True)
            waited = True
            # Announcements are judged as of a successful look at origin:
            # a blip here must not make a live deploy look dead.
            failed_polls = 0
            while True:
                time.sleep(WAIT_POLL)
                if fetch_origin("--no-auto-gc", check=False).returncode == 0:
                    break
                failed_polls += 1
                if failed_polls >= 12:
                    die(strings.DEPLOY_REMOTE_SILENT(remote=cfg().remote))
        if waited:
            print(strings.DEPLOY_WAIT_ENDED, flush=True)
            PERF.mark("probe")
            with ThreadPoolExecutor(max(1, len(probes))) as pool:
                probes = {n: pool.submit(targets.probe, n) for n in probes}
            collect_probes()
        return waited

    def stage(wt: str, union: str, listed: list[str], branches: list[tuple[str, str]],
              laned: list[tuple[str, Lane]]) -> bool:
        """Eval, tree gate, build and copy for `union`, checked out in `wt`,
        the work branches shaped like `listed` (nixconvoy.toml's branch_prefix), `branches`
        the ones it merged - the targets of each of `laned` from that
        lane's union and worktree instead: whether the deploy ends here."""
        nonlocal plan, affected, left_alone, unmerged, tops, committed, records, attested, provenances, ann, policies
        nonlocal customs
        if skip:
            if dry:
                print(strings.DEPLOY_SKIP_DRY(union=union))
                return True
            if wb is not None:
                if snap:
                    commit_deployed(wb, snap, msg or "")
                with commit_push(wb, committed=bool(snap)):
                    push_work_branch(wb)
            print(strings.DEPLOY_SKIP(union=union))
            return True

        if ann is not None and not ann.collect():
            die(strings.DEPLOY_ANNOUNCE_FAILED(remote=cfg().remote, detail=ann.detail))
        # Each target's union, its worktree and the branches it holds; a
        # lane without a union did not merge, its targets left out of this
        # deploy (the union core said so).
        lane_of = {h: (lwt, lane.union, lane.branches) for lwt, lane in laned if lane.union for h in lane.targets}
        unmerged = sorted(h for _, lane in laned if not lane.union for h in lane.targets)

        def lane(h: str) -> tuple[str, str, list[tuple[str, str]]]:
            assert h not in unmerged
            return lane_of.get(h, (wt, union, branches))

        groups: dict[tuple[str, str], list[str]] = {}
        for h in all_targets:
            if running.get(h) is not None and h not in unmerged:
                groups.setdefault(lane(h)[:2], []).append(h)
                # Probed as this checkout's nixconvoy.toml has it, evaluated
                # and switched as the union's does.
                if (cfg().custom_switch(h) is None) != (memo.union_config(lane(h)[0]).custom_switch(h) is None):
                    die(strings.DEPLOY_TARGET_KIND(target=h))
        PERF.mark("eval")
        with memo.memo_lock(memo.memo_dir()):
            memo.memo_prune(memo.memo_dir())
        # The tree gate (the flake checks and the pre-switch controller
        # statements) gates each union, not the increment: a branch rebased
        # by pull/land, a skip-switch push or a merge of two passing
        # branches can each carry a violation no increment introduced.
        unproven = [g for g in ({(wt, union): None} | dict.fromkeys(groups)) if memo.tree_checks_due(g[1])]

        def prechecks() -> str | None:
            """The first failure among the unions' tree gates, all at once."""
            if len(unproven) == 1:
                return memo.tree_gate(*unproven[0])
            gates = ThreadPoolExecutor(len(unproven))
            try:
                return next((err for gate in as_completed([gates.submit(memo.tree_gate, *g) for g in unproven])
                             if (err := gate.result())), None)
            finally:
                gates.shutdown(wait=False, cancel_futures=True)

        check: Future[str | None] | None = None
        if unproven:
            check_pool = ThreadPoolExecutor(1)
            check = check_pool.submit(prechecks)
            check_pool.shutdown(wait=False)
        tops = {}
        with term.step(*((strings.DEPLOY_EVALUATING, strings.DEPLOY_EVALUATED) if check is None else
                         (strings.DEPLOY_EVALUATING_PRECHECK, strings.DEPLOY_EVALUATED_PRECHECK))):
            if len(groups) == 1:
                ((gwt, gunion), hs), = groups.items()
                tops = memo.eval_toplevels(gwt, gunion, hs, check)
            elif groups:
                with ThreadPoolExecutor(len(groups)) as pool:
                    for part in pool.map(lambda g: memo.eval_toplevels(g[0][0], g[0][1], g[1], check), groups.items()):
                        tops.update(part)
            if check is not None:
                err = check.result()
                if err:
                    die(strings.PROC_WITH_NOTHING_DONE(problem=err))
        runs = own_runs(snap or head)
        reached: set[str] = set()
        for (gwt, gunion), hs in groups.items():
            reached |= memo.reached_targets(gwt, gunion, sorted(hs), snap or head, runs)
        policies = {h: memo.union_config(lane(h)[0]).switch_policy(h) for h in tops}
        customs = {h: memo.union_config(lane(h)[0]).custom_switch(h) for h in tops}
        cx = Context(names=repo_names(), me=(me, str(Path.cwd())), listed=sorted(listed),
                     tips={**origin_tips(), **(as_if or {})},
                     in_flight=announced(ann.key if ann is not None else None), dead=sorted(dead),
                     tz_offset=time.localtime().tm_gmtoff)
        with term.step() as said:
            verdict = decide(DriftParams(
                cx=cx, union=union, unions={h: lane_of[h][1] for h in tops if h in lane_of},
                targets=[h for h in all_targets if h not in unmerged],
                candidates=[h for h in candidates if h not in unmerged],
                evict=evict, named=bool(filter_targets), reached=sorted(reached),
                running=running, built={h: t.out for h, t in tops.items()},
                provenances={h: p.provenance for h, p in probed.items()}),
                GitQueries(as_if=as_if) if as_if else None, said.log)
        say_drift(said.lines, verdict, all_targets)
        plan, affected = verdict.plan, verdict.affected
        left_alone = [h for h, (kind, _) in verdict.drift.items() if kind == "left-alone"] + unmerged

        # The pre-switch target statements (the union's nixconvoy.toml),
        # before anything is built: one ssh per target, all at once.
        pres = {h: memo.union_config(lane(h)[0]).pre_switch_checks(h).statements("target_shell") for h in plan}
        if due := [h for h in plan if pres[h]]:
            with ThreadPoolExecutor(len(due)) as pool:
                reports = {h: pool.submit(targets.pre_switch_check, h, pres[h], tops[h].out, running[h] or "")
                           for h in due}
            for h in due:
                if (report := reports[h].result()) is not None:
                    die(strings.DEPLOY_PRE_SWITCH_FAILED(target=h, report=report))

        # Nothing pending, but targets to switch: announced now, for the
        # records to ride (and the provenance to name).
        if ann is None and plan and not dry:
            ann = run.ann = Announce(current_branch() or cfg().main_branch, "HEAD")
            if not ann.collect():
                die(strings.DEPLOY_ANNOUNCE_FAILED(remote=cfg().remote, detail=ann.detail))

        # The increment's commit and each target's record, before the
        # switch: the provenance the targets get names the commit origin will
        # hold, and the records reach origin before anything runs them
        # (carried by the announcement).
        # The commit's trailers, for a reader of the log (and undeploy,
        # which takes a commit carrying them for an increment): Reaches, the
        # targets the increment reaches among those deployable from here;
        # Deployed, the probed targets running the branch's tip once this
        # deploy is over (switched now, or up to date already).
        committed = ""
        fmt = ", ".join
        if snap and not dry:
            assert wb is not None  # a snapshot needs the work branch (deploy)
            reaches = sorted(memo.reached_between(wt, union, all_targets,
                                                  "HEAD", snap))
            deployed = sorted(h for h in tops if h in plan or h not in affected)
            full = (f"{msg}\n\nReaches: {fmt(reaches) or 'none'}"
                    f"\nDeployed: {fmt(deployed) or 'none'}")
            committed = deployed_commit(snap, full)
        records, attested, provenances = {}, {}, {}
        if not dry:
            docs: dict[tuple[str, tuple[tuple[str, str], ...]], dict[str, object]] = {}
            runs_now = running_records()
            main = rev(main_ref()) or ""
            own = committed or rev("HEAD") or ""

            def doc_of(h: str) -> dict[str, object]:
                """The provenance of `h`'s lane."""
                _, lunion, lbranches = lane(h)
                key = (lunion, tuple(lbranches))
                if key not in docs:
                    docs[key] = provenance_record(lunion, lbranches, committed, ann.sha if ann else "",
                                                  ann.key if ann else "")
                return docs[key]

            def record(h: str, parent: str, **more: object) -> str:
                """`h`'s record of its lane's union, on `parent` - then
                main, the branches' commits and this branch's own, which
                the provenance names and the history thereby keeps."""
                _, lunion, lbranches = lane(h)
                subject = ((msg or "").partition("\n")[0] if committed else "") or (
                    cfg().main_branch + "".join(strings.DEPLOY_SUBJECT_BRANCH(branch=n) for n, _ in lbranches))
                body = {**doc_of(h), "toplevel": tops[h].out, **more}
                return record_commit(h, lunion, [parent, main, *(t for _, t in lbranches), own], subject,
                                     dump_json(body))

            for h in plan:
                records[h] = record(h, chains_on(h, runs_now.get(h)))
                provenances[h] = dump_json({**doc_of(h), "toplevel": tops[h].out, "record": records[h]})
            # A candidate this checkout's work reaches that evaluates to
            # the system it runs: nothing to switch, and without a record
            # the work would count as never deployed there (lanes.lagging).
            # Attested on the record it runs, when that is its history's tip.
            for h in sorted(tops):
                r = runs_now.get(h)
                if (h in candidates and h in reached and h not in plan and running.get(h) == tops[h].out
                        and r is not None and r[1] and lanes.history_tip(h) == r[1]):
                    attested[h] = (record(h, r[1], attested=True), r[1])
            # A target an earlier run from this checkout switched without
            # its push landing (died, or its push failed) runs a record its
            # history branch lacks (unrecorded): carried and pushed with
            # this run's, so the branch chains on it - whether or not this
            # run switches it.
            for h, pr in probed.items():
                if h not in records and (r := unrecorded(h, runs_now.get(h), pr.provenance, me)):
                    records[h] = r

        # A custom-switch target's output is built in its own store, beside the copies.
        if built := [h for h in plan if customs[h] is None]:
            b = targets.builder_host()
            where = strings.DEPLOY_BUILD_WHERE(host=b) if b else ""
            PERF.mark("build")
            what = ", ".join(built)
            with term.step(strings.DEPLOY_BUILDING(what=what, where=where),
                           strings.DEPLOY_BUILT(what=what, where=where)):
                err = targets.build_drvs([d for h in built for d in (tops[h].drv, tops[h].kit_drv) if d],
                                         strings.DEPLOY_BUILD_OF(what=what))
                if err:
                    die(strings.PROC_WITH_NOTHING_DONE(problem=err))

        # Another machine may have pushed a work branch while we built;
        # switching without it would revert its deployed changes (the union
        # core compares once this returns).
        PERF.mark("copy")

        def copy_then_dry(name: str, top: Top, quiet: bool) -> str | None:
            if (custom := customs[name]) is not None:
                targets.stage_custom(name, top.out, top.drv, quiet)
                return targets.dry_activate_custom(name, top.out, running[name] or "", custom) if dry else None
            targets.copy_closure(name, [top.out, *([top.kit] if top.kit else [])], quiet)
            return targets.dry_activate(name, top.out) if dry else None

        tried = ", ".join(plan) if dry else ""
        sent = ", ".join(n for n in plan if customs[n] is not None or not targets.built_on(n))
        with term.step(strings.DEPLOY_DRY_ACTIVATING(targets=tried) if tried else "",
                       strings.DEPLOY_DRY_ACTIVATED(targets=tried) if tried
                       else strings.DEPLOY_COPIED(targets=sent) if sent else "") as copying, \
                ThreadPoolExecutor(2 + len(plan)) as pool:
            refetch = pool.submit(fetch_origin)
            # Carried, or a redone stage's stale records dropped.
            pushed = pool.submit(ann.carry, records) if ann is not None and (records or ann.records) else None
            copies = [pool.submit(copy_then_dry, n, tops[n], len(plan) > 1) for n in plan]
            failures = [r for r in (cp.result() for cp in copies) if r]
            copying.ok = not failures
            refetch.result()
            unpushed = pushed.result() if pushed is not None else None
        if dry:
            if failures:
                die(strings.DEPLOY_DRY_FAILED(failures="\n".join(failures)))
            if plan:
                print(term.good(strings.DEPLOY_DRY_WOULD_SWITCH(targets=", ".join(plan), union=short(union))))
            elif left_alone:
                print(term.good(strings.DEPLOY_DRY_LEFT_ALONE(targets=", ".join(left_alone), union=short(union))))
            else:
                print(term.good(strings.DEPLOY_DRY_NO_DRIFT(union=short(union))))
            return True
        if unpushed:
            die(strings.DEPLOY_RECORDS_ANNOUNCE_FAILED(remote=cfg().remote,
                                                       detail=unpushed))
        return False

    def switch_all(nixconvoy_switch: str) -> None:
        """The plan's switches, all at once.  A failed switch dies once the
        others finish and the records of the targets that switched are
        pushed (record_switched); one refused because the target moved
        meanwhile (SwitchedMeanwhile) is raised once none failed, the moved
        targets' claims taken back."""
        if not plan:
            return
        expected: dict[str, str] = {}
        for name in plan:
            r = running.get(name)
            assert r is not None  # unreachable targets never enter the plan
            expected[name] = r
        PERF.mark("switch:" + "+".join(plan))
        for name in plan:
            if (fault := parse_checks(policies[name].statements("controller_shell"))) is not None:
                die(strings.DEPLOY_CONTROLLER_CHECK_UNPARSED(target=name, fault=fault))
        # Claimed before the switch starts: a switch cut short (a signal,
        # a sibling's die) may still leave the target running it.
        if ann is not None:
            ann.claimed += [n for n in plan if n not in ann.claimed]
        with ThreadPoolExecutor(len(plan)) as pool:
            switches = [pool.submit(switch, n, expected[n], tops[n].out, tops[n].kit, nixconvoy_switch,
                                    len(plan) > 1, provenances[n], probed[n].digest, policies[n].statements("controller_shell"),
                                    customs[n])
                        for n in plan]
        moved: list[SwitchedMeanwhile] = []
        failed: Fail | None = None
        switched: dict[str, bool] = {}
        for n, f in zip(plan, switches, strict=True):
            try:
                f.result()
                switched[n] = True
            except SwitchedMeanwhile as e:
                moved.append(e)
            except Fail as e:
                failed = failed or e
                switched[n] = False
        if moved and ann is not None:
            ann.claimed = [h for h in ann.claimed if h not in {e.target for e in moved}]
        if failed is not None:
            # Whatever the records' push meets, the switch's failure is the run's.
            try:
                record_switched(switched, {h: r for h, r in records.items() if h in switched or h not in plan}, tops)
            except Exception as e:  # noqa: BLE001
                print(strings.CHECKOUT_PUSH_DEPLOYED_FAILED(output=strings.CHECKOUT_PUSH_OUTPUT(output=proc.failure(e))),
                      file=sys.stderr)
            raise failed
        if moved:
            raise moved[0]

    for redo in range(SWITCH_REDOS + 1):
        queries = UnionQueries(lambda: snap or head, fetch, refresh, stage, await_pending, cuts, as_if)
        try:
            done = decide(UnionParams(repo_names(), wb or "", evict, main0), queries, say_union)
            if skip or dry:
                return False
            union = done.union
            try:
                switch_all(binary("nixconvoy-switch") if plan else "")
            except SwitchedMeanwhile as e:
                if redo == SWITCH_REDOS:
                    die(strings.DEPLOY_MOVED_TOO_OFTEN(moved=e, times=redo + 1))
                # Its deploy's push may still be on its way: the union redone
                # with what origin has by then (await_pending waits for a
                # deploy still announced), the targets probed afresh.
                print(strings.DEPLOY_MOVED_REDO(moved=e), flush=True)
                PERF.mark("probe")
                with ThreadPoolExecutor(1 + len(probes)) as pool:
                    fetch = pool.submit(fetch_origin)
                    probes = {n: pool.submit(targets.probe, n) for n in probes}
                collect_probes()
                continue
        finally:
            queries.drop()
        break

    PERF.mark("commit-push")
    if committed:
        assert wb is not None
        adopt_commit(wb, committed)
    # A target this pass did not switch may run an increment the branch
    # holds under another commit: the rebase map says so, pushed with the
    # branch or alone.  Failing that, a lane elsewhere refuses the target
    # (Kind::Misplaced): the switches' records still go out.
    if wb is not None and current_branch() == wb and (tip := rev(f"refs/heads/{wb}")) is not None:
        try:
            # A target the probe could not reach is taken to run its history's tip.
            ran = [doc for h, r in running_records().items() if h not in plan and (doc := (
                r[0] if r is not None else lanes.history_doc(h) if probed[h].running is None else None)) is not None]
            if moved := superseded(wb, tip, ran):
                note_rewritten(wb, moved, set(subprocess.run(["git", "rev-list", f"{main_ref()}..{tip}"], capture_output=True,
                                                             check=True).stdout.decode().split()))
        except subprocess.CalledProcessError as e:
            said = (e.stderr or b"").decode(errors="replace").strip() or str(e)
            print(strings.DEPLOY_SUPERSEDED_FAILED(wb=wb, problem=said), file=sys.stderr)
        except Exception:  # noqa: BLE001 - the records' push must not depend on it
            print(strings.DEPLOY_SUPERSEDED_FAILED(wb=wb, problem=traceback.format_exc().strip()), file=sys.stderr)
    # A local main ahead of origin is pushed by its owner once every
    # target it affects has switched.
    with commit_push(wb, committed=bool(committed)):
        problem = push_deployed(wb, ann, records, attested)

    if plan:
        print(term.good(strings.DEPLOY_DONE(targets=", ".join(plan), union=short(union))))
    elif left_alone:
        print(term.good(strings.DEPLOY_LEFT_ALONE(targets=", ".join(left_alone), union=short(union))))
    else:
        print(term.good(strings.DEPLOY_NO_DRIFT(union=short(union))))
    if problem is not None:
        die(strings.DEPLOY_UNPUSHED(wb=wb, problem=problem))
    run.unmerged = unmerged
    return True
