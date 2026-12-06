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
    print("Starting read-only database dashboard on http://127.0.0.1:8081", file=sys.stderr, flush=True)
    try:
        status = subprocess.run(command, env=env).returncode
        print(f"Database dashboard exited with status {status}.", file=sys.stderr)
        return status
    except OSError as exc:
        sys.exit(f"Database dashboard launch failed ({type(exc).__name__}). Check the pgweb installation.")
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
