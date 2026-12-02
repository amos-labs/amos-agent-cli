"""Exercise SQL schema loading and psql inside the real disposable Rails worker.

Run with an installed project Ruby, Rails 8 and pg. Only temporary fixtures and
the isolated worker's PostgreSQL socket are used.
"""

import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import coding_checks
import worker_env


def process(argv, repo, *, timeout, env):
    result = subprocess.run(argv, cwd=repo, env=env, timeout=timeout, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    output = result.stdout.decode(errors="replace")
    if result.returncode:
        print(output, file=sys.stderr)
    return result.returncode, output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ruby", required=True, help="Installed Ruby version to declare in the fixture")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="amos-rails-sql-") as folder:
        repo = Path(folder)
        files = {
            ".ruby-version": args.ruby,
            "Gemfile": 'source "https://rubygems.org"\ngem "rails", "~> 8.1.0"\ngem "pg"\n',
            "bin/rails": '#!/usr/bin/env ruby\nAPP_PATH = File.expand_path("../config/application", __dir__)\nrequire "rails/commands"\n',
            "config/application.rb": 'require "bundler/setup"\nrequire "rails"\nrequire "active_record/railtie"\nclass Fixture < Rails::Application\n  config.eager_load = false\n  config.active_record.schema_format = :sql\nend\n',
            "config/environment.rb": 'require_relative "application"\nRails.application.initialize!\n',
            "config/database.yml": "test:\n  adapter: postgresql\n  database: amos_test\n",
            "Rakefile": 'require_relative "config/application"\nRails.application.load_tasks\n',
            "db/structure.sql": "CREATE TABLE sql_fixture (term integer PRIMARY KEY);\nINSERT INTO sql_fixture VALUES (45);\n",
        }
        for name, body in files.items():
            target = repo / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body)
        (repo / "bin/rails").chmod(0o755)
        _, runtime = worker_env.ruby_runtime(repo)
        subprocess.run([str(runtime / "bin/bundle"), "lock", "--local"], cwd=repo, check=True,
                       env={**os.environ, "BUNDLE_LOCKFILE_CHECKSUMS": "false", "PATH": str(runtime / "bin") + os.pathsep + os.environ["PATH"]})
        command = """command -v psql && psql -XAt -v ON_ERROR_STOP=1 -d amos_test -c 'SELECT term FROM sql_fixture'"""
        code, output = coding_checks.run_check(command, repo, process, worker=True, test_database=True)
        if code or output.splitlines()[-1:] != ["45"]:
            raise SystemExit(f"SQL worker check failed ({code}): {output}")
        print(output.strip())


if __name__ == "__main__":
    main()
