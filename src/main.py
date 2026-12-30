"""Orchestrator: discover Greenhouse jobs -> prioritise by freshness -> fill with
AI -> (optionally) submit -> log to Excel.

Usage:
    python -m src.main            # normal run (respects auto_submit in settings.yaml)
    python -m src.main --once URL # apply to a single Greenhouse job URL (testing)
    python -m src.main --discover-only   # just print matched jobs, newest first
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timezone

from .apply import GreenhouseApplier, applier_for
from .config import load_config
from .discover import Job, discover, discover_all, fetch_job, fetch_posting
from .excel_log import log_application
from .job_filter import JobFilter
from .llm import LLM
from .match import rank_jobs
from .resume import parse_resume
from .tracker import UNKNOWN_TITLE, Tracker, has_title, role_key


def select_to_apply(jobs: list[Job], cfg) -> list[Job]:
    """Order the candidates for the apply loop. Default 'match': best resume-fit
    first, then most-recent (so the per-run cap applies to the TOP matches, not
    just whatever's newest). 'recent' keeps pure newest-first."""
    rank_by = str(cfg.settings.get("selection", {}).get("rank_by", "match")).lower()
    if rank_by == "recent":
        return jobs
    ranked = rank_jobs(jobs, cfg.profile)
    return [j for _, j in ranked]


def terminal_ask(question: str, options, company: str, role: str):
    """Ask the user for an unknown answer in the terminal (CLI runs). Returns the
    typed answer (saved to learned_answers.json by the applier), or None to skip
    and let the bot fall back to a safe default. No-ops on a non-interactive run."""
    if not sys.stdin.isatty():
        return None
    print(f"\n  ❓ I don't have an answer for this {company} question:")
    print(f"       \"{question}\"")
    if options:
        print(f"       Options: {' | '.join(str(o) for o in options[:12])}")
    try:
        ans = input("       Your answer (Enter to skip & let it guess): ").strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if ans:
        print("       ✓ Saved — I'll reuse this answer next time.")
    return ans or None


def answer_pending_cli(cfg) -> int:
    """Answer the unknown questions captured during unattended runs. Each answer is
    saved to learned_answers.json (company-templated) so it's reused automatically
    for every future occurrence. Run in a terminal to answer; otherwise it just
    lists what's waiting."""
    from .pending import PendingQuestions
    from .learned import LearnedAnswers

    pending = PendingQuestions(cfg.root / "config" / "pending_questions.json")
    learned = LearnedAnswers(cfg.root / "config" / "learned_answers.json")
    items = pending.list()
    if not items:
        print("✅ No pending questions — nothing to answer.")
        return 0

    if not sys.stdin.isatty():
        # Non-interactive (cron/pipe): can't prompt, so just show what's queued.
        print(f"📋 {len(items)} pending question(s) — run in a terminal to answer:\n")
        for it in items:
            print(f"  ❓ {it.get('question','')}")
            if it.get("options"):
                print(f"     options: {' | '.join(str(o) for o in it['options'][:12])}")
            cos = it.get("companies") or []
            print(f"     seen {it.get('seen', 1)}×"
                  + (f" · e.g. {', '.join(cos[:5])}" if cos else ""))
        print("\n   To answer them: run `python -m src.main --answer-pending` in a terminal.")
        return 0

    print(f"📝 {len(items)} unknown question(s) captured during unattended runs.")
    print("   Type an answer to teach the bot (saved + reused everywhere).")
    print("   Enter = skip this one · Ctrl+C = stop and keep the rest.\n")
    answered = 0
    try:
        for it in items:
            q = it.get("question", "")
            cos = it.get("companies") or []
            print(f"❓ {q}")
            if it.get("options"):
                print(f"   Options: {' | '.join(str(o) for o in it['options'][:12])}")
            if cos:
                more = "…" if len(cos) > 5 else ""
                print(f"   (asked by {', '.join(cos[:5])}{more}, seen {it.get('seen', 1)}×)")
            try:
                resp = input("   Your answer (Enter to skip): ").strip()
            except EOFError:
                break
            if resp:
                learned.save(q, resp, cos[0] if cos else "")
                pending.remove(it.get("match", ""))
                answered += 1
                print("   ✓ Saved — I'll reuse this answer.\n")
            else:
                print("   · skipped\n")
    except KeyboardInterrupt:
        print("\n⏹  Stopped — remaining questions kept for next time.")
    print(f"\nDone. Answered {answered} of {len(items)}. {len(pending)} still pending.")
    return 0


def build_context(cfg, resume_text: str) -> str:
    about = cfg.profile.get("about_me", "")
    name = f"{cfg.profile.get('first_name','')} {cfg.profile.get('last_name','')}".strip()
    structured = _render_resume(cfg.profile.get("resume", {}))
    return (f"Candidate name: {name}\nAbout:\n{about}\n\n"
            f"{structured}\nResume (parsed from PDF):\n{resume_text}")


def _render_resume(r: dict) -> str:
    """Flatten the structured resume in profile.yaml into clean LLM context."""
    if not r:
        return ""
    out = ["=== STRUCTURED RESUME ==="]
    if r.get("summary"):
        out.append(f"Summary: {r['summary'].strip()}")
    if r.get("experience"):
        out.append("\nExperience:")
        for e in r["experience"]:
            out.append(f"- {e.get('title','')} — {e.get('company','')} "
                       f"({e.get('start','')}–{e.get('end','')})")
            out.extend(f"    • {h}" for h in e.get("highlights", []))
    if r.get("education"):
        out.append("\nEducation:")
        for e in r["education"]:
            out.append(f"- {e.get('degree','')} in {e.get('field','')}, "
                       f"{e.get('school','')}")
    if r.get("certifications"):
        out.append("\nCertifications: " + "; ".join(r["certifications"]))
    skills = r.get("skills", {})
    if skills:
        flat = [s for v in skills.values() for s in (v if isinstance(v, list) else [v])]
        out.append("Skills: " + ", ".join(flat))
    return "\n".join(out)


def _posting_job(ats: str, company: str, job_id: str, url: str, apply_url: str,
                 known_title: str, known_company: str) -> Job:
    """A Lever/Ashby job from its URL. The title goes into answer text and the
    duplicate check, so look up the real one unless we already recorded it."""
    found = None if has_title(known_title) else fetch_posting(ats, company, job_id)
    return Job(company=company, job_id=job_id,
               title=known_title if has_title(known_title) else (found.title if found else UNKNOWN_TITLE),
               location=found.location if found else "", url=url,
               description=found.description if found else "",
               company_name=known_company or (found.company_name if found else company),
               apply_url=apply_url, ats=ats)


def _split_job_url(url: str) -> tuple[str, str, str]:
    """(ats, board token, job id) from a posting URL."""
    parts = [p for p in url.split("?")[0].rstrip("/").split("/") if p]
    for host, ats in (("jobs.ashbyhq.com", "ashby"), ("jobs.lever.co", "lever")):
        if host in url:
            i = parts.index(host) if host in parts else 1
            return (ats, parts[i + 1] if len(parts) > i + 1 else "unknown",
                    parts[i + 2] if len(parts) > i + 2 else parts[-1])
    # Parse around the ".../<token>/jobs/<id>" segment (works for job-boards.* and boards.*).
    token, job_id = "unknown", parts[-1]
    if "jobs" in parts:
        i = parts.index("jobs")
        job_id = parts[i + 1] if i + 1 < len(parts) else parts[-1]
        token = parts[i - 1] if i >= 1 else "unknown"
    return "greenhouse", token, job_id


def skipped_by_filter(tracker, job, job_filter) -> bool:
    """Record and report a job the job filter rules out."""
    why = job_filter.reason(job, fetch=(lambda: fetch_job(job.company, job.job_id)) if job.ats == "greenhouse" else None)
    if why:
        tracker.record(job, "skipped_defense", why)
        print(f"  · skip ({why}): {job.company_name or job.company} — {job.title}")
    return bool(why)


def job_key_from_url(url: str) -> str:
    """The tracker's key for this posting (same as Job.key)."""
    ats, token, job_id = _split_job_url(url)
    return Job(company=token, job_id=job_id, title="", location="", url=url, ats=ats).key


def apply_once(tracker: Tracker, job: Job, run, within_days: int = 15, force: bool = False):
    """Apply to `job` with `run()` -> (status, detail) and record the result.
    None if it was skipped: another window is on it, or it was just finished
    there. force: you named this job yourself, so past results don't block it."""
    if not tracker.claim(job):
        print(f"  · skip (being applied to in another window): {job.company_name or job.company} — {job.title}")
        return None
    try:
        if not force and (tracker.already_handled(job.key)
                          or tracker.role_done(job.company, job.title, within_days=within_days)):
            print(f"  · skip (just applied in another window): {job.company_name or job.company} — {job.title}")
            return None
        status, detail = run()
        tracker.record(job, status, detail)
        return status, detail
    finally:
        tracker.release(job)


def single_job_from_url(url: str, known_title: str = "", known_company: str = "") -> Job:
    ats, token, job_id = _split_job_url(url)
    clean = url.split("?")[0].rstrip("/")
    if ats != "greenhouse":
        page = {"ashby": "/application", "lever": "/apply"}[ats]
        return _posting_job(ats, token, job_id, url, clean if clean.endswith(page) else clean + page,
                            known_title, known_company)
    if token != "unknown":
        full = fetch_job(token, job_id)   # real title/description -> better tailored answers
        if full:
            return full
    canonical = f"https://job-boards.greenhouse.io/{token}/jobs/{job_id}" if token != "unknown" else url
    return Job(company=token, job_id=job_id,
               title=known_title if has_title(known_title) else UNKNOWN_TITLE, location="",
               url=url, company_name=known_company or token, apply_url=canonical)


# --------------------------------------------------------------------- freshness
from .discover import age_hours as _job_age_hours


def _age_hours(job: Job, now: datetime) -> float:
    # Freshness by the more recent of first_published / updated_at (a refreshed
    # listing counts as fresh — matches what job sites show as "posted today").
    return _job_age_hours(job, use_updated=True)


def _age_label(job: Job) -> str:
    h = _age_hours(job, datetime.now(timezone.utc))
    if h == float("inf"):
        return "(undated)"
    if h < 1:
        return f"({int(h * 60)}m ago)"
    if h < 48:
        return f"({h:.1f}h ago)"
    return f"({h / 24:.1f}d ago)"


def prioritize(jobs: list[Job], fresh_cfg: dict) -> list[Job]:
    now = datetime.now(timezone.utc)
    aged = [(_age_hours(j, now), j) for j in jobs]

    max_age = fresh_cfg.get("max_age_hours")
    if max_age:
        before = len(aged)
        aged = [(a, j) for a, j in aged if a <= max_age]
        if before - len(aged):
            print(f"  Skipped {before - len(aged)} listing(s) older than {max_age}h.")

    if fresh_cfg.get("prioritize_newest_first", True):
        aged.sort(key=lambda t: t[0])

    tiers = fresh_cfg.get("tier_hours") or [3, 24]
    lo, parts = 0, []
    for hi in tiers:
        n = sum(1 for a, _ in aged if (a <= hi if lo == 0 else lo < a <= hi))
        parts.append(f"≤{hi}h: {n}")
        lo = hi
    older = sum(1 for a, _ in aged if a != float("inf") and a > tiers[-1])
    undated = sum(1 for a, _ in aged if a == float("inf"))
    parts.append(f">{tiers[-1]}h: {older}")
    if undated:
        parts.append(f"undated: {undated}")
    if aged:
        print("  Freshness: " + " | ".join(parts) + "  (applying newest-first)")
    return [j for _, j in aged]


def fresh_jobs(all_jobs: list[Job], fresh_cfg: dict, tracker: Tracker) -> tuple[list[Job], bool]:
    """Unhandled jobs in the freshness window, newest first. When that's empty,
    fall back to the last-24h backlog (anything not yet truly applied to) so a
    run still has something to work on. Returns (jobs, used_backlog)."""
    _dedup_days = int(fresh_cfg.get("dedup_window_days", 15) or 0)
    roles = tracker.applied_roles(within_days=_dedup_days)  # same company+title, last N days
    def keep(j):
        return (not tracker.already_handled(j.key)
                and role_key(j.company, j.title) not in roles)
    jobs = [j for j in prioritize(all_jobs, fresh_cfg) if keep(j)]
    if jobs or not fresh_cfg.get("fallback_to_last_24h", True):
        return jobs, False
    fb = dict(fresh_cfg)
    fb["max_age_hours"] = max(24, int(fresh_cfg.get("max_age_hours") or 0))
    jobs = [j for j in prioritize(all_jobs, fb) if keep(j)]
    return jobs, bool(jobs)


def _print_job(job, icon: str = "📋") -> None:
    """Show an ACTUAL position (title/company/location/date/link) — not a board name."""
    print(f"  {icon} {job.company_name or job.company} — {job.title}")
    print(f"       📍 {job.location or 'Location N/A'}   ·   🕒 posted {_age_label(job)}")
    print(f"       🔗 {job.url}")


def watch_loop(cfg, llm, interval_min: int) -> None:
    """Live mode: poll boards every interval_min minutes; apply to NEW postings only.
    The freshness `max_age_hours` cutoff keeps it focused on just-posted jobs, and the
    SQLite tracker guarantees nothing is applied to twice across cycles."""
    tracker = Tracker(cfg.root / "applied.sqlite3", retry_dry_run=cfg.auto_submit)
    excel_path = cfg.root / "applications.xlsx"
    max_age = cfg.settings.get("freshness", {}).get("max_age_hours")
    cap = int(cfg.settings.get("max_applications_per_run", 15))
    delay = int(cfg.settings.get("delay_between_applications_seconds", 45))
    browser = "Chrome" if cfg.browser_channel else "Chromium"
    nboards = len(cfg.boards) + len(cfg.lever_boards) + len(cfg.ashby_boards)
    print(f"\n👁  LIVE WATCH — polling {nboards} boards (Greenhouse + Lever + Ashby) "
          f"every {interval_min} min for NEW software posts (newer than {max_age}h).")
    print(f"    Browser: {browser} ({'visible' if not cfg.headless else 'headless'}) | "
          f"auto-submit: {cfg.auto_submit}.  Press Ctrl+C to stop.\n")
    cycle = 0
    try:
        while True:
            cycle += 1
            stamp = datetime.now().strftime("%H:%M:%S")
            window = max(24.0, float(max_age or 0))  # cover the 24h-backlog fallback
            fresh, used_backlog = fresh_jobs(
                discover_all(cfg, max_age_hours=window),
                cfg.settings.get("freshness", {}), tracker)
            if not fresh:
                print(f"[{stamp} · cycle {cycle}] no new positions yet — next check in {interval_min}m")
            else:
                if used_backlog:
                    print(f"\n[{stamp}] no brand-new posts — applying to the last-24h "
                          f"backlog: {len(fresh)} position(s)\n")
                else:
                    print(f"\n[{stamp}] 🆕 {len(fresh)} NEW position(s) just posted:\n")
                for job in fresh:
                    _print_job(job, icon="🆕")
                print()
                fresh = select_to_apply(fresh, cfg)  # best resume-fit first
                if cap < len(fresh):
                    print(f"   → applying to the top {cap} best-matching of {len(fresh)} "
                          "this cycle.\n")
                job_filter = JobFilter(cfg)
                handled = 0  # same per-run cap + human-ish delay as one-off runs
                for job in fresh:
                    if handled >= cap:
                        print(f"   Reached per-cycle cap ({cap}); the rest will be "
                              "picked up next cycle.")
                        break
                    if llm.relevance_filter and not llm.is_relevant(job.title, job.description):
                        tracker.record(job, "skipped_irrelevant", "relevance gate")
                        print(f"   ⏭  Skipping (not a software role): {job.title}")
                        continue
                    if skipped_by_filter(tracker, job, job_filter):
                        continue
                    print(f"   🌐 Opening in Chrome & applying [{job.ats}] → {job.company_name} — {job.title}")
                    done = apply_once(
                        tracker, job, lambda: applier_for(job, cfg, llm, ask_fn=terminal_ask).apply(job),
                        within_days=int(cfg.settings.get("dedup_window_days", 15) or 0))
                    if done is None:
                        continue
                    status, detail = done
                    log_application(excel_path, job, status, datetime.now(), detail)
                    print(f"   ✓ [{status}] {job.title}\n")
                    if status in ("submitted", "submitted_unconfirmed", "dry_run"):
                        handled += 1
                        time.sleep(delay)
            time.sleep(interval_min * 60)
    except KeyboardInterrupt:
        print("\n👋 Watch stopped.")
    finally:
        tracker.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="AI Greenhouse auto-applier (Puter-powered)")
    ap.add_argument("--once", metavar="URL", help="apply to one Greenhouse job URL and exit")
    ap.add_argument("--discover-only", action="store_true", help="list matched jobs, don't apply")
    ap.add_argument("--watch", type=int, metavar="MIN", nargs="?", const=-1,
                    help="LIVE mode: poll every MIN minutes for newly-posted jobs and apply "
                         "(omit MIN to use watch_interval_minutes from settings)")
    ap.add_argument("--all", action="store_true",
                    help="apply to ALL current matching positions — ignores the freshness "
                         "window AND the dedupe (use to watch a full demo run)")
    ap.add_argument("--hours", type=float, metavar="N",
                    help="only apply to positions posted in the last N hours "
                         "(e.g. --hours 1, --hours 3, --hours 24); overrides "
                         "freshness.max_age_hours for this run/watch")
    ap.add_argument("--gmail-auth", action="store_true",
                    help="one-time Google consent so the bot can read Greenhouse "
                         "security codes from your Gmail and submit unattended")
    ap.add_argument("--expand-boards", action="store_true",
                    help="discover + validate NEW company boards (keyless) and append "
                         "them to config/*_boards.txt. Common Crawl bulk-harvests "
                         "Greenhouse + Ashby; Lever grows from its seed list only")
    ap.add_argument("--no-cc", action="store_true",
                    help="with --expand-boards: skip the Common Crawl bulk harvest")
    ap.add_argument("--search", action="store_true",
                    help="with --expand-boards: ALSO try a real-browser site: search "
                         "(best-effort — search engines often block automation; may "
                         "do better in your visible Chrome)")
    ap.add_argument("--max-new", type=int, default=600, metavar="N",
                    help="with --expand-boards: cap NEW boards validated per ATS per "
                         "run (default 600; re-run to continue). Bounds runtime and "
                         "how many companies get added to each scan.")
    ap.add_argument("--answer-pending", action="store_true",
                    help="answer the unknown questions captured during unattended "
                         "runs; each answer is saved to learned_answers.json and "
                         "reused automatically for every future occurrence")
    ap.add_argument("--dashboard", type=int, metavar="PORT", nargs="?", const=8000,
                    help="serve the live applications dashboard (default port 8000)")
    args = ap.parse_args()

    cfg = load_config()
    if args.hours:
        cfg.settings.setdefault("freshness", {})["max_age_hours"] = args.hours
        print(f"⏱  Freshness window: last {args.hours:g}h (from --hours)")

    if args.gmail_auth:
        from .email_verify import EmailCodeFetcher
        return 0 if EmailCodeFetcher(cfg).run_oauth_consent() else 1

    if args.expand_boards:
        from .find_boards import expand_boards
        roles = cfg.discovery("title_keywords", []) or []
        print("🔭 Expanding boards (Greenhouse + Ashby via Common Crawl; "
              f"Common Crawl: {not args.no_cc}, browser search: {args.search})…")
        added = expand_boards(
            cfg.root,
            use_commoncrawl=not args.no_cc,
            use_search=args.search,
            headless=cfg.headless,
            channel=cfg.browser_channel,
            role_queries=[str(r).lower() for r in roles] or None,
            max_new_per_ats=args.max_new,
        )
        print(f"\n✅ Added {added} newly-validated board(s) this run. "
              "Re-run --expand-boards to harvest more (known tokens are remembered).")
        return 0

    if args.answer_pending:
        return answer_pending_cli(cfg)

    if args.dashboard is not None:
        from .dashboard import serve
        llm = LLM(cfg)
        llm.set_context(build_context(cfg, parse_resume(cfg.resume_path)))
        serve(cfg, llm, port=args.dashboard)
        return 0

    # --- preflight ------------------------------------------------------------
    if not args.discover_only and cfg.llm("use_puter", True) and not cfg.puter_token:
        print("ERROR: PUTER_TOKEN missing. Copy .env.example to .env and add your token,")
        print("       or set use_puter: false in config/settings.yaml to run without it.")
        return 1
    if not cfg.profile.get("email"):
        print("WARNING: no email set in config/profile.yaml — many forms will reject submission.")

    # --- resume + LLM context -------------------------------------------------
    llm = None
    if not args.discover_only:
        resume_text = parse_resume(cfg.resume_path)
        llm = LLM(cfg)
        llm.set_context(build_context(cfg, resume_text))
        print(f"Loaded resume ({len(resume_text)} chars). Auto-submit: {cfg.auto_submit}")
        if not llm.puter_enabled:
            print("ℹ️  Puter is OFF — filling from your config + answer cache only (no AI calls).")

    # --- live watch mode ------------------------------------------------------
    if args.watch is not None:
        interval = args.watch if args.watch and args.watch > 0 else int(
            cfg.settings.get("watch_interval_minutes", 10))
        watch_loop(cfg, llm, interval)
        return 0

    # --- discover + prioritise ------------------------------------------------
    if args.once:
        jobs = [single_job_from_url(args.once)]
    else:
        nboards = len(cfg.boards) + len(cfg.lever_boards) + len(cfg.ashby_boards)
        print(f"🔎 Searching {nboards} career boards (Greenhouse + Lever + Ashby) for software roles…")
        jobs = discover_all(cfg)

    if args.discover_only:
        # "Show me the positions" view: every current match, newest first, no age cap.
        fresh_all = dict(cfg.settings.get("freshness", {}))
        fresh_all["max_age_hours"] = None
        jobs = prioritize(jobs, fresh_all)
        print(f"\n📋 {len(jobs)} matching position(s) live right now (newest first):\n")
        for j in jobs[:30]:
            _print_job(j)
        if len(jobs) > 30:
            print(f"  …and {len(jobs) - 30} more.")
        return 0

    fresh_cfg = dict(cfg.settings.get("freshness", {}))
    tracker = Tracker(cfg.root / "applied.sqlite3", retry_dry_run=cfg.auto_submit)
    used_backlog = False
    if args.all:
        fresh_cfg["max_age_hours"] = None   # demo run: consider every match, newest first
        jobs = prioritize(jobs, fresh_cfg)
    elif not args.once:                     # --once = explicit URL, skip freshness/dedupe cuts
        jobs, used_backlog = fresh_jobs(jobs, fresh_cfg, tracker)
    if not jobs:
        print("\nNo unapplied positions in the freshness window or the last-24h backlog. "
              "Widen freshness.max_age_hours in settings to see more.")
        tracker.close()
        return 0
    if used_backlog:
        print("\nℹ️  No brand-new positions — applying to the last-24h backlog instead.")
    if not args.once:
        jobs = select_to_apply(jobs, cfg)   # best resume-fit first, then recency
    cap_preview = int(cfg.settings.get("max_applications_per_run", 15))
    print(f"\n📋 {len(jobs)} match(es); applying to the top {min(cap_preview, len(jobs))} "
          "(best resume-fit, most recent):\n")
    for j in jobs[:cap_preview]:
        _print_job(j)
    print(f"\n— Opening each in {'Chrome' if cfg.browser_channel else 'Chromium'} to apply —")

    # --- apply loop -----------------------------------------------------------
    excel_path = cfg.root / "applications.xlsx"
    cap = int(cfg.settings.get("max_applications_per_run", 15))
    delay = int(cfg.settings.get("delay_between_applications_seconds", 45))
    submitted = 0
    job_filter = JobFilter(cfg)

    try:
        for job in jobs:
            if submitted >= cap:
                print(f"Reached per-run cap ({cap}). Stopping.")
                break
            if not args.once and not args.all and tracker.already_handled(job.key):
                continue
            # Same company+position applied within the dedup window (even under a
            # different job_id) → skip without opening it.
            _dd = int(cfg.settings.get("dedup_window_days", 15) or 0)
            if not args.once and not args.all and tracker.role_done(job.company, job.title, within_days=_dd):
                tracker.record(job, "skipped_cooldown", "same role applied within the dedup window")
                print(f"  · skip (already applied to this company+position in {_dd}d): "
                      f"{job.company_name or job.company} — {job.title}")
                continue

            # Relevance gate: drop keyword matches that aren't real software roles.
            if llm.relevance_filter and not args.once:
                if not llm.is_relevant(job.title, job.description):
                    tracker.record(job, "skipped_irrelevant", "relevance gate")
                    print(f"  · skip (not software-domain): {job.company_name or job.company} — {job.title}")
                    continue

            if not args.once and skipped_by_filter(tracker, job, job_filter):
                continue

            print(f"\n🌐 Opening in Chrome & applying [{job.ats}]:")
            _print_job(job, icon="→")
            done = apply_once(tracker, job, lambda: applier_for(job, cfg, llm, ask_fn=terminal_ask).apply(job),
                              within_days=_dd, force=bool(args.once or args.all))
            if done is None:
                continue
            status, detail = done
            applied_dt = datetime.now()
            log_application(excel_path, job, status, applied_dt, detail)
            print(f"   ✓ [{status}] {detail}")

            if status in ("submitted", "submitted_unconfirmed", "dry_run"):
                submitted += 1
                if submitted < cap and not args.once:
                    time.sleep(delay)
    finally:
        tracker.close()

    print(f"\nDone. Handled {submitted} application(s) this run. Log: {excel_path}")
    _notify_pending(cfg)
    return 0


def _notify_pending(cfg) -> None:
    """Tell the user if unattended runs captured unknown questions to answer."""
    from .pending import PendingQuestions
    n = len(PendingQuestions(cfg.root / "config" / "pending_questions.json"))
    if n:
        print(f"ℹ️  {n} unknown question(s) were captured (no live prompt available). "
              "Answer them with: python -m src.main --answer-pending")


if __name__ == "__main__":
    sys.exit(main())
