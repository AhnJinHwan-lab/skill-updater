"""설치된 스킬과 플러그인의 새 버전을 찾아 검사용으로 내려받고, 백업한 뒤 적용한다.
사용법: update.py check | review <이름> | apply <이름> [--force] | rollback <이름> | skip <이름> | hook"""
import ast, datetime, hashlib, json, os, re, shutil, subprocess, sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HOME = Path.home()
CLAUDE = Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude")
AGENTS = Path(os.environ.get("SKILL_UPDATER_AGENTS") or HOME / ".agents")  # 시험할 때만 바꾼다
WORK = CLAUDE / "skill-updates"
LOCK = AGENTS / ".skill-lock.json"
PLUGINS = CLAUDE / "plugins" / "installed_plugins.json"
STATE = WORK / "state.json"
WATCH = Path(os.environ.get("SKILL_UPDATER_WATCH") or Path(__file__).with_name("watch.json"))  # 옮겨 적어 쓰는 원본. 알리기만 한다


def load(path, default=None):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def run(*args, timeout=120):
    env = os.environ | {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}  # 로그인 창에서 멈추지 않게
    p = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       stdin=subprocess.DEVNULL, timeout=timeout, env=env)
    if p.returncode:
        raise RuntimeError(f"{' '.join(map(str, args[:4]))}: {(p.stderr or p.stdout).strip()[-600:]}")
    return p.stdout.strip()


def git(repo, *args, **kw):
    return run("git", "-c", "core.autocrlf=false", "-c", "core.symlinks=false", "-C", str(repo), *args, **kw)


def own(folder, *args):
    """사용자가 받은 저장소는 그 컴퓨터의 줄바꿈 설정대로 다뤄야 고친 파일로 잘못 보이지 않는다."""
    return run("git", "-C", str(folder), *args)


def fetch(url, ref="HEAD"):
    repo = WORK / "repos" / re.sub(r"\W+", "_", url)
    if not (repo / ".git").exists():
        repo.mkdir(parents=True, exist_ok=True)
        git(repo, "init", "-q")
        git(repo, "remote", "add", "origin", url)
    git(repo, "fetch", "-q", "--depth", "1", "--filter=blob:none", "origin", ref, timeout=30)
    return repo, git(repo, "rev-parse", "FETCH_HEAD")


def sources():
    """업데이트를 받을 곳을 아는 것들. {이름: 정보}"""
    out = {}
    for name, v in ((load(LOCK) or {}).get("skills") or {}).items():
        # 설치 방법에 따라 ~/.agents 대신 ~/.claude/skills 에 바로 들어 있다. 둘 다 없으면 지운 스킬이다
        folder = next((d for d in (AGENTS / "skills" / name, CLAUDE / "skills" / name) if d.exists()), None)
        if not folder:
            continue
        out[name] = {"kind": "skill", "url": v["sourceUrl"], "sub": v["skillPath"].rpartition("/")[0],  # 저장소 맨 위에 있으면 빈 값
                     "dir": str(folder), "old": v.get("commit"), "tree": v.get("skillFolderHash")}
    for pid, entries in ((load(PLUGINS) or {}).get("plugins") or {}).items():
        market = CLAUDE / "plugins" / "marketplaces" / pid.split("@")[-1]
        rel = (entries[0].get("entryDeclarations") or {}).get("relativeSource")
        if entries[0].get("scope") == "user" and rel and (market / ".git").exists():
            out[pid] = {"kind": "plugin", "url": git(market, "remote", "get-url", "origin"), "sub": rel.removeprefix("./").strip("/") or ".",
                        "dir": entries[0]["installPath"], "old": entries[0].get("gitCommitSha"), "version": entries[0].get("version")}
    for d in (CLAUDE / "skills").iterdir() if (CLAUDE / "skills").exists() else []:
        if (d / ".git").exists() and d.name not in out:
            try:
                out[d.name] = {"kind": "git", "url": git(d, "remote", "get-url", "origin"), "sub": ".", "dir": str(d), "old": git(d, "rev-parse", "HEAD")}
            except RuntimeError:
                pass  # 아직 깃허브에 연결하지 않은 저장소
    seen = (load(STATE) or {}).get("watched", {})
    for name, v in (load(WATCH) or {}).items():
        v = v | seen.get(name, {})
        out.setdefault(name, {"kind": "watch", "url": v["url"], "sub": v["sub"], "dir": None, "old": v["commit"], "tree": v["tree"], "used_in": v["used_in"]})
    return out


