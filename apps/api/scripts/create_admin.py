"""Create the first administrator account.

Every data endpoint needs a signed-in user, and a fresh database has none.
This script adds one without loading any demonstration data:

    python scripts/create_admin.py admin@example.org "Full Name"

The password is read from the terminal, or from TRACEX_ADMIN_PASSWORD when
there is no terminal. An existing account is left unchanged.
"""

import asyncio
import getpass
import os
import sys
from pathlib import Path

from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.auth import hash_password
from src.core import get_session_context
from src.models import User, UserRole

MIN_PASSWORD_LENGTH = 12


async def create_admin(email: str, full_name: str, password: str) -> bool:
    """Add the account. Returns False when the email is already registered."""
    async with get_session_context() as session:
        existing = await session.execute(select(User).where(User.email == email))
        if existing.scalar_one_or_none() is not None:
            return False
        session.add(
            User(
                email=email,
                full_name=full_name,
                hashed_password=hash_password(password),
                role=UserRole.ADMIN,
            )
        )
    return True


def main() -> int:
    if len(sys.argv) != 3:
        print('usage: python scripts/create_admin.py <email> "<full name>"')
        return 2
    password = os.environ.get("TRACEX_ADMIN_PASSWORD") or getpass.getpass("Password: ")
    if len(password) < MIN_PASSWORD_LENGTH:
        print(f"The password must be at least {MIN_PASSWORD_LENGTH} characters.")
        return 2
    email, full_name = sys.argv[1].strip(), sys.argv[2].strip()
    if not asyncio.run(create_admin(email, full_name, password)):
        print(f"{email} already exists; nothing changed.")
        return 1
    print(f"Administrator {email} created.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
