"""분리된 임시 폴더에서 가짜 스킬, 플러그인, 저장소로 시험한다. 진짜 설정은 건드리지 않는다. 사용법: python test_update.py [skills | plugins]"""
import json, os, subprocess, sys, tempfile
from pathlib import Path

T = Path(tempfile.mkdtemp(prefix="skill_updater_test_"))
os.environ |= {"CLAUDE_CONFIG_DIR": str(T / "claude"), "SKILL_UPDATER_AGENTS": str(T / "agents"), "PYTHONIOENCODING": "utf-8", "SKILL_UPDATER_WATCH": str(T / "watch.json")}
os.environ.pop("CLAUDE_CODE_ENTRYPOINT", None)
import update as u
which = u.shutil.which
u.shutil.which = lambda name: None if name == "agent-reach" else which(name)  # 진짜 agent-reach 의 새 버전이 섞이지 않게


def sh(*a, cwd=None):
    return subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True, encoding="utf-8", stdin=subprocess.DEVNULL).stdout.strip()


def commit(repo, files):
    for k, v in files.items():
        (repo / k).parent.mkdir(parents=True, exist_ok=True)
        (repo / k).write_text(v, encoding="utf-8", newline="\n")
    if not (repo / ".git").exists():
        sh("git", "init", "-q", cwd=repo)
    sh("git", "add", "-A", cwd=repo)
    sh("git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", "commit", "-qm", "x", cwd=repo)
    return sh("git", "rev-parse", "HEAD", cwd=repo)


def cli(*a):
    p = subprocess.run([sys.executable, u.__file__, *a], capture_output=True, text=True, encoding="utf-8", stdin=subprocess.DEVNULL)
    return p.returncode, p.stdout + p.stderr


md = lambda name, body: f"---\nname: {name}\ndescription: d\n---\n{body}\n"

def skills():
    # 깃허브에서 설치한 스킬
    src = T / "src"
    old = commit(src, {"skills/demo/SKILL.md": md("demo", "v1"), "skills/demo/a.py": "x = 1\n", "other.txt": "1"})
    demo = T / "agents/skills/demo"
    u.shutil.copytree(src / "skills/demo", demo)
    u.save(u.LOCK, {"version": 3, "skills": {"demo": {"commit": old, "skillPath": "skills/demo/SKILL.md", "sourceUrl": src.as_uri(),
                                                      "skillFolderHash": sh("git", "rev-parse", "HEAD:skills/demo", cwd=src)}}})
    commit(src, {"other.txt": "2"})
    assert u.check()[0] == {}, "스킬과 상관없는 변경은 새 버전이 아니다"
    v2 = commit(src, {"skills/demo/SKILL.md": md("demo", "v2")})
    assert u.check()[0] == {"demo": v2}
    assert cli("apply", "demo")[0], "검사하지 않으면 적용하지 않는다"
    assert "v2" in cli("review", "demo")[1] or (u.WORK / "review/demo/changes.diff").read_text(encoding="utf-8").count("+v2")
    v3 = commit(src, {"skills/demo/SKILL.md": md("demo", "v3")})
    assert cli("apply", "demo")[0] == 0
    assert "v2" in (demo / "SKILL.md").read_text() and u.load(u.LOCK)["skills"]["demo"]["commit"] == v2, "검사한 v2 만 적용한다"
    cli("review", "demo")
    (demo / "a.py").write_text("x = 99\n")
    assert "a.py" in cli("apply", "demo")[1] and "99" in (demo / "a.py").read_text(), "직접 고친 파일을 덮지 않는다"
    (demo / "a.py").write_bytes(b"x = 1\n")
    bad = commit(src, {"skills/demo/a.py": "x = (\n"})
    cli("review", "demo")
    assert cli("apply", "demo")[0] and "v2" in (demo / "SKILL.md").read_text(), "깨진 버전은 적용하지 않는다"
    cli("skip", "demo")
    assert u.check()[0] == {}
    commit(src, {"other.txt": "3"})
    assert u.check()[0] == {}, "건너뛴 버전은 다른 파일이 바뀌어도 다시 알리지 않는다"
    assert cli("rollback", "demo")[0] == 0
    assert "v1" in (demo / "SKILL.md").read_text() and u.load(u.LOCK)["skills"]["demo"]["commit"] == old

    # ~/.claude/skills 에 바로 설치된 스킬, 그리고 기록만 남은 지운 스킬
    direct = T / "claude/skills/demo"
    direct.parent.mkdir(parents=True, exist_ok=True)
    os.rename(demo, direct)
    v4 = commit(src, {"skills/demo/SKILL.md": md("demo", "v4"), "skills/demo/a.py": "x = 1\n"})
    cli("review", "demo")
    assert "+v4" in (u.WORK / "review/demo/changes.diff").read_text(encoding="utf-8")
    assert cli("apply", "demo")[0] == 0 and "v4" in (direct / "SKILL.md").read_text() and not demo.exists()
    # 저장소 맨 위에 SKILL.md 가 있는 스킬
    top = T / "top"
    t1 = commit(top, {"SKILL.md": md("top", "v1")})
    u.shutil.copytree(top, T / "claude/skills/top", ignore=u.shutil.ignore_patterns(".git"))
    u.save(u.LOCK, {"skills": u.load(u.LOCK)["skills"] | {"top": {"commit": t1, "skillPath": "SKILL.md", "sourceUrl": top.as_uri(), "skillFolderHash": t1}}})
    commit(top, {"SKILL.md": md("top", "v2")})
    assert "직접 고친" not in cli("review", "top")[1]
    assert cli("apply", "top")[0] == 0 and "v2" in (T / "claude/skills/top/SKILL.md").read_text()
    assert "top" not in u.check()[0]
    u.rmtree(direct)
    assert "demo" not in u.sources(), "지운 스킬은 다시 깔지 않는다"
    print("ok 스킬")

    # 옮겨 적어 쓰는 원본: 알리기만 한다
    w = T / "w"
    w1 = commit(w, {"g/SKILL.md": md("g", "v1")})
    u.save(u.WATCH, {"g": {"url": w.as_uri(), "sub": "g", "commit": w1, "tree": sh("git", "rev-parse", "HEAD:g", cwd=w), "used_in": "x"}})
    assert "g" not in u.check()[0]
    w2 = commit(w, {"g/SKILL.md": md("g", "v2")})
    assert u.check()[0]["g"] == w2
    cli("review", "g")
    diff = (u.WORK / "review/g/changes.diff").read_text(encoding="utf-8")
    assert "-v1" in diff and "+v2" in diff
    assert cli("apply", "g")[0], "원본은 설치하지 않는다"
    cli("skip", "g")
    assert "g" not in u.check()[0]
    w3 = commit(w, {"g/SKILL.md": md("g", "v3")})
    assert u.check()[0]["g"] == w3
    print("ok 지켜보는 원본")

    # 자기 자신처럼 git 저장소로 설치한 스킬
    me = T / "me"
    g1 = commit(me, {"SKILL.md": md("me", "v1")})
    mine = T / "claude/skills/me"
    mine.parent.mkdir(parents=True, exist_ok=True)
    sh("git", "clone", "-q", me.as_uri(), str(mine))
    g2 = commit(me, {"SKILL.md": md("me", "v2")})
    assert u.check()[0]["me"] == g2
    cli("review", "me")
    code, out = cli("apply", "me")
    assert code == 0, out
    assert "v2" in (mine / "SKILL.md").read_text()
    assert cli("rollback", "me")[0] == 0 and "v1" in (mine / "SKILL.md").read_text()
    print("ok git 스킬 (자기 자신)")

    # 훅: 하루 한 번, 새 버전이 있을 때만
    u.save(u.STATE, {})
    assert "새 버전" in cli("hook")[1] and cli("hook")[1] == ""
    print("ok 훅")


