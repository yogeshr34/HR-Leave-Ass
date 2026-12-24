"""Operator commands, run on the server (they need the database, not a sign-in).

    python -m hr_assistant.admin add-employee --id E401 --name "Asha" --email asha@company.example --role hr
    python -m hr_assistant.admin reset-password --id E401

Both print a one-time temporary password. The employee must choose a new one
when they first sign in. With HR_ENV=production and HR_DEMO_ACCOUNTS=false this
is how the first HR account is created; after that, HR adds nobody here and
resets passwords from the People page.
"""

import argparse
from datetime import date

from .app_factory import build_components
from .errors import LeaveError
from .ledger import ANNUAL_ALLOWANCE


def main(argv=None) -> int:
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = cli.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add-employee", help="Create an employee with a temporary password")
    add.add_argument("--id", required=True, help="Employee ID, e.g. E401")
    add.add_argument("--name", required=True)
    add.add_argument("--email", required=True)
    add.add_argument("--role", choices=["employee", "manager", "hr"], default="employee")
    add.add_argument("--manager", help="Manager's employee ID")
    add.add_argument("--balance", type=int, default=ANNUAL_ALLOWANCE,
                     help=f"Opening balance for this year (default {ANNUAL_ALLOWANCE})")
    reset = commands.add_parser("reset-password", help="Give an employee a new temporary password")
    reset.add_argument("--id", required=True)
    args = cli.parse_args(argv)

    components = build_components(seed=False, check_demo_passwords=False)
    try:
        if args.command == "add-employee":
            temporary = components.auth.create_account(args.id, args.name, args.email, args.role, args.manager,
                                                       args.balance, date.today().year)
            print(f"Created {args.id.upper()} ({args.role}).")
        else:
            temporary = components.auth.operator_reset_password(args.id)
            print(f"Reset the password of {args.id.upper()}; their sessions were ended.")
    except LeaveError as error:
        print(f"Error: {error.message}")
        return 1
    finally:
        components.close()
    print(f"Temporary password (shown once, pass it on in person): {temporary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
