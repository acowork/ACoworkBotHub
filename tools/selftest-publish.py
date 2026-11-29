#!/usr/bin/env python3
"""Self-test the publish pipeline's incremental behaviour, hermetically.

`selftest.py` proves the *verifier* rejects a tampered package. This proves the
publish pipeline's two rules, which are pure Python and need no Rust:

  1. nothing is republished when no content changed, and the gate can say *why*
     it fired (data / builder / signer);
  2. reuse never trusts bookkeeping — not the changed list, and not a digest
     file that claims a package is current.

Everything runs against a copy of the repo in a temp directory, because
`REPO_ROOT` is derived from the script's own location: mutating the real tree to
test "an agent changed" would leave the working copy dirty if a case failed
halfway, and a test that can corrupt the repo is not a test you can run in CI.

Usage:
  python tools/selftest-publish.py [--keep] [--verbose]
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

SKIP_DIRS = {".git", "dist", ".ci", ".keys", "node_modules", "__pycache__"}
SKIP_FILES = {"registry.digest.json"}

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> bool:
    if cond:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}" + (f"\n        {detail}" if detail else ""))
        failures.append(label)
    return cond


def exact_child(parent: Path, name: str) -> Path:
    """Resolve `name` inside `parent`, requiring an *exact* case match.

    Windows and macOS resolve `detA` to `deta` silently; Linux does not. A
    path that is spelled with the wrong case therefore passes on the developer's
    machine and fails in CI, and the failure reads like a missing file rather
    than like a typo. This helper refuses the wrong spelling everywhere, so
    the mistake fails the same way on every platform.

    It also refuses a name that does not exist at all, which is the ordinary
    case this was written for: a test pointing at a path nobody creates.
    """
    try:
        entries = os.listdir(parent)
    except FileNotFoundError:
        raise AssertionError(f"{parent} does not exist") from None
    if name not in entries:
        close = sorted(e for e in entries if e.lower() == name.lower())
        hint = f" (case-insensitive match: {close})" if close else ""
        raise AssertionError(f"{parent / name} does not exist{hint}")
    return parent / name


def filesystem_is_case_sensitive(root: Path) -> bool:
    """Can this filesystem hold two files whose names differ only in case?

    If it cannot, a case bug in a path literal is invisible here and can only
    be caught in CI - which is why the paths in this file are resolved through
    `exact_child` rather than trusted.

    The probe writes two files that differ only in case and then reads one of
    them back: on a case-insensitive filesystem the second write overwrites
    the first and the content changes, on a case-sensitive one it does not.
    """
    probe = root / ".selftest" / "CaseProbe"
    probe.parent.mkdir(parents=True, exist_ok=True)
    lower = probe.with_name("caseprobe")
    try:
        probe.write_text("upper", encoding="utf-8")
        lower.write_text("lower", encoding="utf-8")
        # If reading the upper-case name gives back the lower-case content,
        # both names are the same file, i.e. the filesystem ignores case.
        return probe.read_text(encoding="utf-8") != "lower"
    except OSError:
        return True
    finally:
        for p in (probe, lower):
            try:
                p.unlink()
            except OSError:
                pass


def run_tool(root: Path, tool: str, *args: str,
             env: dict | None = None) -> subprocess.CompletedProcess:
    """Run a tools/ script inside the fixture.

    `env` is layered on top of the inherited environment: the determinism cases
    need to pin SOURCE_DATE_EPOCH without mutating the parent process.
    """
    run_env = None
    if env:
        run_env = dict(os.environ)
        run_env.update(env)
    return subprocess.run(
        [sys.executable, str(root / "tools" / tool), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(root),
        env=run_env,
    )


def make_fixture(dest: Path) -> Path:
    def ignore(dir_path: str, names: list[str]) -> set[str]:
        skip = {n for n in names if n in SKIP_DIRS or n in SKIP_FILES}
        skip |= {n for n in names if n.endswith((".agent", ".bot"))}
        return skip

    shutil.copytree(REPO_ROOT, dest, ignore=ignore)
    return dest


def _shell_path(path: str) -> str:
    """Spell `path` the way the local bash can execute it.

    On Windows the shell that runs these scripts is Git Bash, which mounts the
    system drive at `/c` and cannot execute a `C:/...` path. `cygpath` is the
    tool that knows the answer; on a POSIX system the path is already right.
    """
    if os.name != "nt":
        return path
    try:
        out = subprocess.run(
            ["cygpath", "-u", path], capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except (OSError, FileNotFoundError):
        pass
    # No cygpath: guess the mount point from the drive letter.
    p = Path(path)
    if len(p.drive) >= 2 and p.drive[1] == ":":
        return "/" + p.drive[0].lower() + p.as_posix()[2:]
    return p.as_posix()


def _bash_for(root: Path) -> str:
    """A bash that can see the same filesystem the fixture lives on.

    On Windows there are two `bash` programs and they do not agree:

    * `C:\\Program Files\\Git\\usr\\bin\\bash.exe` (Git Bash) sees the Windows
      filesystem, with the system drive mounted at `/c`.
    * `C:\\Windows\\System32\\bash.exe` is the WSL launcher. It sees the
      *Linux* filesystem, so `/c/...` does not exist and every path in the
      fixture is missing.

    `subprocess` resolves `bash` through PATH, and on a machine with WSL
    installed that can be the WSL one - which is why a script that works in
    a terminal failed under the test. The interpreter is chosen by asking
    each candidate whether it can see the fixture, rather than by guessing.
    """
    candidates: list[str] = []
    git_bash = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "usr" / "bin" / "bash.exe"
    if git_bash.is_file():
        candidates.append(str(git_bash))
    for name in ("bash", "sh"):
        found = shutil.which(name)
        if found:
            candidates.append(found)

    for cand in candidates:
        try:
            probe = subprocess.run(
                [cand, "-c", "cd . && pwd >/dev/null && test -d tools"],
                capture_output=True, text=True, cwd=str(root),
            )
        except (OSError, FileNotFoundError):
            continue
        if probe.returncode == 0:
            return cand
    raise SystemExit(
        "no bash on this machine can see the fixture directory - the test "
        "cannot run the gate script"
    )


def run_bash(root: Path, script: str, *args: str,
             env: dict | None = None) -> subprocess.CompletedProcess:
    """Run a shell script inside the fixture, the way GitHub runs it.

    GitHub executes every `run:` block as `bash -e {0}`, so a script that
    returns a non-zero exit code aborts there and the lines after it never
    run. That is not a detail of the harness: it is how the workflow behaves,
    and a test that invokes the underlying tool directly cannot see it.

    The script is invoked by its path *relative to the fixture root*, which is
    the working directory. An absolute path would have to be spelled the way
    the local bash understands it - `C:/...` for the Windows one, `/home/...`
    for the Linux one - and that spelling differs per platform. A relative
    path is the same string everywhere.
    """
    run_env = dict(os.environ)
    run_env.update(env or {})
    # The script needs a Python interpreter, and the one on the shell's PATH is
    # not necessarily the one running this test - on Windows there often is no
    # `python` on the shell's PATH at all. The interpreter is handed over in a
    # file rather than an environment variable, because environment variables
    # do not reliably cross the Windows/Unix boundary a shell script sits on.
    run_env.pop("PYTHON", None)
    bash = _bash_for(root)
    return subprocess.run(
        [bash, "-e", f"tools/{script}", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(root),
        env=run_env,
    )


def det_dir(root: Path, label: str) -> Path:
    """The directory holding the determinism build for `label`.

    The name is built here and nowhere else. It used to be spelled out at each
    use site as `.selftest/det{label}` on one line and `.selftest/detA` on
    another - "detA" is "deta" with the wrong case, which Windows and macOS
    resolve silently and Linux does not. The test therefore passed on the
    developer's machine and failed in CI with a FileNotFoundError that looked
    like a missing package.

    One function, one spelling, no way to disagree about the name.
    """
    return root / ".selftest" / f"det{label}"


def _load_tool(name: str):
    """Import a module from tools/, whose files are hyphenated and unimportable."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(name.replace("-", "_"),
                                                  REPO_ROOT / "tools" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def packable_agent_dirs(root: Path) -> list[Path]:
    """The agent directories `ci-pack-all.py` would actually pack, in the fixture.

    Its two-level rule (`bots/<owner>/<name>/`) is what excludes the submission
    template. Re-implementing it here would mean the test measures a directory
    set the pipeline does not use, and every count below would be off by the
    number of templates in the tree.
    """
    pack_all = _load_tool("ci-pack-all")
    return [root / d.relative_to(REPO_ROOT) for d in pack_all.agent_dirs()]


