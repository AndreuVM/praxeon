"""Shells detectadas y entorno de la terminal integrada (R-093, RQ-013, D4).

La lógica de Windows y de POSIX se prueba desde cualquier sistema inyectando variables, `which` y la existencia de archivos.
"""

import ntpath

import pytest

from praxeon import env as praxeon_env
from praxeon.runtime.terminal import (
    PROVIDER_SECRET_ENV,
    ShellInfo,
    TerminalShellError,
    default_shell_id,
    discover_shells,
    resolve_shell,
    terminal_environment,
)

WIN_ENV = {
    "SystemRoot": "C:\\WINDOWS",
    "ComSpec": "C:\\WINDOWS\\system32\\cmd.exe",
    "ProgramFiles": "C:\\Program Files",
    "ProgramW6432": "C:\\Program Files",
    "ProgramFiles(x86)": "C:\\Program Files (x86)",
    "LocalAppData": "C:\\Users\\yo\\AppData\\Local",
}


def _win(existing, which=None, env=None):
    present = {p.lower() for p in existing}
    return discover_shells(
        platform="win32",
        env=env or WIN_ENV,
        which=(lambda name: (which or {}).get(name)),
        is_file=lambda path: path.lower() in present,
    )


def _ids(shells):
    return [s.id for s in shells]


# ---------------------------------------------------------------- Windows


def test_windows_lists_only_the_shells_that_exist_in_the_expected_order():
    shells = _win([
        "C:\\Program Files\\PowerShell\\7\\pwsh.exe",
        "C:\\WINDOWS\\System32\\WindowsPowerShell\\v1.0\\powershell.exe",
        "C:\\WINDOWS\\system32\\cmd.exe",
        "C:\\Program Files\\Git\\bin\\bash.exe",
        "C:\\WINDOWS\\System32\\wsl.exe",
    ])
    assert _ids(shells) == ["pwsh", "powershell", "cmd", "git-bash", "wsl"]
    assert default_shell_id(shells) == "pwsh"


def test_windows_without_powershell_7_falls_back_to_windows_powershell():
    shells = _win([
        "C:\\WINDOWS\\System32\\WindowsPowerShell\\v1.0\\powershell.exe",
        "C:\\WINDOWS\\system32\\cmd.exe",
    ])
    assert _ids(shells) == ["powershell", "cmd"]
    assert default_shell_id(shells) == "powershell"


def test_windows_finds_powershell_7_on_the_path_even_outside_program_files():
    shells = _win(["C:\\WINDOWS\\system32\\cmd.exe"], which={"pwsh": "D:\\Tools\\pwsh.exe"})
    assert shells[0].id == "pwsh" and shells[0].path == "D:\\Tools\\pwsh.exe"


def test_windows_git_bash_is_found_from_where_git_is_installed():
    shells = _win(["D:\\Dev\\Git\\bin\\bash.exe", "C:\\WINDOWS\\system32\\cmd.exe"], which={"git": "D:\\Dev\\Git\\cmd\\git.exe"})
    git_bash = next(s for s in shells if s.id == "git-bash")
    assert git_bash.path == "D:\\Dev\\Git\\bin\\bash.exe"
    assert git_bash.args == ("--login", "-i")


def test_windows_never_picks_the_wsl_launcher_called_bash_as_git_bash():
    # C:\Windows\System32\bash.exe es el lanzador de WSL: `which("bash")` lo encontraría y NO es Git Bash
    shells = _win(["C:\\WINDOWS\\system32\\cmd.exe", "C:\\WINDOWS\\System32\\bash.exe"], which={"bash": "C:\\WINDOWS\\System32\\bash.exe"})
    assert "git-bash" not in _ids(shells)


def test_windows_with_missing_variables_never_searches_relative_paths():
    seen = []
    shells = discover_shells(platform="win32", env={}, which=lambda _n: None, is_file=lambda p: seen.append(p) or False)
    assert shells == []
    assert all(ntpath.isabs(p) for p in seen)  # con ProgramFiles vacío no se prueba «PowerShell\7\pwsh.exe» respecto a la carpeta actual


def test_windows_shells_start_in_utf8_without_skipping_the_users_profile():
    shells = {s.id: s for s in _win([
        "C:\\WINDOWS\\System32\\WindowsPowerShell\\v1.0\\powershell.exe",
        "C:\\WINDOWS\\system32\\cmd.exe",
    ])}
    ps = shells["powershell"].argv()
    assert "-NoExit" in ps and "-NoProfile" not in ps
    assert any("OutputEncoding" in arg and "UTF8Encoding" in arg for arg in ps)
    assert shells["cmd"].argv()[-2:] == ["/K", "chcp 65001>nul"]


