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
            for count in (1, 7, 1024):
                buckets = db.make_buckets(split.packages, count)
                self.assertEqual(db.assemble_tar(buckets, split.owner, split.tar_size), tar)
            self.assertEqual(db.gzip_compress(tar), raw)

    def test_owner_does_not_affect_buckets(self):
        raw = OLD.read_bytes()
        other = b"001750 \0" * 2 + b"someone".ljust(32, b"\0") + b"users".ljust(32, b"\0")
        a = db.split_tar(db.gzip_decompress(raw))
        b = db.split_tar(db.gzip_decompress(reown(raw, other)))
        self.assertNotEqual(a.owner, b.owner)
        self.assertEqual(db.make_buckets(a.packages, 64), db.make_buckets(b.packages, 64))

    def test_package_stays_in_its_bucket(self):
        self.assertEqual(db.bucket_of(b"linux", 1024), db.bucket_of(b"linux", 1024))
        self.assertLess(db.bucket_of(b"linux", 1024), 1024)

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

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def publish(self, path: Path, mtime: int = 1_700_000_000):
        server.main(["import", str(self.out), "core", str(path), "--mtime", str(mtime)])

    def sync(self, *extra: str) -> int:
        return client.main(["sync", "--server", self.server_url, "--dbpath", str(self.dbpath), *extra])

    def local(self) -> bytes:
        return (self.dbpath / "core.db").read_bytes()

    def test_delta_update(self):
        self.publish(OLD)
        self.publish(NEW, mtime=1_700_000_123)
        shutil.copy(OLD, self.dbpath / "core.db")

        c = client.Client(self.server_url, self.dbpath, None)
        index, _ = c.fetch_index()
        result = c.sync_repo("core", index)
        self.assertEqual(result.status, "delta")
        self.assertEqual(self.local(), NEW.read_bytes())
        self.assertEqual(os.stat(self.dbpath / "core.db").st_mtime, 1_700_000_123)

        manifest = Manifest.from_compressed(
            index.repos["core"].manifest, (self.out / manifest_path(index.repos["core"].manifest)).read_bytes()
        )
        nonempty = sum(1 for i in manifest.objects if i)
        self.assertLess(result.requests - 1, nonempty)  # fetched only some buckets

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
        index = Index.from_bytes((self.out / "index.json").read_bytes())
        manifest_id = index.repos["core"].manifest
        manifest = Manifest.from_compressed(manifest_id, (self.out / manifest_path(manifest_id)).read_bytes())
        old_ids = set(client.Client(self.server_url, self.dbpath, None).local_buckets(manifest.bucket_count))
        victim = next(i for i in manifest.objects if i and i not in old_ids)
        (self.out / object_path(victim)).write_bytes(b"garbage")
        self.assertEqual(self.sync("--mirror", self.mirror_url), 0)
        self.assertEqual(self.local(), NEW.read_bytes())

    def test_unreproducible_snapshot_is_published_without_delta(self):
        weird = self.tmp / "weird.db"
        weird.write_bytes(gzip.compress(db.gzip_decompress(NEW.read_bytes()), compresslevel=9, mtime=0))
        self.publish(weird)
        index = Index.from_bytes((self.out / "index.json").read_bytes())
        self.assertIsNone(index.repos["core"].manifest)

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