def plugins():
    # 플러그인: 진짜 claude 명령을 임시 설정 폴더로 쓴다
    plug = T / "plug"
    files = lambda v: {".claude-plugin/plugin.json": json.dumps({"name": "pdemo", "version": v}), "skills/s/SKILL.md": md("s", v),
                       ".claude-plugin/marketplace.json": json.dumps({"name": "mk", "owner": {"name": "t"}, "plugins": [{"name": "pdemo", "source": "./"}]})}
    p1 = commit(plug, files("1.0.0"))
    bare = T / "plug.git"
    sh("git", "clone", "-q", "--bare", str(plug), str(bare))
    push = lambda: sh("git", "push", "-q", str(bare), "HEAD", cwd=plug)
    # claude는 file:// 주소를 받지 않아서 가짜 https 주소를 로컬 저장소로 연결한다
    os.environ |= {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{bare.as_uri()}.insteadOf", "GIT_CONFIG_VALUE_0": "https://plug.invalid/plug.git"}
    u.claude("marketplace", "add", "https://plug.invalid/plug.git")
    u.claude("install", "pdemo@mk")
    name = "pdemo@mk"
    assert u.plugin_entry(name)["gitCommitSha"] == p1
    p2 = commit(plug, files("1.1.0")); push()
    assert u.check()[0].get(name) == p2, u.check()
    cli("review", "pdemo")
    code, out = cli("apply", "pdemo")
    assert code == 0 and u.plugin_entry(name)["version"] == "1.1.0", out
    assert cli("rollback", "pdemo")[0] == 0 and u.plugin_entry(name)["version"] == "1.0.0"
    row = next(p for p in json.loads(u.claude("list", "--json")) if p["id"] == name)
    assert row["version"] == "1.0.0" and not row.get("errors"), row
    p3 = commit(plug, files("1.2.0")); push()
    cli("review", "pdemo")
    p4 = commit(plug, files("1.3.0")); push()
    code, out = cli("apply", "pdemo")
    assert code and "다른 버전" in out and u.plugin_entry(name)["version"] == "1.0.0", out
    print("ok 플러그인")


parts = {"skills": skills, "plugins": plugins}
for part in sys.argv[1:] or parts:
    parts[part]()
u.rmtree(T)