def plugin_version(repo, s, commit):
    prefix = "" if s["sub"] == "." else s["sub"] + "/"
    try:
        return json.loads(git(repo, "show", f"{commit}:{prefix}.claude-plugin/plugin.json")).get("version")
    except RuntimeError:
        return None


def ident(s, commit):
    """건너뛸 버전을 가리는 값. 저장소의 다른 파일만 바뀌면 같은 값이다."""
    repo, _ = fetch(s["url"], commit)
    if s["kind"] in ("skill", "watch"):
        return git(repo, "rev-parse", f"{commit}:{s['sub']}")
    return (plugin_version(repo, s, commit) if s["kind"] == "plugin" else None) or commit


def newer(s):
    """새 버전이 있으면 그 커밋, 없으면 None"""
    repo, commit = fetch(s["url"])
    if commit == s["old"]:
        return None
    if s["kind"] in ("skill", "watch"):
        return commit if git(repo, "rev-parse", f"{commit}:{s['sub']}") != s["tree"] else None
    if s["kind"] == "plugin":
        version = plugin_version(repo, s, commit)
        # 버전이 적힌 플러그인은 버전이 바뀌어야 claude plugin update 가 새로 받는다
        return None if version and version == s["version"] else commit
    try:  # 아직 올리지 않은 내 커밋만 앞서 있으면 새 버전이 아니다
        git(s["dir"], "merge-base", "--is-ancestor", commit, "HEAD")
        return None
    except RuntimeError:
        return commit


def check():
    src, found, failed = sources(), {}, {}
    skipped = (load(STATE) or {}).get("skipped", {})

    def one(name):
        try:
            commit = newer(src[name])
            if commit and name in skipped and skipped[name] == ident(src[name], commit):
                commit = None
            return name, commit, None
        except Exception as e:
            return name, None, str(e)

    by_url = {}
    for n in src:
        by_url.setdefault(src[n]["url"], []).append(n)
    with ThreadPoolExecutor(8) as ex:  # 같은 저장소는 한 줄로 처리해야 git 잠금이 겹치지 않는다
        for group in ex.map(lambda names: [one(n) for n in names], by_url.values()):
            for name, commit, err in group:
                if err:
                    failed[name] = err
                elif commit:
                    found[name] = commit
    exe = shutil.which("agent-reach")
    if exe:  # 버전을 지정해 받을 수 없어서 알리기만 한다
        try:
            v = json.loads(run(exe, "update", "--check", timeout=30))["result"]
            if v["update_available"]:
                found["agent-reach"] = v["latest"]
        except Exception as e:
            failed["agent-reach"] = str(e)
    known = {n.split("@")[0] for n in src} | {"agent-reach", "synced"}
    unknown = [d.name for d in (CLAUDE / "skills").iterdir() if not d.name.startswith(".") and d.name not in known] if (CLAUDE / "skills").exists() else []
    return found, failed, unknown, len(src)


def pick(name):
    src = sources()
    hits = [n for n in src if n == name or n.split("@")[0] == name]
    if len(hits) != 1:
        sys.exit(f"'{name}' 을 찾을 수 없음. 가능한 이름: {', '.join(src)}")
    return hits[0], src[hits[0]]


def rmtree(path):
    def fix(fn, p, _):
        os.chmod(p, 0o700)
        fn(p)
    if Path(path).exists():
        shutil.rmtree(path, **({"onexc": fix} if sys.version_info >= (3, 12) else {"onerror": fix}))


