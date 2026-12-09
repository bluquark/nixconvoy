use super::*;
use crate::plan::{drive, Effect, Query, Replay, Reply};
use proptest::prelude::*;
use serde_json::json;

const BRANCH: &str = "work/haswell-wsl/2";
const NEW: &str = "/nix/store/new-system";
const OLD: &str = "/nix/store/old-system";
const ME: (&str, &str) = ("haswell-wsl", "/home/blu/projects/homelab3");
const OTHER: (&str, &str) = ("haswell-wsl", "/home/blu/projects/homelab2");
const T0: f64 = 1e6;

fn base() -> String {
    "a".repeat(40)
}

fn landed() -> String {
    "b".repeat(40)
}

/// nixconvoy's provenance_doc with the toplevel added: `pending` is the
/// deploying checkout's own branch and origin's tip of it, `announce` its
/// increment's announcement.
fn doc_ann(top: &str, by: (&str, &str), pending: Option<(&str, Option<&str>)>, announce: Option<&str>, others: &[&str], at: f64) -> String {
    let own = pending.map(|p| p.0).unwrap_or(BRANCH);
    let mut branches = serde_json::Map::new();
    for b in others {
        branches.insert(b.to_string(), json!("c".repeat(40)));
    }
    branches.insert(own.to_string(), json!("h".repeat(40)));
    let pending = pending.map(|(b, base)| {
        let mut p = json!({"branch": b, "base": base, "head": "s".repeat(40)});
        if let Some(a) = announce {
            p["announce"] = json!(a);
            if b == "main" {
                p["key"] = json!("main@chikuwa");
            }
        }
        p
    });
    json!({
        "version": 2, "union": "u".repeat(40), "main": "m".repeat(40),
        "branches": branches,
        "pending": pending,
        "at": at, "by": {"machine": by.0, "checkout": by.1, "pid": 4242},
        "toplevel": top,
    })
    .to_string()
}

fn doc(top: &str, by: (&str, &str), pending: Option<(&str, Option<&str>)>, others: &[&str], at: f64) -> String {
    doc_ann(top, by, pending, None, others, at)
}

fn cx(tips: &[(&str, &str)]) -> Context {
    Context {
        names: Names::default(),
        me: (ME.0.into(), ME.1.into()),
        listed: ["main", BRANCH, "work/haswell-wsl/3", "work/chikuwa/1"].iter().map(|s| s.to_string()).collect(),
        tips: tips.iter().map(|(a, b)| (a.to_string(), b.to_string())).collect(),
        in_flight: BTreeMap::new(),
        dead: BTreeSet::new(),
        tz_offset: 0,
    }
}

fn prov_ann(
    top: &str,
    by: (&str, &str),
    pending: Option<(&str, Option<&str>)>,
    announce: Option<&str>,
    others: &[&str],
    at: f64,
) -> Provenance {
    let l = parse(&doc_ann(top, by, pending, announce, others, at)).expect("a provenance_doc parses");
    assert_eq!(l.pending, pending.map(|(b, base)| (b.to_string(), base.map(str::to_string))));
    assert_eq!(l.announce.as_deref(), announce.filter(|_| pending.is_some()));
    l
}

fn prov(top: &str, by: (&str, &str), pending: Option<(&str, Option<&str>)>, others: &[&str], at: f64) -> Provenance {
    prov_ann(top, by, pending, None, others, at)
}

fn std_prov() -> Provenance {
    let b = base();
    prov(NEW, OTHER, Some((BRANCH, Some(&b))), &["work/chikuwa/1"], T0)
}

fn verdict(l: Option<&Provenance>, c: &Context, take_over: bool, reached: bool) -> (Kind, String) {
    let (kind, why) = classify(l, NEW, c);
    demote(kind, why, take_over, reached)
}

