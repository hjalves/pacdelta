import gzip
import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
import unittest.mock
from compression import zstd
from pathlib import Path

from pacdelta import client, db, diff, server
from pacdelta.manifest import Index, Manifest, manifest_path, object_path
from pacdelta.tar import iter_entries, with_owner

DATA = Path(__file__).parent / "data"
OLD = DATA / "core-old.db"
NEW = DATA / "core-new.db"
# valid tar owner fields (uid, gid, uname, gname) of another developer
OTHER_OWNER = b"001750 \0" * 2 + b"someone".ljust(32, b"\0") + b"users".ljust(32, b"\0")


def reown(raw: bytes, owner: bytes) -> bytes:
    """Rewrite every header of a database with another owner (like another dev running repo-add)."""
    tar = db.gzip_decompress(raw)
    entries, end = iter_entries(tar)
    body = b"".join(with_owner(e.header, owner) + e.data for e in entries)
    return db.gzip_compress(body + tar[end:])


class RoundTrip(unittest.TestCase):
    def test_split_and_assemble_is_byte_exact(self):
        for path in (OLD, NEW):
            raw = path.read_bytes()
            tar = db.gzip_decompress(raw)
            split = db.split_tar(tar)
            for chunking in (
                db.Chunking.average(1),
                db.Chunking.average(3, families=True),
                db.Chunking.average(1000, hot=frozenset({b"linux", b"glibc"})),
            ):
                buckets = db.make_buckets(split.packages, chunking)
                self.assertEqual(db.assemble_tar(buckets, split.owner, split.tar_size), tar)
            self.assertEqual(db.gzip_compress(tar), raw)

    def test_owner_does_not_affect_buckets(self):
        raw = OLD.read_bytes()
        other = b"001750 \0" * 2 + b"someone".ljust(32, b"\0") + b"users".ljust(32, b"\0")
        a = db.split_tar(db.gzip_decompress(raw))
        b = db.split_tar(db.gzip_decompress(reown(raw, other)))
        self.assertNotEqual(a.owner, b.owner)
        chunking = db.Chunking.average(3)
        self.assertEqual(db.make_buckets(a.packages, chunking), db.make_buckets(b.packages, chunking))