def review(name):
    name, s = pick(name)
    commit = newer(s)
    if not commit:
        return print(f"{name}: 새 버전 없음")
    repo, _ = fetch(s["url"], commit)
    git(repo, "checkout", "-q", "-f", commit)
    base = WORK / "review" / re.sub(r"\W+", "_", name)
    rmtree(base)
    new = base / "new"
    shutil.copytree(repo / s["sub"], new, ignore=shutil.ignore_patterns(".git"))
    if s["kind"] == "watch":
        s["dir"] = str(base / "old")
        fetch(s["url"], s["old"])
        git(repo, "checkout", "-q", "-f", s["old"])
        shutil.copytree(repo / s["sub"], s["dir"])
    p = subprocess.run(["git", "diff", "--no-index", "--no-ext-diff", "--ignore-cr-at-eol", "--stat=160", "--patch", s["dir"], str(new)],
                       capture_output=True, stdin=subprocess.DEVNULL)
    (base / "changes.diff").write_bytes(p.stdout)
    state = load(STATE) or {}
    state.setdefault("reviewed", {})[name] = {"commit": commit, "new": str(new)}
    save(STATE, state)
    print(f"{name}\n이전: {s['old']}\n새것: {commit}\n원본: {s['url']}\n바뀐 내용: {base / 'changes.diff'} ({len(p.stdout):,} 바이트)\n새 파일: {new}")
    if s["kind"] == "watch":
        print(f"옮겨 적어 쓰는 곳: {s['used_in']}. 설치하지 않음")
    edits = local_edits(s)
    if edits:
        print("주의, 직접 고친 파일이 있음:", ", ".join(edits))


def local_edits(s):
    if s["kind"] == "git":
        return own(s["dir"], "status", "--porcelain").splitlines()
    if s["kind"] != "skill":
        return []
    try:
        repo, _ = fetch(s["url"], s["old"])
        rows = git(repo, "ls-tree", "-r", f"{s['old']}:{s['sub']}").splitlines()
    except Exception:
        return ["(설치 당시 원본을 못 받아서 비교 못 함)"]
    want = {r.split("\t", 1)[1]: r.split()[2] for r in rows}
    sha = lambda b: hashlib.sha1(b"blob %d\0" % len(b) + b).hexdigest()
    out = []
    for f in Path(s["dir"]).rglob("*"):
        rel = f.relative_to(s["dir"]).as_posix()
        if f.is_file() and "__pycache__" not in rel:
            b = f.read_bytes()
            if want.get(rel) not in (sha(b), sha(b.replace(b"\r\n", b"\n"))):
                out.append(rel)
    return out


def problems(folder, need_skill=True):
    """깨진 파일을 찾는다. 코드를 실행하지는 않는다."""
    folder, out = Path(folder), []
    skills = [folder / "SKILL.md"] if need_skill else list(folder.glob("skills/*/SKILL.md"))
    for f in skills:
        text = f.read_text(encoding="utf-8-sig", errors="replace") if f.exists() else ""
        head = re.match(r"---\r?\n(.*?)\r?\n---", text, re.S)
        if not head or not re.search(r"^name:\s*\S", head[1], re.M) or not re.search(r"^description:\s*\S", head[1], re.M):
            out.append(f"{f.name}: 이름이나 설명이 없음 ({f.parent.name})")
    check_files = folder.rglob("*") if need_skill else [*folder.glob("hooks/**/*"), *folder.glob("skills/**/*"), *folder.glob(".claude-plugin/*")]
    for f in check_files:
        try:
            if ".git" in f.parts or not f.is_file():
                continue
            if f.suffix == ".py":
                ast.parse(f.read_bytes())
            elif f.suffix == ".json":
                json.loads(f.read_text(encoding="utf-8-sig"))
        except (SyntaxError, ValueError) as e:
            out.append(f"{f.relative_to(folder)}: {e}")
    return out