#[test]
fn classifies_provenances() {
    let b = base();
    let at_base = cx(&[(BRANCH, &b)]);
    let k = |l: Option<&Provenance>, c: &Context, over: bool| verdict(l, c, over, true);

    let (kind, why) = k(Some(&std_prov()), &at_base, false);
    assert_eq!(kind, Kind::InFlight);
    assert!(kind.refused());
    assert!(why.contains(&format!("{BRANCH} deployed by haswell-wsl:/home/blu/projects/homelab2 (pid 4242)")), "{why}");
    assert!(why.contains(&format!("origin/{BRANCH} is still at {}", &b[..12])), "{why}");
    assert_eq!(k(Some(&std_prov()), &cx(&[(BRANCH, &landed())]), false).0, Kind::CatchUp);

    // A provenance without an announcement (nothing tells its deploy's end)
    // stays in flight however old; the writer's `at` is display only.
    let old = prov(NEW, OTHER, Some((BRANCH, Some(&b))), &["work/chikuwa/1"], T0 - 7200.0);
    assert_eq!(k(Some(&old), &at_base, false).0, Kind::InFlight);

    // An announced increment is in flight while origin's pending ref of
    // its branch is uncleared - whatever commit the renewals left there,
    // dead or not (then said so) - and abandoned the moment it is cleared:
    // its deploy ended without the push.
    let announced = prov_ann(NEW, OTHER, Some((BRANCH, Some(&b))), Some("p"), &["work/chikuwa/1"], T0);
    let mut live = at_base.clone();
    live.in_flight.insert(BRANCH.into(), "p".into());
    let (kind, why) = k(Some(&announced), &live, false);
    assert!(kind == Kind::InFlight && !why.contains("dead"), "{why}");
    live.in_flight.insert(BRANCH.into(), "q".into());
    assert_eq!(k(Some(&announced), &live, false).0, Kind::InFlight);
    live.dead.insert(BRANCH.into());
    let (kind, why) = k(Some(&announced), &live, false);
    assert!(kind == Kind::InFlight && why.contains("that deploy looks dead"), "{why}");
    assert_eq!(verdict(Some(&announced), &live, false, false).0, Kind::LeftAlone);
    let (kind, why) = k(Some(&announced), &at_base, false);
    assert!(kind == Kind::Abandoned && why.contains("the announcement cleared without the push"), "{why}");
    assert_eq!(verdict(Some(&announced), &at_base, false, false).0, Kind::Abandoned);
    assert_eq!(k(Some(&announced), &cx(&[(BRANCH, &landed())]), false).0, Kind::CatchUp);
    // A dead deploy's provenance without an announcement: nothing to go by.
    let mut dead = at_base.clone();
    dead.dead.insert(BRANCH.into());
    let (kind, why) = k(Some(&std_prov()), &dead, false);
    assert!(kind == Kind::InFlight && !why.contains("dead"), "{why}");

    let (kind, why) = k(Some(&std_prov()), &at_base, true);
    assert!(kind == Kind::Overridden && why.contains(EVICT_FLAG), "{why}");

    // Refused work on a target this checkout's work does not reach is left
    // there; --evict still reverts it.
    let (kind, why) = verdict(Some(&std_prov()), &at_base, false, false);
    assert!(kind == Kind::LeftAlone && !kind.refused() && why.contains("does not reach it"), "{why}");
    assert_eq!(verdict(Some(&old), &at_base, false, false).0, Kind::LeftAlone);
    assert_eq!(verdict(Some(&std_prov()), &at_base, true, false).0, Kind::Overridden);
    assert_eq!(verdict(Some(&std_prov()), &cx(&[(BRANCH, &landed())]), false, false).0, Kind::CatchUp);

    let unl = prov(NEW, OTHER, Some(("work/M3-Air/9", Some(&b))), &["work/chikuwa/1"], T0);
    let (kind, why) = k(Some(&unl), &cx(&[("work/M3-Air/9", &b)]), false);
    assert!(kind == Kind::Unlisted && why.contains("work/M3-Air/9"), "{why}");
    assert_eq!(k(Some(&unl), &cx(&[("work/M3-Air/9", &landed())]), false).0, Kind::Unlisted);
    // Pushed work of a branch not listed here is refused too.
    let pushed_unl = prov(NEW, OTHER, None, &["work/M3-Air/9"], T0);
    assert_eq!(k(Some(&pushed_unl), &at_base, false).0, Kind::Unlisted);

    assert_eq!(k(None, &at_base, false), (Kind::Untracked, String::new()));
    assert_eq!(parse(""), None);
    assert_eq!(parse("{not json"), None);
    assert_eq!(parse(r#"{"version": 3}"#), None);
    assert_eq!(parse(&doc(NEW, OTHER, None, &[], T0).replace(r#""version":2"#, r#""version":3"#)), None);
    assert_eq!(parse(&doc(NEW, OTHER, None, &[], T0).replace(r#""version":2"#, r#""version":1"#)), None);
    let malformed = json!({"branch": BRANCH, "base": 7});
    assert_eq!(parse(&doc(NEW, OTHER, None, &[], T0).replace(r#""pending":null"#, &format!(r#""pending":{malformed}"#))), None);
    assert_eq!(k(Some(&prov(OLD, OTHER, None, &[], T0)), &at_base, false).0, Kind::Untracked);
    assert_eq!(k(Some(&prov(NEW, ME, Some((BRANCH, Some(&b))), &[], T0)), &at_base, false).0, Kind::ThisBranch);
    assert_eq!(k(Some(&prov(NEW, OTHER, None, &["work/chikuwa/1"], T0)), &at_base, false).0, Kind::CatchUp);

    // The nightly's unpushed lock commit on main.
    let nightly = prov(NEW, ("chikuwa", "/var/lib/homelab"), Some(("main", Some(&b))), &[], T0);
    assert_eq!(k(Some(&nightly), &cx(&[("main", &b)]), false).0, Kind::InFlight);
    assert_eq!(k(Some(&nightly), &cx(&[("main", &landed())]), false).0, Kind::CatchUp);
    // Announced under its own ref (main@<machine>): judged by that ref,
    // not by another main checkout's.
    let nightly = prov_ann(NEW, ("chikuwa", "/var/lib/homelab"), Some(("main", Some(&b))), Some("p"), &[], T0);
    assert_eq!(nightly.key.as_deref(), Some("main@chikuwa"));
    let mut live = cx(&[("main", &b)]);
    live.in_flight.insert("main@chikuwa".into(), "q".into());
    assert_eq!(k(Some(&nightly), &live, false).0, Kind::InFlight);
    let mut other = cx(&[("main", &b)]);
    other.in_flight.insert("main@haswell-wsl".into(), "q".into());
    assert_eq!(k(Some(&nightly), &other, false).0, Kind::Abandoned);
    // A branch whose very first push has not landed.
    let first = prov(NEW, OTHER, Some((BRANCH, None)), &[], T0);
    assert_eq!(k(Some(&first), &cx(&[]), false).0, Kind::InFlight);
}

#[test]
fn refusal_advice() {
    let a = refusal(&[("side1".into(), Kind::InFlight, None)], "origin");
    assert!(
        a.contains("side1 runs another")
            && a.contains("reaches it too")
            && a.contains("Re-run once that deploy ends, or push its branch from its checkout; or deploy with"),
        "{a}"
    );
    assert!(a.contains(&format!("{EVICT_FLAG} side1")) && !a.contains(BRANCHES_KEY) && !a.contains("dead"), "{a}");
    let a = refusal(&[("side1".into(), Kind::Unlisted, None), ("side6".into(), Kind::InFlight, None)], "origin");
    assert!(a.contains("side1, side6 run another") && a.contains("reaches them too"), "{a}");
    assert!(
        a.contains(
            "Re-run once that deploy ends, or push its branch from its checkout; or redeploy its work from a branch shaped like nixconvoy.toml's branch_prefix, or --evict"
        ),
        "{a}"
    );
    assert!(a.contains(&format!("{EVICT_FLAG} side1 ")), "{a}");
    // A dead deploy's: the clear that ends it, named once per branch.
    let a =
        refusal(&[("side1".into(), Kind::InFlight, Some(BRANCH.into())), ("side6".into(), Kind::InFlight, Some(BRANCH.into()))], "origin");
    assert!(a.starts_with(&format!("nothing switched or committed: side1, side6 run another checkout's work this union lacks, and this checkout's work reaches them too (see above).  The deploy of {BRANCH} looks dead")), "{a}");
    assert_eq!(a.matches("looks dead").count(), 1);
    assert!(a.contains(&format!("git push origin :{PENDING_REFS}/{BRANCH} - or push {BRANCH} from its checkout")), "{a}");
    assert!(!a.contains("Re-run once"), "{a}");
    let a = refusal(&[("side1".into(), Kind::Misplaced, None), ("side6".into(), Kind::InFlight, None)], "origin");
    assert!(
        a.contains("side1, side6 run another checkout's work this union lacks, or work this union holds that a lane cut would revert"),
        "{a}"
    );
    let a = refusal(&[("side1".into(), Kind::InFlight, Some("main@chikuwa".into())), ("side6".into(), Kind::InFlight, None)], "origin");
    assert!(
        a.contains("from its checkout; or the deploy of main looks dead")
            && a.contains(&format!("{PENDING_REFS}/main@chikuwa - or push main from")),
        "{a}"
    );
}

#[test]
fn clock_is_local() {
    assert_eq!(clock(3600.0 * 5.0 + 60.0 * 7.0 + 59.0, 0), "05:07");
    assert_eq!(clock(0.0, -3600), "23:00");
}

fn params(targets: &[&str], candidates: &[&str], evict: (bool, bool), drifting: &[(&str, Option<String>)]) -> Params {
    let s = |v: &[&str]| v.iter().map(|h| h.to_string()).collect::<Vec<_>>();
    let b = base();
    Params {
        cx: cx(&[(BRANCH, &b)]),
        union: "u".repeat(40),
        unions: BTreeMap::new(),
        targets: s(targets),
        candidates: s(candidates),
        evict: evict.0,
        named: evict.1,
        reached: targets.iter().map(|h| h.to_string()).collect(),
        running: targets
            .iter()
            .map(|h| (h.to_string(), Some(if drifting.iter().any(|d| d.0 == *h) { OLD } else { NEW }.to_string())))
            .collect(),
        built: targets.iter().map(|h| (h.to_string(), NEW.to_string())).collect(),
        provenances: drifting.iter().filter_map(|(h, l)| l.clone().map(|l| (h.to_string(), l))).collect(),
    }
}

/// The core run with every increment that left origin's tips `fate`
/// ("kept" or "abandoned"); it asks nothing else.
fn run_with(p: Params, fate: &str) -> (Vec<Query>, Vec<Effect>, Result<Outcome, String>) {
    drive(Replay::new(p, program), 64, |q| match q {
        Query::Fate { .. } => Reply::Text(Some(fate.into())),
        q => panic!("drift asked {q:?}"),
    })
}

fn run(p: Params) -> (Vec<Effect>, Result<Outcome, String>) {
    let (_, fx, out) = run_with(p, "kept");
    (fx, out)
}

/// A switch to pushed work names the abandoned increments it reverts: the
/// provenance's branch tips origin no longer has, whose fate git reports
/// abandoned - asked once per tip, never for a tip origin still has.
#[test]
fn names_the_abandoned_increments() {
    let b = base();
    let pushed = doc(OLD, OTHER, None, &["work/chikuwa/1"], T0);
    let mut p =
        params(&["chikuwa", "choko"], &["chikuwa", "choko"], (false, false), &[("chikuwa", Some(pushed.clone())), ("choko", Some(pushed))]);
    // The provenance holds BRANCH at h..h and work/chikuwa/1 at c..c; origin
    // has BRANCH reset (at `b`) and work/chikuwa/1 still at c..c.
    p.cx = cx(&[(BRANCH, &b), ("work/chikuwa/1", &"c".repeat(40))]);
    let (asked, fx, out) = run_with(p.clone(), "abandoned");
    assert_eq!(out.unwrap().plan, ["chikuwa", "choko"]);
    assert_eq!(asked, [Query::Fate { branch: BRANCH.into(), tip: "h".repeat(40), union: "u".repeat(40), checkout: Some(OTHER.1.into()) }]);
    // A target of a lane of its own is judged against that lane's union.
    let mut q = p.clone();
    q.unions.insert("choko".into(), "v".repeat(40));
    let (asked, _, out) = run_with(q, "abandoned");
    assert_eq!(out.unwrap().plan, ["chikuwa", "choko"]);
    let unions: Vec<&str> = asked
        .iter()
        .map(|a| match a {
            Query::Fate { union, .. } => union.as_str(),
            a => panic!("{a:?}"),
        })
        .collect();
    assert_eq!(unions, ["u".repeat(40), "v".repeat(40)]);
    let line = format!("  chikuwa: will switch (catch-up: runs pushed work deployed by haswell-wsl:/home/blu/projects/homelab2 (pid 4242) at 13:46; reverting {BRANCH}'s abandoned increment hhhhhhhhhhhh)");
    assert_eq!(fx[0], Effect::Print(line));
    assert!(
        matches!(&fx[1], Effect::Print(l) if l.ends_with("reverting work/haswell-wsl/2's abandoned increment hhhhhhhhhhhh)")),
        "{fx:?}"
    );

    // Still in the union (rebased, redeployed, landed intact): nothing is
    // reverted, so nothing is said.
    let (asked, fx, _) = run_with(p.clone(), "kept");
    assert_eq!(asked.len(), 1);
    assert!(fx.is_empty(), "{fx:?}");

    // A pending increment of a branch origin has no tip of: in flight
    // while its first push is on its way, caught up once the branch is
    // gone with its subagent worktree and the union lacks the increment.
    let sub = "work/haswell-wsl/2-agent-x";
    let first = doc(OLD, OTHER, Some((sub, None)), &[], T0);
    let mut p = params(&["chikuwa"], &["chikuwa"], (false, false), &[("chikuwa", Some(first))]);
    p.cx = cx(&[(BRANCH, &b)]);
    p.cx.listed.insert(sub.into());
    let (asked, _, out) = run_with(p.clone(), "kept");
    assert_eq!(asked.len(), 1);
    assert!(out.unwrap_err().contains("Re-run once that deploy ends"));
    // Deployed from another machine: no checkout here to look at.
    let elsewhere = doc(OLD, ("chikuwa", "/var/lib/homelab"), Some((sub, None)), &[], T0);
    let mut q = p.clone();
    q.provenances.insert("chikuwa".into(), elsewhere);
    let (asked, _, _) = run_with(q, "kept");
    assert!(matches!(&asked[0], Query::Fate { checkout: None, .. }), "{asked:?}");
    let (asked, fx, out) = run_with(p.clone(), "abandoned");
    assert_eq!(asked.len(), 1, "one fate per tip: {asked:?}");
    assert_eq!(out.unwrap().plan, ["chikuwa"]);
    assert_eq!(fx[0], Effect::Print(format!("  chikuwa: will switch (catch-up: runs {sub}'s increment deployed by haswell-wsl:/home/blu/projects/homelab2 (pid 4242), the branch gone since; reverting {sub}'s abandoned increment hhhhhhhhhhhh)")));
    p.reached.clear();
    let (_, _, out) = run_with(p, "abandoned");
    assert_eq!(out.unwrap().plan, ["chikuwa"]);

    // This checkout's own deploy, abandoned here since.
    let mine = doc(OLD, ME, Some((BRANCH, Some(&b))), &[], T0);
    let mut p = params(&["chikuwa"], &["chikuwa"], (false, false), &[("chikuwa", Some(mine))]);
    p.cx = cx(&[(BRANCH, &b)]);
    let (asked, fx, _) = run_with(p, "abandoned");
    assert_eq!(asked.len(), 1);
    assert!(
        matches!(&fx[0], Effect::Print(l) if l.starts_with("  chikuwa: will switch (this-branch: over this checkout's deploy of 13:46; reverting")),
        "{fx:?}"
    );

    // A refused or left-alone target, and one whose provenance tips origin
    // still has, asks nothing.
    let in_flight = doc(OLD, OTHER, Some((BRANCH, Some(&b))), &[], T0);
    let mut p = params(&["chikuwa"], &["chikuwa"], (false, false), &[("chikuwa", Some(in_flight))]);
    p.cx = cx(&[(BRANCH, &b)]);
    let (asked, _, out) = run_with(p.clone(), "abandoned");
    assert!(out.is_err() && asked.is_empty());
    p.reached.clear();
    let (asked, _, out) = run_with(p, "abandoned");
    assert!(out.is_ok() && asked.is_empty());
    let pushed = doc(OLD, OTHER, None, &[], T0);
    let mut p = params(&["chikuwa"], &["chikuwa"], (false, false), &[("chikuwa", Some(pushed))]);
    p.cx = cx(&[(BRANCH, &"h".repeat(40))]);
    let (asked, fx, _) = run_with(p, "abandoned");
    assert!(asked.is_empty());
    assert!(fx.is_empty(), "{fx:?}");
}

/// A target of a lane of its own running an increment its lane's union
/// lacks though the deploy's holds it: refused, left alone when this
/// checkout's work does not reach it; one both unions lack is reverted aloud.
#[test]
fn refuses_a_lane_short_of_what_its_target_runs() {
    let b = base();
    let (u, v) = ("u".repeat(40), "v".repeat(40));
    let pushed = doc(OLD, OTHER, None, &[], T0);
    let mut p =
        params(&["chikuwa", "choko"], &["chikuwa", "choko"], (false, false), &[("chikuwa", Some(pushed.clone())), ("choko", Some(pushed))]);
    p.cx = cx(&[(BRANCH, &b)]);
    p.unions.insert("chikuwa".into(), v.clone());
    let fated = |p: Params, full: &'static str, lane: &'static str| {
        let u = u.clone();
        drive(Replay::new(p, program), 64, move |q| match q {
            Query::Fate { union, .. } => Reply::Text(Some(if *union == u { full } else { lane }.into())),
            q => panic!("drift asked {q:?}"),
        })
    };
    let by_union = |p: Params, lane: &'static str| fated(p, "kept", lane);
    let (_, fx, out) = by_union(p.clone(), "abandoned");
    let msg = out.unwrap_err();
    assert!(
        msg.starts_with("nothing switched or committed: chikuwa runs work this union holds that a lane cut would revert")
            && msg.contains("Redeploy that branch from its checkout"),
        "{msg}"
    );
    assert!(
        matches!(&fx[0], Effect::Print(l) if l.starts_with("  chikuwa: refused:") && l.contains(&format!("its lane would revert {BRANCH}'s hhhhhhhhhhhh, which this union does not abandon"))),
        "{fx:?}"
    );
    p.reached.remove("chikuwa");
    let (_, fx, out) = by_union(p.clone(), "abandoned");
    let out = out.unwrap();
    assert_eq!(out.plan, ["choko"]);
    assert_eq!(out.drift["chikuwa"].0, Kind::LeftAlone);
    assert!(matches!(&fx[0], Effect::Print(l) if l.starts_with("  chikuwa: left alone:")), "{fx:?}");
    // Kept by its lane too: switched.
    let (_, _, out) = by_union(p.clone(), "kept");
    assert_eq!(out.unwrap().plan, ["chikuwa", "choko"]);
    // Conflicting with the deploy's union (or never fetched): not abandoned
    // by it either, so refused all the same, and said so.
    let mut q = p.clone();
    q.reached.insert("chikuwa".into());
    let (_, fx, out) = fated(q, "unknown", "abandoned");
    assert!(out.is_err());
    assert!(matches!(&fx[0], Effect::Print(l) if l.contains("hhhhhhhhhhhh (conflicting with this union)")), "{fx:?}");
    // Lacked by both: abandoned, reverted aloud.
    let (_, fx, out) = run_with(p, "abandoned");
    assert_eq!(out.unwrap().plan, ["chikuwa", "choko"]);
    assert!(matches!(&fx[0], Effect::Print(l) if l.contains(&format!("reverting {BRANCH}'s abandoned increment"))), "{fx:?}");
}

#[test]
fn reports_the_plan() {
    let b = base();
    let in_flight = doc(OLD, OTHER, Some((BRANCH, Some(&b))), &[], T0);
    let p = params(
        &["chikuwa", "choko", "side1"],
        &["choko", "side1"],
        (false, true),
        &[("choko", None), ("chikuwa", None), ("side1", Some(in_flight.clone()))],
    );
    let (fx, out) = run(p.clone());
    let msg = out.unwrap_err();
    assert!(msg.starts_with("nothing switched or committed: side1 runs another"), "{msg}");
    assert_eq!(fx[1], Effect::Print("  side1: refused: runs an increment of work/haswell-wsl/2 deployed by haswell-wsl:/home/blu/projects/homelab2 (pid 4242) at 13:46 whose push has not landed (origin/work/haswell-wsl/2 is still at aaaaaaaaaaaa)".into()));
    assert_eq!(fx[0], Effect::Print("  choko: will switch".into()));
    assert_eq!(fx[2], Effect::Print("  chikuwa: differs but excluded by the target filter".into()));
    assert_eq!(fx.len(), 3);
    // The announced increment of a deploy found dead: refused still, the
    // refusal naming the deploy and the clear that ends it.
    let mut q = p.clone();
    q.provenances.insert("side1".into(), doc_ann(OLD, OTHER, Some((BRANCH, Some(&b))), Some("p"), &[], T0));
    q.cx.in_flight.insert(BRANCH.into(), "q".into());
    q.cx.dead.insert(BRANCH.into());
    let (fx, out) = run(q);
    let msg = out.unwrap_err();
    assert!(msg.contains(&format!("The deploy of {BRANCH} looks dead")) && !msg.contains("Re-run once"), "{msg}");
    assert!(
        matches!(&fx[1], Effect::Print(l) if l.starts_with("  side1: refused: ") && l.ends_with("that deploy looks dead, its announcement no longer renewed")),
        "{fx:?}"
    );

    let p = params(
        &["chikuwa", "choko", "side1"],
        &["chikuwa", "choko", "side1"],
        (true, false),
        &[("choko", None), ("side1", Some(in_flight.clone()))],
    );
    let (fx, out) = run(p);
    let out = out.unwrap();
    assert_eq!(out.plan, ["choko", "side1"]);
    assert_eq!(out.affected, ["choko", "side1"]);
    assert_eq!(fx[0], Effect::Print("  chikuwa: up to date".into()));
    assert!(matches!(&fx[2], Effect::Print(l) if l.starts_with("  side1: will switch, reverting it: runs an increment")), "{fx:?}");
    assert_eq!(fx.len(), 3);

    // The in-flight target is outside this checkout's work: left alone, the
    // rest switched.
    let mut p = params(
        &["chikuwa", "choko", "side1"],
        &["chikuwa", "choko", "side1"],
        (false, false),
        &[("choko", None), ("side1", Some(in_flight.clone()))],
    );
    p.reached = ["chikuwa".to_string(), "choko".to_string()].into_iter().collect();
    let (fx, out) = run(p.clone());
    let out = out.unwrap();
    assert_eq!(out.plan, ["choko"]);
    assert_eq!(out.affected, ["choko", "side1"]);
    assert_eq!(out.drift["side1"].0, Kind::LeftAlone);
    assert!(
        matches!(&fx[2], Effect::Print(l) if l.starts_with("  side1: left alone: runs an increment") && l.ends_with("this checkout's work does not reach it")),
        "{fx:?}"
    );
    assert_eq!(fx[1], Effect::Print("  choko: will switch".into()));

    // An unnamed --evict leaves it alone too; one naming the targets takes it over.
    p.evict = true;
    let (_, out) = run(p.clone());
    assert_eq!(out.unwrap().drift["side1"].0, Kind::LeftAlone);
    p.named = true;
    let (_, out) = run(p.clone());
    let out = out.unwrap();
    assert_eq!(out.drift["side1"].0, Kind::Overridden);
    assert_eq!(out.plan, ["choko", "side1"]);

    // Named or not, a --evict never takes over a target outside the filter.
    p.candidates = vec!["choko".into()];
    let (fx, out) = run(p);
    assert_eq!(out.unwrap().plan, ["choko"]);
    assert!(fx.contains(&Effect::Print("  side1: differs but excluded by the target filter".into())), "{fx:?}");
}

fn arb_name() -> impl Strategy<Value = String> {
    prop::sample::select(vec!["main", BRANCH, "work/haswell-wsl/3", "work/chikuwa/1", "work/M3-Air/9", "x"]).prop_map(str::to_string)
}

fn arb_top() -> impl Strategy<Value = String> {
    prop::sample::select(vec![NEW, OLD, "/nix/store/other"]).prop_map(str::to_string)
}

fn arb_provenance() -> impl Strategy<Value = Option<String>> {
    prop_oneof![
        Just(None),
        any::<String>().prop_map(Some),
        (
            arb_top(),
            any::<bool>(),
            proptest::option::of((arb_name(), proptest::option::of(prop::sample::select(vec!["a", "b"])))),
            proptest::option::of(prop::sample::select(vec!["p", "q"])),
            prop::collection::vec(arb_name(), 0..3),
            0.0..1e7f64,
        )
            .prop_map(|(top, mine, pending, announce, others, at)| {
                let others: Vec<&str> = others.iter().map(String::as_str).collect();
                Some(doc_ann(
                    &top,
                    if mine { ME } else { OTHER },
                    pending.as_ref().map(|(b, base)| (b.as_str(), *base)),
                    announce,
                    &others,
                    at,
                ))
            }),
    ]
}

const TARGETS: [&str; 5] = ["chikuwa", "choko", "haswell-wsl", "side1", "side6"];

fn arb_params() -> impl Strategy<Value = Params> {
    let target = || prop::sample::select(TARGETS.to_vec()).prop_map(str::to_string);
    (
        prop::collection::btree_set(target(), 0..5),
        prop::collection::btree_set(target(), 0..5),
        (any::<bool>(), any::<bool>()),
        prop::collection::btree_set(target(), 0..5),
        prop::collection::vec((proptest::option::of(arb_top()), arb_top(), arb_provenance()), 5),
        prop::collection::btree_map(arb_name(), prop::sample::select(vec!["a", "b"]).prop_map(str::to_string), 0..4),
        prop::collection::btree_map(arb_name(), prop::sample::select(vec!["p", "q"]).prop_map(str::to_string), 0..3),
        prop::collection::btree_set(arb_name(), 0..3),
        prop::collection::btree_map(target(), prop::sample::select(vec!["u", "v"]).prop_map(|u| u.repeat(40)), 0..3),
    )
        .prop_map(|(targets, cands, (evict, named), reached, facts, tips, in_flight, dead, unions)| {
            let targets: Vec<String> = targets.into_iter().collect();
            let mut p = Params {
                cx: Context { tips, in_flight, dead, ..cx(&[]) },
                union: "u".repeat(40),
                unions,
                candidates: cands.into_iter().filter(|c| targets.contains(c)).collect(),
                targets: targets.clone(),
                evict,
                named,
                reached,
                running: BTreeMap::new(),
                built: BTreeMap::new(),
                provenances: BTreeMap::new(),
            };
            for (h, (running, built, provenance)) in targets.iter().zip(facts) {
                if running.is_some() {
                    p.built.insert(h.clone(), built);
                }
                p.running.insert(h.clone(), running);
                if let Some(l) = provenance {
                    p.provenances.insert(h.clone(), l);
                }
            }
            p
        })
}

proptest! {
    #![proptest_config(ProptestConfig { cases: 4000, failure_persistence: None, ..ProptestConfig::default() })]

    #[test]
    fn parse_never_panics(text in any::<String>()) {
        let _ = parse(&text);
    }

    /// The verdicts follow from the provenance, and only refusals are
    /// demoted by a cleared announcement or --evict.
    #[test]
    fn verdicts(text in arb_provenance(), running in arb_top(), p in arb_params()) {
        let prov = text.as_deref().and_then(parse);
        let (kind, why) = classify(prov.as_ref(), &running, &p.cx);
        prop_assert_eq!(demote(kind, why.clone(), false, true), (kind, why.clone()));
        let (over, _) = demote(kind, why.clone(), true, true);
        let (alone, _) = demote(kind, why.clone(), false, false);
        let (over_alone, _) = demote(kind, why, true, false);
        prop_assert_eq!(over_alone, over);
        if kind.refused() {
            prop_assert_eq!(alone, Kind::LeftAlone);
        } else {
            prop_assert_eq!(alone, kind);
        }
        prop_assert_ne!(kind, Kind::LeftAlone);
        let tracked = prov.as_ref().filter(|l| l.toplevel == running);
        prop_assert_eq!(kind == Kind::Untracked, tracked.is_none());
        if let Some(l) = tracked {
            let mine = (l.machine.as_str(), l.checkout.as_str()) == ME;
            prop_assert_eq!(kind == Kind::ThisBranch, mine);
            let unlisted = l.branches.iter().any(|b| !p.cx.listed.contains(b));
            if kind == Kind::Unlisted { prop_assert!(unlisted); }
            if !mine && unlisted { prop_assert!(matches!(kind, Kind::Unlisted | Kind::Abandoned)); }
            // An announced increment is judged by its branch's announcement
            // alone: uncleared, in flight (dead or not); cleared, abandoned.
            // One without is in flight until its push lands or a --evict.
            let announced_live = l.announce_key().is_some_and(|k| p.cx.in_flight.contains_key(k));
            if kind == Kind::InFlight {
                let (b, base) = l.pending.clone().unwrap();
                prop_assert_eq!(p.cx.tips.get(&b), base.as_ref());
                prop_assert!(l.announce.is_none() || announced_live);
            }
            if kind == Kind::Abandoned {
                prop_assert!(l.announce.is_some() && !announced_live);
            }
        }
        if kind.refused() {
            prop_assert_eq!(over, Kind::Overridden);
        } else {
            prop_assert_eq!(over, kind);
        }
    }

    /// A --evict never refuses: a refusal needs a reached target, which it
    /// takes over.  The plan is the drifting candidates not left alone, in
    /// switch order.
    #[test]
    fn plans(p in arb_params(), fate in prop::sample::select(vec!["kept", "abandoned"])) {
        let (_, fx, out) = run_with(p.clone(), fate);
        let affected: Vec<String> = by_name(&p.targets).into_iter()
            .filter(|h| matches!((p.running.get(h), p.built.get(h)), (Some(Some(r)), Some(b)) if r != b))
            .collect();
        if p.evict { prop_assert!(out.is_ok(), "{:?}", out); }
        if let Ok(o) = &out {
            prop_assert_eq!(&o.affected, &affected);
            prop_assert!(o.drift.values().all(|(k, _)| !k.refused()));
            let plan: Vec<&String> = affected.iter().filter(|h| o.drift.get(*h).is_some_and(|(k, _)| *k != Kind::LeftAlone)).collect();
            prop_assert_eq!(o.plan.iter().collect::<Vec<_>>(), plan);
        }
        // One report line per candidate and per excluded drifting target,
        // none for a switch over contained work that reverts nothing.
        let printed = fx.iter().filter(|e| matches!(e, Effect::Print(_))).count();
        let lines = p.candidates.len() + affected.iter().filter(|h| !p.candidates.contains(h)).count();
        match &out {
            Ok(o) => {
                let routine = o.drift.values()
                    .filter(|(k, why)| matches!(k, Kind::ThisBranch | Kind::CatchUp) && !why.contains("; reverting "))
                    .count();
                prop_assert_eq!(printed, lines - routine);
            }
            Err(_) => prop_assert!(printed <= lines),
        }
        prop_assert!(!fx.iter().any(|e| matches!(e, Effect::Warn(_))));
    }
}