class Chunks(unittest.TestCase):
    def setUp(self):
        self.packages = db.split_tar(db.gzip_decompress(NEW.read_bytes())).packages

    def bases(self, chunks):
        return [sorted({p.base for p in chunk}) for chunk in chunks]

    def test_split_packages_stay_together(self):
        for chunk in db.Chunking.average(1).make_chunks(self.packages):
            self.assertEqual(len({p.base for p in chunk}), 1)
        self.assertTrue(any(len(c) > 1 for c in db.Chunking.average(1).make_chunks(self.packages)))

    def test_removing_a_base_only_touches_its_neighbourhood(self):
        chunking = db.Chunking.average(3)
        before = {db.content_id(b) for b in db.make_buckets(self.packages, chunking)}
        victim = self.packages[len(self.packages) // 2].base
        after = db.make_buckets([p for p in self.packages if p.base != victim], chunking)
        changed = [b for b in after if db.content_id(b) not in before]
        self.assertLessEqual(len(changed), 1)  # the victim's chunk (possibly merged with the next)
        self.assertGreater(len(before), 50)

    def test_hot_bases_get_their_own_chunk(self):
        chunking = db.Chunking.average(1000, hot=frozenset({b"linux", b"systemd"}))
        bases = self.bases(chunking.make_chunks(self.packages))
        self.assertIn([b"linux"], bases)
        self.assertIn([b"systemd"], bases)

    def test_family_cuts(self):
        for bases in self.bases(db.Chunking.average(1000, families=True).make_chunks(self.packages)):
            self.assertEqual(len({b.split(b"-", 1)[0] if b"-" in b else b"" for b in bases}), 1)

    def test_rejects_split_depends_layout(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as t:
            for name, data in (("a-1-1/", None), ("a-1-1/depends", b"%DEPENDS%\nb\n"), ("a-1-1/desc", b"%NAME%\na\n")):
                info = tarfile.TarInfo(name)
                if data is None:
                    info.type = tarfile.DIRTYPE
                    t.addfile(info)
                else:
                    info.size = len(data)
                    t.addfile(info, io.BytesIO(data))
        with self.assertRaisesRegex(db.UnsupportedDatabase, "single-desc layout"):
            db.split_tar(buf.getvalue())


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pacdelta-test-"))
        self.out = self.tmp / "out"
        self.dbpath = self.tmp / "pacman" / "sync"
        self.dbpath.mkdir(parents=True)
        self.mirror = self.tmp / "mirror" / "core" / "os" / "x86_64"
        self.mirror.mkdir(parents=True)
        shutil.copy(NEW, self.mirror / "core.db")
        self.mirror_url = (self.tmp / "mirror").as_uri() + "/$repo/os/$arch"
        self.server_url = self.out.as_uri()
        self.cache = self.tmp / "cache"
        # never this machine's pacman configuration
        servers = unittest.mock.patch.object(client, "repo_servers", return_value=[])
        servers.start()
        self.addCleanup(servers.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def publish(self, path: Path, mtime: int = 1_700_000_000):
        staged = self.tmp / "staging" / "core.db"
        staged.parent.mkdir(exist_ok=True)
        shutil.copy(path, staged)
        server.main(["import", str(self.out), str(staged), "--mtime", str(mtime)])

    def client(self) -> client.Client:
        return client.Client(self.server_url, self.dbpath, None, self.cache)

    def sync(self, *extra: str) -> int:
        args = ["sync", "--server", self.server_url, "--dbpath", str(self.dbpath), "--cache", str(self.cache)]
        if "--seed" not in extra:
            args.append("--no-seed")
        return client.main([*args, *extra])

    def manifest(self) -> Manifest:
        manifest_id = Index.from_bytes((self.out / "index.json").read_bytes()).repos["core"].manifest
        return Manifest.from_compressed(manifest_id, (self.out / manifest_path(manifest_id)).read_bytes())

    def local(self) -> bytes:
        return (self.dbpath / "core.db").read_bytes()

    def test_patch_update(self):
        self.publish(OLD)
        self.publish(NEW, mtime=1_700_000_123)
        shutil.copy(OLD, self.dbpath / "core.db")
        c = self.client()
        index, _ = c.fetch_index()
        result = c.sync_repo("core", index)
        self.assertEqual(result.status, "patch")
        self.assertEqual(result.requests, 1)
        self.assertLess(result.downloaded, 30 * 1024)
        self.assertEqual(self.local(), NEW.read_bytes())
        self.assertEqual(os.stat(self.dbpath / "core.db").st_mtime, 1_700_000_123)

    def test_patches_reuse_cached_normalized_archives(self):
        mid = self.tmp / "mid.db"
        mid.write_bytes(reown(OLD.read_bytes(), OTHER_OWNER))
        self.publish(OLD, mtime=1_700_000_000)
        history = self.out / ".pacdelta" / "history" / "core"
        cached = history / f"{db.sha256(OLD.read_bytes())[:16]}.tar.zst"
        self.assertTrue(cached.exists())
        cached.write_bytes(b"garbage")  # a broken cache is rebuilt from the database
        self.publish(mid, mtime=1_700_000_100)
        self.assertNotEqual(cached.read_bytes(), b"garbage")
        server.main(["config", str(self.out), "--set", "patch_versions=1"])
        self.publish(NEW, mtime=1_700_000_200)
        self.assertFalse(cached.exists())  # pruned with its database
        self.assertEqual(len(list(history.glob("*.tar.zst"))), len(list(history.glob("*.db"))))
        for path in (OLD, mid):
            shutil.copy(path, self.dbpath / "core.db")
            c = self.client()
            index, _ = c.fetch_index()
            result = c.sync_repo("core", index)
            self.assertEqual(result.status, "patch" if path == mid else "delta")
            self.assertEqual(self.local(), NEW.read_bytes())

    def reference_diff(self, old: Path, new: Path, old_time: int, new_time: int, fmt: int = 1) -> dict:
        """The diff from whole databases read with tarfile (format 1: as archpkgdb-fetcher computes it)."""

        def read(path: Path) -> dict:
            with tarfile.open(path, "r:gz") as tar:
                return {
                    os.path.dirname(m.name): diff.parse_desc(tar.extractfile(m).read().decode())
                    for m in tar.getmembers()
                    if m.isfile() and os.path.basename(m.name) == "desc"
                }

        if fmt == 2:
            sides = [
                {"time": t, "sha256": db.sha256(p.read_bytes()), "size": p.stat().st_size}
                for p, t in ((old, old_time), (new, new_time))
            ]
            return __import__("json").loads(diff.render_v2("core", "x86_64", *sides, read(old), read(new)))
        added, removed = diff.changes(read(old), read(new))
        sides = [
            diff.side(t, p.stat().st_size, db.sha256(p.read_bytes())) for p, t in ((old, old_time), (new, new_time))
        ]
        return __import__("json").loads(diff.render(*sides, added, removed))

    def test_diff_matches_a_full_comparison(self):
        mid = self.tmp / "mid.db"
        mid.write_bytes(reown(OLD.read_bytes(), OTHER_OWNER))  # same packages, other bytes
        self.publish(OLD, mtime=1_700_000_000)
        self.publish(mid, mtime=1_700_003_600)
        self.publish(NEW, mtime=1_700_007_200)
        json_ = __import__("json")
        base = ["diff", "core", "--server", self.server_url, "--cache", str(self.cache), "--dbpath", str(self.dbpath)]
        args = [*base, "--format", "1"]
        out = io.TextIOWrapper(io.BytesIO())
        with unittest.mock.patch("sys.stdout", out), unittest.mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(client.main([*args, "-o", "-"]), 0)  # latest against the one before
        got = json_.loads(out.buffer.getvalue())
        self.assertEqual(got, self.reference_diff(mid, NEW, 1_700_003_600, 1_700_007_200))
        self.assertTrue(got["added"] and got["removed"])
        self.assertEqual(got["current"]["modified_at"], "2023-11-15T00:13:20Z")
        names = {d["name"] for d in got["added"].values()} & {d["name"] for d in got["removed"].values()}
        self.assertTrue(names)  # updates: removed and added under the same name

        # one file per version, named and dated like pub.archpkg.org's
        with unittest.mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(client.main([*args, "--since", "2023-11-14", "--dir", str(self.tmp / "d")]), 0)
        files = sorted((self.tmp / "d").rglob("*.diff.json.zst"))
        self.assertEqual(
            [f.relative_to(self.tmp / "d").as_posix() for f in files],
            ["2023-11-14/20231114-231320.core.x86_64.db.diff.json.zst",
             "2023-11-15/20231115-001320.core.x86_64.db.diff.json.zst"],
        )  # fmt: skip
        first = json_.loads(zstd.decompress(files[0].read_bytes()))
        self.assertEqual(first, self.reference_diff(OLD, mid, 1_700_000_000, 1_700_003_600))
        self.assertEqual((first["added"], first["removed"]), ({}, {}))  # same packages
        self.assertEqual(files[1].stat().st_mtime, 1_700_007_200)

        # a diff written under the old to-the-minute name counts as written...
        legacy = self.tmp / "l"
        (legacy / "2023-11-14").mkdir(parents=True)
        (legacy / "2023-11-15").mkdir(parents=True)
        files[0].rename(legacy / "2023-11-14/20231114-2313.core.x86_64.db.diff.json.zst")
        # ...but one of another version under it does not: that version is still written
        (legacy / "2023-11-15/20231115-0013.core.x86_64.db.diff.json.zst").write_bytes(
            (legacy / "2023-11-14/20231114-2313.core.x86_64.db.diff.json.zst").read_bytes()
        )
        with unittest.mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(client.main([*args, "--since", "2023-11-14", "--dir", str(legacy)]), 0)
        self.assertEqual(
            sorted(f.relative_to(legacy).as_posix() for f in legacy.rglob("*.diff.json.zst")),
            ["2023-11-14/20231114-2313.core.x86_64.db.diff.json.zst",
             "2023-11-15/20231115-0013.core.x86_64.db.diff.json.zst",
             "2023-11-15/20231115-001320.core.x86_64.db.diff.json.zst"],
        )  # fmt: skip

        # a name taken by a diff of another version is an error, not a silent skip
        taken = legacy / "2023-11-15/20231115-001320.core.x86_64.db.diff.json.zst"
        taken.write_bytes((legacy / "2023-11-14/20231114-2313.core.x86_64.db.diff.json.zst").read_bytes())
        with unittest.mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(client.main([*args, "--since", "2023-11-14", "--dir", str(legacy)]), 1)
        self.assertIn("name clash, not written", err.getvalue())

        # --from/--to: any two versions; a version kept whole (no manifest) is read in full
        weird = self.tmp / "weird.db"
        weird.write_bytes(gzip.compress(db.gzip_decompress(OLD.read_bytes()), compresslevel=9, mtime=0))
        self.publish(weird, mtime=1_700_010_800)
        target = self.tmp / "x.json.zst"
        with unittest.mock.patch("sys.stderr", new_callable=io.StringIO):
            code = client.main([*args, "--from", "2023-11-14T22:13:20", "--to", "2023-11-15T03:00", "-o", str(target)])
        self.assertEqual(code, 0)
        self.assertEqual(
            json_.loads(zstd.decompress(target.read_bytes())),
            self.reference_diff(OLD, weird, 1_700_000_000, 1_700_010_800),
        )

    def test_diff_format_2(self):
        mid = self.tmp / "mid.db"
        mid.write_bytes(reown(OLD.read_bytes(), OTHER_OWNER))
        self.publish(OLD, mtime=1_700_000_000)
        self.publish(mid, mtime=1_700_003_600)
        self.publish(NEW, mtime=1_700_007_200)
        json_ = __import__("json")
        base = ["diff", "core", "--server", self.server_url, "--cache", str(self.cache), "--dbpath", str(self.dbpath)]
        out = io.TextIOWrapper(io.BytesIO())
        with unittest.mock.patch("sys.stdout", out), unittest.mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(client.main([*base, "--from", "2023-11-14T22:13:20", "-o", "-"]), 0)
        got = json_.loads(out.buffer.getvalue())
        self.assertEqual(got, self.reference_diff(OLD, NEW, 1_700_000_000, 1_700_007_200, fmt=2))
        self.assertEqual((got["format"], got["repo"], got["arch"]), (2, "core", "x86_64"))
        self.assertEqual(got["to"]["time"], "2023-11-15T00:13:20Z")
        s = got["summary"]
        self.assertEqual(
            (s["added"], s["removed"], s["updated"]), tuple(len(got[k]) for k in ("added", "removed", "updated"))
        )
        self.assertTrue(got["updated"])
        name, entry = next(iter(got["updated"].items()))
        self.assertEqual(list(entry), ["base", "from", "to", "changes", "package"])
        self.assertNotEqual(entry["from"], entry["to"])
        self.assertEqual(entry["package"]["version"], entry["to"])
        self.assertNotIn("name", entry["package"])
        self.assertNotIn("pgpsig", entry["package"])
        for package in got["added"].values():
            self.assertNotIn("pgpsig", package)

    def test_desc_changes(self):
        old = {
            "version": "1-1",
            "sha256sum": "a",
            "packager": "A",
            "csize": 10,
            "depends": ["glibc", "zlib", "zlib"],
            "license": ["GPL"],
            "url": "u",
        }
        new = {"version": "1-2", "sha256sum": "b", "packager": "B", "csize": 12,
               "depends": ["zlib", "glibc", "openssl"], "conflicts": ["x"], "url": "u"}  # fmt: skip
        self.assertEqual(
            diff.desc_changes(old, new),
            {
                "packager": {"from": "A", "to": "B"},
                "csize": {"from": 10, "to": 12},
                "depends": {"added": ["openssl"]},  # reordered and deduplicated: not a change
                "conflicts": {"added": ["x"]},
                "license": {"removed": ["GPL"]},
            },
        )
        # a rebuild: same version, another file
        doc = __import__("json").loads(
            diff.render_v2(
                "core", "x86_64", {"time": 0, "sha256": "0", "size": 1}, {"time": 1, "sha256": "1", "size": 1},
                {"p-1-1": {"name": "p", "base": "p", "version": "1-1", "sha256sum": "a", "pgpsig": "x"}},
                {"p-1-1": {"name": "p", "base": "p", "version": "1-1", "sha256sum": "b", "pgpsig": "y"}},
            )
        )  # fmt: skip
        self.assertEqual(doc["updated"]["p"]["from"], doc["updated"]["p"]["to"])
        self.assertEqual(doc["updated"]["p"]["changes"], {})

    def test_archive_log_and_bulk_import(self):
        staged = self.tmp / "staging" / "core.db"
        staged.parent.mkdir()
        for path, mtime in ((OLD, 1_700_000_000), (NEW, 1_700_003_600)):
            shutil.copy(path, staged)
            server.main(["import", str(self.out), str(staged), "--mtime", str(mtime), "--no-patches"])
        self.assertFalse(any((self.out / "patches").rglob("*.pdp")) if (self.out / "patches").exists() else False)
        lines = (self.out / ".pacdelta" / "archive" / "core.jsonl").read_text().splitlines()
        entries = [__import__("json").loads(line) for line in lines]
        self.assertEqual([e["time"] for e in entries], [1_700_000_000, 1_700_003_600])
        self.assertEqual(entries[1]["sha256"], db.sha256(NEW.read_bytes()))
        self.assertTrue(all(e["manifest"] for e in entries))
        # versions are still remembered, so the next normal publish can build patches
        self.publish(OLD, mtime=1_700_007_200)
        self.assertTrue(any((self.out / "patches").rglob("*.pdp")))

    def test_unreproducible_version_is_kept_raw(self):
        weird = self.tmp / "staging" / "core.db"
        weird.parent.mkdir()
        weird.write_bytes(gzip.compress(db.gzip_decompress(NEW.read_bytes()), compresslevel=9, mtime=0))
        # published, but reported: exit status 3, and `raw` lists it
        self.assertEqual(server.main(["import", str(self.out), str(weird)]), server.EXIT_UNREPRODUCIBLE)
        entry = __import__("json").loads((self.out / ".pacdelta" / "archive" / "core.jsonl").read_text())
        self.assertIsNone(entry["manifest"])
        self.assertIn("not reproducible", entry["reason"])
        self.assertEqual((self.out / entry["raw"]).read_bytes(), weird.read_bytes())  # published whole
        out = io.StringIO()
        with unittest.mock.patch("sys.stdout", out):
            self.assertEqual(server.main(["raw", str(self.out)]), server.EXIT_UNREPRODUCIBLE)
        self.assertIn("not reproducible", out.getvalue())

    def test_empty_database_is_kept_raw_quietly(self):
        empty = self.tmp / "staging" / "core.db"
        empty.parent.mkdir()
        empty.write_bytes(db.gzip_compress(bytes(10240)))
        self.assertEqual(server.main(["import", str(self.out), str(empty)]), 0)
        entry = __import__("json").loads((self.out / ".pacdelta" / "archive" / "core.jsonl").read_text())
        self.assertEqual(entry["reason"], "empty")
        self.assertEqual((self.out / entry["raw"]).read_bytes(), empty.read_bytes())
        out = io.StringIO()
        with unittest.mock.patch("sys.stdout", out):
            self.assertEqual(server.main(["raw", str(self.out)]), 0)
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(server.main(["raw", str(self.out), "--all"]), 0)
        self.assertIn("empty", out.getvalue())
        # entries recorded before reasons were: classified from the file
        log = self.out / ".pacdelta" / "archive" / "core.jsonl"
        log.write_text(log.read_text().replace(',"reason":"empty"', ""))
        self.assertEqual(server.main(["raw", str(self.out)]), 0)

    def test_corrupt_patch_falls_back_to_buckets(self):
        self.publish(OLD)
        self.publish(NEW)
        for path in (self.out / "patches").rglob("*.pdp"):
            data = bytearray(path.read_bytes())
            data[-20] ^= 0xFF
            path.write_bytes(bytes(data))
        shutil.copy(OLD, self.dbpath / "core.db")
        c = self.client()
        index, _ = c.fetch_index()
        self.assertEqual(c.sync_repo("core", index).status, "delta")
        self.assertEqual(self.local(), NEW.read_bytes())

    def test_bucket_update(self):
        self.publish(OLD)
        self.publish(NEW, mtime=1_700_000_123)
        shutil.rmtree(self.out / "patches")  # client too far behind for a patch
        shutil.copy(OLD, self.dbpath / "core.db")

        c = self.client()
        index, _ = c.fetch_index()
        result = c.sync_repo("core", index)
        self.assertEqual(result.status, "delta")
        self.assertEqual(self.local(), NEW.read_bytes())
        self.assertEqual(os.stat(self.dbpath / "core.db").st_mtime, 1_700_000_123)

        self.assertLess(result.requests, len(self.manifest().objects) / 2)  # fetched only some buckets
        self.assertTrue(any((self.cache / "dicts").iterdir()))

        self.assertEqual(c.sync_repo("core", index).status, "current")
        self.assertFalse((self.tmp / "pacman" / "db.lck").exists())

    def test_cli_sync_and_check(self):
        self.publish(NEW)
        shutil.copy(OLD, self.dbpath / "core.db")
        check = ["check", "--server", self.server_url, "--dbpath", str(self.dbpath)]
        self.assertEqual(client.main(check), 0)
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.local(), NEW.read_bytes())
        self.assertEqual(client.main(check), 1)

    def test_sync_without_permission(self):
        self.publish(NEW)
        shutil.copy(OLD, self.dbpath / "core.db")
        self.dbpath.chmod(0o555)
        try:
            if os.access(self.dbpath, os.W_OK):
                self.skipTest("running as root")
            with self.assertRaises(SystemExit) as cm:
                self.sync()
            self.assertIn("no permission to update", str(cm.exception.code))
            self.assertIn("--dbpath", str(cm.exception.code))
        finally:
            self.dbpath.chmod(0o755)

    def test_os_errors_have_no_traceback(self):
        self.publish(NEW)
        args = ["get", "core", "--at", "2030-01-01", "--server", self.server_url, "--cache", str(self.cache)]
        with unittest.mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            code = client.main([*args, "-o", str(self.tmp / "missing" / "core.db")])
        self.assertEqual(code, 1)
        self.assertIn("No such file or directory", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())

    def test_fresh_install_uses_mirror(self):
        self.publish(NEW)
        self.assertEqual(self.sync("--repo", "core", "--mirror", self.mirror_url), 0)
        self.assertEqual(self.local(), NEW.read_bytes())

    def test_corrupt_object_falls_back_to_mirror(self):
        self.publish(NEW)
        shutil.copy(OLD, self.dbpath / "core.db")
        manifest = self.manifest()
        old_ids = set(self.client().local_buckets(manifest, frozenset()))
        victim = next(i for i in manifest.objects if i not in old_ids)
        (self.out / object_path(manifest.zstd_dict, victim)).write_bytes(b"garbage")
        os.utime(self.dbpath / "core.db", (1, 1))  # older than the mirror's
        self.assertEqual(self.sync("--mirror", self.mirror_url), 0)
        self.assertEqual(self.local(), NEW.read_bytes())

    # --- matching the user's mirror ---------------------------------------------

    def on_mirror(self, path: Path, mtime: int):
        shutil.copy(path, self.mirror / "core.db")
        os.utime(self.mirror / "core.db", (mtime, mtime))

    def mirror_client(self) -> client.Client:
        return client.Client(self.server_url, self.dbpath, self.mirror_url, self.cache, match_mirror=True)

    def test_stale_mirror_gets_its_own_version(self):
        mid = self.tmp / "mid.db"  # OLD with another owner: same packages, different bytes
        mid.write_bytes(reown(OLD.read_bytes(), OTHER_OWNER))
        self.publish(OLD, mtime=1_700_000_000)
        self.publish(mid, mtime=1_700_000_100)
        self.publish(NEW, mtime=1_700_000_200)
        self.on_mirror(mid, 1_700_000_100)  # the server already has NEW, the mirror not yet
        shutil.copy(OLD, self.dbpath / "core.db")
        os.utime(self.dbpath / "core.db", (1_700_000_000, 1_700_000_000))
        c = self.mirror_client()
        index, _ = c.fetch_index()
        result = c.sync_repo("core", index)
        self.assertEqual(result.status, "delta")
        self.assertEqual(self.local(), mid.read_bytes())
        self.assertEqual(os.stat(self.dbpath / "core.db").st_mtime, 1_700_000_100)
        self.assertEqual(c.sync_repo("core", index).status, "current")
        # the mirror catches up: now a patch to the latest
        self.on_mirror(NEW, 1_700_000_200)
        result = c.sync_repo("core", index)
        self.assertEqual(result.status, "patch")
        self.assertEqual(self.local(), NEW.read_bytes())
        self.assertEqual(os.stat(self.dbpath / "core.db").st_mtime, 1_700_000_200)

    def test_seed_with_the_mirror_version(self):
        self.publish(OLD, mtime=1_700_000_000)
        self.publish(NEW, mtime=1_700_000_200)
        self.on_mirror(OLD, 1_700_000_000)
        seed = self.seed(OLD, mtime=1_600_000_000)
        c = client.Client(self.server_url, self.dbpath, self.mirror_url, self.cache, [seed], match_mirror=True)
        index, _ = c.fetch_index()
        self.assertEqual(c.sync_repo("core", index).status, "seeded")
        self.assertEqual(self.local(), OLD.read_bytes())
        self.assertEqual(os.stat(self.dbpath / "core.db").st_mtime, 1_700_000_000)

    def test_local_newer_than_mirror_is_kept(self):
        self.publish(OLD, mtime=1_700_000_000)
        self.publish(NEW, mtime=1_700_000_200)
        self.on_mirror(OLD, 1_700_000_000)
        shutil.copy(OLD, self.dbpath / "core.db")
        os.utime(self.dbpath / "core.db", (1_700_000_100, 1_700_000_100))  # e.g. from a faster mirror
        c = self.mirror_client()
        index, _ = c.fetch_index()
        result = c.sync_repo("core", index)
        self.assertEqual(result.status, "current")
        self.assertIn("ahead of your mirror", result.note)
        self.assertEqual(os.stat(self.dbpath / "core.db").st_mtime, 1_700_000_100)

    def test_mirror_ahead_of_server_downloads_from_mirror(self):
        self.publish(OLD, mtime=1_700_000_100)
        self.on_mirror(NEW, 1_700_000_300)  # the server hasn't seen it yet
        older = reown(OLD.read_bytes(), OTHER_OWNER)
        (self.dbpath / "core.db").write_bytes(older)
        os.utime(self.dbpath / "core.db", (1_700_000_000, 1_700_000_000))
        c = self.mirror_client()
        index, _ = c.fetch_index()
        result = c.sync_repo("core", index)
        self.assertEqual(result.status, "mirror")
        self.assertIn("2023-11-14 22:18:20 UTC, which the pacdelta server doesn't have yet", result.note)
        self.assertIn("its newest is of 2023-11-14 22:15:00 UTC", result.note)
        self.assertEqual(self.local(), NEW.read_bytes())
        self.assertEqual(os.stat(self.dbpath / "core.db").st_mtime, 1_700_000_300)

    def test_version_the_server_missed_is_explained(self):
        mid = reown(OLD.read_bytes(), OTHER_OWNER)
        self.publish(OLD, mtime=1_700_000_000)
        self.publish(NEW, mtime=1_700_000_200)
        (self.tmp / "mid.db").write_bytes(mid)
        self.on_mirror(self.tmp / "mid.db", 1_700_000_100)  # published and replaced between two checks
        shutil.copy(OLD, self.dbpath / "core.db")
        os.utime(self.dbpath / "core.db", (1_700_000_000, 1_700_000_000))
        with unittest.mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(self.sync("--mirror", self.mirror_url), 0)
        self.assertIn("full download: your mirror has the version of 2023-11-14 22:15:00 UTC", out.getvalue())
        self.assertIn("never saw (it has none between 2023-11-14 22:13:20 UTC and", out.getvalue())
        self.assertEqual(self.local(), mid)

    def test_history_error_is_explained(self):
        self.publish(OLD, mtime=1_700_000_000)
        self.publish(NEW, mtime=1_700_000_200)
        shutil.rmtree(self.out / "history")
        self.on_mirror(NEW, 1_700_000_200)
        shutil.copy(OLD, self.dbpath / "core.db")
        os.utime(self.dbpath / "core.db", (1_700_000_000, 1_700_000_000))
        c = self.mirror_client()
        index, _ = c.fetch_index()
        result = c.sync_repo("core", index)
        self.assertEqual(result.status, "mirror")
        self.assertIn("cannot get the server's list of versions for 2023-11: curl", result.note)

    def test_verbose_explains_the_steps(self):
        self.publish(OLD)
        self.publish(NEW, mtime=1_700_000_123)
        shutil.rmtree(self.out / "patches")
        for flag, expected in (("-v", True), ("-q", False)):
            shutil.copy(OLD, self.dbpath / "core.db")
            with (
                unittest.mock.patch("sys.stdout", new_callable=io.StringIO),
                unittest.mock.patch("sys.stderr", new_callable=io.StringIO) as err,
            ):
                self.assertEqual(self.sync(flag), 0)
            for text in ("local database", "can start from", "no patch", "not in the local databases"):
                self.assertEqual(text in err.getvalue(), expected, text)

    def test_unreachable_mirror_leaves_database(self):
        self.publish(OLD, mtime=1_700_000_000)
        self.publish(NEW, mtime=1_700_000_200)
        shutil.copy(OLD, self.dbpath / "core.db")
        missing = (self.tmp / "nowhere").as_uri() + "/$repo/os/$arch"
        with unittest.mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(self.sync("--mirror", missing), 1)
        self.assertIn("no mirror answered", err.getvalue())
        self.assertEqual(self.local(), OLD.read_bytes())
        # --latest follows the server whatever the mirror has
        self.assertEqual(self.sync("--mirror", missing, "--latest", "-q"), 0)
        self.assertEqual(self.local(), NEW.read_bytes())

    def test_next_mirror_when_one_fails(self):
        self.publish(OLD, mtime=1_700_000_000)
        self.publish(NEW, mtime=1_700_000_200)
        self.on_mirror(OLD, 1_700_000_000)
        missing = (self.tmp / "nowhere").as_uri() + "/$repo/os/$arch"
        c = client.Client(self.server_url, self.dbpath, [missing, self.mirror_url], self.cache, match_mirror=True)
        index, _ = c.fetch_index()
        with unittest.mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(c.sync_repo("core", index).status, "mirror")  # nothing local to build on
        self.assertEqual(self.local(), OLD.read_bytes())

    def test_cli_check_follows_the_mirror(self):
        self.publish(OLD, mtime=1_700_000_000)
        self.publish(NEW, mtime=1_700_000_200)
        self.on_mirror(OLD, 1_700_000_000)
        shutil.copy(OLD, self.dbpath / "core.db")
        os.utime(self.dbpath / "core.db", (1_700_000_000, 1_700_000_000))
        check = ["check", "--server", self.server_url, "--dbpath", str(self.dbpath), "--mirror", self.mirror_url]
        with unittest.mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(client.main(check), 1)
            self.assertEqual(client.main([*check, "--latest"]), 0)
        self.assertIn("ahead of your mirror", out.getvalue())
        self.on_mirror(NEW, 1_700_000_200)
        with unittest.mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(client.main(check), 0)

    def test_mirror_last_modified_over_http(self):
        result = subprocess.CompletedProcess([], 0, b"Wed, 09 Dec 2026 13:20:05 GMT", b"")
        with unittest.mock.patch.object(client, "_run_curl", return_value=result) as curl:
            self.assertEqual(client.last_modified("https://example.org/core.db"), 1_796_822_405)
        self.assertIn("--head", curl.call_args.args[0])
        empty = subprocess.CompletedProcess([], 0, b"", b"")
        with unittest.mock.patch.object(client, "_run_curl", return_value=empty), self.assertRaises(client.FetchError):
            client.last_modified("https://example.org/core.db")

    def test_unreproducible_snapshot_is_published_without_delta(self):
        weird = self.tmp / "weird.db"
        weird.write_bytes(gzip.compress(db.gzip_decompress(NEW.read_bytes()), compresslevel=9, mtime=0))
        self.publish(weird)
        index = Index.from_bytes((self.out / "index.json").read_bytes())
        self.assertIsNone(index.repos["core"].manifest)

    def seed(self, path: Path, mtime: int = 1_700_000_456) -> Path:
        seed = self.tmp / "checkup-db" / "sync"
        seed.mkdir(parents=True, exist_ok=True)
        shutil.copy(path, seed / "core.db")
        os.utime(seed / "core.db", (mtime, mtime))
        return seed

    def test_current_seed_is_copied_without_download(self):
        self.publish(OLD)
        self.publish(NEW)
        shutil.copy(OLD, self.dbpath / "core.db")
        seed = self.seed(NEW)
        c = client.Client(self.server_url, self.dbpath, None, self.cache, [seed])
        index, _ = c.fetch_index()
        result = c.sync_repo("core", index)
        self.assertEqual((result.status, result.downloaded, result.requests), ("seeded", 0, 0))
        self.assertEqual(self.local(), NEW.read_bytes())
        self.assertEqual(os.stat(self.dbpath / "core.db").st_mtime, 1_700_000_456)
        self.assertEqual((seed / "core.db").read_bytes(), NEW.read_bytes())  # seeds are never written

    def test_patch_from_seed_when_local_db_is_missing(self):
        self.publish(OLD)
        self.publish(NEW)
        c = client.Client(self.server_url, self.dbpath, None, self.cache, [self.seed(OLD)])
        index, _ = c.fetch_index()
        result = c.sync_repo("core", index)
        self.assertEqual((result.status, result.requests), ("patch", 1))
        self.assertEqual(self.local(), NEW.read_bytes())

    def test_buckets_from_seed(self):
        self.publish(OLD)
        self.publish(NEW)
        shutil.rmtree(self.out / "patches")
        c = client.Client(self.server_url, self.dbpath, None, self.cache, [self.seed(OLD)])
        index, _ = c.fetch_index()
        result = c.sync_repo("core", index)
        self.assertEqual(result.status, "delta")
        self.assertLess(result.requests, len(self.manifest().objects) / 2)
        self.assertEqual(self.local(), NEW.read_bytes())

    def test_tampered_seed_is_ignored(self):
        self.publish(NEW)
        shutil.copy(OLD, self.dbpath / "core.db")
        seed = self.seed(OLD)
        (seed / "core.db").unlink()
        (seed / "core.db").symlink_to(NEW)  # symlinks are refused, even to the right file
        self.assertEqual(self.sync("--seed", str(seed), "--quiet"), 0)
        self.assertEqual(self.local(), NEW.read_bytes())
        self.assertNotEqual(os.stat(self.dbpath / "core.db").st_mtime, 1_700_000_456)

    def test_default_cache(self):
        env = {"XDG_CACHE_HOME": str(self.tmp / "xdg")}
        with unittest.mock.patch.dict(os.environ, env), unittest.mock.patch("os.geteuid", return_value=1000):
            self.assertEqual(client.default_cache(), self.tmp / "xdg" / "pacdelta")
        with unittest.mock.patch("os.geteuid", return_value=0):
            self.assertEqual(client.default_cache(), Path("/var/cache/pacdelta"))

    def test_default_seeds(self):
        env = {"CHECKUPDATES_DB": "/x/db", "SUDO_UID": "1000", "TMPDIR": "/t"}
        with unittest.mock.patch.dict(os.environ, env), unittest.mock.patch("os.getuid", return_value=0):
            self.assertEqual(
                client.default_seeds(),
                [
                    Path("/x/db/sync"),
                    Path("/t/checkup-db-1000/sync"),
                    Path("/t/checkup-db-0/sync"),
                    client.DEFAULT_DBPATH,
                ],
            )

    def test_retrain_hot_list_and_dictionary(self):
        self.publish(OLD)
        self.publish(NEW)
        old_dict = self.manifest().zstd_dict
        server.main(["config", str(self.out), "--set", "hot_min=1", "--set", "avg_bases=8"])
        server.main(["train", str(self.out), "--hot", "--dict"])
        manifest = self.manifest()
        self.assertIsNotNone(manifest.hot)
        self.assertNotEqual(manifest.zstd_dict, old_dict)
        shutil.copy(OLD, self.dbpath / "core.db")
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.local(), NEW.read_bytes())
        server.main(["gc", str(self.out), "--keep", "1"])
        self.assertFalse((self.out / "objects" / old_dict).exists())

    def get(self, at: str, *extra: str) -> bytes:
        out = self.tmp / "got.db"
        args = ["get", "core", "--at", at, "-o", str(out), "--server", self.server_url, "--cache", str(self.cache)]
        self.assertEqual(client.main([*args, "--dbpath", str(self.dbpath), *extra]), 0)
        return out.read_bytes()

    def test_history_and_get(self):
        self.publish(OLD, mtime=1_700_000_000)  # 2023-11-14 22:13:20 UTC
        self.publish(NEW, mtime=1_700_100_000)
        server.main(["train", str(self.out), "--hot"])  # republished: same version, new manifest
        listing = __import__("json").loads((self.out / "history" / "core.json").read_text())
        self.assertEqual(listing["months"], ["2023-11"])
        versions = client.HistoryMonth.from_compressed(
            (self.out / "history" / "core" / "2023-11.json.zst").read_bytes()
        ).versions
        self.assertEqual([v.time for v in versions], [1_700_000_000, 1_700_100_000])
        self.assertEqual(versions[-1].manifest, self.manifest().compressed()[0])  # the newest manifest

        self.assertEqual(self.get("2023-11-14T23:00"), OLD.read_bytes())
        self.assertEqual(os.stat(self.tmp / "got.db").st_mtime, 1_700_000_000)
        self.assertEqual(self.get("2023-11-15T01:00+02:00"), OLD.read_bytes())  # 23:00 UTC
        self.assertEqual(self.get("2023-12-25"), NEW.read_bytes())
        shutil.copy(NEW, self.dbpath / "core.db")  # local buckets are reused, never written
        self.assertEqual(self.get("2023-11-15"), OLD.read_bytes())
        self.assertEqual((self.dbpath / "core.db").read_bytes(), NEW.read_bytes())
        with self.assertRaises(SystemExit):
            self.get("2023-11-14T21:00")  # before the first version

    def test_get_unreproducible_version(self):
        weird = self.tmp / "weird.db"
        weird.write_bytes(gzip.compress(db.gzip_decompress(NEW.read_bytes()), compresslevel=9, mtime=0))
        self.publish(weird)
        self.assertEqual(self.get("2024-01-01"), weird.read_bytes())

    def test_history_publishes_privately_kept_raw_versions(self):
        self.publish(OLD)
        log = self.out / ".pacdelta" / "archive" / "core.jsonl"
        private = self.out / ".pacdelta" / "archive" / "raw" / "core" / "x.db"
        private.parent.mkdir(parents=True)
        private.write_bytes(b"old raw")
        log.write_text(
            log.read_text()
            + '{"time":1700000100,"published":1,"sha256":"%s","manifest":null,"raw":"archive/raw/core/x.db"}\n'
            % ("ab" * 32)
        )
        server.main(["history", str(self.out)])
        self.assertEqual((self.out / "raw" / "core" / f"{'ab' * 32}.db").read_bytes(), b"old raw")
        entries = [__import__("json").loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([e["size"] for e in entries], [len(OLD.read_bytes()), len(b"old raw")])

    def test_cli_history(self):
        self.publish(OLD, mtime=1_700_000_000)
        self.publish(NEW, mtime=1_700_100_000)
        with unittest.mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            client.main(["history", "core", "--server", self.server_url, "--since", "2023-11-15"])
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        self.assertIn("2023-11-16 02:00:00 UTC", out.getvalue())

    def test_store_is_locked_while_open(self):
        import fcntl

        with server.Store(self.out), (self.out / ".pacdelta" / "lock").open("a") as other:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with (self.out / ".pacdelta" / "lock").open("a") as other:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)  # released

    def test_gc_keeps_recent_objects(self):
        self.publish(OLD)
        self.publish(NEW)
        server.main(["gc", str(self.out), "--keep", "1"])
        self.assertEqual(len(list((self.out / "manifests").iterdir())), 1)
        shutil.copy(OLD, self.dbpath / "core.db")
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.local(), NEW.read_bytes())

    def test_gc_by_age(self):
        day = 86400
        now = int(time.time())
        other = b"001750 \0" * 2 + b"someone".ljust(32, b"\0") + b"users".ljust(32, b"\0")
        old_again = self.tmp / "old-again.db"
        old_again.write_bytes(reown(OLD.read_bytes(), other))  # same packages, another sha256
        self.publish(NEW, mtime=now - 500 * day)  # deleted
        self.publish(OLD, mtime=now - 400 * day)  # current when the last 365 days began: kept
        self.publish(old_again, mtime=now - 100 * day)
        new_only = {object_path(m.zstd_dict, i) for m in [self.manifest_of(now - 500 * day)] for i in m.objects}
        new_only -= {object_path(m.zstd_dict, i) for m in [self.manifest()] for i in m.objects}
        self.assertTrue(new_only)

        server.main(["gc", str(self.out), "--days", "365"])

        self.assertTrue(all(not (self.out / p).exists() for p in new_only))
        self.assertEqual(len(list((self.out / "manifests").iterdir())), 2)

        def when(days_ago: int) -> str:
            return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - days_ago * day))

        with self.assertRaises(SystemExit):
            self.get(when(450))
        self.assertEqual(self.get(when(380)), OLD.read_bytes())  # before the window, still current in it
        self.assertEqual(self.get(when(50)), old_again.read_bytes())
        listing = __import__("json").loads((self.out / "history" / "core.json").read_text())
        self.assertEqual(len(listing["months"]), 2)
        self.assertEqual(
            sorted(p.name.removesuffix(".json.zst") for p in (self.out / "history" / "core").iterdir()),
            listing["months"],
        )
        log = (self.out / ".pacdelta" / "archive" / "core.jsonl").read_text().splitlines()
        self.assertEqual(len(log), 3)  # the private log still lists every version
        # publishing goes on as normal, and gc is idempotent
        self.publish(NEW, mtime=now)
        server.main(["gc", str(self.out), "--days", "365"])
        self.assertEqual(self.get(when(0)), NEW.read_bytes())

    def manifest_of(self, mtime: int) -> Manifest:
        entries = [
            __import__("json").loads(line)
            for line in (self.out / ".pacdelta" / "archive" / "core.jsonl").read_text().splitlines()
        ]
        manifest_id = next(e["manifest"] for e in entries if e["time"] == mtime)
        return Manifest.from_compressed(manifest_id, (self.out / manifest_path(manifest_id)).read_bytes())


