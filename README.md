<!-- README template: Solvro/pm-testownik/docs/readme/template.md -->

<p align="center">
  <a href="https://testownik.solvro.pl">
    <img src="https://raw.githubusercontent.com/Solvro/pm-testownik/main/docs/readme/logo.svg" width="285" alt="Testownik">
  </a>
</p>

<h1 align="center">Backend and API</h1>

<p align="center">The Django API behind Testownik: accounts, quizzes, study progress and the MCP server.</p>

<p align="center">
  <a href="https://testownik.solvro.pl">Open Testownik</a> ·
  <a href="https://testownik.solvro.pl/api/">API documentation</a> ·
  <a href="https://github.com/Solvro/backend-testownik/issues/new">Report a problem</a>
</p>

## <img src="https://raw.githubusercontent.com/Solvro/pm-testownik/main/docs/readme/terminal.svg" alt=""> Local setup

Use **Python 3.13** and pip. The default local database is SQLite. Production uses PostgreSQL.

```bash
git clone https://github.com/Solvro/backend-testownik.git
cd backend-testownik
python -m venv .venv
```

Activate the environment with `source .venv/bin/activate` on macOS and Linux, or `.\.venv\Scripts\Activate.ps1` in PowerShell.

```bash
python -m pip install -r requirements.txt
cp .env.example .env
```

In `.env`, set local values for `JWT_SECRET` and `INTERNAL_API_KEY`. Use the same values in the [web app](https://github.com/Solvro/web-testownik). USOS login also requires `USOS_CONSUMER_KEY` and `USOS_CONSUMER_SECRET`.

```bash
python manage.py migrate
python manage.py runserver
```

Check the [server status](http://localhost:8000/api/status/) or open [Swagger UI](http://localhost:8000/api/swagger/).

## <img src="https://raw.githubusercontent.com/Solvro/pm-testownik/main/docs/readme/book-open.svg" alt=""> Background tasks

Profile pictures, quizzes generated from PDFs and emails about shared quizzes are processed as background tasks. With `DEBUG=True`, Django runs them immediately, inside the request. With `DEBUG=False`, run the task queue worker in a separate terminal.

```bash
python manage.py db_worker --backend background --queue-name '*'
```

To watch the progress of quiz generation locally, set `BACKGROUND_TASKS_INLINE=False` and run the worker.

A worker runs one task at a time and a quiz can take a few minutes. In production, give quizzes their own worker with `--queue-name ai`, and run the other one with `--queue-name images,emails`.

## <img src="https://raw.githubusercontent.com/Solvro/pm-testownik/main/docs/readme/list-checks.svg" alt=""> Useful commands

| Task                                                                             | Command                                  |
| -------------------------------------------------------------------------------- | ---------------------------------------- |
| Apply migrations                                                                 | `python manage.py migrate`               |
| Create an admin account                                                          | `python manage.py createsuperuser`       |
| Run the tests                                                                    | `python manage.py test`                  |
| Download the latest [email template](https://github.com/Solvro/emails-testownik) | `python manage.py update_email_template` |

## <img src="https://raw.githubusercontent.com/Solvro/pm-testownik/main/docs/readme/git-pull-request.svg" alt=""> Contributing

Install the development tools and set up pre-commit. Ruff will check and format the code on every commit.

```bash
python -m pip install -r requirements-dev.txt
pre-commit install
pre-commit run --all-files
```

1. [Report an API or database problem](https://github.com/Solvro/backend-testownik/issues/new). If you're not sure where the problem is, [start with the web app](https://github.com/Solvro/web-testownik/issues/new/choose).
2. If you don't have write access, create a fork. Name your branch `type/number-description`, e.g. `fix/87-token-refresh`.
3. Follow [Conventional Commits](https://www.conventionalcommits.org/), e.g. `fix(auth): refresh expired tokens`. Run the tests and explain in the pull request how to verify the change.

<details>
<summary>Branch names and commit format</summary>

Use the prefixes `feat/`, `fix/`, `hotfix/`, `design/`, `refactor/`, `test/` or `docs/`. For example, a branch for USOS login could be `feat/123-usos-login`.

Commit messages follow the format `type(scope): description`. The scope is optional. The most common types are `feat`, `fix`, `docs`, `refactor`, `test` and `chore`.

</details>

---

<p align="center">
  <a href="https://github.com/Solvro/web-testownik">Web</a> ·
  <a href="https://github.com/Solvro/mobile-testownik">Mobile</a> ·
  <strong>Backend</strong> ·
  <a href="https://github.com/Solvro/emails-testownik">Emails</a> ·
  <a href="https://github.com/Solvro/pm-testownik">Project Management</a>
</p>

<p align="center">
  <a href="https://solvro.pwr.edu.pl/"><img src="https://raw.githubusercontent.com/Solvro/pm-testownik/main/docs/readme/powered-by-solvro.svg" alt="Powered by KN Solvro"></a><br>
  Wrocław University of Science and Technology · <a href="mailto:testownik@solvro.pl">testownik@solvro.pl</a>
</p>
