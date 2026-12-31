"""WB2 round-trips actual task arguments and the generated cap script."""
import base64
import json
from pathlib import Path, PureWindowsPath
import re
import shutil
import tempfile

from hypothesis import Phase, example, given, seed, settings, strategies as st
import pytest

from wbkit import run_process


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts" / "windows"
POWERSHELL = shutil.which("powershell.exe") or shutil.which("pwsh")
TASKS = {
    "setup.ps1": "loop",
    "install-remote.ps1": "remote tick",
    "start-fixer.ps1": "fixes watch",
    "start-posting.ps1": "cap3",
}

HELPER = SCRIPTS / "task-command.ps1"
QUOTES = "'\u2018\u2019\u201a\u201b"
PS_LITERAL = rf"'(?:[^{QUOTES}]|([{QUOTES}])\1)*'"
DOT_SOURCE = '. (Join-Path $PSScriptRoot "task-command.ps1")'


def snippet(script):
    source = re.sub(r"`\r?\n\s*", " ", (SCRIPTS / script).read_text(encoding="utf-8"))
    anchor = {
        "setup.ps1": r"\$inner", "install-remote.ps1": r"\$inner",
        "start-fixer.ps1": r"\$envLines", "start-posting.ps1": r"\$cap3",
    }[script]
    # The helper call and its preparatory assignments precede the old anchors.
    first = rf"(?:{re.escape(DOT_SOURCE)}|{anchor}\s*=)"
    # Start-fixer initializes envLines before dot-sourcing.
    return re.search(rf"(?ms)^[ \t]*{first}.*?^[ \t]*\$action\s*=.*?$", source)[0]


def quote(value):
    return "'" + re.sub(f"[{QUOTES}]", lambda m: m[0] * 2, str(value)) + "'"


def encode(command):
    return base64.b64encode(command.encode("utf-16-le")).decode("ascii")


def transport(argument):
    encoded = re.search(r'(?i)(?:^| )-EncodedCommand "?([\w+/=]+)"?$', argument)
    if encoded:
        return "command", base64.b64decode(encoded[1], validate=True).decode("utf-16-le")
    legacy = re.search(r'(?i)(?:^| )-(Command|File) "(.*)"$', argument)
    assert legacy, f"Unsupported PowerShell invocation: {argument}"
    return legacy[1].lower(), legacy[2]


def helper_quote(value):
    # Read the actual regex from the helper. The fallback models its replacement
    # callback and the two wrapper delimiters instead of supplying the right regex.
    source = HELPER.read_text(encoding="utf-8")
    rule = re.search(
        r"""return "([^"]*)" \+ \[regex\]::Replace\(\$Value, "([^"]+)", """
        r'\{ param\(\$m\) (\$m\.Value(?: \+ \$m\.Value)?) \}\) \+ "([^"]*)"',
        source,
    )
    assert rule, "Unsupported Quote-TaskLiteral implementation in PowerShell fallback"
    count = rule[3].count("$m.Value")
    return rule[1] + re.sub(rule[2], lambda m: m[0] * count, value) + rule[4]


def interpolate(template, variables):
    tokens = re.compile(
        r"""`(.)|\$\((Quote-TaskLiteral|Encode-TaskCommand) \$(\w+)\)|"""
        r"""\$\(\$(\w+) -replace "'", "''"\)|\$\{(\w+)\}|\$(\w+)"""
    )

    def expand(m):
        escaped, operation, operand, legacy, braced, plain = m.groups()
        if escaped:
            return escaped
        if operation:
            return (helper_quote if operation == "Quote-TaskLiteral" else encode)(variables[operand])
        if legacy:
            return variables[legacy].replace("'", "''")
        return variables[braced or plain]

    return tokens.sub(expand, template)


def read_literal(text):
    assert re.fullmatch(PS_LITERAL, text), f"PowerShell would not read one literal path: {text!r}"
    return re.sub(rf"([{QUOTES}])\1", r"\1", text[1:-1])