def test_the_environment_variable_names_are_matched_without_regard_to_case_on_windows():
    shells = _win(["C:\\WINDOWS\\system32\\cmd.exe"], env={"SYSTEMROOT": "C:\\WINDOWS", "COMSPEC": "C:\\WINDOWS\\system32\\cmd.exe"})
    assert _ids(shells) == ["cmd"]


# ---------------------------------------------------------------- POSIX


def _posix(existing, which=None, env=None, platform="linux"):
    return discover_shells(
        platform=platform,
        env=env if env is not None else {"SHELL": "/bin/zsh"},
        which=lambda name: (which or {}).get(name),
        is_file=lambda path: path in existing,
    )


def test_posix_puts_the_users_shell_first_and_skips_duplicates_of_it():
    shells = _posix({"/bin/zsh", "/usr/bin/bash", "/bin/sh"}, which={"zsh": "/bin/zsh", "bash": "/usr/bin/bash", "sh": "/bin/sh"})
    assert _ids(shells) == ["system", "bash", "sh"]            # `zsh` es la del sistema: no se repite
    assert shells[0].label == "Shell del sistema (zsh)" and shells[0].path == "/bin/zsh"
    assert default_shell_id(shells) == "system"


def test_posix_falls_back_to_bin_sh_when_shell_is_unset_or_unusable():
    for env in ({}, {"SHELL": "relativa/zsh"}, {"SHELL": "/usr/sbin/nologin"}, {"SHELL": "/no/existe"}):
        shells = _posix({"/bin/sh", "/usr/sbin/nologin"}, env=env)
        assert _ids(shells) == ["system"] and shells[0].path == "/bin/sh", env


def test_macos_opens_shells_as_login_shells_so_the_path_from_the_profile_is_there():
    assert _posix({"/bin/zsh"}, platform="darwin")[0].args == ("-l",)
    assert _posix({"/bin/zsh"}, platform="linux")[0].args == ()


# ---------------------------------------------------------------- elegir shell


def test_resolve_shell_accepts_only_known_ids():
    shells = _posix({"/bin/zsh", "/usr/bin/bash"}, which={"bash": "/usr/bin/bash"})
    assert resolve_shell("bash", shells).path == "/usr/bin/bash"
    assert resolve_shell(" BASH ", shells).id == "bash"
    assert resolve_shell(None, shells).id == "system"
    assert resolve_shell("", shells).id == "system"
    with pytest.raises(TerminalShellError, match="no está disponible"):
        resolve_shell("fish", shells)
    with pytest.raises(TerminalShellError, match="ninguna shell"):
        resolve_shell("bash", [])


def test_the_public_view_of_a_shell_never_carries_the_path():
    shell = ShellInfo("git-bash", "Git Bash", "C:\\Users\\yo\\secreto\\bash.exe", ("--login",))
    assert shell.public() == {"id": "git-bash", "label": "Git Bash"}


# ---------------------------------------------------------------- entorno sin secretos (D4)


SOURCE = {
    "PATH": "/usr/bin", "HOME": "/home/yo", "JAVA_HOME": "/jdk", "CONDA_PREFIX": "/conda", "VIRTUAL_ENV": "/venv",
    "LANG": "es_ES.UTF-8", "GITHUB_TOKEN": "del-usuario", "TERM": "dumb", "LINES": "50", "COLUMNS": "200",
}


def test_the_environment_keeps_what_the_users_tools_need_instead_of_an_allowlist():
    env = terminal_environment({**SOURCE, "PRAXEON_API_KEY": "x"}, dotenv_keys=())
    for name in ("PATH", "HOME", "JAVA_HOME", "CONDA_PREFIX", "VIRTUAL_ENV", "LANG", "GITHUB_TOKEN"):
        assert env[name] == SOURCE[name], name


def test_praxeon_and_legacy_prefixes_never_reach_the_shell_in_any_case():
    source = {
        **SOURCE, "PRAXEON_API_KEY": "k", "PRAXEON_OPERATOR_KEY": "o", "praxeon_receipt_key": "r", "JEV_API_KEY": "legacy",
        "PRAXEON_TERMINAL_MAX": "3",
    }
    env = terminal_environment(source, dotenv_keys=())
    assert not [n for n in env if n.upper().startswith(("PRAXEON_", "JEV_"))]


def test_known_provider_keys_are_removed():
    source = {**SOURCE, **{name: "secreto" for name in PROVIDER_SECRET_ENV}}
    env = terminal_environment(source, dotenv_keys=())
    assert not set(PROVIDER_SECRET_ENV) & {n.upper() for n in env}
    assert {"ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY"} <= PROVIDER_SECRET_ENV


