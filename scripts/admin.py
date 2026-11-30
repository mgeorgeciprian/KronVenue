"""KronVenue operator tool: the white-label Brand plan of a venue, straight on the database file.

Billing is not built, so the Brand plan (venue colours, logo, custom domain, hiding the KronVenue mention; price in
kronvenue/pricing.py, BRAND_PLAN_MONTHLY_BANI) is turned on and off here by an operator, or over the owner's admin API
(superuser token, docs/ADMIN-API.md). grant and revoke are audited (source 'cli') and queue the CRM webhooks.

    python scripts/admin.py [--db PATH] list [--json]
    python scripts/admin.py [--db PATH] grant VENUE --months N --yes [--note TEXT]
    python scripts/admin.py [--db PATH] revoke VENUE --yes [--note TEXT]
    python scripts/admin.py [--db PATH] new-venue-key VENUE --yes

new-venue-key is for a venue that LOST its API key (with the key, the venue makes a new one itself, in the Dashboard):
check first that the request comes from the owner's e-mail address, then give the new key to the owner over a channel
you trust. The old key stops working at once. The key is printed once; only its hash is stored.

Platform admins, API tokens and CRM webhooks (kronvenue/admin_cli.py, docs/ADMIN-API.md): create-superuser,
create-support, list-users, disable-user, create-token, list-tokens, revoke-token, add-webhook, list-webhooks,
remove-webhook (each one that writes needs --yes).

VENUE is the venue id or the owner's email. --db defaults to $KRONVENUE_DB, else ./kronvenue.sqlite; the file must
already exist (a typo never creates an empty database). Without --yes, grant and revoke only print what they WOULD do
and exit with code 2: nothing is written. A grant extends an active plan from its last day; otherwise it starts today
(Romanian date). Revoking keeps the venue's colours, logo and domain saved; they come back with the next grant.
Exit codes: 0 done, 1 refused (unknown venue, bad input, missing database), 2 not confirmed.

Any other subcommand (show, approve ID --editor NAME, unpublish, reject, sources, enable, disable, set-terms,
takedown --yes) is handed, with the same arguments and --db, to scripts/directory_admin.py, the directory editor tool;
its exit code is returned. `list` stays the venue list here: the directory's article list is
`python scripts/directory_admin.py list`.

Adding a command: write `cmd_<name>(args, out) -> int` (its docstring's first line is the help text) and, if it takes
arguments, `args_<name>(parser)`; then add one line to COMMANDS (and to ARGUMENTS).
"""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from kronvenue import admin_auth, admin_cli, engine, pricing, whitelabel  # noqa: E402

DIRECTORY_TOOL = HERE / "directory_admin.py"


def _plan_line(state: dict) -> str:
    if state["active"]:
        return f"brand until {state['brand_until']}"
    if state["expired"]:
        return f"brand ENDED {state['brand_until']} (KronVenue look now)"
    return "basic"


def _state(s: whitelabel.PlanState) -> dict:
    return s.as_json()


def _who(venue: dict) -> str:
    return f"{venue['name'] or venue['owner_email']} ({venue['id']})"


# --------------------------------------------------------------------------- commands

def cmd_list(args, out) -> int:
    """every venue with its plan"""
    rows = whitelabel.list_venues(args.db, whitelabel.today(time.time()))
    if args.json:
        out.write(json.dumps(rows, ensure_ascii=False, indent=2) + "\n")
        return 0
    if not rows:
        out.write("No venues.\n")
        return 0
    for r in rows:
        name = r["name"] or "(no name yet)"
        site = f"/v/{r['slug']}" if r["slug"] else "no site"
        logo = ", logo" if r["has_logo"] else ""
        out.write(f"{r['id']}  {name} <{r['owner_email']}>  {r['city'] or '-'}  [{_plan_line(r)}]  {site}{logo}\n")
    out.write(f"{len(rows)} venue(s). Brand plan price: {pricing.BRAND_PLAN_MONTHLY_BANI / 100:.2f} RON / month "
              f"(plus VAT if applicable).\n")
    return 0


def cmd_grant(args, out) -> int:
    """give a venue the Brand plan for N months (extends an active plan)"""
    on = whitelabel.today(time.time())
    if not args.yes:
        months = whitelabel.check_months(args.months)   # refuse a bad number before asking for confirmation
        venue, before = whitelabel.current(args.db, args.venue, on=on)
        until = whitelabel.plan_after_grant(before, months, on)
        out.write(f"Would give {_who(venue)} the Brand plan for {months} month(s): now [{_plan_line(_state(before))}], "
                  f"after [brand until {until.isoformat()}].\n"
                  "Nothing changed. Run again with --yes to confirm.\n")
        return 2
    venue, before, after = whitelabel.grant(args.db, args.venue, args.months, on=on, note=args.note,
                                            inside=admin_cli.plan_hook("grant", args.months))
    out.write(f"Granted: {_who(venue)} [{_plan_line(_state(before))}] -> [{_plan_line(_state(after))}].\n")
    return 0


