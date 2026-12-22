"""B-114 root helper 의 실제 명령 계획 — 가짜 podman·systemctl 로 스크립트를 그대로 돌린다.

운영 경로 상수만 임시 경로로 바꾼다. 격리 옵션·이미지 식별자·UID 매핑이 계획대로인지 본다.
실제 Podman·systemd·user namespace 동작은 Linux 서버에서만 확인할 수 있다.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
IMAGE_ID = "c" * 64
SHA = "d" * 64


def _bash():
    bash = shutil.which("bash")
    if not bash:
        return None
    try:
        ok = subprocess.run([bash, "-c", "echo ok"], capture_output=True, text=True,
                            timeout=20).stdout.strip()
    except Exception:
        return None
    return bash if ok == "ok" else None


BASH = _bash()
pytestmark = pytest.mark.skipif(BASH is None, reason="bash 가 없다")


def posix(path: Path) -> str:
    return path.as_posix()


def path_entry(path: Path) -> str:
    """PATH 칸. Windows 의 `C:` 는 PATH 구분자(:)와 겹치므로 `/c/...` 로 쓴다."""
    text = path.as_posix()
    if len(text) > 1 and text[1] == ":":
        return "/" + text[0].lower() + text[2:]
    return text


def fake_bin(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = posix(tmp_path / "calls.log")
    scripts = {
        "podman": (
            "#!/usr/bin/env bash\n"
            f"echo \"podman $*\" >> {log}\n"
            "case \"$1 $2\" in\n"
            f"  \"image inspect\") echo sha256:{IMAGE_ID} ;;\n"
            "esac\n"
            "exit 0\n"
        ),
        "systemctl": f"#!/usr/bin/env bash\necho \"systemctl $*\" >> {log}\nexit 0\n",
        "curl": (
            "#!/usr/bin/env bash\n"
            f"echo \"{{\\\"contract\\\":\\\"tybot-business/v1\\\",\\\"source_sha256\\\":\\\"{SHA}\\\"}}\"\n"
        ),
        "install": (
            "#!/usr/bin/env bash\n"
            f"echo \"install $*\" >> {log}\n"
            "args=()\n"
            "while [[ $# -gt 0 ]]; do case \"$1\" in -o|-g|-m) shift 2 ;; *) args+=(\"$1\"); shift ;; esac; done\n"
            "exec /usr/bin/install \"${args[@]}\"\n"
        ),
    }
    for name, body in scripts.items():
        path = bin_dir / name
        path.write_text(body, encoding="utf-8", newline="\n")
        path.chmod(0o755)
    return bin_dir


def prepared(tmp_path: Path, name: str, replacements: dict[str, str]) -> Path:
    text = (ROOT / "deploy" / name).read_text(encoding="utf-8")
    for old, new in replacements.items():
        assert old in text, old
        text = text.replace(old, new)
    path = tmp_path / name
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def run(tmp_path, script, *args, env=None):
    bin_dir = fake_bin(tmp_path) if not (tmp_path / "bin").exists() else tmp_path / "bin"
    command = f"PATH={path_entry(bin_dir)}:$PATH " + " ".join(
        [*(f"{k}={v}" for k, v in (env or {}).items()), "bash", posix(script), *args])
    return subprocess.run([BASH, "-c", command], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=120)


def calls(tmp_path) -> str:
    path = tmp_path / "calls.log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


@pytest.mark.parametrize("name", ["tybot-business-executor", "tybot-business-build",
                                  "tybot-toolserver-run", "tybot-toolserver-deploy"])
def test_helper_syntax(name):
    done = subprocess.run([BASH, "-n", posix(ROOT / "deploy" / name)], capture_output=True,
                          text=True, timeout=60)
    assert done.returncode == 0, done.stderr


def test_no_helper_creates_per_bot_login_accounts_or_runs_rootless_stores():
    for name in ("tybot-business-executor", "tybot-toolserver-run", "tybot-toolserver-deploy"):
        text = (ROOT / "deploy" / name).read_text(encoding="utf-8")
        assert "useradd" not in text and "usermod" not in text
    unit = (ROOT / "deploy" / "tybot-toolserver@.service").read_text(encoding="utf-8")
    assert "User=" not in unit  # 같은 root 이미지 저장소 — 이미지 전송이 필요 없다
    assert "--log-driver=none" in (ROOT / "deploy" / "tybot-toolserver-run").read_text(
        encoding="utf-8")


def build_helper(tmp_path):
    source = tmp_path / "src"
    shutil.copytree(ROOT / "templates" / "tybot-profile" / "business", source / "business")
    (source / "tests").mkdir()
    shutil.copy(ROOT / "templates" / "tybot-profile" / "tests" / "business_cases.json",
                source / "tests" / "business_cases.json")
    (tmp_path / "build").mkdir()
    script = prepared(tmp_path, "tybot-business-build", {
        "PODMAN=/usr/bin/podman": "PODMAN=" + posix(tmp_path / "bin" / "podman"),
        "RUNNER=/opt/tybot/src/tybot/business_runner.py":
            "RUNNER=" + posix(ROOT / "src" / "tybot" / "business_runner.py"),
        "BUILD_ROOT=/var/lib/tybot-subbots/build": "BUILD_ROOT=" + posix(tmp_path / "build"),
    })
    fake_bin(tmp_path)
    return script, source


def test_build_runs_cases_offline_and_reports_the_local_image_id(tmp_path):
    import json

    script, source = build_helper(tmp_path)
    done = run(tmp_path, script, "example-bot", posix(source), "0.1.0", SHA)
    assert done.returncode == 0, done.stdout + done.stderr
    assert json.loads(done.stdout.strip().splitlines()[-1]) == {
        "status": "image_ready", "image_digest": "sha256:" + IMAGE_ID}
    log = calls(tmp_path)
    test_run = next(line for line in log.splitlines() if line.startswith("podman run"))
    for flag in ("--network=none", "--read-only", "--cap-drop=ALL",
                 "--security-opt=no-new-privileges", "--user 10002:10002", "--cases"):
        assert flag in test_run
    build = next(line for line in log.splitlines() if line.startswith("podman build"))
    assert "--network=none" in build and "--pull=never" in build
    assert "localhost/tybot-toolserver/example-bot:src-" + SHA[:32] in build
    assert "untag" not in log  # 태그를 지우면 prune 이 승인 이미지를 지운다
    assert list((tmp_path / "build").iterdir()) == []  # 작업 디렉터리는 지운다


def test_build_labels_only_disposable_copies_for_selinux(tmp_path):
    """SELinux: `:Z` 는 지울 사본에만 — 원본 묶음과 /opt/tybot 의 실행기는 컨테이너에 걸지 않는다."""
    script, source = build_helper(tmp_path)
    log = posix(tmp_path / "calls.log")
    # 컨테이너가 뜨는 순간 걸린 경로가 실제로 있는지 남긴다(작업 디렉터리는 끝나면 지워진다).
    (tmp_path / "bin" / "podman").write_text(
        "#!/usr/bin/env bash\n"
        f"echo \"podman $*\" >> {log}\n"
        "prev=\n"
        "for arg in \"$@\"; do\n"
        "  if [[ $prev == --volume ]]; then\n"
        "    src=${arg%:*}; src=${src%:*}\n"
        f"    [[ -d $src ]] && ls -R \"$src\" | tr '\n' ' ' | sed 's/^/mounted /' >> {log}"
        f" && echo >> {log}\n"
        "  fi\n"
        "  prev=$arg\n"
        "done\n"
        f"[[ \"$1 $2\" == \"image inspect\" ]] && echo sha256:{IMAGE_ID}\n"
        "exit 0\n", encoding="utf-8", newline="\n")
    done = run(tmp_path, script, "example-bot", posix(source), "0.1.0", SHA)
    assert done.returncode == 0, done.stdout + done.stderr
    lines = calls(tmp_path).splitlines()
    test_run = next(line for line in lines if line.startswith("podman run"))
    work = posix(tmp_path / "build") + "/"
    volumes = test_run.split("--volume ")[1:]
    assert len(volumes) == 2
    assert volumes[0].startswith(work) and "/case:/work:ro,Z,noexec,nosuid,nodev" in volumes[0]
    assert volumes[1].startswith(work) and "/runner:/runner:ro,Z,noexec,nosuid,nodev" in volumes[1]
    assert posix(source) + ":" not in test_run
    assert "business_runner.py" not in test_run
    mounted = [line for line in lines if line.startswith("mounted ")]
    assert len(mounted) == 2
    assert "handler.py" in mounted[0] and "business_cases.json" in mounted[0]
    assert "runner.py" in mounted[1]
    assert list((tmp_path / "build").iterdir()) == []  # 라벨을 바꾼 사본도 지운다


@pytest.mark.parametrize("name", ["tybot-business-build", "tybot-toolserver-run",
                                  "tybot-toolserver-deploy", "tybot-business-executor"])
def test_helpers_never_relax_selinux_globally(name):
    text = (ROOT / "deploy" / name).read_text(encoding="utf-8")
    for forbidden in ("setenforce", "label=disable", "chcon", "restorecon", "semanage",
                      "/opt/tybot:", ":z", ",z,"):
        assert forbidden not in text, forbidden


@pytest.mark.parametrize(("args", "error"), [
    (("Bad-Key", "src", "0.1.0", SHA), "invalid-key"),
    (("example-bot", "src", "v0.1.0", SHA), "invalid-version"),
    (("example-bot", "src", "0.1.0", "zz"), "invalid-sha"),
])
def test_build_refuses_bad_arguments_before_podman(tmp_path, args, error):
    script = prepared(tmp_path, "tybot-business-build", {
        "PODMAN=/usr/bin/podman": "PODMAN=" + posix(tmp_path / "bin" / "podman"),
    })
    fake_bin(tmp_path)
    done = run(tmp_path, script, *args)
    assert done.returncode != 0 and error in done.stdout
    assert "podman" not in calls(tmp_path)


def run_helper(tmp_path):
    state = tmp_path / "state"
    (state / "slots").mkdir(parents=True)
    return prepared(tmp_path, "tybot-toolserver-run", {
        "PODMAN=/usr/bin/podman": "PODMAN=" + posix(tmp_path / "bin" / "podman"),
        "RUN_DIR=/run/tybot-tools": "RUN_DIR=" + posix(tmp_path / "run"),
        "SECRET_RUN=/run/tybot-toolserver-secrets": "SECRET_RUN=" + posix(tmp_path / "secrets"),
        "STATE=/var/lib/tybot-subbots/toolserver": "STATE=" + posix(state),
    }), state


def test_container_runs_unprivileged_in_its_own_uid_range_without_network_or_logs(tmp_path):
    script, state = run_helper(tmp_path)
    (state / "slots" / "example-bot").write_text("3\n", encoding="ascii", newline="\n")
    done = run(tmp_path, script, "start", "example-bot", env={"TYBOT_TOOLSERVER_IMAGE": IMAGE_ID})
    assert done.returncode == 0, done.stderr
    line = calls(tmp_path).strip()
    base = 1879048192 + 3 * 65536
    for flag in ("--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                 "--read-only", "--log-driver=none", "--pull=never", "--pids-limit=128",
                 "--memory=512m", f"--uidmap 0:{base}:65536", f"--gidmap 0:{base}:65536",
                 "--user 10001:10001", "/run/business:rw,Z,noexec,nosuid,nodev",
                 "/run/secrets/hmac:ro"):
        assert flag in line, flag
    # SELinux: 이 봇의 소켓 디렉터리와 키 사본에만 이 컨테이너 전용 라벨
    run_dir, secrets = posix(tmp_path / "run"), posix(tmp_path / "secrets")
    assert (f"--volume {run_dir}/example-bot:/run/business:rw,Z,noexec,nosuid,nodev"
            in line)
    assert (f"--volume {secrets}/example-bot/hmac:/run/secrets/hmac:ro,Z,noexec,nosuid,nodev"
            in line)
    assert line.endswith(IMAGE_ID)
    for forbidden in ("--privileged", " -p ", "--publish", "--network=host", "podman.sock",
                      "/etc/tybot", "--cap-add"):
        assert forbidden not in line


@pytest.mark.parametrize(("image", "slot"), [
    ("localhost/tybot-toolserver/example-bot:latest", "3"),
    (IMAGE_ID, None),
    (IMAGE_ID, "0"),
    (IMAGE_ID, "99999"),
])
def test_container_refuses_unpinned_images_or_missing_slots(tmp_path, image, slot):
    script, state = run_helper(tmp_path)
    if slot is not None:
        (state / "slots" / "example-bot").write_text(slot, encoding="ascii")
    done = run(tmp_path, script, "start", "example-bot", env={"TYBOT_TOOLSERVER_IMAGE": image})
    assert done.returncode != 0
    assert "podman run" not in calls(tmp_path)


def test_long_bot_keys_need_no_linux_account(tmp_path):
    key = "a" + "b" * 31  # 32자 — 계정을 만들지 않으니 사용자 이름 제한이 없다
    script, state = run_helper(tmp_path)
    (state / "slots" / key).write_text("1", encoding="ascii")
    done = run(tmp_path, script, "start", key, env={"TYBOT_TOOLSERVER_IMAGE": IMAGE_ID})
    assert done.returncode == 0, done.stderr
    assert "--name tybot-toolserver-" + key in calls(tmp_path)


SECRET_VALUE = "hmac-secret-value-for-test"


def precheck_helper(tmp_path):
    """precheck 준비. 실행기가 두는 자리에 키 원본을 둔다(root 0600 은 흉내 — 아래 find)."""
    script, state = run_helper(tmp_path)
    (state / "slots" / "example-bot").write_text("3\n", encoding="ascii", newline="\n")
    store = state / "secrets" / "example-bot"
    store.mkdir(parents=True)
    (store / "hmac").write_text(SECRET_VALUE, encoding="ascii")
    fake_bin(tmp_path)
    # 권한 비트만 흉내 낸다(NTFS 에는 0700 이 없다). FAKE_LOOSE 로 끝나는 경로는 그룹·기타 권한이
    # 있는 것으로 본다. 링크·소유자·빈 파일 검사는 실제 파일로 한다.
    find = tmp_path / "bin" / "find"
    find.write_text("#!/usr/bin/env bash\n"
                    "[[ -n ${FAKE_LOOSE:-} && $1 == *\"$FAKE_LOOSE\" ]] || echo \"$1\"\n",
                    encoding="utf-8", newline="\n")
    find.chmod(0o755)
    return script, state, store


def test_precheck_copies_the_root_only_secret_without_systemd_credentials(tmp_path):
    script, state, _ = precheck_helper(tmp_path)
    done = run(tmp_path, script, "precheck", "example-bot",
               env={"TYBOT_TOOLSERVER_IMAGE": IMAGE_ID})
    assert done.returncode == 0, done.stderr
    copy = tmp_path / "secrets" / "example-bot" / "hmac"
    assert copy.read_text(encoding="ascii") == SECRET_VALUE
    host_uid = 1879048192 + 3 * 65536 + 10001
    log = calls(tmp_path)
    assert (f"install -o {host_uid} -g root -m 0400 {posix(state)}/secrets/example-bot/hmac "
            f"{posix(copy)}") in log
    # 키 값은 파일로만 옮긴다 — 명령 인자·출력에 없다
    assert SECRET_VALUE not in log + done.stdout + done.stderr
    text = (ROOT / "deploy" / "tybot-toolserver-run").read_text(encoding="utf-8")
    assert "CREDENTIALS_DIRECTORY" not in text
    unit = (ROOT / "deploy" / "tybot-toolserver@.service").read_text(encoding="utf-8")
    assert "LoadCredential=" not in unit  # systemd 239(Rocky 8)에 없다


@pytest.mark.parametrize("problem", ["missing", "empty", "loose", "file-link", "dir-link"])
def test_precheck_refuses_missing_or_unsafe_secrets(tmp_path, problem):
    import os

    script, _state, store = precheck_helper(tmp_path)
    env = {"TYBOT_TOOLSERVER_IMAGE": IMAGE_ID}
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "hmac").write_text(SECRET_VALUE, encoding="ascii")
    try:
        if problem == "missing":
            (store / "hmac").unlink()
        elif problem == "empty":
            (store / "hmac").write_text("", encoding="ascii")
        elif problem == "loose":
            env["FAKE_LOOSE"] = "/hmac"
        elif problem == "file-link":
            (store / "hmac").unlink()
            os.symlink(elsewhere / "hmac", store / "hmac")
        else:
            shutil.rmtree(store)
            os.symlink(elsewhere, store, target_is_directory=True)
    except OSError:
        pytest.skip("이 환경에서는 심볼릭 링크를 만들 수 없다")
    done = run(tmp_path, script, "precheck", "example-bot", env=env)
    assert done.returncode != 0
    assert "서명 키 원본" in done.stderr
    assert not (tmp_path / "secrets" / "example-bot" / "hmac").exists()
    assert "-m 0400" not in calls(tmp_path)
    assert SECRET_VALUE not in calls(tmp_path) + done.stdout + done.stderr


def test_deploy_allocates_distinct_slots_and_pins_the_image_id(tmp_path):
    quote = chr(34)
    socket_test = "[[ -S " + quote + "$socket" + quote + " ]]"
    state = tmp_path / "state"
    script = prepared(tmp_path, "tybot-toolserver-deploy", {
        "DROPIN_DIR=/etc/systemd/system": "DROPIN_DIR=" + posix(tmp_path / "units"),
        "RUN_DIR=/run/tybot-tools": "RUN_DIR=" + posix(tmp_path / "run"),
        "STATE=/var/lib/tybot-subbots/toolserver": "STATE=" + posix(state),
        "PODMAN=/usr/bin/podman": "PODMAN=" + posix(tmp_path / "bin" / "podman"),
        socket_test: socket_test.replace("-S", "-e"),
    })
    fake_bin(tmp_path)
    if shutil.which("flock") is None:
        # Windows Git Bash 에는 flock 이 없다. 잠금 자체가 아니라 slot 배정 순서를 본다.
        fake = tmp_path / "bin" / "flock"
        fake.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8", newline="\n")
        fake.chmod(0o755)
    for key in ("first-bot", "second-bot", "first-bot"):
        (tmp_path / "run" / key).mkdir(parents=True, exist_ok=True)
        (tmp_path / "run" / key / "run.sock").write_text("", encoding="ascii")
        done = run(tmp_path, script, "apply", key, "sha256:" + IMAGE_ID, SHA)
        assert done.returncode == 0, done.stderr
    slots = {p.name: p.read_text(encoding="ascii").strip() for p in (state / "slots").iterdir()
             if not p.name.startswith(".")}
    assert slots == {"first-bot": "1", "second-bot": "2"}  # 다시 배포해도 slot 은 그대로
    dropin = tmp_path / "units" / "tybot-toolserver@first-bot.service.d" / "image.conf"
    assert dropin.read_text(encoding="ascii") == (
        "[Service]\nEnvironment=TYBOT_TOOLSERVER_IMAGE=" + IMAGE_ID + "\n")
    assert "podman image exists " + IMAGE_ID in calls(tmp_path)


def test_deploy_fails_when_the_approved_image_is_missing(tmp_path):
    script = prepared(tmp_path, "tybot-toolserver-deploy", {
        "PODMAN=/usr/bin/podman": "PODMAN=" + posix(tmp_path / "bin" / "podman"),
        "STATE=/var/lib/tybot-subbots/toolserver": "STATE=" + posix(tmp_path / "state"),
    })
    fake_bin(tmp_path)
    (tmp_path / "bin" / "podman").write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8",
                                             newline="\n")
    done = run(tmp_path, script, "apply", "example-bot", "sha256:" + IMAGE_ID, SHA)
    assert done.returncode != 0
    assert not (tmp_path / "state" / "slots").exists()
    assert "systemctl" not in calls(tmp_path)