def claude(*args):
    exe = shutil.which("claude")
    if not exe:
        raise RuntimeError("claude 명령을 찾을 수 없음")
    return run(exe, "plugin", *args, timeout=300)


def plugin_entry(name):
    return load(PLUGINS)["plugins"][name][0]


def apply(name, force=False):
    name, s = pick(name)
    if s["kind"] == "watch":
        sys.exit(f"{name} 은 알리기만 하는 원본이라 적용하지 않음. 옮겨 적어 쓰는 곳: {s['used_in']}")
    state = load(STATE) or {}
    r = state.get("reviewed", {}).get(name)
    if not r:
        sys.exit("먼저 review 로 내려받아 검사해야 함")
    edits = local_edits(s)
    if edits and (not force or s["kind"] == "git"):
        sys.exit("직접 고친 파일이 있어 멈춤: " + ", ".join(edits))
    bad = problems(r["new"], s["kind"] != "plugin")
    if bad:
        sys.exit("새 버전에 깨진 파일이 있어 적용하지 않음 (지금 버전 그대로):\n" + "\n".join(bad))

    safe = re.sub(r"[^\w-]+", "_", name)
    backup = WORK / "backups" / f"{safe}-{datetime.datetime.now():%Y%m%d-%H%M%S-%f}"
    backup.parent.mkdir(parents=True, exist_ok=True)
    record = {"kind": s["kind"], "dir": s["dir"], "backup": str(backup), "commit": s["old"], "to": ident(s, r["commit"])}
    if s["kind"] == "skill":
        record["lock"] = load(LOCK)["skills"][name]
    if s["kind"] == "plugin":
        record["entry"] = plugin_entry(name)
    if s["kind"] != "git":
        shutil.copytree(s["dir"], backup)
    state.setdefault("applied", {})[name] = record  # 도중에 꺼져도 rollback 할 수 있게 먼저 적는다
    save(STATE, state)
    try:
        if s["kind"] == "skill":
            swap(r["new"], s["dir"])
            lock = load(LOCK)
            now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            repo, _ = fetch(s["url"], r["commit"])
            lock["skills"][name] |= {"commit": r["commit"], "skillFolderHash": git(repo, "rev-parse", f"{r['commit']}:{s['sub']}"), "updatedAt": now}
            save(LOCK, lock)
        elif s["kind"] == "git":
            own(s["dir"], "fetch", "-q", "origin")
            own(s["dir"], "merge", "-q", "--ff-only", r["commit"])
        else:
            claude("marketplace", "update", name.split("@")[-1])
            claude("update", name)
            e = plugin_entry(name)
            if e.get("gitCommitSha") != r["commit"]:
                raise RuntimeError(f"검사한 버전과 다른 버전이 설치됨: {e.get('gitCommitSha')}")
            row = next((p for p in json.loads(claude("list", "--json")) if p.get("id") == name), None)
            if not row or row.get("errors"):
                raise RuntimeError(f"플러그인을 불러오지 못함: {row and row['errors']}")
        folder = plugin_entry(name)["installPath"] if s["kind"] == "plugin" else s["dir"]
        bad = problems(folder, s["kind"] != "plugin")
        if bad:
            raise RuntimeError("\n".join(bad))
    except Exception as e:
        rollback(name)
        sys.exit(f"적용 실패, 이전 버전으로 되돌림: {e}")
    state["reviewed"].pop(name)
    save(STATE, state)
    print(f"{name}: 적용함. 백업: {backup if s['kind'] != 'git' else s['old']}")


def swap(new, target):
    """폴더를 통째로 바꾼다. 실패하면 원래 폴더를 제자리에 돌려놓는다."""
    target, tmp = Path(target), Path(str(target) + ".new")
    old = Path(str(target) + ".old")
    rmtree(tmp), rmtree(old)
    shutil.copytree(new, tmp)
    if target.exists():
        os.rename(target, old)
    try:
        os.rename(tmp, target)
    except OSError:
        if old.exists():
            os.rename(old, target)
        raise
    rmtree(old)


