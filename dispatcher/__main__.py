"""CLI entrypoint: `claude-pipeline <command>`.

Commands:
  run          Start the dispatcher daemon (poll → claim → work → gate → PR).
  selftest     Verify config, Vikunja connectivity, buckets, ntree, gh.
  cleanup      Run one PR-close cleanup pass and exit.
  nightly      Run the nightly pass (ntree doctor + report) and exit.
  prepare-repo Drop worker-settings.json + CLAUDE.md template into the target repo.
  web          Serve the read-only web dashboard.
  release-owner  Show, set (--set NODE) or clear (--clear) the node that builds a release.
  release-claim  Show or clear (--clear) the `dispatched:` claim comments on a ticket.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys

from . import config as cfgmod
from . import log as logmod
from .cleanup import nightly as run_nightly
from .cleanup import process_closed_prs
from .notify import Slack
from .ntree import Ntree
from .repoprep import TEMPLATES, hook_command, render_worker_settings, stop_hook_command


def _load(env_file: str):
    cfg = cfgmod.load(env_file)
    logmod.setup(cfg.log_level)
    return cfg


def cmd_run(args) -> int:
    from .daemon import Dispatcher

    cfg = _load(args.env)
    problems = cfgmod.validate(cfg)
    if problems:
        print("Configuration problems:", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 2
    Dispatcher(cfg, args.env).run()
    return 0


def cmd_dashboard(args) -> int:
    cfg = _load(args.env)
    if args.once and args.task:
        from .db import Ledger
        from .detail import format_detail, task_detail

        print(format_detail(task_detail(cfg, Ledger(cfg.db_path), args.task)))
        return 0
    if args.once:
        from .dashboard import snapshot_text
        from .db import Ledger

        print(snapshot_text(cfg, Ledger(cfg.db_path), state=args.state))
        return 0
    from . import dashboard

    return dashboard.run(args.env)


def cmd_web(args) -> int:
    cfg = _load(args.env)
    try:
        from .web.app import serve
    except ModuleNotFoundError as e:
        print(f"The web dashboard needs its dependencies ({e.name}). Install them with:\n"
              "  uv sync --group web", file=sys.stderr)
        return 1
    print(f"dashboard on http://{cfg.dashboard_host}:{cfg.dashboard_port} (read-only)")
    return serve(cfg)


def cmd_selftest(args) -> int:
    cfg = _load(args.env)
    log = logmod.get("selftest")
    ok = True

    problems = cfgmod.validate(cfg)
    for p in problems:
        log.error("config: %s", p)
        ok = False
    if problems:
        return 2

    # Vikunja
    try:
        from .vikunja import Vikunja

        vk = Vikunja(cfg.vikunja_url, cfg.vikunja_token)
        view = vk.kanban_view_id(cfg.project_id)
        bmap = vk.bucket_map(cfg.project_id, view)
        log.info("Vikunja OK: kanban view=%s buckets=%s", view, sorted(bmap))
        for key, title in cfg.bucket_names.items():
            if title.strip().lower() not in bmap:
                log.error("missing bucket '%s' (%s)", title, key)
                ok = False
        label_id = vk.ensure_label(cfg.claude_label)
        log.info("label '%s' id=%s", cfg.claude_label, label_id)
        from .releases import target_of
        from .vikunja import stuck_dependents

        board = vk.board(cfg.project_id, view)
        tasks = {t["id"]: t for b in board for t in b.get("tasks") or []}
        for tid, blocker in stuck_dependents(board, cfg.bucket_ready, cfg.bucket_blocked, cfg.claude_label):
            target = target_of(tasks.get(tid, {}).get("description"))
            log.warning("task %s%s is in %s but waits for task %s, which is in %s: it will not "
                        "start until that one is dealt with", tid,
                        f" (release {target.release})" if target else "", cfg.bucket_ready, blocker,
                        cfg.bucket_blocked)
    except Exception as e:  # noqa: BLE001
        log.error("Vikunja check failed: %s", e)
        ok = False

    # Slack: the planner bot's token, used to post task events into planner threads
    if cfg.slack_bot_token:
        try:
            import requests

            r = requests.post("https://slack.com/api/auth.test", timeout=15,
                              headers={"Authorization": f"Bearer {cfg.slack_bot_token}"}).json()
            if r.get("ok"):
                log.info("Slack bot token OK: workspace %s, bot %s", r.get("team"), r.get("user"))
            else:
                log.error("SLACK_BOT_TOKEN rejected by Slack: %s", r.get("error"))
                ok = False
        except Exception as e:  # noqa: BLE001
            log.error("Slack check failed: %s", e)
            ok = False
    else:
        log.info("SLACK_BOT_TOKEN not set: task events go to the webhook channel only")

    # ntree + gh
    for tool in ("ntree", "gh", "claude", "git"):
        if shutil.which(tool) is None:
            log.error("missing tool on PATH: %s", tool)
            ok = False
        else:
            log.info("found %s", tool)

    # target repo readiness — files must be COMMITTED on the base branch, because
    # worktrees only contain tracked files.
    base = Ntree(cfg.repo_path, cfg.base_branch).base_ref()
    for rel in (cfg.settings_file, "CLAUDE.md"):
        cp = subprocess.run(["git", "ls-tree", "--name-only", base, "--", rel],
                            cwd=cfg.repo_path, capture_output=True, text=True)
        if rel not in cp.stdout.split():
            log.error("%s is not committed on %s — workers' worktrees won't have it "
                      "(run `prepare-repo`, then commit and push it)", rel, base)
            ok = False
    settings = cfg.repo_path / cfg.settings_file
    if settings.exists():
        cmd = hook_command(settings.read_text())
        if cmd != stop_hook_command(cfg.test_cmd):
            log.warning("Stop hook in %s does not run TEST_CMD (%s); re-run `prepare-repo` "
                        "so the worker's hook and the dispatcher's gate agree",
                        cfg.settings_file, cfg.test_cmd)
    if sys.platform.startswith("linux"):
        for tool in ("bwrap", "socat"):
            if shutil.which(tool) is None:
                log.warning("%s not found: Claude Code's sandbox needs it on Linux and the "
                            "worker settings set failIfUnavailable (apt install bubblewrap socat)",
                            tool)

    print("SELFTEST:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def cmd_cleanup(args) -> int:
    cfg = _load(args.env)
    from .daemon import Dispatcher

    d = Dispatcher(cfg)
    d.refresh_board()
    process_closed_prs(cfg, d.ledger, d.ntree, d.vk, d.buckets, d.slack)
    return 0


def cmd_nightly(args) -> int:
    cfg = _load(args.env)
    ntree = Ntree(cfg.repo_path, cfg.base_branch)
    slack = Slack(cfg.slack_webhook)
    from .db import Ledger
    from .vikunja import Vikunja

    summary = run_nightly(cfg, ntree, slack, Ledger(cfg.db_path),
                          vikunja=Vikunja(cfg.vikunja_url, cfg.vikunja_token))
    if cfg.pipeline_role == "worker" or cfg.dashboard_nodes:     # several nodes: tell the posts apart
        summary = f"node {cfg.pipeline_node}: {summary}"
    slack.nightly(summary)
    return 0


def cmd_sync(args) -> int:
    """Remove ledger rows (and workspaces/branches/logs) of tickets deleted in Vikunja."""
    from . import dashboard
    from .db import Ledger

    cfg = _load(args.env)
    print(dashboard.sync_deleted(cfg, Ledger(cfg.db_path)))
    return 0


def cmd_release_owner(args) -> int:
    """Show, set or clear the node that builds a release (the tracker's `release-owner:` comment)."""
    from . import nodes, releases
    from .vikunja import Vikunja

    cfg = _load(args.env)
    rel = args.release.upper()
    try:
        vk = Vikunja(cfg.vikunja_url, cfg.vikunja_token)
        tracker = releases.trackers(vk.board(cfg.project_id, vk.kanban_view_id(cfg.project_id))).get(rel)
        if tracker is None:
            print(f"no tracker for release {rel} on the board", file=sys.stderr)
            return 1
        if args.clear or args.set:
            if args.set:
                nodes.set_owner(vk, tracker["id"], args.set)
            else:
                print(f"cleared {nodes.clear_owner(vk, tracker['id'])} owner comment(s)")
        print(nodes.describe_owner(vk, tracker["id"]) or f"{rel} has no owner yet")
    except Exception as e:  # noqa: BLE001
        print(f"release-owner failed: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_release_claim(args) -> int:
    """Show or clear the `dispatched:` claim comments of a ticket (a workspace on a dead node)."""
    from . import nodes
    from .vikunja import Vikunja

    cfg = _load(args.env)
    tid = args.task_id
    try:
        vk = Vikunja(cfg.vikunja_url, cfg.vikunja_token)
        if args.clear:
            print(f"cleared {nodes.clear_claims(vk, tid)} claim comment(s) on task {tid}")
            return 0
        found = nodes.with_prefix(vk.comments(tid), nodes.DISPATCHED)
        if not found:
            print(f"no claim on task {tid}")
        for c in sorted(found, key=lambda c: c.get("id", 0)):
            print(f"comment {c.get('id')}: node={nodes.node_of(c)} pid={nodes.pid_of(c)} "
                  f"workspace={nodes.workspace_of(c)}")
    except Exception as e:  # noqa: BLE001
        print(f"release-claim failed: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_prepare_repo(args) -> int:
    cfg = _load(args.env)
    log = logmod.get("prepare-repo")
    dest_settings = cfg.repo_path / ".claude" / "worker-settings.json"
    dest_settings.parent.mkdir(parents=True, exist_ok=True)
    dest_settings.write_text(render_worker_settings(cfg.test_cmd))
    log.info("wrote %s", dest_settings)

    dest_claude = cfg.repo_path / "CLAUDE.md"
    if dest_claude.exists() and not args.force:
        log.warning("CLAUDE.md exists; not overwriting (use --force). Template at %s",
                    TEMPLATES / "CLAUDE.md.template")
    else:
        shutil.copyfile(TEMPLATES / "CLAUDE.md.template", dest_claude)
        log.info("wrote %s (edit it before enabling the repo)", dest_claude)
    print("Prepared. Review the two files, COMMIT them to the base branch (worktrees only\n"
          "contain tracked files), then run `claude-pipeline selftest`.")
    return 0


def cmd_tag(args) -> int:
    """One release-tag pass now (D17); --dry-run prints what it would tag and writes nothing."""
    from . import tagging
    from .db import Ledger

    cfg = _load(args.env)
    if not cfg.release_tags and not args.dry_run:
        print("RELEASE_TAGS is off; set RELEASE_TAGS=true in .env, or use --dry-run", file=sys.stderr)
        return 2
    slack = None if args.dry_run else Slack(cfg.slack_webhook)
    ledger = None if args.dry_run else Ledger(cfg.db_path)
    out = tagging.Tagger(cfg, slack=slack, ledger=ledger).run_pass(dry_run=args.dry_run)
    print(tagging.describe(out))
    return 1 if out.error else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="claude-pipeline")
    p.add_argument("--env", default=".env", help="path to env file (default: .env)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("run", help="start the dispatcher daemon").set_defaults(func=cmd_run)
    sub.add_parser("selftest", help="verify config and connectivity").set_defaults(func=cmd_selftest)
    sub.add_parser("cleanup", help="run one PR-close cleanup pass").set_defaults(func=cmd_cleanup)
    sub.add_parser("nightly", help="run the nightly maintenance pass").set_defaults(func=cmd_nightly)
    sub.add_parser("sync", help="forget tasks whose Vikunja ticket was deleted").set_defaults(func=cmd_sync)
    dash = sub.add_parser("dashboard", help="terminal control panel (status + config + controls)")
    dash.add_argument("--once", action="store_true", help="print a one-shot text status and exit (no TUI)")
    dash.add_argument("--task", type=int, default=0,
                      help="with --once: show the live detail of one task (phase, turns, cost, ...)")
    dash.add_argument("--state", default="all", choices=["all", "active", "blocked", "pr_open", "done"],
                      help="with --once: only show tasks in this state group")
    dash.set_defaults(func=cmd_dashboard)
    sub.add_parser("web", help="read-only web dashboard (DASHBOARD_HOST:DASHBOARD_PORT)").set_defaults(func=cmd_web)
    tg = sub.add_parser("tag", help="tag the newest settled commit now (RELEASE_TAGS, integration D17)")
    tg.add_argument("--dry-run", action="store_true", help="print what would be tagged; change nothing")
    tg.set_defaults(func=cmd_tag)
    ro = sub.add_parser("release-owner", help="show, set or clear the node that builds a release")
    ro.add_argument("release", help="release id, e.g. R-4")
    grp = ro.add_mutually_exclusive_group()
    grp.add_argument("--set", metavar="NODE", help="make NODE the owner (replaces the current one)")
    grp.add_argument("--clear", action="store_true", help="remove the owner; the next claimant takes it")
    ro.set_defaults(func=cmd_release_owner)
    rc = sub.add_parser("release-claim", help="show or clear the claim comments of a ticket")
    rc.add_argument("task_id", type=int, help="Vikunja task id")
    rc.add_argument("--clear", action="store_true", help="delete every claim; any node may then claim it fresh")
    rc.set_defaults(func=cmd_release_claim)
    pr = sub.add_parser("prepare-repo", help="install worker-settings.json + CLAUDE.md into target repo")
    pr.add_argument("--force", action="store_true", help="overwrite an existing CLAUDE.md")
    pr.set_defaults(func=cmd_prepare_repo)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
