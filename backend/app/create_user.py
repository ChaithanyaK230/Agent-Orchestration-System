"""Create your login:  python -m app.create_user you@example.com"""

import argparse
import getpass
import sys

from app.core.errors import AppError
from app.services.user_service import create_user


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a login for the API.")
    parser.add_argument("email")
    args = parser.parse_args()
    password = getpass.getpass("Choose a password (at least 10 characters, not shown): ")
    if password != getpass.getpass("Type it again: "):
        print("The passwords are different. Nothing was created.", file=sys.stderr)
        return 2
    try:
        create_user(args.email, password)
    except AppError as error:
        print(error.message, file=sys.stderr)
        return 2
    print("Account created.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