if __name__ == "__main__":
    unittest.main()


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "pacdelta-checkupdates"


class CheckupdatesScript(unittest.TestCase):
    """scripts/pacdelta-checkupdates with fake pacman-conf and checkupdates."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pacdelta-test-"))
        self.out = self.tmp / "out"
        staged = self.tmp / "staging" / "core.db"
        staged.parent.mkdir()
        shutil.copy(NEW, staged)
        server.main(["import", str(self.out), str(staged)])
        self.system = self.tmp / "var-lib-pacman"
        (self.system / "sync").mkdir(parents=True)
        (self.system / "local").mkdir()
        shutil.copy(OLD, self.system / "sync" / "core.db")
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.calls = self.tmp / "calls"
        src = Path(client.__file__).resolve().parents[1]
        self.tool(
            "pacman-conf",
            f"""
            if [[ $1 == DBPath ]]; then echo {self.system}/
            elif [[ $1 == --repo-list ]]; then printf '%s\\n' $REPOS
            elif [[ $1 == --repo && $3 == Server && -n $MIRROR ]]; then echo "$MIRROR/$2"; fi""",
        )
        self.tool("checkupdates", f'echo "checkupdates $*" >> {self.calls}')
        self.tool(
            "pacdelta",
            f"""
            echo "pacdelta $*" >> {self.calls}
            [[ -n $PACDELTA_FAIL ]] && exit 1
            if [[ $1 == repos ]]; then
                PYTHONPATH={src} exec {sys.executable} -m pacdelta.client repos --server {self.out.as_uri()}
            fi
            PYTHONPATH={src} exec {sys.executable} -m pacdelta.client "$@" --server {self.out.as_uri()} \\
                --no-seed --cache {self.tmp}/cache""",
        )

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def tool(self, name: str, body: str):
        path = self.bin / name
        path.write_text("#!/usr/bin/bash\n" + "\n".join(line.strip() for line in body.splitlines()) + "\n")
        path.chmod(0o755)

    def run_script(self, *args: str, repos: str = "core", **env: str) -> list[str]:
        environ = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "TMPDIR": str(self.tmp),
            "REPOS": repos,
            **env,
        }
        environ.pop("CHECKUPDATES_DB", None)
        result = subprocess.run([str(SCRIPT), *args], env=environ, check=True, capture_output=True, text=True)
        self.stderr = result.stderr
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def db(self) -> Path:
        return self.tmp / f"checkup-db-{os.getuid()}" / "sync" / "core.db"

    def test_official_repos_only(self):
        calls = self.run_script("-c")
        self.assertEqual(calls[-1], "checkupdates --nosync -c")
        self.assertEqual(calls[0], "pacdelta repos")
        self.assertTrue(calls[1].startswith("pacdelta sync --quiet --dbpath"))
        self.assertEqual(self.db().read_bytes(), NEW.read_bytes())
        self.assertTrue((self.db().parent.parent / "local").is_symlink())
        self.assertEqual((self.system / "sync" / "core.db").read_bytes(), OLD.read_bytes())

    def test_other_repos_still_sync(self):
        calls = self.run_script(repos="core custom")
        self.assertEqual(calls[-1], "checkupdates ")
        self.assertEqual(self.db().read_bytes(), NEW.read_bytes())

    def test_repos_come_from_the_server(self):
        calls = self.run_script(repos="core core-testing")  # the server doesn't publish core-testing
        self.assertEqual(calls[-1], "checkupdates ")
        self.assertIn("--repo core", calls[-2])
        self.assertNotIn("core-testing", calls[-2])
        calls = self.run_script(repos="core core-testing", PACDELTA_REPOS="core core-testing")
        self.assertEqual(calls[-1], "checkupdates ")  # sync fails (unknown repo): plain checkupdates
        self.assertIn("server does not publish: core-testing", self.stderr)
        self.assertIn("pacdelta failed, falling back to a full sync", self.stderr)

    def test_stale_mirror_holds_the_update_back(self):
        mirror = self.tmp / "mirror"
        (mirror / "core").mkdir(parents=True)
        shutil.copy(OLD, mirror / "core" / "core.db")
        os.utime(mirror / "core" / "core.db", (1_600_000_000, 1_600_000_000))
        calls = self.run_script(MIRROR=mirror.as_uri())
        self.assertEqual(calls[-1], "checkupdates --nosync")
        self.assertEqual(self.db().read_bytes(), OLD.read_bytes())  # what pacman -Syu would see
        shutil.copy(NEW, mirror / "core" / "core.db")  # the mirror catches up
        later = int(time.time()) + 60
        os.utime(mirror / "core" / "core.db", (later, later))
        self.run_script(MIRROR=mirror.as_uri())
        self.assertEqual(self.db().read_bytes(), NEW.read_bytes())

    def test_nosync_skips_pacdelta(self):
        self.assertEqual(self.run_script("-cn"), ["checkupdates -cn"])

    def test_failure_falls_back_to_checkupdates(self):
        calls = self.run_script("-d", PACDELTA_FAIL="1")
        self.assertEqual(calls[-1], "checkupdates -d")
        self.assertIn("cannot reach the pacdelta server", self.stderr)