def parse_without_powershell(source, task, variables):
    variables = variables.copy()
    if task == "fixes watch":
        template = re.search(r'\$envLines \+= "(.*)"', source)[1]
        variables["envLines"] = "".join(
            interpolate(template, {"v": name, "val": variables[key]})
            for name, key in (("AUTOCLIP_HOME", "AutoclipHome"), ("PUBLIKCLIP_REPO", "ClipDir"))
        )
    for line in source.splitlines():
        line = line.strip()
        assignment = re.fullmatch(r'\$(inner|cmd|capCommand) = "(.*)"', line)
        literal = re.fullmatch(r"\$(\w+) = Quote-TaskLiteral \$(\w+)", line)
        join = re.fullmatch(r'\$(\w+) = (Quote-TaskLiteral \()?Join-Path \$(\w+) "([^"]+)"\)?', line)
        if assignment:
            variables[assignment[1]] = interpolate(assignment[2], variables)
        elif literal:
            variables[literal[1]] = helper_quote(variables[literal[2]])
        elif join:
            path = str(PureWindowsPath(variables[join[3]]) / join[4])
            variables[join[1]] = helper_quote(path) if join[2] else path

    action = re.search(r"\$action\s*=.*$", source, re.M)[0]
    argument, _, working_dir = action.split(' -Argument "', 1)[1].partition('" -WorkingDirectory $')
    mode, command = transport(interpolate(argument if working_dir else argument.removesuffix('"'), variables))
    if task == "cap3":
        if mode == "file":
            assert command == variables["cap3"]
            emitted = interpolate(re.search(r'^\s*Set-Content \$cap3 "(.*)"$', source, re.M)[1], variables)
            paths = re.fullmatch(r"\(Get-Content (.+)\) -replace .+ \| Set-Content (.+)", emitted)
        else:
            paths = re.fullmatch(
                r"\[IO.File\]::WriteAllLines\((.+), \[string\[\]\]\(\[IO.File\]::ReadAllLines\((.+)\) -replace .+\)\)",
                command,
            )
        assert paths and [read_literal(token) for token in paths.groups()] == [variables["f"]] * 2
        return

    assert mode == "command"
    if working_dir:
        assert variables[working_dir] == variables["autoclipDir"]
    observed = {}
    invoked = []
    for statement in command.split("; "):
        loc = re.fullmatch(r"Set-Location( -LiteralPath)? (.+)", statement)
        var = re.fullmatch(r"\$env:(\w+)\s*=\s*(.+)", statement)
        if loc:
            observed["cwd"] = read_literal(loc[2])
            assert loc[1] or not re.search(r"\[.*\]", observed["cwd"])
        elif var:
            reference = re.fullmatch(r"\$env:(\w+)", var[2])
            observed[var[1]] = observed[reference[1]] if reference else read_literal(var[2])
        elif statement != "exit $LASTEXITCODE":
            invoked.append(statement)
    assert len(invoked) == 1
    if task == "fixes watch":
        assert invoked[0] == "uv run --no-sync python -m autoclip fixes watch"
    else:
        run = re.fullmatch(
            rf"& (.+) run --no-sync python -m autoclip {task}( --home \$env:AUTOCLIP_HOME)? "
            r"(?:\*>> (.+)|\*>&1 \| Out-File -LiteralPath (.+) -Append -Encoding UTF8)",
            invoked[0],
        )
        assert run, invoked
        assert read_literal(run[1]) == variables["uv"]
        assert read_literal(run[3] or run[4]) == variables["logDir"] + f"\\{task.split()[0]}-console.log"
    expected = {"cwd": variables["autoclipDir"], "AUTOCLIP_HOME": variables["AutoclipHome"],
                "PUBLIKCLIP_REPO": variables["ClipDir"]}
    if task != "fixes watch":
        expected["PUBLIKCLIP_WORKTREE"] = variables["ClipDir"]
    assert observed == expected


