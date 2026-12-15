"""Юниты и сценарии установки кабинета Avromed согласованы между собой.

Устройство то же, что у экземпляра электроники (`tests/test_electronics_infra.py`);
здесь — то, чем кабинет отличается: своя роль PostgreSQL, которой в аптечной базе
видны только колонки каталога, зеркало вместо сборов и порты, не занятые двумя
другими экземплярами. `sync.sh` исполняется целиком в той же песочнице.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from src import main as main_module
from src import mirror
from tests import test_electronics_sync_sandbox as electronics_sandbox
from tests.test_electronics_infra import PHARMACY_ENV

ROOT = Path(__file__).resolve().parent.parent
INFRA = ROOT / "infra" / "avromed"
UNITS = sorted((INFRA / "systemd").iterdir())


def _text(name: str) -> str:
    return (INFRA / name).read_text(encoding="utf-8")


def _commands(body: str) -> list[str]:
    return [line for line in body.splitlines() if not line.lstrip().startswith("#")]


@pytest.mark.parametrize("script", ["install.sh", "sync.sh"])
def test_scripts_parse(script):
    done = subprocess.run(["bash", "-n", str(INFRA / script)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_units_belong_to_the_cabinet_only():
    assert {unit.name for unit in UNITS} == {
        f"avromed-monitor-{name}"
        for name in (
            "api.service",
            "frontend.service",
            "health.service",
            "health.timer",
            "mirror.service",
            "mirror.timer",
            "sync.service",
            "sync.timer",
        )
    }
    for unit in UNITS:
        body = unit.read_text(encoding="utf-8")
        own = body.replace("InaccessiblePaths=-/etc/pharmacy-monitor -/etc/electro-monitor", "")
        assert "/etc/pharmacy-monitor" not in own and "electro" not in own, unit.name
        for line in body.splitlines():
            if line.startswith(("WorkingDirectory=", "ReadWritePaths=")):
                assert "/opt/pharmacy-monitor" not in line, (unit.name, line)
        if "python -m" in body:
            assert "EnvironmentFile=/etc/avromed-monitor/env" in body, unit.name
            assert "WorkingDirectory=/opt/avromed-monitor" in body, unit.name


def test_unit_commands_are_allowed_to_the_cabinet():
    # Профиль с зеркалом пускает не все команды: юнит с чужой падал бы всегда.
    seen = set()
    for unit in UNITS:
        for found in re.findall(r"python -m src\.main ([a-z-]+)", unit.read_text("utf-8")):
            seen.add(found)
            assert found in main_module._MIRRORED_COMMANDS, (unit.name, found)
    assert seen == {"mirror", "health-check"}


def test_ports_are_the_cabinets_own():
    api = re.search(r"--port (\d+)", (INFRA / "systemd/avromed-monitor-api.service").read_text())
    web = re.search(
        r"Environment=PORT=(\d+)", (INFRA / "systemd/avromed-monitor-frontend.service").read_text()
    )
    ports = {api.group(1), web.group(1)}
    install, sync = _text("install.sh"), _text("sync.sh")
    assert f"API_PORT={api.group(1)}" in install and f"WEB_PORT={web.group(1)}" in install
    assert f"API_PORT={api.group(1)}" in sync
    # Аптечный экземпляр, Grafana, Prometheus и экземпляр электроники.
    assert len(ports) == 2 and ports.isdisjoint({"8080", "3000", "3001", "9090", "8090", "3010"})


def test_installer_asks_only_for_files_that_exist():
    # Сценарий требует их от выложенного кода: опечатка — и установка невозможна.
    install = _text("install.sh")
    listed = re.findall(r"^for needed in (.+); do$", install, re.M)
    assert len(listed) == 2
    for base, names in zip((INFRA, ROOT), listed, strict=True):
        for name in names.split():
            assert (base / name).is_file(), name


def test_rollback_names_every_unit_it_stops():
    # `systemctl disable` шаблонов не понимает: таймеры вернулись бы после перезагрузки.
    line = next(x for x in _text("install.sh").splitlines() if "systemctl disable --now" in x)
    assert "*" not in line
    done = subprocess.run(
        ["bash", "-c", f"echo {line.split('--now')[1]}"], capture_output=True, text=True
    )
    enabled = {unit.name for unit in UNITS if "[Install]" in unit.read_text("utf-8")}
    assert set(done.stdout.split()) == enabled


def test_pharmacy_secrets_are_hidden_from_the_cabinet_processes():
    for unit in UNITS:
        body = unit.read_text("utf-8")
        if "User=pm" in body:
            assert "InaccessiblePaths=-/etc/pharmacy-monitor" in body, unit.name


def test_no_trace_of_the_template():
    # Сценарии сделаны по образцу электроники: чужой путь в них — установка
    # поверх чужого экземпляра.
    for name in ("install.sh", "sync.sh", "make-env.py", "Caddyfile.block"):
        assert not re.search(r"electro|irshad|kontakt|scrape@", _text(name), re.I), name


def test_the_list_of_columns_never_reaches_the_superuser():
    # Код лежит в каталоге pm: SQL, который он печатает, отдавать postgres нельзя.
    sync, install = _text("sync.sh"), _text("install.sh")
    assert 'mirror grants --role "$DB_ROLE" --apply' in sync
    assert "postgres" not in "\n".join(_commands(sync))
    assert "mirror grants" not in "\n".join(_commands(install))
    # Права ставятся аптечным окружением — владельцем таблиц.
    grants = sync[
        sync.index("systemd-run --quiet --wait --pipe --collect -p User=pm -p Group=pm") :
    ]
    assert grants.index('EnvironmentFile="$SRC_ENV"') < grants.index("mirror grants")
    # …и до перезапуска API: зеркало со старыми правами не увидело бы новую колонку.
    assert sync.index("mirror grants --role") < sync.index("перезапуск API")


def test_the_role_password_stays_out_of_arguments_and_output():
    install = _text("install.sh")
    for line in _commands(install):
        if "role_password" in line:
            assert "echo" not in line or "пароля роли" in line, line
            assert not re.search(r"(psql|sudo|createdb).*role_password", line), line
    assert "SET log_statement = 'none';" in install
    assert "NOSUPERUSER NOCREATEDB NOCREATEROLE" in install
    assert "unset role_password" in install


def test_caddy_is_changed_only_through_a_validated_copy():
    install = _text("install.sh")
    append = install.index('"$LIB/Caddyfile.block" >> "$new"')
    validate = install.index('caddy validate --config "$new"')
    assert append < validate < install.index('cp -p "$new" "$CADDYFILE"')
    assert '>> "$CADDYFILE"' not in install
    assert "if ! systemctl restart caddy ||" in install


def _make_env(tmp_path, source_text):
    source, target = tmp_path / "pharmacy.env", tmp_path / "avromed.env"
    source.write_text(source_text, encoding="utf-8")
    done = subprocess.run(
        [
            sys.executable,
            str(INFRA / "make-env.py"),
            str(source),
            str(target),
            "avromed_monitor",
            "https://avromed.example",
        ],
        capture_output=True,
        text=True,
    )
    values = {}
    if target.exists():
        for line in target.read_text(encoding="utf-8").splitlines():
            if line and not line.startswith("#"):
                key, value = line.split("=", 1)
                values[key] = value
    return done, target, values


def test_environment_never_carries_the_pharmacy_account(tmp_path):
    done, target, values = _make_env(tmp_path, PHARMACY_ENV)
    assert done.returncode == 0, done.stderr
    role_password, login_password = done.stdout.splitlines()
    assert re.fullmatch(r"[0-9a-f]{48}", role_password)

    own, source = urlsplit(values["DATABASE_URL"]), urlsplit(values[mirror.SOURCE_ENV])
    # Обе базы — своей ролью; в аптечной ей видны только колонки каталога.
    for url in (own, source):
        assert (url.username, url.password) == ("avromed_monitor", role_password)
        assert (url.hostname, url.port) == ("127.0.0.1", 5432)
        assert url.query == "sslmode=require&application_name=pm/api"
    assert own.path == "/avromed_monitor" and source.path == "/pharmacy_monitor"

    assert values["PM_PROFILE"] == "avromed"
    assert values["REDIS_URL"] == "redis://127.0.0.1:6379/2"
    assert values["SMTP_FROM"] == "Avromed Price Monitor <digest@example>"
    assert values["PHARMACY_COOKIE_SECURE"] == "true"
    assert set(values) == {
        "PM_PROFILE",
        "DATABASE_URL",
        mirror.SOURCE_ENV,
        "REDIS_URL",
        "SMTP_HOST",
        "SMTP_PASSWORD",
        "SMTP_FROM",
        "JWT_SECRET",
        "PHARMACY_API_KEY",
        "ADMIN_PASSWORD_HASH",
        "PHARMACY_PUBLIC_URL",
        "PHARMACY_COOKIE_SECURE",
    }
    text = target.read_text(encoding="utf-8")
    for secret in ("p%40ss", "word!x", "pharmacy-jwt-secret", "pharmacy-api-key", "dec$odo"):
        assert secret not in text + done.stdout + done.stderr, secret
    import bcrypt

    assert bcrypt.checkpw(login_password.encode(), values["ADMIN_PASSWORD_HASH"].encode())
    assert (target.stat().st_mode & 0o777) == 0o640


@pytest.mark.parametrize(
    "url",
    [
        "postgresql:///pharmacy_monitor",
        "postgresql://pm:x@/pharmacy_monitor",
        "postgresql://pm:x@h/",
        "postgresql://pm:x@h/avromed_monitor",
    ],
)
def test_environment_helper_refuses_instead_of_guessing(tmp_path, url):
    done, target, _ = _make_env(tmp_path, f"DATABASE_URL={url}\n")
    assert done.returncode != 0 and not target.exists()
    assert "x@h" not in done.stderr


# ─── sync.sh целиком ────────────────────────────────────────────────────────


class Sandbox(electronics_sandbox.Sandbox):
    """Та же песочница: заглушки сервера, настоящие bash и rsync."""

    SYNC = INFRA / "sync.sh"
    PATHS = (
        ("DST=/opt/avromed-monitor", "dst"),
        ("ENV_FILE=/etc/avromed-monitor/env", "env"),
    )

    def __init__(self, tmp_path: Path):
        super().__init__(tmp_path)
        self.env.write_text(
            "PM_PROFILE=avromed\nADMIN_PASSWORD_HASH=$2b$12$abc\nDATABASE_URL=postgresql://h/x?a=1&b=2\n",
            encoding="utf-8",
        )


@pytest.fixture
def box(tmp_path):
    if electronics_sandbox.shutil.which("rsync") is None:
        pytest.skip("нужен rsync")
    return Sandbox(tmp_path)


def test_first_sync_migrates_grants_and_builds_the_cabinet(box):
    done = box.run()
    assert done.returncode == 0, done.stdout + done.stderr
    calls = box.calls()

    def at(fragment: str) -> int:
        return next(i for i, call in enumerate(calls) if fragment in call)

    # Права даёт аптечное окружение своим кодом, из своего каталога.
    grants = at("mirror grants --role avromed_monitor --apply (cwd=pharmacy)")
    assert calls[grants - 1] == "envfile /etc/pharmacy-monitor/env"
    assert at("alembic upgrade head (cwd=electro)") < at("src.main init-db") < grants
    assert grants < at("systemctl restart avromed-monitor-api.service")
    assert box.did("pnpm build (profile=avromed cwd=frontend-src)")
    assert box.did("systemctl restart avromed-monitor-frontend.service")
    # Действующая аптечная сборка не тронута.
    assert (box.pharmacy_build / "BUILD_ID").read_text() == "pharmacy-build\n"
    assert not (box.dst / "frontend" / ".next").is_symlink()

    again = box.run()
    assert again.returncode == 0
    assert box.did("mirror grants") and not box.did("pnpm") and not box.did("systemctl restart")


def test_running_mirror_postpones_the_sync(box):
    (box.state / "scraping-avromed-monitor-mirror.service").touch()
    done = box.run()
    assert done.returncode == 0 and "пропуск" in done.stdout
    assert not (box.dst / "src" / "main.py").exists()


def test_environment_of_another_profile_is_refused(box):
    box.env.write_text("PM_PROFILE=electronics\nDATABASE_URL=x\n", encoding="utf-8")
    assert box.run().returncode != 0
    assert box.calls() == []
