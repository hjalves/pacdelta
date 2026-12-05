import gzip
import io
import os
import shutil
import tarfile
import tempfile
import unittest
from pathlib import Path

from pacdelta import client, db, server
from pacdelta.manifest import Index, Manifest, manifest_path, object_path
from pacdelta.tar import get_owner, iter_entries, with_owner

DATA = Path(__file__).parent / "data"
OLD = DATA / "core-old.db"
NEW = DATA / "core-new.db"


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
        server.main(["import", str(self.out), str(weird)])
        entry = __import__("json").loads((self.out / ".pacdelta" / "archive" / "core.jsonl").read_text())
        self.assertIsNone(entry["manifest"])
        self.assertEqual((self.out / ".pacdelta" / entry["raw"]).read_bytes(), weird.read_bytes())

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
        self.assertEqual(self.sync("--mirror", self.mirror_url), 0)
        self.assertEqual(self.local(), NEW.read_bytes())

    def test_unreproducible_snapshot_is_published_without_delta(self):
        weird = self.tmp / "weird.db"
        weird.write_bytes(gzip.compress(db.gzip_decompress(NEW.read_bytes()), compresslevel=9, mtime=0))
        self.publish(weird)
        index = Index.from_bytes((self.out / "index.json").read_bytes())
        self.assertIsNone(index.repos["core"].manifest)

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

    def test_gc_keeps_recent_objects(self):
        self.publish(OLD)
        self.publish(NEW)
        server.main(["gc", str(self.out), "--keep", "1"])
        self.assertEqual(len(list((self.out / "manifests").iterdir())), 1)
        shutil.copy(OLD, self.dbpath / "core.db")
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.local(), NEW.read_bytes())


if __name__ == "__main__":
    unittest.main()