def first_editable_file(agent_dir: Path) -> Path:
    """A file that is provably part of the package digest.

    Picking any file at random would not test anything: hub-only metadata is
    not packed, so editing it changes nothing the digest covers and a case
    would "pass" by failing to trigger. The digest list itself decides.
    """
    pack = _load_tool("pack")
    listed = {d["section_name"] for d in pack.compute_digests(pack.collect_files(agent_dir))}
    for cand in sorted(agent_dir.rglob("*")):
        if cand.is_file():
            rel = cand.relative_to(agent_dir).as_posix()
            if rel in listed or str(cand) in listed:
                return cand
    raise SystemExit(f"no digest-covered file found under {agent_dir}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--keep", action="store_true", help="keep the temp fixture for inspection")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    work = Path(tempfile.mkdtemp(prefix="hubselftest"))
    root = make_fixture(work / "repo")
    keys = root / ".keys"
    (keys / "a").mkdir(parents=True, exist_ok=True)
    (keys / "b").mkdir(parents=True, exist_ok=True)

    for name in ("a", "b"):
        r = run_tool(root, "make-ci-key.py", "--output-dir", str(keys / name), "--ephemeral")
        if r.returncode != 0:
            print(f"FATAL: could not make a key:\n{r.stdout}\n{r.stderr}", file=sys.stderr)
            return 2

    key_a = keys / "a" / "registry.key"
    key_b = keys / "b" / "registry.key"
    dist1 = root / ".selftest" / "dist1"
    empty = root / ".selftest" / "empty.txt"
    empty.parent.mkdir(parents=True, exist_ok=True)
    empty.write_text("", encoding="utf-8")

    agents = packable_agent_dirs(root)
    total = len(agents)
    import tomllib

    all_ids = sorted(
        tomllib.loads((a / "manifest.toml").read_bytes().decode("utf-8"))["agent_id"] for a in agents
    )
    print(f"[selftest-publish] fixture: {total} agent(s) at {root}\n")

    # ---- 1. a cold build packs everything -------------------------------
    print("1) cold build")
    r = run_tool(root, "ci-pack-all.py", "--out", str(dist1), "--key", str(key_a))
    out = r.stdout + r.stderr
    check(r.returncode == 0, "cold build succeeds", out[-400:])
    check(f"{total} packed" in out, f"cold build packs all {total}", out[-300:])
    check("0 reused" in out, "cold build reuses nothing (no --reuse given)", out[-300:])

    # ---- 2. same key, nothing changed -> full reuse ---------------------
    print("\n2) unchanged rebuild")
    dist2 = root / ".selftest" / "dist2"
    r = run_tool(root, "ci-pack-all.py", "--out", str(dist2), "--key", str(key_a),
                 "--reuse", str(dist1), "--changed", str(empty))
    out = r.stdout + r.stderr
    check(r.returncode == 0, "reuse build succeeds", out[-400:])
    check(f"0 packed, {total} reused" in out, f"nothing repacked when nothing changed (0/{total})",
          out[-300:])
    same = all(
        (dist1 / p.name).read_bytes() == (dist2 / p.name).read_bytes()
        for p in dist1.glob("*.bot")
    )
    check(same, "reused bytes are identical to the published ones")

    # ---- 3. key rotation -> reuse refused -------------------------------
    print("\n3) signing key rotation")
    dist3 = root / ".selftest" / "dist3"
    r = run_tool(root, "ci-pack-all.py", "--out", str(dist3), "--key", str(key_b),
                 "--reuse", str(dist1), "--changed", str(empty))
    out = r.stdout + r.stderr
    check(r.returncode == 0, "rotation build succeeds", out[-400:])
    check(f"{total} packed, 0 reused" in out,
          f"every package is re-signed under a new key ({total}/{total})", out[-300:])
    check("re-signed for a new key" in out, "the refusal is reported, not silent", out[-300:])

    # ---- 4. the changed list is honoured --------------------------------
    print("\n4) one agent marked changed")
    one = agents[0]
    listed = root / ".selftest" / "one.txt"
    manifest = tomllib.loads((one / "manifest.toml").read_bytes().decode("utf-8"))
    listed.write_text(manifest["agent_id"] + "\n", encoding="utf-8")
    dist4 = root / ".selftest" / "dist4"
    r = run_tool(root, "ci-pack-all.py", "--out", str(dist4), "--key", str(key_a),
                 "--reuse", str(dist1), "--changed", str(listed))
    out = r.stdout + r.stderr
    check(r.returncode == 0, "incremental build succeeds", out[-400:])
    check(f"1 packed, {total - 1} reused" in out, "exactly one package is rebuilt", out[-300:])

    # ---- 5. the changed list LIES -------------------------------------
    print("\n5) changed list contradicts the source tree")
    target_file = first_editable_file(one)
    original = target_file.read_bytes()
    target_file.write_bytes(original + b"\n")
    dist5 = root / ".selftest" / "dist5"
    r = run_tool(root, "ci-pack-all.py", "--out", str(dist5), "--key", str(key_a),
                 "--reuse", str(dist1), "--changed", str(empty))
    out = r.stdout + r.stderr
    check(r.returncode == 0, "build with a lying list still succeeds", out[-400:])
    check(f"1 packed, {total - 1} reused" in out,
          "content check repacks the modified agent despite the empty list", out[-300:])
    target_file.write_bytes(original)

    # ---- 6. the gate: unchanged, changed, reverted ----------------------
    print("\n6) content gate")
    dg0 = root / ".selftest" / "digest0.json"
    r = run_tool(root, "registry-digest.py", "--out", str(dg0), "--packages", str(dist1),
                 "--key", str(key_a))
    check(r.returncode == 0, "baseline digest written", (r.stdout + r.stderr)[-300:])

    r = run_tool(root, "registry-digest.py", "--compare", str(dg0), "--packages", str(dist1),
                 "--key", str(key_a))
    check(r.returncode == 2, "unchanged tree -> exit 2 (no publish)",
          (r.stdout + r.stderr)[-300:])
    check("NOT NEEDED" in r.stdout + r.stderr, "the gate says so in words",
          (r.stdout + r.stderr)[-300:])

    changed_out = root / ".selftest" / "gate_changed.txt"
    target_file.write_bytes(original + b"\n")
    r = run_tool(root, "registry-digest.py", "--compare", str(dg0), "--packages", str(dist1),
                 "--key", str(key_a), "--changed-out", str(changed_out))
    body = r.stdout + r.stderr
    check(r.returncode == 0, "changed agent -> exit 0 (publish required)", body[-300:])
    names = changed_out.read_text(encoding="utf-8").split() if changed_out.exists() else []
    check(names == [manifest["agent_id"]],
          f"the gate names exactly the changed agent, got {names}", body[-300:])
    target_file.write_bytes(original)

    r = run_tool(root, "registry-digest.py", "--compare", str(dg0), "--packages", str(dist1),
                 "--key", str(key_a))
    check(r.returncode == 2, "reverting the change -> no publish again",
          (r.stdout + r.stderr)[-300:])

    # ---- 7. builder-only change ----------------------------------------
    print("\n7) builder changed, data untouched")
    builder = root / "tools" / "pack.py"
    pack_original = builder.read_bytes()
    builder.write_bytes(pack_original + b"\n# selftest: builder touched\n")
    changed_out.unlink(missing_ok=True)
    r = run_tool(root, "registry-digest.py", "--compare", str(dg0), "--packages", str(dist1),
                 "--key", str(key_a), "--changed-out", str(changed_out))
    body = r.stdout + r.stderr
    check(r.returncode == 0, "builder change alone triggers a publish", body[-300:])
    check("builder changed" in body, "and it is attributed to the builder", body[-300:])
    names = changed_out.read_text(encoding="utf-8").split() if changed_out.exists() else []
    check(sorted(names) == sorted(all_ids),
          f"a builder change rebuilds every package, got {len(names)}/{total}", body[-300:])
    builder.write_bytes(pack_original)

    # ---- 7b. signer rotation is an envelope change too -----------------
    print("\n7b) signer rotated")
    changed_out.unlink(missing_ok=True)
    r = run_tool(root, "registry-digest.py", "--compare", str(dg0), "--packages", str(dist1),
                 "--key", str(key_b), "--changed-out", str(changed_out))
    body = r.stdout + r.stderr
    check(r.returncode == 0, "a rotated key triggers a publish", body[-300:])
    names = changed_out.read_text(encoding="utf-8").split() if changed_out.exists() else []
    check(sorted(names) == sorted(all_ids),
          f"a rotated key re-signs every package, got {len(names)}/{total}", body[-300:])

    # ---- 8. line endings are not content -------------------------------
    print("\n8) platform line endings")
    builder.write_bytes(pack_original.replace(b"\r\n", b"\n"))
    r = run_tool(root, "registry-digest.py", "--compare", str(dg0), "--packages", str(dist1),
                 "--key", str(key_a))
    check(r.returncode == 2,
          "CRLF vs LF in builder code does not force a republish",
          (r.stdout + r.stderr)[-300:])
    builder.write_bytes(pack_original)

    # ---- 9. the same source builds the same bytes ----------------------
    # The fixture has no .git, so the stamp comes from SOURCE_DATE_EPOCH (or the
    # 1980 fallback). Either way the point is the property, not the source:
    # nothing in a package may depend on when the build ran.
    print("\n9) deterministic package bytes")
    stamp_mod = _load_tool("buildtime")
    signing_mod = _load_tool("signing")
    epoch_a, epoch_b = 1_700_000_000, 1_700_000_001
    det: dict[str, dict[str, bytes]] = {}
    for label, epoch in (("a", epoch_a), ("b", epoch_a), ("c", epoch_b)):
        out_dir = det_dir(root, label)
        r = run_tool(root, "ci-pack-all.py", "--out", str(out_dir), "--key", str(key_a),
                     env={"SOURCE_DATE_EPOCH": str(epoch)})
        check(r.returncode == 0, f"determinism build {label} succeeds", (r.stdout + r.stderr)[-300:])
        # Read the result back through the exact-case resolver: on a
        # case-insensitive filesystem a mis-spelled path would silently work,
        # and the test would keep passing on the developer's machine while
        # failing on Linux.
        built = exact_child(out_dir.parent, out_dir.name)
        det[label] = {f.name: f.read_bytes() for f in sorted(built.glob("*.bot"))}
    check(len(det["a"]) == total, f"determinism build produced all {total} packages",
          f"got {len(det['a'])}")
    check(det["a"] == det["b"], "same epoch twice -> byte-identical packages",
          f"{sum(1 for k in det['a'] if det['a'][k] != det['b'].get(k))} of {total} differ")
    check(det["a"] != det["c"], "a different epoch changes the bytes (the stamp is really in there)")

    import zipfile as _zip
    from io import BytesIO as _BytesIO

    sample = sorted(det["a"])[0]
    entries = _zip.ZipFile(_BytesIO(det["a"][sample])).infolist()
    want = stamp_mod.zip_date(epoch_a)
    check(all(e.date_time == want for e in entries),
          "entries carry the UTC build stamp, not the local clock",
          f"want {want}, got {sorted({e.date_time for e in entries})[:2]}")
    check(all(e.compress_type == _zip.ZIP_STORED for e in entries),
          "stored, so the bytes cannot depend on the zlib build")
    check(all(e.external_attr == 0o644 << 16 and e.create_system == 0 for e in entries),
          "entry attributes are explicit, not interpreter defaults")

    pack_mod = _load_tool("pack")
    det_a = det_dir(root, "a")
    verified = pack_mod.verify_package(exact_child(det_a.parent, det_a.name) / sample)
    check(verified.get("signing_time") == stamp_mod.utc_stamp(epoch_a),
          "the signed signing_time equals the build stamp",
          f"got {verified.get('signing_time')!r} want {stamp_mod.utc_stamp(epoch_a)!r}")
    check(verified.get("ok", True) is True, "the deterministic package still verifies",
          str(verified)[:200])

    # ---- 10. the index is reproducible too -------------------------------
    print("\n10) deterministic index")
    idx = {}
    for label, epoch in (("a", epoch_a), ("b", epoch_a), ("c", epoch_b)):
        target = root / ".selftest" / f"index{label}.json"
        r = run_tool(root, "build-index.py", "--packages",
                     str(exact_child(det_a.parent, det_a.name)),
                     "--out", str(target), env={"SOURCE_DATE_EPOCH": str(epoch)})
        check(r.returncode == 0, f"index build {label} succeeds", (r.stdout + r.stderr)[-300:])
        idx[label] = target.read_bytes() if target.exists() else b""
    check(bool(idx["a"]) and idx["a"] == idx["b"],
          "same epoch -> identical index.json (generated_at is not wall clock)")
    check(idx["a"] != idx["c"], "different epoch -> different index.json")

    # ---- 11. a seed that ends in a whitespace byte ----------------------
    # The seed is raw bytes. If a random seed happens to end in 0x09, 0x0a,
    # 0x0d or 0x20, stripping the file turns it into a 31-byte key and the
    # whole pipeline dies with "expected a 32-byte Ed25519 seed". That is one
    # seed in twenty, so it failed the CI self test intermittently and looked
    # like a flake. This case is forced here so it can never be a flake again.
    print("\n11) a seed whose last byte looks like whitespace")
    ws_key = root / ".selftest" / "ws.key"
    ws_key.parent.mkdir(parents=True, exist_ok=True)
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    for last in (b"\x09", b"\x0a", b"\x0d", b"\x20", b"\x00"):
        k = Ed25519PrivateKey.from_private_bytes(bytes(range(31)) + last)
        ws_key.write_bytes(k.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        ))
        try:
            signing_mod.load_ed25519_private_key(ws_key)
            ok = True
            detail = ""
        except Exception as exc:  # noqa: BLE001
            ok = False
            detail = str(exc)
        check(ok, f"a seed ending in {last!r} loads unchanged", detail)
    # The public key must match, i.e. the bytes really were preserved.
    ws_key.write_bytes(bytes(range(31)) + b"\x0a")
    loaded = signing_mod.load_ed25519_private_key(ws_key)
    expected_pub = Ed25519PrivateKey.from_private_bytes(bytes(range(31)) + b"\x0a").public_key()
    check(loaded.public_key().public_bytes_raw() == expected_pub.public_bytes_raw(),
          "the loaded key is the same key, byte for byte")

    # ---- 12. the paths this file names must exist with the exact case ----
    # This test used to read `.selftest/detA` while creating `.selftest/deta`.
    # On Windows and macOS that resolves; on Linux it does not, so the test
    # passed on the developer's machine and failed in CI - which is why the
    # failure looked like a missing package rather than a typo.
    print("\n12) path literals resolve with the exact case on every platform")
    case_sensitive = filesystem_is_case_sensitive(root)
    print(f"  (this filesystem is {'case-sensitive' if case_sensitive else 'case-insensitive'})")
    for label in ("a", "b", "c"):
        d = det_dir(root, label)
        try:
            exact_child(d.parent, d.name)
            ok = True
            detail = ""
        except AssertionError as exc:
            ok = False
            detail = str(exc)
        check(ok, f"{d.name} exists with exactly that name", detail)
    # The resolver itself must refuse a wrong-case name even where the
    # filesystem would happily accept it. "detA" differs from the real "deta"
    # only in case, and it is exactly the spelling that used to break CI.
    real = det_dir(root, "a").name
    wrong_case = real.swapcase()  # differs from `real` only in case, by construction
    try:
        exact_child(det_dir(root, "a").parent, wrong_case)
        ok = False
        detail = "the resolver accepted a wrong-case name"
    except AssertionError as exc:
        ok = True
        detail = str(exc)
    check(ok, f"the resolver rejects '{wrong_case}' where the real name is '{real}'", detail)
    if not case_sensitive:
        print("  NOTE  this filesystem ignores case, so the assertions above are the "
              "only thing standing between a typo and a red CI run")

    # ---- 13. the gate script, run the way GitHub runs it ---------------
    # `registry-digest.py --compare` exits 2 to mean "nothing to publish".
    # GitHub runs every `run:` block under `bash -e`, which aborts at the
    # first non-zero exit, so the workflow used to die with exit 2 on every
    # push that did not change the registry - while this test, which called
    # the Python tool directly, stayed green the whole time.
    #
    # The fix is to run the real script, under the real shell, with the real
    # flags. A test that measures a different thing from the one that ships
    # is how both this bug and the `detA` bug got in.
    print("\n13) the publish gate, run under 'bash -e' the way GitHub runs it")
    gate_out = root / ".selftest" / "gate_output.txt"
    # The script reads the baseline from .ci/registry.digest.json - the same
    # place the workflow puts it.
    baseline = root / ".ci" / "registry.digest.json"
    (root / ".ci").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(dg0, baseline)
    (root / ".keys" / "registry.key").parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(key_a, root / ".keys" / "registry.key")
    # Hand the script the interpreter that is running this test. It is passed
    # in a file, not an environment variable, because environment variables do
    # not reliably cross the Windows/Unix boundary a shell script sits on.
    #
    # The path is written the way the shell that will run it can execute it:
    # Git Bash resolves `C:/x` and `/c/x` differently, and only one of them
    # works on a given machine. `bash -c 'cygpath ...'` is the shell's own
    # answer to that question.
    (root / ".ci").mkdir(parents=True, exist_ok=True)
    py_path = _shell_path(sys.executable)
    (root / ".ci" / "python-path").write_text(py_path, encoding="utf-8")

    # (a) nothing changed -> the gate must succeed and say publish=false.
    gate_out.write_text("", encoding="utf-8")
    r = run_bash(root, "gate-step.sh", env={"GITHUB_OUTPUT": str(gate_out)})
    body = r.stdout + r.stderr
    check(r.returncode == 0,
          "an unchanged tree does NOT fail the workflow",
          body[-400:])
    check("publish=false" in gate_out.read_text(encoding="utf-8"),
          "and it reports publish=false", body[-300:])

    # (b) something changed -> the gate must succeed and say publish=true.
    target_file.write_bytes(original + b"\n")
    gate_out.write_text("", encoding="utf-8")
    r = run_bash(root, "gate-step.sh", env={"GITHUB_OUTPUT": str(gate_out)})
    body = r.stdout + r.stderr
    check(r.returncode == 0, "a changed tree does not fail the workflow", body[-400:])
    check("publish=true" in gate_out.read_text(encoding="utf-8"),
          "and it reports publish=true", body[-300:])
    target_file.write_bytes(original)

    # (c) force -> the gate is overridden and everything is republished.
    gate_out.write_text("", encoding="utf-8")
    r = run_bash(root, "gate-step.sh",
                 env={"GITHUB_OUTPUT": str(gate_out), "FORCE": "true"})
    body = r.stdout + r.stderr
    check(r.returncode == 0, "force does not fail the workflow", body[-400:])
    check("publish=true" in gate_out.read_text(encoding="utf-8"),
          "force ignores the content gate and republishes", body[-300:])

    # (d) no baseline at all -> a full build, not a failure.
    baseline.unlink(missing_ok=True)
    gate_out.write_text("", encoding="utf-8")
    r = run_bash(root, "gate-step.sh", env={"GITHUB_OUTPUT": str(gate_out)})
    body = r.stdout + r.stderr
    check(r.returncode == 0, "a missing baseline does not fail the workflow", body[-400:])
    check("publish=true" in gate_out.read_text(encoding="utf-8"),
          "a missing baseline means a full build", body[-300:])

    # (e) the deploy decision. The site is deployed only when its content or
    # its code moved, so the commit that was deployed last decides.
    baseline.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(dg0, baseline)
    deployed = root / ".ci" / "deployed-commit"

    deployed.write_text("some-other-commit\n", encoding="utf-8")
    gate_out.write_text("", encoding="utf-8")
    r = run_bash(root, "gate-step.sh",
                 env={"GITHUB_OUTPUT": str(gate_out), "GITHUB_SHA": "abc123"})
    body = r.stdout + r.stderr
    check("deploy=true" in gate_out.read_text(encoding="utf-8"),
          "a new commit means the site is deployed", body[-300:])

    deployed.write_text("abc123\n", encoding="utf-8")
    gate_out.write_text("", encoding="utf-8")
    r = run_bash(root, "gate-step.sh",
                 env={"GITHUB_OUTPUT": str(gate_out), "GITHUB_SHA": "abc123"})
    body = r.stdout + r.stderr
    check("deploy=false" in gate_out.read_text(encoding="utf-8"),
          "the same commit means the site is not deployed again", body[-300:])
    deployed.unlink(missing_ok=True)

    # ---- 14. the "has upstream moved?" report never blocks ------------
    # `sync-official.py --check --report-only` asks a question that by nature
    # fires on every commit upstream makes: "is master ahead of what we
    # publish?". It must report and exit 0, always.
    #
    # It used to hard-fail on one input: a whitelisted package that the
    # compared ref does not carry. That is not a mirror problem, it is the
    # answer to the question being asked ("upstream does not have this yet"),
    # and failing on it blocked the very PR that was bringing the hub up to
    # date - the PR that whitelisted the package in the first place.
    #
    # The fixture is a real git repo, because the tool reads the main repo
    # through `git archive` and a ref that does not exist must stay an error
    # (that is a broken checkout, not "upstream moved").
    print("\n14) the 'has upstream moved?' report never blocks")
    fake_main = root / ".selftest" / "fake-main-repo"
    fake_main.mkdir(parents=True, exist_ok=True)

    def git_in(repo: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(repo), *args],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace")

    git_in(fake_main, "init", "-q", "-b", "master")
    git_in(fake_main, "config", "user.email", "selftest@example.invalid")
    git_in(fake_main, "config", "user.name", "selftest")
    # A main repo whose bots/ tree holds NONE of the whitelisted packages -
    # the "upstream is behind" shape, and the case that used to be fatal.
    (fake_main / "bots").mkdir(exist_ok=True)
    (fake_main / "README.md").write_text("empty upstream\n", encoding="utf-8")
    git_in(fake_main, "add", "-A")
    git_in(fake_main, "commit", "-q", "-m", "upstream with no bots")
    empty_sha = git_in(fake_main, "rev-parse", "HEAD").stdout.strip()

    r = run_tool(root, "sync-official.py", "--main-repo", str(fake_main),
                 "--main-ref", empty_sha, "--check", "--report-only")
    body = r.stdout + r.stderr
    check(r.returncode == 0,
          "report-only exits 0 even when the compared ref has none of the "
          "packages", body[-400:])
    check("::warning" in body,
          "report-only reports the lag as a warning, not an error", body[-400:])

    # The strict mode is the hand-edit alarm. It MUST still fail when the
    # mirror does not match - weakening it to fix the report-only bug would
    # remove the alarm that catches a hand-edited mirror.
    r = run_tool(root, "sync-official.py", "--main-repo", str(fake_main),
                 "--main-ref", empty_sha, "--check")
    body = r.stdout + r.stderr
    check(r.returncode != 0,
          "the strict --check still fails when the mirror does not match",
          body[-400:])

    # A ref that does not exist is an environment error, not "upstream moved" -
    # it must stay an error in BOTH modes, or a broken clone would look like a
    # clean bill of health.
    for mode in (["--check", "--report-only"], ["--check"]):
        r = run_tool(root, "sync-official.py", "--main-repo", str(fake_main),
                     "--main-ref", "no-such-ref", *mode)
        body = r.stdout + r.stderr
        check(r.returncode != 0,
              f"a ref that does not exist is still an error ({' '.join(mode)})",
              body[-400:])

    if not args.keep:
        shutil.rmtree(work, ignore_errors=True)
    else:
        print(f"\n[selftest-publish] fixture kept at {root}")

    if failures:
        print(f"[selftest-publish] {len(failures)} FAILURE(S): " + "; ".join(failures),
              file=sys.stderr)
        return 1
    print("[selftest-publish] OK: the publish pipeline is incremental, honest about "
          "bookkeeping, and refuses to reuse a package across a key rotation")
    return 0


if __name__ == "__main__":
    sys.exit(main())
