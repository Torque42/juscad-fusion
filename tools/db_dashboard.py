"""Open the local pgweb server with the backend's PostgreSQL connection."""

import os
import shutil
import subprocess
import sys


def main():
    pgweb = shutil.which("pgweb")
    if not pgweb:
        sys.exit("Install pgweb and add it to PATH. See the database dashboard section in README.md.")
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        sys.exit("Set DATABASE_URL in backend/.env and launch with uv --env-file backend/.env.")

    env = os.environ.copy()
    env.pop("OPENAI_API_KEY", None)
    env["PGWEB_DATABASE_URL"] = database_url
    command = [pgweb, "--bind=127.0.0.1", "--listen=8081", "--readonly", "--lock-session", "--skip-open"]
    try:
        return subprocess.run(command, env=env).returncode
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