def cmd_revoke(args, out) -> int:
    """put a venue back on the Basic plan now (its brand settings stay saved)"""
    on = whitelabel.today(time.time())
    if not args.yes:
        venue, before = whitelabel.current(args.db, args.venue, on=on)
        out.write(f"Would put {_who(venue)} on the Basic plan now: [{_plan_line(_state(before))}] -> [basic]. "
                  "Colours, logo and domain stay saved.\n"
                  "Nothing changed. Run again with --yes to confirm.\n")
        return 2
    venue, before, after = whitelabel.revoke(args.db, args.venue, on=on, note=args.note,
                                             inside=admin_cli.plan_hook("revoke"))
    out.write(f"Revoked: {_who(venue)} [{_plan_line(_state(before))}] -> [{_plan_line(_state(after))}].\n")
    return 0


def cmd_new_venue_key(args, out) -> int:
    """a new API key for a venue that lost its own (the old key stops working)"""
    conn = admin_auth.open_db(args.db, write=False)
    try:
        venue = whitelabel.find_venue(conn, args.venue)
        if not args.yes:
            out.write(f"Would give {_who(venue)} a new API key: the current one stops working at once, in every tab, "
                      "phone, script and integration.\n"
                      "Check first that the request came from the owner's e-mail. Nothing changed. Run again with --yes.\n")
            return 2
        with admin_auth.transaction(conn):
            key = engine.new_venue_key(conn, venue["id"], "admin", admin_auth.iso(time.time()))
    finally:
        conn.close()
    out.write(f"New API key for {_who(venue)} (the old one no longer works):\n\n    {key}\n\n"
              "It is shown only now: give it to the owner over a channel you trust, then clear this screen. "
              "The owner can replace it in the Dashboard at any time.\n")
    return 0


# --------------------------------------------------------------------------- arguments of each command

def args_list(p: argparse.ArgumentParser) -> None:
    p.add_argument("--json", action="store_true", help="machine-readable output")


def args_grant(p: argparse.ArgumentParser) -> None:
    p.add_argument("venue", help="venue id or owner email")
    p.add_argument("--months", type=int, required=True, help=f"1 to {whitelabel.MAX_MONTHS}")
    p.add_argument("--yes", action="store_true", help="confirm: without it nothing is written")
    p.add_argument("--note", help="why (kept with the plan, never shown publicly)")


def args_revoke(p: argparse.ArgumentParser) -> None:
    p.add_argument("venue", help="venue id or owner email")
    p.add_argument("--yes", action="store_true", help="confirm: without it nothing is written")
    p.add_argument("--note", help="why (kept with the plan, never shown publicly)")


def args_new_venue_key(p: argparse.ArgumentParser) -> None:
    p.add_argument("venue", help="venue id or owner email")
    p.add_argument("--yes", action="store_true", help="confirm: without it nothing is written")


# subcommand -> function(args, out) -> exit code. Anything not in here goes to scripts/directory_admin.py.
COMMANDS = {
    "list": cmd_list,
    "grant": cmd_grant,
    "revoke": cmd_revoke,
    "new-venue-key": cmd_new_venue_key,
}
# subcommand -> function(parser) that declares its arguments (a command without arguments needs no entry)
ARGUMENTS = {
    "list": args_list,
    "grant": args_grant,
    "revoke": args_revoke,
    "new-venue-key": args_new_venue_key,
}
COMMANDS.update(admin_cli.COMMANDS)      # platform admins, tokens and webhooks
ARGUMENTS.update(admin_cli.ARGUMENTS)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="admin.py", description="KronVenue operator tool: the white-label Brand plan.",
        epilog="Other subcommands (show, approve, unpublish, reject, sources, enable, disable, set-terms, takedown) "
               "are passed to scripts/directory_admin.py.")
    ap.add_argument("--db", default=os.environ.get("KRONVENUE_DB") or "kronvenue.sqlite",
                    help="SQLite database file (default: $KRONVENUE_DB or ./kronvenue.sqlite)")
    sub = ap.add_subparsers(dest="command", required=True)
    for name, fn in COMMANDS.items():
        p = sub.add_parser(name, help=(fn.__doc__ or "").strip().splitlines()[0] if fn.__doc__ else None)
        if name in ARGUMENTS:
            ARGUMENTS[name](p)
    return ap


# --------------------------------------------------------------------------- forwarding to the directory tool

def subcommand(argv: list[str]) -> str | None:
    """The first word of `argv` that is not the global --db option (or its value)."""
    skip = False
    for word in argv:
        if skip:
            skip = False
            continue
        if word == "--db":
            skip = True
            continue
        if word.startswith("-"):
            continue
        return word
    return None


def _directory_main():
    """scripts/directory_admin.py's main(argv), loaded from its file (scripts/ is not a package)."""
    spec = importlib.util.spec_from_file_location("kronvenue_directory_admin", DIRECTORY_TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.main


def forward(argv: list[str], out) -> int:
    if not DIRECTORY_TOOL.is_file():
        out.write(f"Unknown command: {subcommand(argv)} (and {DIRECTORY_TOOL.name} is not there).\n")
        return 2
    run = _directory_main()
    if out is sys.stdout:
        return run(argv)
    with contextlib.redirect_stdout(out):      # the directory tool prints; its errors stay on stderr
        return run(argv)


def main(argv=None, out=None) -> int:
    out = out or sys.stdout
    argv = list(sys.argv[1:] if argv is None else argv)
    name = subcommand(argv)
    if name is not None and name not in COMMANDS:
        return forward(argv, out)
    args = build_parser().parse_args(argv)
    try:
        return COMMANDS[args.command](args, out)
    except whitelabel.AdminError as e:
        out.write(f"Refused: {e}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