def test_whatever_the_dotenv_of_praxeon_declared_is_removed_by_name():
    source = {**SOURCE, "MI_BASE_DE_DATOS": "postgres://u:p@h/db", "OTRA": "1"}
    env = terminal_environment(source, dotenv_keys=["mi_base_de_datos"])
    assert "MI_BASE_DE_DATOS" not in env and env["OTRA"] == "1"


def test_term_variables_describe_xtermjs_and_override_the_launching_console_and_stale_size():
    env = terminal_environment({**SOURCE, "Term_Program": "vscode"}, dotenv_keys=())
    assert env["TERM"] == "xterm-256color" and env["COLORTERM"] == "truecolor" and env["TERM_PROGRAM"] == "praxeon"
    assert "Term_Program" not in env
    assert "LINES" not in env and "COLUMNS" not in env


def test_the_source_environment_is_not_modified():
    source = dict(SOURCE, PRAXEON_API_KEY="k")
    before = dict(source)
    terminal_environment(source, dotenv_keys=())
    assert source == before


def test_by_default_it_uses_the_process_environment_and_the_praxeon_dotenv(monkeypatch):
    monkeypatch.setenv("PRAXEON_TOKEN_DE_ESTE_ARRANQUE", "secreto")
    monkeypatch.setenv("VARIABLE_DEL_ENV", "valor")
    monkeypatch.setenv("VARIABLE_DEL_USUARIO", "conservar")
    monkeypatch.setattr(praxeon_env, "_DOTENV_KEYS", {"VARIABLE_DEL_ENV"})
    env = terminal_environment()
    assert "PRAXEON_TOKEN_DE_ESTE_ARRANQUE" not in env and "VARIABLE_DEL_ENV" not in env
    assert env["VARIABLE_DEL_USUARIO"] == "conservar"


# ---------------------------------------------------------------- nombres del .env


def test_load_dotenv_tracked_records_the_names_it_loads_but_not_the_values(tmp_path, monkeypatch):
    dotenv = tmp_path / ".env"
    dotenv.write_text("CLAVE_DE_PRUEBA_UNO=valor-secreto-1\n# comentario\nclave_de_prueba_dos = valor-2\n", encoding="utf-8")
    for name in ("CLAVE_DE_PRUEBA_UNO", "clave_de_prueba_dos"):
        monkeypatch.setenv(name, "")      # así el final de la prueba deja el entorno como estaba, pase lo que pase
        monkeypatch.delenv(name)
    monkeypatch.setattr(praxeon_env, "_DOTENV_KEYS", set())

    assert praxeon_env.load_dotenv_tracked(dotenv) is True
    assert praxeon_env.dotenv_loaded_keys() >= {"CLAVE_DE_PRUEBA_UNO", "CLAVE_DE_PRUEBA_DOS"}
    assert all("valor" not in name.lower() for name in praxeon_env.dotenv_loaded_keys())


def test_load_dotenv_tracked_without_a_file_does_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(praxeon_env, "_DOTENV_KEYS", set())
    assert praxeon_env.load_dotenv_tracked(tmp_path / "no-existe.env") in (True, False)
    assert praxeon_env.dotenv_loaded_keys() == frozenset()


def test_load_dotenv_tracked_still_calls_load_dotenv_when_it_finds_no_file(monkeypatch):
    """Igual que `load_dotenv()`: se invoca aunque no haya `.env` (CI no tiene ninguno y otra prueba cuenta esas llamadas)."""
    calls = []
    monkeypatch.setattr("dotenv.find_dotenv", lambda *a, **k: "")
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: calls.append((a, k)) or False)
    monkeypatch.setattr(praxeon_env, "_DOTENV_KEYS", set())
    assert praxeon_env.load_dotenv_tracked() is False
    assert len(calls) == 1
    assert praxeon_env.dotenv_loaded_keys() == frozenset()


def test_dotenv_loaded_keys_ignores_the_file_when_praxeon_does_not_load_it(monkeypatch):
    monkeypatch.setenv("PRAXEON_NO_DOTENV", "1")
    monkeypatch.setattr(praxeon_env, "_DOTENV_KEYS", {"SOLO_LA_ANOTADA"})
    assert praxeon_env.dotenv_loaded_keys() == frozenset({"SOLO_LA_ANOTADA"})
    praxeon_env.record_dotenv_keys(["otra_mas", ""])
    assert "OTRA_MAS" in praxeon_env.dotenv_loaded_keys()