def run_powershell(source, task, root, variables):
    paths = {key: Path(value) for key, value in variables.items()}
    for key in ("AutoclipHome", "autoclipDir", "ClipDir", "logDir"):
        paths[key].mkdir(parents=True, exist_ok=True)
    paths["f"].write_text("daily_cap: 1\n", encoding="ascii")
    recorded = root / "uv-observed.json"
    paths["uv"].write_text(
        "$data = @{ cwd = (Get-Location).Path; home = $env:AUTOCLIP_HOME; "
        "repo = $env:PUBLIKCLIP_REPO; worktree = $env:PUBLIKCLIP_WORKTREE; argv = @($args) }\n"
        f"[IO.File]::WriteAllText({quote(recorded)}, (ConvertTo-Json -Compress $data), "
        "[Text.UTF8Encoding]::new($false))\nWrite-Output 'stub uv ran'\n$global:LASTEXITCODE = 0\n",
        encoding="utf-8-sig",
    )
    action_file = root / "task-arguments.txt"
    working_dir_file = root / "task-working-directory.txt"
    driver = root / "capture-action.ps1"
    source = source.replace(DOT_SOURCE, f". {quote(HELPER)}")
    prefix = "\n".join(f"${key} = {quote(value)}" for key, value in variables.items())
    if task == "fixes watch":
        source = source.replace('[Environment]::GetEnvironmentVariable($v, "User")', '(Get-Item "Env:$v").Value')
        prefix += "\n$env:AUTOCLIP_HOME = $AutoclipHome\n$env:PUBLIKCLIP_REPO = $ClipDir"
    driver.write_text(
        '$ErrorActionPreference = "Stop"\n'
        'function New-ScheduledTaskAction($Execute, $Argument, $WorkingDirectory) {\n'
        '    @{ Argument = $Argument; WorkingDirectory = $WorkingDirectory }\n'
        '}\n'
        + prefix + "\n" + source + "\n"
        + f"[IO.File]::WriteAllText({quote(action_file)}, $action.Argument, [Text.UTF8Encoding]::new($false))\n"
        + f"[IO.File]::WriteAllText({quote(working_dir_file)}, [string]$action.WorkingDirectory, "
        "[Text.UTF8Encoding]::new($false))\n",
        encoding="utf-8-sig",
    )
    run_process([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(driver)])
    argument = action_file.read_text(encoding="utf-8")
    working_dir = working_dir_file.read_text(encoding="utf-8")
    mode, command = transport(argument)
    if working_dir and task != "cap3":
        assert working_dir == variables["autoclipDir"]
    if mode == "file":
        assert command == variables["cap3"]
        argv = [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", command]
    else:
        if task == "fixes watch":
            command = f"function uv {{ & {quote(paths['uv'])} @args }}; " + command
        command = '$ErrorActionPreference = "Stop"; ' + command
        argv = [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encode(command)]
    run_process(argv, cwd=working_dir or root)
    if task == "cap3":
        assert paths["f"].read_text(encoding="ascii").strip() == "daily_cap: 3"
        return

    observed = json.loads(recorded.read_text(encoding="utf-8"))
    expected = ["run", "--no-sync", "python", "-m", "autoclip", *task.split()]
    allowed = [expected]
    if task == "loop":
        allowed.append([*expected, "--home", variables["AutoclipHome"]])
    assert observed["argv"] in allowed
    assert observed["cwd"] == variables["autoclipDir"]
    assert observed["home"] == variables["AutoclipHome"]
    assert observed["repo"] == variables["ClipDir"]
    if task != "fixes watch":
        assert observed["worktree"] == variables["ClipDir"]
        assert (paths["logDir"] / f"{task.split()[0]}-console.log").is_file()


@pytest.mark.parametrize("script,task", TASKS.items())
@seed(5102)
@settings(max_examples=1, deadline=None, phases=(Phase.explicit, Phase.generate))
@example(folder="O'Neil")
@example(folder="José’s & Co [50%] (test)")
@given(folder=st.text(alphabet="abcé012'‘’‚‛&%()[]", min_size=3, max_size=9).map(lambda text: f"Team {text} Home"))
def test_WB2_property_task_paths_round_trip(script, task, folder):
    source = snippet(script)
    with tempfile.TemporaryDirectory(prefix="wb2-") as directory:
        root = Path(directory).resolve()
        prefix = root if POWERSHELL else PureWindowsPath("C:/Users") / "Tester"
        base = prefix / folder
        home = base / "bot home"
        checkout = base / "ops" / "autoclip"
        variables = {
            "autoclipDir": str(checkout), "root": str(checkout),
            "AutoclipHome": str(home), "home_": str(home), "ClipDir": str(base / "clip repo"),
            "uv": str(base / "uv stub.ps1"), "logDir": str(home / "logs"),
            "f": str(home / "accounts.yaml"), "cap3": str(home / "cap3.ps1"),
        }
        if POWERSHELL:
            run_powershell(source, task, root, variables)
        else:
            parse_without_powershell(source, task, variables)
