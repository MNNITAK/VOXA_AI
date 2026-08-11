"""Generate a MASTER_KEY for the credential vault.

Usage::

    python -m scripts.generate_key
"""

from __future__ import annotations

from control_plane.crypto import generate_master_key


def main() -> None:
    key = generate_master_key()
    print("Add this to your .env file:\n")
    print(f"MASTER_KEY={key}\n")
    print(
        "Back it up somewhere safe. If you lose it, every credential stored in "
        "the vault becomes unreadable and must be re-entered."
    )


if __name__ == "__main__":
    main()