def rollback(name):
    state = load(STATE) or {}
    hits = [n for n in state.get("applied", {}) if n == name or n.split("@")[0] == name]
    if len(hits) != 1:
        sys.exit(f"'{name}' 의 백업 기록이 없음")
    name, r = hits[0], state["applied"][hits[0]]
    if r["kind"] == "git":
        if own(r["dir"], "status", "--porcelain"):
            sys.exit("직접 고친 파일이 있어 되돌리지 않음")
        own(r["dir"], "reset", "-q", "--hard", r["commit"])
    else:
        swap(r["backup"], r["dir"])
        if r["kind"] == "skill":
            lock = load(LOCK)
            lock["skills"][name] = r["lock"]
            save(LOCK, lock)
        else:
            (Path(r["dir"]) / ".orphaned_at").unlink(missing_ok=True)  # 남아 있으면 Claude Code가 나중에 지운다
            data = load(PLUGINS)
            data["plugins"][name][0] = r["entry"]
            save(PLUGINS, data)
    state["applied"].pop(name)
    state.setdefault("skipped", {})[name] = r["to"]  # 같은 버전을 매일 다시 시도하지 않는다
    save(STATE, state)
    print(f"{name}: 이전 버전으로 되돌림. 이 버전은 건너뛰고 다음 새 버전부터 다시 확인함")


def skip(name):
    name, s = pick(name)
    state = load(STATE) or {}
    commit = state.get("reviewed", {}).pop(name, {}).get("commit") or newer(s)
    if not commit:
        return print(f"{name}: 새 버전 없음")
    if s["kind"] == "watch":  # 반영했든 안 했든 여기까지 본 것으로 적는다
        state.setdefault("watched", {})[name] = {"commit": commit, "tree": ident(s, commit)}
    else:
        state.setdefault("skipped", {})[name] = ident(s, commit)
    save(STATE, state)
    print(f"{name}: {commit[:10]} 은 확인한 것으로 적고 건너뜀")


def hook():
    state, today = load(STATE) or {}, f"{datetime.date.today()}"
    if state.get("checked") == today or os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk"):
        return
    found, failed, _, total = check()
    if total and len(failed) == total:
        return  # 인터넷이 끊긴 것으로 보고 다음에 켤 때 다시 확인한다
    state["checked"] = today
    save(STATE, state)
    if found or failed:
        print("[스킬 업데이트 훅] " + (f"새 버전: {', '.join(found)}. " if found else "") + (f"확인 실패: {', '.join(failed)}. " if failed else "")
              + "사용자의 요청을 먼저 끝낸 뒤 skill-updater 스킬을 Skill 도구로 호출해 처리할 것. 검사를 통과한 업데이트는 묻지 말고 적용하도록 사용자가 미리 승인했음.")


def main():
    for f in (sys.stdout, sys.stderr):
        f.reconfigure(encoding="utf-8")  # 윈도우 기본값(cp949)이면 한글이 깨진다
    cmd, *args = sys.argv[1:] or ["help"]
    if cmd == "hook":
        try:
            hook()
        except Exception as e:  # 오류가 나도 세션 시작은 막지 않는다
            print(f"skill-updater: {e}", file=sys.stderr)
    elif cmd == "check":
        found, failed, unknown, total = check()
        print(f"확인 {total}개, 새 버전 {len(found)}개")
        for n, c in found.items():
            print(f"새 버전: {n} ({c[:10]})")
        for n, e in failed.items():
            print(f"확인 실패: {n}: {e}")
        print("받아올 곳 기록 없음:", ", ".join(unknown) or "없음")
    elif cmd in ("review", "rollback", "skip", "apply") and args:
        {"review": review, "rollback": rollback, "skip": skip}[cmd](args[0]) if cmd != "apply" else apply(args[0], "--force" in args)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
